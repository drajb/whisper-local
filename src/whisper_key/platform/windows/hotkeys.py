# platform/windows/hotkeys.py
# Global hotkey registration via the `global-hotkeys` library, including the key
# name mapping from this app's config syntax to the library's expected format,
# Start menu suppression for chords that contain the Win key (issue #51), and a
# supervisor that keeps the hotkeys alive if the library's thread dies (#70).
# macOS mirror: platform/macos/hotkeys.py (NSEvent taps).
import logging
import queue
import sys
import threading
import time
import traceback

from global_hotkeys import (clear_hotkeys, hotkey_checker, register_hotkeys,
                            start_checking_hotkeys, stop_checking_hotkeys)

from . import keyboard

logger = logging.getLogger(__name__)

# global-hotkeys library expects: 'control + window + shift' format
KEY_MAP = {
    'ctrl': 'control',
    'win': 'window',
    'windows': 'window',
    'cmd': 'window',
    'super': 'window',
    'esc': 'escape',
}

# Every key name register() accepts: the library's own table plus this app's
# aliases. hotkey_validation checks config against it so an unknown key is
# caught before register() raises on it (issue #52).
def known_key_names() -> frozenset:
    from global_hotkeys.keycodes import vk_key_names
    return frozenset(vk_key_names) | frozenset(KEY_MAP)

def _normalize_hotkey(hotkey_str: str) -> str:
    keys = hotkey_str.lower().split('+')
    converted = [KEY_MAP.get(k.strip(), k.strip()) for k in keys]
    return ' + '.join(converted)


# The library's names for the Win key: 'window' is either one, the others pin a side.
_WIN_KEY_NAMES = {'window', 'left_window', 'right_window'}


def _contains_win_key(normalized_hotkey: str) -> bool:
    return any(part.strip() in _WIN_KEY_NAMES for part in normalized_hotkey.split('+'))


# ── Running hotkey actions off the polling thread (issue #70) ────────────────
# global-hotkeys polls GetAsyncKeyState on ONE thread and calls our callbacks
# from inside that loop. A callback that raised killed the thread, and one that
# blocked (a lock, a stuck audio device) stopped all polling: either way every
# hotkey went dead with nothing in the log until the app was restarted. So the
# polling thread now only queues the action, and a separate worker runs the
# actions in order (press before release). Polling never waits on app work.

_action_queue: "queue.Queue" = queue.Queue()
_worker_lock = threading.Lock()
_worker_thread = None
# (label, start time, thread id) of the action running now, for the watchdog.
_running_action = None


def _run_actions_forever():
    global _running_action
    while True:
        label, action = _action_queue.get()
        _running_action = (label, time.monotonic(), threading.get_ident())
        try:
            action()
        except Exception:
            # Logged, not raised: one failing action must not stop the others.
            logger.exception(f"Hotkey action failed: {label}")
        finally:
            _running_action = None
            _action_queue.task_done()


def _ensure_worker():
    global _worker_thread
    with _worker_lock:
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_thread = threading.Thread(target=_run_actions_forever, daemon=True,
                                              name='hotkey-actions')
            _worker_thread.start()


# The callback the library sees: queue the real one and return at once.
def _queued(callback, label: str):
    if callback is None:
        return None

    def enqueue():
        _ensure_worker()
        _action_queue.put((label, callback))
    return enqueue


# Waits until every queued action has run. For tests and orderly shutdown.
def wait_for_pending_actions(timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while _action_queue.unfinished_tasks:
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


# global-hotkeys polls GetAsyncKeyState, so it sees keys but can't consume them:
# releasing Win after Ctrl+Win would still open Start (issue #51). The library
# calls a press callback once per press, the moment the whole chord is down, so
# Win is still held here and one mask tap per press is enough. The tap runs on
# the polling thread itself, before the action is queued, so it lands while Win
# is guaranteed to still be down.
def _with_start_menu_suppressed(press_callback):
    if press_callback is None:
        return None

    def press():
        try:
            keyboard.suppress_start_menu()
        except Exception as e:
            # Worst case Start opens; the hotkey itself must still fire.
            logger.debug(f"Start menu suppression failed: {e}")
        press_callback()
    return press


# ── Registration ─────────────────────────────────────────────────────────────
# REPLACES the current bindings — it does not add to them. The macOS mirror
# rebinds its whole list on every call, and callers rely on that: the pause
# hotkey re-registers a reduced set and then the full set again on resume.
#
# global-hotkeys keeps its registrations across stop_checking_hotkeys(), so
# without clear_hotkeys() the second register() raises "already registered".
# That exception aborted the pause path before start() could run, leaving the
# listener stopped with every hotkey dead — including pause itself, so there
# was no way back without restarting the app (issue #6).
#
# Like the library's clear_hotkeys(), this stops checking: call start() after.
def register(bindings: list):
    with _lifecycle_lock:
        _stop_checking_locked()
        clear_hotkeys()
        normalized = []
        for binding in bindings:
            hotkey = _normalize_hotkey(binding[0])
            press_callback = _queued(binding[1] if len(binding) > 1 else None, f"{hotkey} press")
            release_callback = _queued(binding[2] if len(binding) > 2 else None, f"{hotkey} release")
            if _contains_win_key(hotkey):
                press_callback = _with_start_menu_suppressed(press_callback)
            normalized.append([hotkey, press_callback, release_callback] + list(binding[3:]))
        register_hotkeys(normalized)


# ── The polling thread and its watchdog (issue #70) ─────────────────────────
# The app starts the library's polling loop on a thread it owns, so it can tell
# when that thread has died (an exception inside the library) and start a new
# one, instead of sitting deaf until restarted. The watchdog also logs the
# stack of any hotkey action that runs far too long, which is what a hang
# looks like from the outside.

_lifecycle_lock = threading.RLock()
_checker_thread = None
_should_be_checking = False
_watchdog_thread = None

_WATCHDOG_INTERVAL_SECONDS = 2.0
# Generous: an AI transform hotkey legitimately waits on the local model.
_SLOW_ACTION_SECONDS = 30.0


# True when this library version exposes the loop we drive ourselves; older or
# newer versions fall back to the library's own start, without supervision.
def _can_supervise() -> bool:
    return hasattr(hotkey_checker, 'run') and hasattr(getattr(hotkey_checker, 'state', None), 'active')


def _start_checker_locked():
    global _checker_thread
    if not _can_supervise():
        start_checking_hotkeys()
        return
    hotkey_checker.state.active = True
    _checker_thread = threading.Thread(target=hotkey_checker.run, daemon=True,
                                       name='hotkey-checker')
    _checker_thread.start()


def _stop_checking_locked():
    global _should_be_checking, _checker_thread
    was_checking = _should_be_checking
    _should_be_checking = False
    stop_checking_hotkeys()
    old_thread, _checker_thread = _checker_thread, None
    # The library's stop only flips a flag; its loop notices within one 20 ms
    # poll. Waiting for it means the bindings are never cleared while it is
    # still iterating them (issue #7).
    if old_thread is not None:
        if old_thread is not threading.current_thread():
            old_thread.join(timeout=1.0)
    elif was_checking:
        time.sleep(_STOP_SETTLE_SECONDS)   # library fallback: no handle to join


def start():
    global _should_be_checking
    with _lifecycle_lock:
        _start_checker_locked()
        _should_be_checking = True
    _ensure_watchdog()


# Without our own thread handle (library fallback) give the library's thread
# 10 poll cycles to notice the stop flag; its own restart path waits 0.7 s.
_STOP_SETTLE_SECONDS = 0.2


def stop():
    with _lifecycle_lock:
        _stop_checking_locked()


def _ensure_watchdog():
    global _watchdog_thread
    with _lifecycle_lock:
        if _watchdog_thread is None or not _watchdog_thread.is_alive():
            _watchdog_thread = threading.Thread(target=_watch_forever, daemon=True,
                                                name='hotkey-watchdog')
            _watchdog_thread.start()


def _watch_forever():
    reported_action = None
    while True:
        time.sleep(_WATCHDOG_INTERVAL_SECONDS)
        try:
            _restart_checker_if_dead()
            reported_action = _report_slow_action(reported_action)
        except Exception as e:
            logger.debug(f"Hotkey watchdog check failed: {e}")


# One pass of the watchdog: if the hotkeys should be live but the polling
# thread is gone, say so in the log and bring it back.
def _restart_checker_if_dead() -> bool:
    with _lifecycle_lock:
        if not _should_be_checking or not _can_supervise():
            return False
        # The library's loop exits on its own once the main thread has ended
        # (the app is shutting down): that is not a failure to repair.
        if not threading.main_thread().is_alive():
            return False
        if _checker_thread is not None and _checker_thread.is_alive():
            return False
        logger.error("The hotkey listener stopped unexpectedly; restarting it")
        _start_checker_locked()
        return True


# Logs, once per action, which hotkey action has been running too long and
# where it is stuck. Returns the action now reported, so it isn't repeated.
def _report_slow_action(already_reported):
    running = _running_action
    if running is None or running is already_reported:
        return already_reported
    label, started, thread_id = running
    elapsed = time.monotonic() - started
    if elapsed < _SLOW_ACTION_SECONDS:
        return already_reported
    frame = sys._current_frames().get(thread_id)
    where = ''.join(traceback.format_stack(frame)) if frame else '(stack unavailable)'
    logger.warning(f"Hotkey action '{label}' has been running for {elapsed:.0f}s; "
                   f"other hotkeys wait until it finishes. It is at:\n{where}")
    return running
