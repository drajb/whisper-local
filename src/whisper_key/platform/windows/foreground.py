# platform/windows/foreground.py
# Identifies the focused window's executable and title, which per-app rules use
# to decide delivery and formatting behaviour, and the exact input target (window
# plus focused control) so a paste can be checked against where dictation began.
# macOS mirror: platform/macos/foreground.py.
import ctypes
import ctypes.wintypes as wt
import logging
import os

logger = logging.getLogger(__name__)

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32
_psapi = ctypes.windll.psapi

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010


def get_foreground_app() -> dict:
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return {}

        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == 0:
            return {}

        handle = _kernel32.OpenProcess(
            PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid.value
        )
        if not handle:
            return {}

        try:
            buf = ctypes.create_unicode_buffer(520)
            _psapi.GetModuleFileNameExW(handle, None, buf, 520)
            exe_path = buf.value
        finally:
            _kernel32.CloseHandle(handle)

        title_len = _user32.GetWindowTextLengthW(hwnd)
        title_buf = ctypes.create_unicode_buffer(title_len + 1)
        _user32.GetWindowTextW(hwnd, title_buf, title_len + 1)

        return {
            'exe': os.path.basename(exe_path).lower() if exe_path else '',
            'path': exe_path,
            'title': title_buf.value,
        }
    except Exception as e:
        logger.debug(f"Foreground app probe failed: {e}")
        return {}


# ── Input target identity ─────────────────────────────────────────────────────
# The exe name alone can't tell two windows of one app apart (two Notepads, or
# an IntelliJ editor and terminal both being idea64.exe), so the identity is
# the foreground window handle plus the control that has keyboard focus in it.

class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ('cbSize', wt.DWORD),
        ('flags', wt.DWORD),
        ('hwndActive', wt.HWND),
        ('hwndFocus', wt.HWND),
        ('hwndCapture', wt.HWND),
        ('hwndMenuOwner', wt.HWND),
        ('hwndMoveSize', wt.HWND),
        ('hwndCaret', wt.HWND),
        ('rcCaret', wt.RECT),
    ]


# An opaque, comparable identity of where typed text would land right now:
# (foreground window, focused child control). The focused control is 0 when
# the owning thread won't say. None means "unknown", and callers then keep
# today's behaviour rather than block a paste they can't judge.
def get_input_target():
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return None
        focus = 0
        thread_id = _user32.GetWindowThreadProcessId(hwnd, None)
        if thread_id:
            info = _GUITHREADINFO()
            info.cbSize = ctypes.sizeof(_GUITHREADINFO)
            if _user32.GetGUIThreadInfo(thread_id, ctypes.byref(info)):
                focus = info.hwndFocus or 0
        return (int(hwnd), int(focus))
    except Exception as e:
        logger.debug(f"Input target probe failed: {e}")
        return None
