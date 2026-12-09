# hotkey_validation.py
# Checks a hotkey string ("ctrl+shift+space") before it reaches the platform
# backend, which on Windows raises on an unknown key and used to stop the app
# from starting (issue #52). UI-independent: config, listener and Settings use it.

from functools import lru_cache
from typing import Collection, Optional

# Every hotkey setting the listener registers. The first two must always be
# set: without a record and a stop key the app can't be used at all.
REQUIRED_HOTKEY_SETTINGS = ('recording_hotkey', 'stop_key')
OPTIONAL_HOTKEY_SETTINGS = ('auto_send_key', 'cancel_combination', 'command_hotkey',
                            'rephrase_hotkey', 'pause_hotkey', 'paste_last_hotkey')
HOTKEY_SETTINGS = REQUIRED_HOTKEY_SETTINGS + OPTIONAL_HOTKEY_SETTINGS
# Hotkeys that press Enter, run a command or type into the focused app. When
# one of these can't be used it is switched OFF, never swapped for a default
# chord the user didn't choose: fail closed.
ACTING_HOTKEY_SETTINGS = ('auto_send_key', 'command_hotkey', 'paste_last_hotkey', 'rephrase_hotkey')


# The key names this platform's hotkey backend accepts, aliases included, or
# None when the backend's table can't be loaded here (Linux, a test env without
# pywin32/pyobjc). Cached: the table never changes while the app runs.
@lru_cache(maxsize=1)
def backend_key_names() -> Optional[frozenset]:
    try:
        from .platform import hotkeys
        names = hotkeys.known_key_names()
    except Exception:
        return None
    # A stand-in platform module (tests) answers with a mock, not a set.
    if not isinstance(names, (set, frozenset)):
        return None
    return frozenset(name.lower() for name in names)


# Returns why `combination` can't be used as a hotkey, or None if it can.
# `required` rejects an empty value (recording_hotkey and stop_key); optional
# hotkeys may be "" or None to switch them off. `known_keys` overrides the
# backend's table; when no table is available only the structure is checked,
# so a missing table never rejects every hotkey.
def validate_hotkey(combination, required: bool = True,
                    known_keys: Optional[Collection[str]] = None) -> Optional[str]:
    if combination is None or (isinstance(combination, str) and not combination.strip()):
        return "a key is required" if required else None
    if not isinstance(combination, str):
        return f"must be text like ctrl+shift+space, not {type(combination).__name__}"

    tokens = [token.strip().lower() for token in combination.split('+')]
    if any(not token for token in tokens):
        return "has an empty key between '+' signs"

    table = known_keys if known_keys is not None else backend_key_names()
    if table is None:
        return None
    table = {name.lower() for name in table}
    unknown = [token for token in tokens if token not in table]
    if unknown:
        return f"unknown key {', '.join(repr(t) for t in unknown)}"
    return None


# Convenience for a settings field: knows which hotkey settings are required.
def validate_hotkey_setting(setting: str, combination,
                            known_keys: Optional[Collection[str]] = None) -> Optional[str]:
    return validate_hotkey(combination, required=setting in REQUIRED_HOTKEY_SETTINGS,
                           known_keys=known_keys)
