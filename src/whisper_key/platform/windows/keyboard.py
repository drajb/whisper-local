# platform/windows/keyboard.py
# Synthesises keystrokes for auto-paste and auto-send via the Win32 SendInput
# API. SendInput is used rather than higher-level helpers because it is the only
# approach that reliably reaches elevated windows and games.
# macOS mirror: platform/macos/keyboard.py (Quartz events).
import ctypes
import ctypes.wintypes as wintypes

user32 = ctypes.windll.user32

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_RETURN = 0x0D
VK_TAB = 0x09


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class INPUT(ctypes.Structure):
    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_union", _INPUT_UNION),
    ]


VK_MAP = {
    "enter": VK_RETURN, "return": VK_RETURN,
    "tab": VK_TAB,
    "backspace": 0x08, "delete": 0x2E, "escape": 0x1B, "esc": 0x1B,
    "space": 0x20,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "insert": 0x2D,
    "ctrl": 0xA2, "control": 0xA2, "lctrl": 0xA2, "rctrl": 0xA3,
    "shift": 0xA0, "lshift": 0xA0, "rshift": 0xA1,
    "alt": 0xA4, "lalt": 0xA4, "ralt": 0xA5,
    "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C,
    "cmd": 0x5B, "command": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "media_play_pause": 0xB3, "media_next": 0xB0, "media_prev": 0xB1, "media_stop": 0xB2,
    "volume_up": 0xAF, "volume_down": 0xAE, "volume_mute": 0xAD,
}

for c in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[c] = ord(c.upper())
for d in "0123456789":
    VK_MAP[d] = ord(d)

def _make_vk_input(vk, flags=0):
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki.wVk = vk
    inp.ki.dwFlags = flags
    return inp


def _make_unicode_input(char_code, flags=0):
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki.wVk = 0
    inp.ki.wScan = char_code
    inp.ki.dwFlags = KEYEVENTF_UNICODE | flags
    return inp


def _send(inputs):
    n = len(inputs)
    array = (INPUT * n)(*inputs)
    user32.SendInput(n, array, ctypes.sizeof(INPUT))


def validate_delivery_method(method: str) -> str:
    return method


def set_delay(delay: float):
    pass


def send_key(key: str):
    vk = VK_MAP.get(key.lower())
    if vk is None:
        return
    _send([_make_vk_input(vk), _make_vk_input(vk, KEYEVENTF_KEYUP)])


def send_hotkey(*keys: str):
    down = []
    up = []
    for key in keys:
        vk = VK_MAP.get(key.lower())
        if vk is None:
            continue
        down.append(_make_vk_input(vk))
        up.insert(0, _make_vk_input(vk, KEYEVENTF_KEYUP))
    _send(down + up)


# The platform's own copy and paste chords, for callers that must not hardcode
# one: Ctrl here, Command on macOS. A caller that sent 'ctrl'+'c' on a Mac
# pressed Control-C, which copies nothing, so rephrase and selection-seeding
# silently did nothing there. macOS mirror: same names.
def send_copy():
    send_hotkey('ctrl', 'c')


def send_paste():
    send_hotkey('ctrl', 'v')


# ── Start menu suppression for Win-key hotkeys (issue #51) ──────────────────
# Windows opens Start when Win is released, unless some other key event
# happened while Win was down. The polling hotkey backend can't swallow keys,
# so Ctrl+Win (the default record hotkey) used to pop Start over the app being
# dictated into. Tapping an unassigned virtual key while Win is still held is
# that "other key event": Start stays shut and nothing else reacts to the key.
# AutoHotkey's menu mask key (#MenuMaskKey) uses this same code, 0xE8.
#
# 0xE8 is safe from our own hotkeys: global-hotkeys polls only the keys named
# in registered chords, and no chord or stop key in this app names 0xE8.
VK_MENU_MASK = 0xE8


def suppress_start_menu():
    _send([_make_vk_input(VK_MENU_MASK), _make_vk_input(VK_MENU_MASK, KEYEVENTF_KEYUP)])


def type_text(text: str):
    inputs = []
    for char in text:
        if char == "\n":
            inputs.append(_make_vk_input(VK_RETURN))
            inputs.append(_make_vk_input(VK_RETURN, KEYEVENTF_KEYUP))
        elif char == "\t":
            inputs.append(_make_vk_input(VK_TAB))
            inputs.append(_make_vk_input(VK_TAB, KEYEVENTF_KEYUP))
        else:
            code = ord(char)
            if code > 0xFFFF:
                high = 0xD800 + ((code - 0x10000) >> 10)
                low = 0xDC00 + ((code - 0x10000) & 0x3FF)
                inputs.append(_make_unicode_input(high))
                inputs.append(_make_unicode_input(high, KEYEVENTF_KEYUP))
                inputs.append(_make_unicode_input(low))
                inputs.append(_make_unicode_input(low, KEYEVENTF_KEYUP))
            else:
                inputs.append(_make_unicode_input(code))
                inputs.append(_make_unicode_input(code, KEYEVENTF_KEYUP))

    if inputs:
        _send(inputs)


# Shift, Ctrl, Alt, left/right Win. Checked before synthesizing a paste from a
# hotkey, because a modifier the user is still physically holding would merge
# into it (Alt+Shift held + Ctrl+V = Ctrl+Alt+Shift+V).
_MODIFIER_VKS = (0x10, 0x11, 0x12, 0x5B, 0x5C)


def modifiers_held() -> bool:
    return any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in _MODIFIER_VKS)


# Whether Backspace or Delete went down since the last call. Windows remembers
# one press per key, so nothing has to listen to the keyboard meanwhile.
def delete_key_used() -> bool:
    states = [user32.GetAsyncKeyState(vk) for vk in (0x08, 0x2E)]
    return any(state & 0x8001 for state in states)
