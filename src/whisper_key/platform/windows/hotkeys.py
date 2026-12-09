# platform/windows/hotkeys.py
# Global hotkey registration via the `global-hotkeys` library, including the key
# name mapping from this app's config syntax to the library's expected format,
# and Start menu suppression for chords that contain the Win key (issue #51).
# macOS mirror: platform/macos/hotkeys.py (NSEvent taps).
import logging
import time

from global_hotkeys import (clear_hotkeys, register_hotkeys, start_checking_hotkeys,
                             stop_checking_hotkeys)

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


# global-hotkeys polls GetAsyncKeyState, so it sees keys but can't consume them:
# releasing Win after Ctrl+Win would still open Start (issue #51). The library
# calls a press callback once per press, the moment the whole chord is down, so
# Win is still held here and one mask tap per press is enough. The tap goes
# first because the app's callback can take a while (starting a recording).
def _with_start_menu_suppressed(press_callback):
    if press_callback is None:
        return None

    def press():
        try:
            keyboard.suppress_start_menu()
        except Exception as e:
            # Worst case Start opens; the hotkey itself must still fire, and an
            # exception escaping here would kill the library's checker thread.
            logger.debug(f"Start menu suppression failed: {e}")
        press_callback()
    return press

# REPLACES the current bindings — it does not add to them. The macOS mirror
# rebinds its whole list on every call, and callers rely on that: the pause
# hotkey re-registers a reduced set and then the full set again on resume.
#
# global-hotkeys keeps its registrations across stop_checking_hotkeys(), so
# without clear_hotkeys() the second register() raises "already registered".
# That exception aborted the pause path before start() could run, leaving the
# listener stopped with every hotkey dead — including pause itself, so there
# was no way back without restarting the app (issue #6).
def register(bindings: list):
    clear_hotkeys()
    normalized = []
    for binding in bindings:
        hotkey = _normalize_hotkey(binding[0])
        press_callback = binding[1] if len(binding) > 1 else None
        if _contains_win_key(hotkey):
            press_callback = _with_start_menu_suppressed(press_callback)
        normalized.append([hotkey, press_callback] + binding[2:])
    register_hotkeys(normalized)

def start():
    start_checking_hotkeys()

# global-hotkeys' stop only flips a flag — it never joins the checker thread,
# which polls on a 20 ms cycle. Returning immediately leaves a window where a
# caller that re-registers next (settings change, transforms refresh) clears
# the bindings dict while that thread is still iterating it, raising
# RuntimeError and killing it (issue #7). Give it 10 poll cycles to notice.
# The library's own restart path waits 0.7 s for the same reason.
_STOP_SETTLE_SECONDS = 0.2


def stop():
    stop_checking_hotkeys()
    time.sleep(_STOP_SETTLE_SECONDS)
