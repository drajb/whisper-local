# platform/windows/console.py
# Show/hide/own the console window. The pyapp .exe launches with a console the
# user didn't ask for, so the app hides it and treats the tray as the real UI;
# these helpers also detect whether we own the window (vs being run from an
# existing terminal, where hiding it would be rude). relaunch_windowless()
# implements console.start_hidden for console-subsystem launches (issue #53).
# macOS mirror: platform/macos/console.py (no-op stubs).
import ctypes
import ctypes.wintypes as wintypes
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

logger = logging.getLogger(__name__)

# Set on the windowless child that relaunch_windowless() starts, so the child
# never relaunches again and never allocates a console of its own. Popped at
# import, before anything can spawn a subprocess: a tray Restart from the child
# must start a normal launch that honours console.start_hidden afresh, not
# inherit "already relaunched" and keep its console.
_RELAUNCHED_ENV = "WHISPER_LOCAL_WINDOWLESS_CHILD"
_is_windowless_child = os.environ.pop(_RELAUNCHED_ENV, None) == "1"

SW_HIDE = 0
SW_RESTORE = 9
STD_OUTPUT_HANDLE = -11
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
ENABLE_PROCESSED_OUTPUT = 0x0001

LF_FACESIZE = 32
FF_MODERN = 0x30
FIXED_PITCH = 0x01
TMPF_TRUETYPE = 0x04

_hwnd = None
_active = False


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class CONSOLE_FONT_INFOEX(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("nFont", wintypes.DWORD),
        ("dwFontSize", COORD),
        ("FontFamily", ctypes.c_uint),
        ("FontWeight", ctypes.c_uint),
        ("FaceName", ctypes.c_wchar * LF_FACESIZE),
    ]


def _get_hwnd():
    global _hwnd
    if _hwnd is None:
        _hwnd = kernel32.GetConsoleWindow()
    return _hwnd


WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1


def _set_icon():
    hwnd = _get_hwnd()
    exe_path = os.environ.get("PYAPP", "")
    if not hwnd or not exe_path:
        return
    shell32 = ctypes.windll.shell32
    icon_handle = shell32.ExtractIconW(0, exe_path, 0)
    if icon_handle and icon_handle != 1:
        user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, icon_handle)
        user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, icon_handle)


def _configure_console():
    kernel32.SetConsoleTitleW("Whisper Local")
    _set_icon()

    handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)

    mode = wintypes.DWORD()
    kernel32.GetConsoleMode(handle, ctypes.byref(mode))
    mode.value |= ENABLE_VIRTUAL_TERMINAL_PROCESSING | ENABLE_PROCESSED_OUTPUT
    kernel32.SetConsoleMode(handle, mode)

    font = CONSOLE_FONT_INFOEX()
    font.cbSize = ctypes.sizeof(CONSOLE_FONT_INFOEX)
    font.dwFontSize.X = 0
    font.dwFontSize.Y = 22
    font.FontFamily = FF_MODERN | FIXED_PITCH | TMPF_TRUETYPE
    font.FontWeight = 400
    font.FaceName = "Cascadia Mono"
    kernel32.SetCurrentConsoleFontEx(handle, False, ctypes.byref(font))


def setup():
    global _hwnd, _active
    if not os.environ.get("PYAPP"):
        return
    # The windowless child keeps PYAPP (Restart and the tray's windows relaunch
    # the .exe through it) but must not grow a console: that would undo the
    # whole point of start_hidden. With no console, owns_console() stays False,
    # so the tray drops "Show Console" and apply_console_settings() is a no-op.
    if _is_windowless_child:
        return
    if not kernel32.AllocConsole():
        return
    _hwnd = None
    _get_hwnd()
    sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
    sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace")
    sys.stdin = open("CONIN$", "r")
    _configure_console()
    _active = True


def owns_console():
    return _active


def hide():
    hwnd = _get_hwnd()
    if hwnd:
        user32.ShowWindow(hwnd, SW_HIDE)


def show():
    hwnd = _get_hwnd()
    if hwnd:
        # Just restore + foreground. (A stray SW_HIDE here — copy-pasted from
        # hide() — made the console flicker hidden-then-visible every time.)
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)


def is_minimized():
    hwnd = _get_hwnd()
    if not hwnd:
        return False
    return bool(user32.IsIconic(hwnd))


def start_minimize_monitor(on_minimize):
    def _poll():
        was_minimized = False
        while True:
            if is_minimized():
                if not was_minimized:
                    on_minimize()
                    was_minimized = True
            else:
                was_minimized = False
            time.sleep(0.2)

    thread = threading.Thread(target=_poll, daemon=True)
    thread.start()


# ── console.start_hidden on a console build (issue #53) ─────────────────────
# The released whisper-local.exe and a pip install's python.exe are console-
# subsystem programs, so Windows gives them a console before any of our code
# runs. Hiding it afterwards (hide() above) only works for a console we own,
# which these launches don't. Instead, start the app again under the
# pythonw.exe beside the running interpreter: GUI subsystem, so no console at
# all. Inside the pyapp build that is the pyapp venv's Scripts\pythonw.exe,
# which runs the same installed packages and settings.

# DETACHED_PROCESS: never attach to the parent's console. CREATE_NEW_PROCESS_GROUP:
# a Ctrl+C typed into the terminal we came from must not reach the child.
_CHILD_CREATION_FLAGS = (getattr(subprocess, 'DETACHED_PROCESS', 0x00000008)
                         | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200))


# The pythonw.exe beside sys.executable, or None. Deliberately not the base
# interpreter's pythonw (utils._windowless_python's fallback): from a venv
# that would run without the venv's packages, and the child would die
# silently after this console process had already exited.
def _sibling_pythonw():
    candidate = Path(sys.executable).with_name("pythonw.exe")
    try:
        return str(candidate) if candidate.is_file() else None
    except OSError:
        return None


# Start this app again without a console, passing on `cli_args`. True means the
# child is running and the caller should exit; False means stay as we are.
def relaunch_windowless(cli_args: list) -> bool:
    if _is_windowless_child or not kernel32.GetConsoleWindow():
        return False  # already windowless (the child, or a pythonw launch)
    pythonw = _sibling_pythonw()
    if not pythonw:
        logger.warning(f"console.start_hidden: no pythonw.exe next to {sys.executable}; "
                       "keeping the console window")
        return False
    # PYAPP rides along in the copied environment: the child's Restart and
    # tray windows find the .exe through it.
    env = dict(os.environ)
    env[_RELAUNCHED_ENV] = "1"
    command = [pythonw, "-m", "whisper_key.main"] + list(cli_args)
    try:
        # Standard handles are left alone on purpose: a pythonw child then gets
        # sys.stdin = None, the signal main.py uses to skip interactive prompts.
        subprocess.Popen(command, env=env, creationflags=_CHILD_CREATION_FLAGS, close_fds=True)
    except OSError as e:
        logger.warning(f"console.start_hidden: could not start {pythonw}: {e}; "
                       "keeping the console window")
        return False
    logger.info(f"console.start_hidden: relaunched windowless via {command}")
    return True
