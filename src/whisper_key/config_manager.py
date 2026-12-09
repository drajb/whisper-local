# config_manager.py
# Owns application settings: the shipped `config.defaults.yaml` layered under the
# user's `user_settings.yaml`, which holds ONLY their overrides. A save edits just
# the one changed key in the file on disk; a file that can't be read is never
# overwritten, and the app falls back to a last-known-good copy (issues #54, #55).

import os
import copy
import io
import logging
import time
from typing import Dict, Any, List, Optional

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from .hotkey_validation import (ACTING_HOTKEY_SETTINGS, HOTKEY_SETTINGS, REQUIRED_HOTKEY_SETTINGS,
                                validate_hotkey)
from .settings_file import atomic_write_text, dump_yaml_atomically
from .utils import (resolve_asset_path, beautify_hotkey, get_user_app_data_path, get_version,
                    MOUSE_BUTTON_LABELS)
from .platform import IS_MACOS

REPO_URL = "https://github.com/drajb/whisper-local"

USER_SETTINGS_FILE = 'user_settings.yaml'
# A copy of the user's file from the last time it loaded cleanly. If the real
# file later can't be read, the app runs on this instead of on shipped defaults
# that would quietly re-enable whatever the user had switched off (issue #54).
LAST_GOOD_SETTINGS_FILE = 'user_settings.last-good.yaml'

# When the user's file is unreadable AND there is no last-good copy, the app
# runs on shipped defaults with everything that acts on its own switched off:
# running commands, pressing Enter, pasting or typing into the focused app, and
# sending Ctrl+C or the media key. Fail closed, never open (issue #54).
FAIL_CLOSED_SETTINGS = {
    'voice_commands.enabled': False,
    'hotkey.auto_send_key': '',
    'clipboard.allow_auto_send': False,
    'clipboard.paste_only_into_original_target': True,
    'clipboard.auto_paste': False,
    'streaming.deliver_to_cursor': False,
    'whisper.prompt_from_selection': False,
    'audio.pause_media_on_record': False,
}

# Marks "no such key" where None is a legitimate setting value.
_MISSING = object()


class SettingsFileError(RuntimeError):
    """user_settings.yaml can't be read, so it must not be written either."""


def _build_settings_header():
    version = get_version()
    ref = "master" if version.endswith("-dev") else f"v{version}"
    return (
        f"# Whisper Local {version} - User Settings\n"
        "#\n"
        f"# Available settings: {REPO_URL}/tree/{ref}?tab=readme-ov-file#%EF%B8%8F-configuration\n"
        f"# Defaults reference: {REPO_URL}/blob/{ref}/src/whisper_key/config.defaults.yaml\n"
        "\n"
    )

# Maps whose entries are the user's own (not defined in the defaults), so a
# settings save must keep every entry rather than drop unknown keys.
EXTENSIBLE_PATHS = {'whisper.models', 'streaming.models',
                    'postprocess.styles', 'postprocess.corrections'}


# True for an extensible map and everything below it. A user's `source` under a
# SHIPPED model key (whisper.models.large-v3-turbo.source) is theirs too, and
# dropping it on save sent the app back to downloading the model (issue #50).
def _is_extensible(path: str) -> bool:
    return path in EXTENSIBLE_PATHS or any(path.startswith(p + '.') for p in EXTENSIBLE_PATHS)

def deep_merge_config(default_config: Dict[str, Any],
                      user_config: Dict[str, Any]) -> Dict[str, Any]:

    result = default_config.copy()

    for key, value in user_config.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge_config(result[key], value)
        else:
            result[key] = value

    return result


def _to_plain(obj):
    if isinstance(obj, dict):
        return {k: _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_plain(v) for v in obj]
    return obj


# The part of `config` that differs from `defaults`: what belongs in the user's
# file. Unknown keys are dropped (stale settings) except inside extensible maps.
def _compute_overrides(config, defaults, path_prefix=''):
    overrides = {}
    for key, value in config.items():
        current_path = f"{path_prefix}.{key}" if path_prefix else key
        if key not in defaults:
            if _is_extensible(current_path):
                overrides[key] = value
            continue
        if isinstance(value, dict) and isinstance(defaults[key], dict):
            nested = _compute_overrides(value, defaults[key], current_path)
            if nested:
                overrides[key] = nested
        elif value != defaults[key]:
            overrides[key] = value
    return overrides


def _parse_platform_value(value: str) -> str:
    parts = value.split(' | macos:')
    default_value = parts[0].strip()
    macos_value = parts[1].strip() if len(parts) > 1 else default_value
    return macos_value if IS_MACOS else default_value


def _resolve_platform_values(config: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in config.items():
        if isinstance(value, dict):
            _resolve_platform_values(value)
        elif isinstance(value, str) and ' | macos:' in value:
            config[key] = _parse_platform_value(value)
    return config


# ── Editing the user's file in place ─────────────────────────────────────────
# A save changes one key in the file as it is on disk NOW, so edits made by
# hand (or by another window) since startup survive (issue #55).

# The text as a stream named after its file, so parser errors point at
# "user_settings.yaml", line 3 rather than at "<unicode string>".
def _named_stream(text: str, path: str):
    stream = io.StringIO(text)
    stream.name = path
    return stream


# One-line form of a parser error for logs, the console and the tray.
def _describe_error(error: Exception) -> str:
    text = ' '.join(str(error).split())
    return text if len(text) <= 300 else text[:297] + '...'


# True for "key:" lines that open a nested block (no inline value).
def _opens_block(stripped_line: str) -> bool:
    code = stripped_line.split(' #')[0].rstrip()
    return code.endswith(':') and not code.startswith('-')


# The (mapping, sequence, offset) indentation the user's file already uses, so
# re-dumping it doesn't re-indent lines that weren't changed. Falls back to the
# layout this app has always written: 2-space maps, "  - item" lists.
def _guess_yaml_indent(text: str):
    mapping = sequence = offset = None
    parent_column = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith('#'):
            continue
        column = len(raw) - len(raw.lstrip(' '))
        if parent_column is not None and column >= parent_column:
            if stripped.startswith('- ') and sequence is None:
                offset = column - parent_column
                item = stripped[2:]
                sequence = offset + 2 + (len(item) - len(item.lstrip(' ')))
            elif column > parent_column and mapping is None and not stripped.startswith('-'):
                mapping = column - parent_column
        parent_column = column if _opens_block(stripped) else None
        if mapping is not None and sequence is not None:
            break
    if sequence is None:
        sequence, offset = 4, 2
    return mapping or 2, max(sequence, offset + 2), offset


def _plain_equal(a, b) -> bool:
    return _to_plain(a) == _to_plain(b)


def _get_path(tree, keys, default=_MISSING):
    node = tree
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


# Sets tree[k1][k2]...= value, creating missing maps. Returns False when the
# file already says exactly that, so an unchanged setting isn't rewritten.
def _set_path(tree, keys, value) -> bool:
    node = tree
    for key in keys[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = CommentedMap()
            node[key] = child
        node = child
    if keys[-1] in node and _plain_equal(node[keys[-1]], value):
        return False
    node[keys[-1]] = value
    return True


# Deletes tree[k1][k2]..., then any map that this alone left empty, so the
# file doesn't collect bare "overlay: {}" sections. False if it wasn't there.
def _remove_path(tree, keys) -> bool:
    parents = [tree]
    for key in keys[:-1]:
        child = parents[-1].get(key) if isinstance(parents[-1], dict) else None
        if not isinstance(child, dict):
            return False
        parents.append(child)
    if keys[-1] not in parents[-1]:
        return False
    del parents[-1][keys[-1]]
    for depth in range(len(keys) - 1, 0, -1):
        if parents[depth]:
            break
        del parents[depth - 1][keys[depth - 1]]
    return True


# The fallback for an unreadable file with no last-good copy: shipped defaults
# with every self-acting feature off. Only keys the defaults define are touched.
def _apply_fail_closed(config: Dict[str, Any]):
    for path, safe_value in FAIL_CLOSED_SETTINGS.items():
        keys = path.split('.')
        if _get_path(config, keys) is not _MISSING:
            _set_path(config, keys, safe_value)


class ConfigManager:
    def __init__(self, config_path: str = None, use_user_settings: bool = True, quiet: bool = False):
        if config_path is None:
            config_path = resolve_asset_path("config.defaults.yaml")

        self.default_config_path = config_path
        self.use_user_settings = use_user_settings
        self.config = {}
        self.logger = logging.getLogger(__name__)

        # What went wrong reading user_settings.yaml, worded for the user, or
        # None when it loaded. main.py announces it; --doctor reports it.
        self.settings_file_error: Optional[str] = None
        # What runs instead when it didn't: 'last_good' or 'safe_defaults'.
        self.settings_fallback: Optional[str] = None
        # Settings that were replaced by their default at load, e.g. an invalid
        # hotkey (issue #52), worded for the user.
        self.config_warnings: List[str] = []

        self.config_path = self._determine_config_path(use_user_settings, config_path)

        self.config = self._load_config()

        # Baseline mtime for postprocess hot-reload (see get_postprocess_config).
        self._postprocess_mtime = None
        if self.use_user_settings:
            try:
                self._postprocess_mtime = os.path.getmtime(self.user_settings_path)
            except OSError:
                pass

        if not quiet:
            self._print_config_status()

        self.logger.info("Configuration loaded successfully")

    def _determine_config_path(self, use_user_settings: bool, config_path: str) -> str:
        if use_user_settings:
            whisperkey_dir = get_user_app_data_path()
            self.user_settings_path = os.path.join(whisperkey_dir, USER_SETTINGS_FILE)
            self.last_good_settings_path = os.path.join(whisperkey_dir, LAST_GOOD_SETTINGS_FILE)
            return self.user_settings_path
        else:
            return config_path

    def _ensure_user_settings_exist(self):
        user_settings_dir = os.path.dirname(self.user_settings_path)

        if not os.path.exists(user_settings_dir):
            os.makedirs(user_settings_dir, exist_ok=True)

        if not os.path.exists(self.user_settings_path):
            with open(self.user_settings_path, 'w', encoding='utf-8') as f:
                f.write(_build_settings_header())
            self.logger.info(f"Created user settings at {self.user_settings_path}")

    def _remove_unused_keys_from_user_config(self, user_config: Dict[str, Any], default_config: Dict[str, Any]):

        sections_to_remove = []

        for section, values in user_config.items():
            if section not in default_config:
                self.logger.info(f"Removed invalid config section: {section}")
                sections_to_remove.append(section)
            elif isinstance(values, dict) and isinstance(default_config[section], dict):
                keys_to_remove = []
                for key in values.keys():
                    if key not in default_config[section] and f"{section}.{key}" not in EXTENSIBLE_PATHS:
                        self.logger.info(f"Removed invalid config key: {section}.{key}")
                        keys_to_remove.append(key)

                for key in keys_to_remove:
                    del values[key]

        for section in sections_to_remove:
            del user_config[section]

    # ── Loading ──────────────────────────────────────────────────────────────

    # Builds the effective config. A user file that can't be read or doesn't
    # make sense is NOT papered over with shipped defaults: see
    # _load_fallback_config for what runs instead.
    def _load_config(self):
        default_config = self._load_default_config()
        # Resolved once, so a setting reset to its default gets "ctrl" rather
        # than the raw "ctrl | macos: fn" template string.
        self._resolved_defaults = _resolve_platform_values(copy.deepcopy(default_config))
        self._defaults_baseline = validate_config(
            copy.deepcopy(self._resolved_defaults), self._resolved_defaults, self.logger)

        if not self.use_user_settings:
            self.logger.info(f"Using default configuration from {self.default_config_path}")
            return copy.deepcopy(self._defaults_baseline)

        self._ensure_user_settings_exist()
        try:
            with open(self.config_path, 'r', encoding='utf-8') as file:
                text = file.read()
            config, warnings = self._build_config(text, default_config, self.config_path)
        except Exception as e:
            return self._load_fallback_config(default_config, e)

        self.config_warnings = warnings
        self._save_last_good_copy(text)
        self.logger.info(f"Loaded user configuration from {self.config_path}")
        return config

    # Parses one settings file's text, layers it over the defaults and validates
    # it. Raises on anything that isn't a usable settings file, including YAML
    # that parses but has the wrong shape (e.g. `hotkey: ctrl`).
    def _build_config(self, text: str, default_config: Dict[str, Any], source_path: str):
        user_config = YAML().load(_named_stream(text, source_path))
        if user_config is None:
            user_config = {}
        if not isinstance(user_config, dict):
            raise ValueError("the file must contain sections such as 'hotkey:', "
                             f"not a {type(user_config).__name__}")
        for section, value in list(user_config.items()):
            if value is None:  # "audio:" with nothing under it yet
                user_config[section] = {}
            elif isinstance(default_config.get(section), dict) and not isinstance(value, dict):
                raise ValueError(f"'{section}:' must hold settings indented under it, not {value!r}")
        self._remove_unused_keys_from_user_config(user_config, default_config)
        merged_config = deep_merge_config(copy.deepcopy(default_config), user_config)
        resolved_config = _resolve_platform_values(merged_config)
        warnings: List[str] = []
        validated = validate_config(resolved_config, self._resolved_defaults, self.logger, warnings)
        return validated, warnings

    # The user's file is unreadable. Never overwrite or delete it (they may
    # want to fix it), and never fall back to plain shipped defaults, which
    # would switch back on what they had turned off (issue #54). Prefer the
    # last copy that loaded cleanly; without one, run fail-closed defaults.
    def _load_fallback_config(self, default_config: Dict[str, Any], error: Exception):
        problem = _describe_error(error)
        self.logger.error(f"Could not read {self.config_path}: {problem}")
        intro = (f"Your settings file {self.user_settings_path} could not be read ({problem}). "
                 "It has not been changed.")
        not_saved = "Changes can't be saved until the file is fixed; fix or delete it, then restart."

        if os.path.exists(self.last_good_settings_path):
            try:
                with open(self.last_good_settings_path, 'r', encoding='utf-8') as file:
                    config, warnings = self._build_config(file.read(), default_config,
                                                         self.last_good_settings_path)
                saved_at = time.strftime('%Y-%m-%d %H:%M',
                                         time.localtime(os.path.getmtime(self.last_good_settings_path)))
                self.settings_fallback = 'last_good'
                self.config_warnings = warnings
                self.settings_file_error = (
                    f"{intro} Using your last working settings from {saved_at} "
                    f"({self.last_good_settings_path}) instead. {not_saved}")
                self.logger.warning(f"Using last-known-good settings from {self.last_good_settings_path}")
                return config
            except Exception as e:
                self.logger.error(f"Last-known-good settings unusable too: {_describe_error(e)}")

        config = copy.deepcopy(self._defaults_baseline)
        _apply_fail_closed(config)
        self.settings_fallback = 'safe_defaults'
        self.settings_file_error = (
            f"{intro} No earlier working copy exists, so the default settings are in use "
            "with voice commands, the auto-send key and auto-paste turned off. " + not_saved)
        self.logger.warning("Using fail-closed default settings")
        return config

    # Keeps a copy of a file that just loaded cleanly, for _load_fallback_config.
    # Best effort: failing to write the copy must not stop the app.
    def _save_last_good_copy(self, text: str):
        try:
            if os.path.exists(self.last_good_settings_path):
                with open(self.last_good_settings_path, 'r', encoding='utf-8') as file:
                    if file.read() == text:
                        return
            atomic_write_text(self.last_good_settings_path, text)
        except OSError as e:
            self.logger.warning(f"Could not save a last-known-good settings copy: {e}")

    def _load_default_config(self) -> Dict[str, Any]:
        try:
            yaml = YAML()
            with open(self.default_config_path, 'r', encoding='utf-8') as file:
                default_config = yaml.load(file)

            if default_config:
                self.logger.info(f"Loaded default configuration from {self.default_config_path}")
                return default_config
            else:
                self.logger.error(f"Default config file {self.default_config_path} is empty")
                raise ValueError("Default configuration is empty")

        except Exception as e:
            if "YAML" in str(e):
                self.logger.error(f"Error parsing default YAML config: {e}")
            else:
                self.logger.error(f"Error loading default config file: {e}")
            raise

    # The shipped hotkey settings for this platform: what the hotkey listener
    # falls back to when the configured ones can't be registered (issue #52).
    def get_default_hotkey_config(self) -> Dict[str, Any]:
        return copy.deepcopy(self._defaults_baseline['hotkey'])

    def _print_config_status(self):
        print("📁 Loading configuration...")

        if self.use_user_settings:
            config_dir = os.path.dirname(self.user_settings_path)
            display_dir = self._display_path(config_dir)
            settings_file = os.path.basename(self.user_settings_path)
            if self.settings_fallback == 'last_good':
                print(f"   ✗ Local settings: {display_dir}{os.sep}{settings_file} can't be read; "
                      "using the last working copy")
            elif self.settings_fallback == 'safe_defaults':
                print(f"   ✗ Local settings: {display_dir}{os.sep}{settings_file} can't be read; "
                      "using safe defaults")
            else:
                print(f"   ✓ Local settings: {display_dir}{os.sep}{settings_file}")

            if self.get_voice_commands_config().get('enabled', True):
                print(f"   ✓ Voice commands: {display_dir}{os.sep}commands.yaml")
            else:
                print("   ✓ Voice commands: disabled")

    def _display_path(self, path: str) -> str:
        if IS_MACOS:
            home = os.path.expanduser("~")
            if path.startswith(home):
                return "~" + path[len(home):]
        else:
            appdata = os.getenv('APPDATA', '')
            if appdata and path.startswith(appdata):
                return "%APPDATA%" + path[len(appdata):]
        return path
    
    def _get_stop_key_display(self) -> str:
        return beautify_hotkey(self.config['hotkey']['stop_key'])

    def print_stop_instructions_based_on_config(self):
        recording_mode = self.config['hotkey'].get('recording_mode', 'toggle')

        if recording_mode == 'push_to_talk':
            print("   Release key to stop and transcribe")
            return

        stop_key = self._get_stop_key_display()
        auto_paste_enabled = self.config['clipboard']['auto_paste']
        auto_send_key = self.config['hotkey'].get('auto_send_key', '')

        if auto_paste_enabled:
            print(f"   [{stop_key}] to stop and auto-paste")
        else:
            print(f"   [{stop_key}] to stop and copy to clipboard")

        # With allow_auto_send off the key still stops and pastes, but never
        # sends, so don't advertise ENTER.
        if auto_paste_enabled and auto_send_key and self.config['clipboard'].get('allow_auto_send', True):
            print(f"   [{beautify_hotkey(auto_send_key)}] to auto-paste and send with ENTER")

    def print_startup_hotkey_instructions(self):
        recording_hotkey = beautify_hotkey(self.config['hotkey']['recording_hotkey'])
        recording_mode = self.config['hotkey'].get('recording_mode', 'toggle')
        mode_hint = " (hold to record)" if recording_mode == "push_to_talk" else ""
        if recording_mode == "push_to_talk" and self.config['hotkey'].get('double_tap_to_lock'):
            mode_hint = " (hold to record, double-tap for hands-free)"
        print(f"   [{recording_hotkey}] for transcription{mode_hint}")

        # The mouse button records exactly like the hotkey (issue #36).
        mouse_button = self.config['hotkey'].get('mouse_button')
        if mouse_button in MOUSE_BUTTON_LABELS:
            print(f"   [{MOUSE_BUTTON_LABELS[mouse_button]}] records the same way")

        paste_last = self.config['hotkey'].get('paste_last_hotkey')
        if paste_last:
            print(f"   [{beautify_hotkey(paste_last)}] to paste your last dictation again")

        if self.get_voice_commands_config().get('enabled', True):
            command_hotkey = self.config['hotkey'].get('command_hotkey')
            if command_hotkey:
                print(f"   [{beautify_hotkey(command_hotkey)}] for voice commands")

    def print_command_stop_instructions(self):
        stop_key = self._get_stop_key_display()
        auto_send_key = self.config['hotkey'].get('auto_send_key', '')
        keys = f"{stop_key}/{beautify_hotkey(auto_send_key)}" if auto_send_key else stop_key
        print(f"   [{keys}] to stop and execute command")
    
    def get_whisper_config(self) -> Dict[str, Any]:
        return self.config['whisper'].copy()
    
    def get_hotkey_config(self) -> Dict[str, Any]:
        return self.config['hotkey'].copy()
    
    def get_audio_config(self) -> Dict[str, Any]:
        return self.config['audio'].copy()

    def get_audio_host(self) -> Optional[str]:
        return self.config['audio'].get('host')
    
    def get_clipboard_config(self) -> Dict[str, Any]:
        return self.config['clipboard'].copy()
    
    def get_logging_config(self) -> Dict[str, Any]:
        return self.config['logging'].copy()
    
    def get_vad_config(self) -> Dict[str, Any]:
        return self.config['vad'].copy()
    
    def get_system_tray_config(self) -> Dict[str, Any]:
        return self.config['system_tray'].copy()
    
    def get_audio_feedback_config(self) -> Dict[str, Any]:
        return self.config['audio_feedback'].copy()

    def get_voice_commands_config(self) -> Dict[str, Any]:
        return self.config.get('voice_commands', {}).copy()

    def get_console_config(self) -> Dict[str, Any]:
        return self.config.get('console', {}).copy()

    def get_postprocess_config(self) -> Dict[str, Any]:
        # Hot-reload the postprocess section if user_settings.yaml changed on disk,
        # so Settings-GUI/manual edits to formatting (filler words, inline
        # replacements, absorb, Ollama) apply on the NEXT dictation without an app
        # restart. Scoped to postprocess only — the one section read fresh per
        # delivery with no separately-cached consumer.
        self._reload_postprocess_if_changed()
        return self.config.get('postprocess', {}).copy()

    def _reload_postprocess_if_changed(self):
        if not self.use_user_settings:
            return
        try:
            mtime = os.path.getmtime(self.user_settings_path)
        except OSError:
            return
        if mtime == getattr(self, '_postprocess_mtime', None):
            return
        self._postprocess_mtime = mtime
        try:
            default_config = self._load_default_config()
            yaml = YAML()
            with open(self.config_path, 'r', encoding='utf-8') as f:
                user_config = yaml.load(f) or {}
            merged = deep_merge_config(default_config, user_config)
            resolved = _resolve_platform_values(merged)
            # `history` rides along: it is read per delivery too, so a changed
            # retention applies to the next dictation without a restart.
            for section in ('postprocess', 'history'):
                fresh = resolved.get(section)
                if fresh is not None:
                    self.config[section] = fresh
            self.logger.debug("Reloaded postprocess/history config from disk")
        except Exception as e:
            self.logger.debug(f"postprocess hot-reload failed: {e}")

    def get_terminal_title_config(self) -> Dict[str, Any]:
        return self.config.get('terminal_title', {}).copy()

    def get_streaming_config(self) -> Dict[str, Any]:
        return self.config.get('streaming', {}).copy()

    def get_log_file_path(self) -> str:
        log_filename = self.config['logging']['file']['filename']
        return os.path.join(get_user_app_data_path(), log_filename)

    def get_setting(self, section: str, key: str) -> Any:
        return self.config[section][key]
    
    # ── Saving ───────────────────────────────────────────────────────────────

    def update_audio_host(self, host_name: Optional[str]):
        self.update_user_setting('audio', 'host', host_name)

    # Saves one setting: re-reads user_settings.yaml from disk, changes only
    # this key in it (comments and every other line kept) and writes it back
    # atomically, then updates the running config. Edits made to the file
    # since startup survive (issue #55). Raises SettingsFileError, changing
    # nothing, if the file on disk can't be read.
    def update_user_setting(self, section: str, key: str, value: Any):
        if section not in self.config or key not in self.config[section]:
            self.logger.error(f"Setting {section}:{key} does not exist")
            return
        old_value = self.config[section][key]
        if self.use_user_settings:
            try:
                self._write_setting_to_file([section, key], old_value, value)
            except Exception as e:
                self.logger.error(f"Error updating user setting {section}.{key}: {e}")
                raise
        self.config[section][key] = value
        if old_value != value:
            self.logger.debug(f"Updated setting {section}.{key}: {old_value} -> {value}")

    # Reads the user's file as round-trip YAML. Refuses (SettingsFileError)
    # when it can't be parsed: writing would replace whatever the user wrote
    # with our guess at it, so the broken file is left exactly as it is.
    def _read_user_document(self):
        try:
            with open(self.user_settings_path, 'r', encoding='utf-8') as file:
                text = file.read()
        except FileNotFoundError:
            text = ''
        yaml = YAML()
        yaml.preserve_quotes = True
        try:
            document = yaml.load(_named_stream(text, self.user_settings_path))
            if document is not None and not isinstance(document, dict):
                raise ValueError("the file must contain sections such as 'hotkey:', "
                                 f"not a {type(document).__name__}")
        except Exception as e:
            problem = _describe_error(e)
            raise SettingsFileError(
                f"{self.user_settings_path} has an error ({problem}). "
                "Fix the file, or delete it to start over, then try again. "
                "Whisper Local won't overwrite a settings file it can't read.") from e
        mapping, sequence, offset = _guess_yaml_indent(text)
        yaml.indent(mapping=mapping, sequence=sequence, offset=offset)
        return text, document, yaml

    # Applies one setting change to the file on disk; writes nothing when the
    # file already says it.
    def _write_setting_to_file(self, keys: List[str], old_value, new_value):
        text, document, yaml = self._read_user_document()
        # A file holding only comments (the fresh-install header) loads as None;
        # keep that text in front of the new content.
        prefix = text if document is None and text.strip() else ''
        if document is None:
            document = CommentedMap()
        if not self._apply_setting_change(document, keys, old_value, new_value):
            return
        if not document:
            atomic_write_text(self.user_settings_path, _build_settings_header())
        else:
            if prefix and not prefix.endswith('\n'):
                prefix += '\n'
            dump_yaml_atomically(self.user_settings_path, yaml, document, prefix)
        self.logger.info(f"Saved {'.'.join(keys)} to {self.user_settings_path}")

    # Mirrors one change into `document`. For a map value (a three-part
    # Settings path saves a whole sub-section) only the leaves that differ from
    # `old_value` are touched, so the rest of that section stays as on disk. A
    # value equal to the shipped default is removed, keeping the file
    # overrides-only. Returns True if the document changed.
    def _apply_setting_change(self, document, keys: List[str], old_value, new_value) -> bool:
        if isinstance(old_value, dict) and isinstance(new_value, dict):
            changed = False
            for child in list(new_value) + [k for k in old_value if k not in new_value]:
                old_child = old_value.get(child, _MISSING)
                new_child = new_value.get(child, _MISSING)
                if old_child is not _MISSING and new_child is not _MISSING \
                        and _plain_equal(old_child, new_child):
                    continue
                changed |= self._apply_setting_change(document, keys + [child], old_child, new_child)
            return changed
        if new_value is _MISSING:
            return _remove_path(document, keys)
        default = _get_path(self._defaults_baseline, keys)
        if default is not _MISSING and _plain_equal(new_value, default):
            return _remove_path(document, keys)
        return _set_path(document, keys, _to_plain(copy.deepcopy(new_value)))


def _get_config_value_at_path(config_dict, path):
    keys = path.split('.')
    current = config_dict
    for key in keys:
        current = current[key]
    return current


def _set_config_value_at_path(config_dict, path, value):
    keys = path.split('.')
    current = config_dict
    for key in keys[:-1]:
        current = current[key]
    current[keys[-1]] = value


# The shipped value for `path`, resolved for this platform even when the caller
# passes the raw template ("ctrl | macos: fn").
def _platform_default(default_config, path):
    default_value = _get_config_value_at_path(default_config, path)
    if isinstance(default_value, str) and ' | macos:' in default_value:
        default_value = _parse_platform_value(default_value)
    return default_value


def _set_to_default(config, default_config, path, prev_value, logger):
    default_value = _platform_default(default_config, path)
    _set_config_value_at_path(config, path, default_value)
    logger.warning(f"{prev_value} value not validated for config {path}, setting to default")


def _validate_numeric_range(config, default_config, path, logger, min_val=None, max_val=None):
    current_value = _get_config_value_at_path(config, path)

    if not isinstance(current_value, (int, float)):
        logger.warning(f"{current_value} must be numeric")
        _set_to_default(config, default_config, path, current_value, logger)
    elif min_val is not None and current_value < min_val:
        logger.warning(f"{current_value} must be >= {min_val}")
        _set_to_default(config, default_config, path, current_value, logger)
    elif max_val is not None and current_value > max_val:
        logger.warning(f"{current_value} must be <= {max_val}")
        _set_to_default(config, default_config, path, current_value, logger)


def _resolve_hotkey_conflicts(config, default_config, stop_key, auto_send_key, recording_hotkey, command_hotkey, logger):
    if stop_key == auto_send_key:
        logger.warning(f"   ✗ Auto-send key disabled: '{auto_send_key}' conflicts with stop key")
        _set_config_value_at_path(config, 'hotkey.auto_send_key', '')

    if stop_key == recording_hotkey:
        logger.warning(f"   ✗ Stop key '{stop_key}' conflicts with recording hotkey, resetting to default")
        _set_to_default(config, default_config, 'hotkey.stop_key', stop_key, logger)

    if command_hotkey and command_hotkey == recording_hotkey:
        logger.warning(f"   ✗ Command hotkey disabled: '{command_hotkey}' conflicts with recording hotkey")
        _set_config_value_at_path(config, 'hotkey.command_hotkey', '')


# A safety switch holding anything but true/false is set to `safe_value`
# (whichever of the two types, sends and pastes less), with a warning.
def _validate_safety_switch(config, path, safe_value: bool, logger):
    value = _get_config_value_at_path(config, path)
    if not isinstance(value, bool):
        logger.warning(f"{path}: {value!r} is not true or false; using the safe setting {safe_value}")
        _set_config_value_at_path(config, path, safe_value)


# Replaces every hotkey the platform backend can't register, so a typo like
# "altgt" costs one hotkey instead of the whole app (issue #52). Record, stop,
# cancel and pause get their shipped default; hotkeys that send Enter, run
# commands or type are switched off instead (fail closed). Each change is
# worded for the user in `warnings`.
def _validate_hotkeys(config, default_config, logger, warnings: List[str]):
    for setting in HOTKEY_SETTINGS:
        path = f'hotkey.{setting}'
        value = _get_path(config, path.split('.'))
        if value is _MISSING:
            continue
        problem = validate_hotkey(value, required=setting in REQUIRED_HOTKEY_SETTINGS)
        if not problem:
            continue
        if setting in ACTING_HOTKEY_SETTINGS:
            replacement, outcome = '', "it is switched off until you set a valid key"
        else:
            replacement = _platform_default(default_config, path)
            outcome = f"using the default {replacement!r} instead"
        message = f"Hotkey setting {path} = {value!r} can't be used ({problem}); {outcome}."
        logger.warning(message)
        warnings.append(message)
        _set_config_value_at_path(config, path, replacement)


# Repairs values the app can't use, in place, falling back to the shipped
# default. Messages the user should see are appended to `warnings`.
def validate_config(config, default_config, logger, warnings: Optional[List[str]] = None):
    if warnings is None:
        warnings = []
    _validate_numeric_range(config, default_config, 'audio.max_duration', logger, min_val=0)

    _validate_numeric_range(config, default_config, 'vad.vad_onset_threshold', logger, min_val=0.0, max_val=1.0)
    _validate_numeric_range(config, default_config, 'vad.vad_offset_threshold', logger, min_val=0.0, max_val=1.0)
    _validate_numeric_range(config, default_config, 'vad.vad_min_speech_duration', logger, min_val=0.001, max_val=5.0)
    _validate_numeric_range(config, default_config, 'vad.vad_silence_timeout_seconds', logger, min_val=1.0, max_val=36000.0)

    _validate_numeric_range(config, default_config, 'stats.typing_wpm', logger, min_val=1, max_val=300)

    # YAML reads true/false as booleans, so compare their string forms too.
    silent_mic = str(_get_config_value_at_path(config, 'notifications.silent_microphone')).strip().lower()
    if silent_mic not in ('auto', 'true', 'false'):
        _set_to_default(config, default_config, 'notifications.silent_microphone', silent_mic, logger)

    theme = str(_get_config_value_at_path(config, 'ui.theme') or '').strip().lower()
    if theme not in ('system', 'dark', 'light'):
        _set_to_default(config, default_config, 'ui.theme', theme, logger)

    mouse_button = str(_get_config_value_at_path(config, 'hotkey.mouse_button') or '').strip().lower()
    if mouse_button not in ('', 'middle', 'x1', 'x2', 'both'):
        _set_to_default(config, default_config, 'hotkey.mouse_button', mouse_button, logger)

    # A hand-edited "yes" or 1 must not decide whether dictated speech is kept.
    pause_discards = _get_config_value_at_path(config, 'hotkey.pause_discards_recording')
    if not isinstance(pause_discards, bool):
        _set_to_default(config, default_config, 'hotkey.pause_discards_recording', pause_discards, logger)

    # The delivery safety switches decide whether Enter is pressed and where
    # text is pasted. They fail closed: a value that isn't a real boolean
    # becomes the SAFE setting, not the shipped default. YAML 1.2 reads "no"
    # and "off" as strings, so `allow_auto_send: no` means "off" to the user
    # and must never turn sending back on.
    _validate_safety_switch(config, 'clipboard.allow_auto_send', False, logger)
    _validate_safety_switch(config, 'clipboard.paste_only_into_original_target', True, logger)

    recording_mode = _get_config_value_at_path(config, 'hotkey.recording_mode')
    if recording_mode not in ('toggle', 'push_to_talk'):
        _set_to_default(config, default_config, 'hotkey.recording_mode', recording_mode, logger)

    _validate_hotkeys(config, default_config, logger, warnings)

    stop_key = _get_config_value_at_path(config, 'hotkey.stop_key')
    auto_send_key = _get_config_value_at_path(config, 'hotkey.auto_send_key')
    recording_hotkey = _get_config_value_at_path(config, 'hotkey.recording_hotkey')
    command_hotkey = _get_config_value_at_path(config, 'hotkey.command_hotkey')
    _resolve_hotkey_conflicts(config, default_config, stop_key, auto_send_key, recording_hotkey, command_hotkey, logger)

    return config
