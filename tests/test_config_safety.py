# Regression tests for settings safety: a save edits only the changed key in
# user_settings.yaml (#55) and keeps a local model source (#50), an unreadable
# file fails closed instead of re-enabling what the user turned off (#54), and
# an invalid hotkey never stops the app from starting (#52).
#
# Everything runs against a temp folder standing in for %APPDATA%\whisperkey,
# under the stand-in platform layer the lean CI env needs.

import contextlib
import io
import os
import sys
import tempfile
import unittest
import unittest.mock as mock

from tests.test_smoke import ROOT, fake_platform_modules, reimport_under, _stand_in_module

# The Windows key table, for checks that only make sense where it exists.
WINDOWS_TEST_KEYS = {'control', 'shift', 'alt', 'window', 'escape', 'space', 'enter',
                     'a', 'r', 'v', 'z', 'f12', 'ctrl', 'win', 'esc'}


# Base for tests that build a real ConfigManager on a throwaway settings folder.
class SettingsFolderTestCase(unittest.TestCase):
    def setUp(self):
        reimport_under(self, fake_platform_modules())  # config_manager imports the platform layer
        from whisper_key import config_manager
        self.cm = config_manager
        self.folder = tempfile.mkdtemp()
        self.addCleanup(self._remove_folder)
        patcher = mock.patch.object(config_manager, 'get_user_app_data_path', return_value=self.folder)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = os.path.join(self.folder, 'user_settings.yaml')
        self.last_good = os.path.join(self.folder, 'user_settings.last-good.yaml')

    def _remove_folder(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def write(self, text):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(text)

    def read(self):
        with open(self.path, encoding='utf-8') as f:
            return f.read()

    def load(self):
        return self.cm.ConfigManager(quiet=True)


# ── #55: a save changes one key in the file as it is on disk now ─────────────

class SaveEditsOnlyTheChangedKeyTests(SettingsFolderTestCase):
    STARTUP_FILE = (
        "# My settings - keep this comment\n"
        "overlay:\n"
        "    position: top-left   # where I like it\n"
        "hotkey:\n"
        "    auto_send_key: ''\n"
    )

    def test_external_edit_after_startup_survives_a_tray_change(self):
        self.write(self.STARTUP_FILE)
        config = self.load()
        # Edited by hand while the app runs: two keys the tray knows nothing about.
        edited = self.STARTUP_FILE + (
            "postprocess:\n"
            "    cleanup: off\n"
            "    strip_filler_words: true\n"
        )
        self.write(edited)
        config.update_user_setting('overlay', 'position', 'top-right')
        # ruamel keeps the comment in its column, so the longer value eats a space.
        self.assertEqual(self.read(), edited.replace('position: top-left   #', 'position: top-right  #'),
                         'only the changed value may differ; comments, quotes and the external edit stay')
        self.assertEqual(config.config['overlay']['position'], 'top-right')

    def test_new_key_is_added_without_touching_the_rest(self):
        self.write(self.STARTUP_FILE)
        config = self.load()
        config.update_user_setting('whisper', 'language', 'de')
        text = self.read()
        self.assertTrue(text.startswith(self.STARTUP_FILE), text)
        self.assertIn('whisper:\n    language: de', text)

    def test_three_part_settings_path_writes_only_that_leaf(self):
        # The Settings window saves e.g. audio.whisper_mode.enabled by handing
        # over the whole sub-section; the defaults around it must not be copied in.
        self.write(self.STARTUP_FILE)
        config = self.load()
        section = dict(config.config['audio']['whisper_mode'])
        section['enabled'] = True
        config.update_user_setting('audio', 'whisper_mode', section)
        self.assertEqual(self.read(), self.STARTUP_FILE + "audio:\n    whisper_mode:\n        enabled: true\n")

    def test_value_back_at_default_is_removed_from_the_file(self):
        self.write(self.STARTUP_FILE)
        config = self.load()
        config.update_user_setting('overlay', 'position', 'bottom-center')  # the shipped default
        self.assertNotIn('overlay', self.read())
        self.assertIn("auto_send_key: ''", self.read())

    def test_save_is_atomic(self):
        self.write(self.STARTUP_FILE)
        config = self.load()
        from whisper_key import settings_file
        with mock.patch.object(settings_file.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                config.update_user_setting('overlay', 'position', 'top-right')
        self.assertEqual(self.read(), self.STARTUP_FILE, 'a failed save leaves the old file whole')
        self.assertEqual(sorted(os.listdir(self.folder)),
                         ['user_settings.last-good.yaml', 'user_settings.yaml'],
                         'no temp file is left behind')

    def test_comment_only_file_keeps_its_header(self):
        config = self.load()  # creates the file with just the header comment
        header = self.read()
        config.update_user_setting('ui', 'theme', 'dark')
        text = self.read()
        self.assertTrue(text.startswith(header.rstrip('\n')), text)
        self.assertIn('ui:', text)


# ── #50: a local model source under a shipped model key survives a save ──────

class LocalModelSourceTests(SettingsFolderTestCase):
    def test_compute_overrides_keeps_nested_keys_under_a_shipped_model(self):
        defaults = {'whisper': {'models': {'large-v3-turbo': {'label': 'Turbo', 'enabled': True}}}}
        user = {'whisper': {'models': {'large-v3-turbo': {'label': 'Turbo', 'enabled': True,
                                                          'source': 'C:/x'}}}}
        kept = self.cm._compute_overrides(user, defaults)
        self.assertEqual(kept, {'whisper': {'models': {'large-v3-turbo': {'source': 'C:/x'}}}})

    def test_source_survives_an_unrelated_save_and_still_resolves_locally(self):
        self.write("whisper:\n"
                   "    model: large-v3-turbo\n"
                   "    models:\n"
                   "        large-v3-turbo:\n"
                   "            source: C:/x\n")
        self.load().update_user_setting('ui', 'theme', 'dark')
        reloaded = self.load()
        models = reloaded.get_whisper_config()['models']
        self.assertEqual(models['large-v3-turbo']['source'], 'C:/x')

        # model_registry imports faster_whisper; stand it in (lean CI env).
        fake_utils = _stand_in_module('faster_whisper.utils')
        fake_utils._MODELS = {'large-v3-turbo': 'mobiuslabsgmbh/faster-whisper-large-v3-turbo'}
        fakes = {'faster_whisper': _stand_in_module('faster_whisper'),
                 'faster_whisper.utils': fake_utils,
                 'ctranslate2': _stand_in_module('ctranslate2')}
        with mock.patch.dict(sys.modules, fakes):
            sys.modules.pop('whisper_key.model_registry', None)
            from whisper_key.model_registry import ModelRegistry
            registry = ModelRegistry(whisper_models_config=models)
            sys.modules.pop('whisper_key.model_registry', None)
        self.assertEqual(registry.get_source('large-v3-turbo'), 'C:/x', 'no download: the local folder is used')
        self.assertTrue(registry.get_model('large-v3-turbo').is_local_path)


# ── #54: an unreadable settings file fails closed ────────────────────────────

class UnreadableSettingsFileTests(SettingsFolderTestCase):
    SAFE_FILE = ("voice_commands:\n"
                 "    enabled: false\n"
                 "hotkey:\n"
                 "    auto_send_key: ''\n")
    BROKEN_FILE = "voice_commands:\n    enabled: false\nhotkey: [\n  auto_send_key: ''\n"

    def test_clean_load_writes_a_last_good_copy(self):
        self.write(self.SAFE_FILE)
        self.load()
        with open(self.last_good, encoding='utf-8') as f:
            self.assertEqual(f.read(), self.SAFE_FILE)

    def test_broken_file_uses_last_good_settings_and_is_left_alone(self):
        self.write(self.SAFE_FILE)
        self.load()
        self.write(self.BROKEN_FILE)
        config = self.load()
        self.assertIs(config.config['voice_commands']['enabled'], False)
        self.assertEqual(config.config['hotkey']['auto_send_key'], '')
        self.assertEqual(config.settings_fallback, 'last_good')
        self.assertIn(self.path, config.settings_file_error)
        self.assertEqual(self.read(), self.BROKEN_FILE, 'the broken file is never rewritten')
        with open(self.last_good, encoding='utf-8') as f:
            self.assertEqual(f.read(), self.SAFE_FILE, 'the good copy is not replaced by the broken file')

    def test_broken_file_without_last_good_turns_self_acting_features_off(self):
        self.write(self.BROKEN_FILE)
        config = self.load()
        self.assertEqual(config.settings_fallback, 'safe_defaults')
        self.assertTrue(config.settings_file_error)
        self.assertIs(config.config['voice_commands']['enabled'], False)
        self.assertEqual(config.config['hotkey']['auto_send_key'], '')
        self.assertIs(config.config['clipboard']['auto_paste'], False)
        self.assertEqual(self.read(), self.BROKEN_FILE)
        self.assertFalse(os.path.exists(self.last_good), 'a broken file is never kept as "good"')

    def test_valid_yaml_with_the_wrong_shape_also_fails_closed(self):
        self.write("hotkey: ctrl\n")
        config = self.load()
        self.assertEqual(config.settings_fallback, 'safe_defaults')
        self.assertIs(config.config['voice_commands']['enabled'], False)
        self.assertEqual(config.config['hotkey']['stop_key'], 'ctrl')

    def test_save_refuses_to_overwrite_a_broken_file(self):
        self.write(self.BROKEN_FILE)
        config = self.load()
        with self.assertRaises(self.cm.SettingsFileError) as raised:
            config.update_user_setting('ui', 'theme', 'dark')
        self.assertIn("won't overwrite", str(raised.exception))
        self.assertEqual(self.read(), self.BROKEN_FILE)
        self.assertEqual(config.config['ui']['theme'], 'system', 'a refused save changes nothing')

    def test_file_broken_while_running_is_not_overwritten(self):
        self.write(self.SAFE_FILE)
        config = self.load()
        self.write(self.BROKEN_FILE)
        with self.assertRaises(self.cm.SettingsFileError):
            config.update_user_setting('overlay', 'position', 'top-right')
        self.assertEqual(self.read(), self.BROKEN_FILE)

    def test_doctor_reports_the_unreadable_file_as_an_error(self):
        self.write(self.BROKEN_FILE)
        from whisper_key import doctor
        out = io.StringIO()
        with mock.patch('whisper_key.utils.get_user_app_data_path', return_value=self.folder), \
                contextlib.redirect_stdout(out):
            failures = doctor._section_config()
        self.assertGreaterEqual(failures, 1)
        settings_lines = [line for line in out.getvalue().splitlines() if 'Settings in use' in line]
        self.assertTrue(settings_lines, out.getvalue())
        self.assertIn('[X]', settings_lines[0])

    def test_app_announces_the_problem_in_console_and_tray(self):
        try:
            from whisper_key import main
        except ImportError as e:
            self.skipTest(f"main not importable here: {e}")
        announce_settings_problems = main.announce_settings_problems
        self.write(self.BROKEN_FILE)
        config = self.load()
        notify = mock.Mock()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            announce_settings_problems(config, None, notify)
        self.assertIn('SETTINGS FILE COULD NOT BE READ', out.getvalue())
        self.assertIn(self.path, out.getvalue())
        notify.assert_called_once()
        self.assertIn('safe defaults', notify.call_args[0][0])


# ── #52: an invalid hotkey never stops the app ───────────────────────────────

class HotkeyValidatorTests(unittest.TestCase):
    def setUp(self):
        reimport_under(self, fake_platform_modules())
        from whisper_key.hotkey_validation import validate_hotkey, validate_hotkey_setting
        self.validate = validate_hotkey
        self.validate_setting = validate_hotkey_setting

    def test_unknown_key_is_rejected(self):
        problem = self.validate('AltGt', known_keys=WINDOWS_TEST_KEYS)
        self.assertIn('altgt', problem)
        self.assertIsNone(self.validate('ctrl+alt', known_keys=WINDOWS_TEST_KEYS))
        self.assertIsNone(self.validate('Ctrl + Shift + F12', known_keys=WINDOWS_TEST_KEYS))

    def test_required_and_optional_hotkeys(self):
        self.assertIsNotNone(self.validate_setting('stop_key', '', known_keys=WINDOWS_TEST_KEYS))
        self.assertIsNotNone(self.validate_setting('recording_hotkey', None, known_keys=WINDOWS_TEST_KEYS))
        self.assertIsNone(self.validate_setting('auto_send_key', '', known_keys=WINDOWS_TEST_KEYS))
        self.assertIsNone(self.validate_setting('command_hotkey', None, known_keys=WINDOWS_TEST_KEYS))

    def test_structure_is_checked_even_without_a_key_table(self):
        self.assertIsNotNone(self.validate('ctrl++a', known_keys=None))
        self.assertIsNotNone(self.validate(42, known_keys=None))
        # The stand-in platform has no key table: unknown names can't be judged.
        self.assertIsNone(self.validate('altgt'))

    def test_shipped_defaults_pass_the_real_windows_table(self):
        try:
            from global_hotkeys.keycodes import vk_key_names  # noqa: F401
        except Exception:
            self.skipTest('global-hotkeys not installed (Windows only)')
        import re
        source = (ROOT / 'src' / 'whisper_key' / 'platform' / 'windows' / 'hotkeys.py').read_text(encoding='utf-8')
        aliases = set(re.findall(r"'(\w+)':\s*'\w+'", source.split('KEY_MAP = {')[1].split('}')[0]))
        table = set(vk_key_names) | aliases
        from ruamel.yaml import YAML
        with open(ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml', encoding='utf-8') as f:
            hotkeys = YAML().load(f)['hotkey']
        from whisper_key.hotkey_validation import HOTKEY_SETTINGS
        for setting in HOTKEY_SETTINGS:
            windows_value = str(hotkeys[setting]).split(' | macos:')[0]
            self.assertIsNone(self.validate(windows_value, known_keys=table), setting)
        self.assertIsNotNone(self.validate('altgt', known_keys=table))

    def test_shipped_defaults_pass_the_macos_table(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'macos_keycodes', ROOT / 'src' / 'whisper_key' / 'platform' / 'macos' / 'keycodes.py')
        keycodes = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(keycodes)
        modifiers = {'ctrl', 'control', 'cmd', 'command', 'option', 'alt', 'shift', 'fn', 'function',
                     'win', 'window', 'windows', 'super'}
        table = set(keycodes.KEY_CODES) | modifiers
        from ruamel.yaml import YAML
        with open(ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml', encoding='utf-8') as f:
            hotkeys = YAML().load(f)['hotkey']
        from whisper_key.hotkey_validation import HOTKEY_SETTINGS
        for setting in HOTKEY_SETTINGS:
            value = str(hotkeys[setting])
            mac_value = value.split(' | macos:')[1].strip() if ' | macos:' in value else value
            self.assertIsNone(self.validate(mac_value, known_keys=table), setting)


class InvalidHotkeyAtStartupTests(SettingsFolderTestCase):
    def setUp(self):
        super().setUp()
        # The stand-in platform has no key table; give it the Windows one.
        from whisper_key import hotkey_validation
        patcher = mock.patch.object(hotkey_validation, 'backend_key_names',
                                    return_value=frozenset(WINDOWS_TEST_KEYS))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_invalid_hotkey_falls_back_to_the_default_with_a_warning(self):
        self.write("hotkey:\n    recording_hotkey: AltGt\n    stop_key: ''\n    pause_hotkey: ctrl+nope\n")
        config = self.load()
        self.assertIsNone(config.settings_file_error, 'a bad hotkey is not a broken file')
        hotkeys = config.get_hotkey_config()
        self.assertEqual(hotkeys['recording_hotkey'], 'ctrl+win')
        self.assertEqual(hotkeys['stop_key'], 'ctrl')
        self.assertEqual(hotkeys['pause_hotkey'], 'ctrl+alt+win')
        warnings = ' '.join(config.config_warnings)
        for name in ('recording_hotkey', 'stop_key', 'pause_hotkey'):
            self.assertIn(name, warnings)

    def test_invalid_acting_hotkey_is_switched_off_not_defaulted(self):
        # Fail closed: an unusable auto-send key must not become Alt, which
        # would press Enter on a key the user never picked.
        self.write("hotkey:\n    auto_send_key: altgt\n    command_hotkey: ctrl+nope\n")
        config = self.load()
        hotkeys = config.get_hotkey_config()
        self.assertEqual(hotkeys['auto_send_key'], '')
        self.assertEqual(hotkeys['command_hotkey'], '')
        self.assertIn('switched off', ' '.join(config.config_warnings))

    def test_switched_off_optional_hotkey_stays_off(self):
        self.write("hotkey:\n    auto_send_key: ''\n    command_hotkey: ''\n")
        config = self.load()
        self.assertEqual(config.config_warnings, [])
        self.assertEqual(config.get_hotkey_config()['auto_send_key'], '')

    def test_stop_key_conflict_resets_to_a_usable_key(self):
        # Used to reset to the raw "ctrl | macos: fn" template string.
        self.write("hotkey:\n    recording_hotkey: ctrl+alt\n    stop_key: ctrl+alt\n")
        self.assertEqual(self.load().get_hotkey_config()['stop_key'], 'ctrl')


class HotkeyListenerResilienceTests(unittest.TestCase):
    DEFAULTS = {'recording_hotkey': 'ctrl+win', 'stop_key': 'ctrl', 'auto_send_key': 'alt',
                'cancel_combination': 'esc', 'command_hotkey': 'alt+win',
                'rephrase_hotkey': 'ctrl+shift+win', 'pause_hotkey': 'ctrl+alt+win',
                'paste_last_hotkey': 'alt+shift+z'}

    def _listener_class(self):
        try:
            import numpy  # noqa: F401  (must predate the sys.modules snapshot)
        except ImportError:
            self.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('PIL', 'PIL.Image', 'PIL.ImageDraw', 'pystray', 'sounddevice', 'soxr',
                     'faster_whisper', 'playsound3'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        from whisper_key.hotkey_listener import HotkeyListener
        return HotkeyListener, fakes['whisper_key.platform.hotkeys']

    def test_failed_registration_falls_back_to_default_hotkeys(self):
        HotkeyListener, backend = self._listener_class()
        backend.register = mock.Mock(side_effect=[
            Exception('The key [altgt] not a valid virtual keystroke.'), None])
        listener = HotkeyListener(mock.Mock(), 'altgt', 'ctrl', auto_send_key='alt+q',
                                  command_hotkey=None, paste_last_hotkey='alt+shift+z',
                                  cancel_combination='esc', fallback_hotkeys=self.DEFAULTS)
        self.assertTrue(listener.is_listening)
        self.assertEqual(listener.recording_hotkey, 'ctrl+win')
        registered = [binding[0] for binding in backend.register.call_args[0][0]]
        self.assertIn('ctrl+win', registered)
        self.assertIn('esc', registered)
        for acting in ('alt', 'alt+q', 'alt+win', 'alt+shift+z', 'ctrl+shift+win'):
            self.assertNotIn(acting, registered, 'nothing that sends, runs or types is moved to a default chord')
        self.assertIn('altgt', listener.registration_problem)

    def test_app_keeps_running_when_even_defaults_fail(self):
        HotkeyListener, backend = self._listener_class()
        backend.register = mock.Mock(side_effect=Exception('hook unavailable'))
        listener = HotkeyListener(mock.Mock(), 'ctrl+win', 'ctrl', fallback_hotkeys=self.DEFAULTS)
        self.assertFalse(listener.is_listening)
        self.assertEqual(backend.register.call_count, 2, 'defaults are tried exactly once')
        self.assertIn('running without them', listener.registration_problem)

    def test_bad_transform_hotkey_is_skipped(self):
        HotkeyListener, backend = self._listener_class()
        transforms = mock.Mock()
        transforms.transforms_with_hotkeys.return_value = [
            {'name': 'broken', 'hotkey': 'ctrl++q'}, {'name': 'fine', 'hotkey': 'ctrl+alt+q'}]
        listener = HotkeyListener(mock.Mock(), 'ctrl+win', 'ctrl', transforms_manager=transforms)
        registered = [binding[0] for binding in listener.hotkey_bindings]
        self.assertIn('ctrl+alt+q', registered)
        self.assertNotIn('ctrl++q', registered)


# ── Other settings writers stay atomic too ───────────────────────────────────

class OtherWritersAreAtomicTests(unittest.TestCase):
    def test_correction_save_never_leaves_a_half_written_file(self):
        from whisper_key import corrections, settings_file
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'user_settings.yaml')
        original = "whisper:\n  hotwords: [Rohit]\n"
        with open(path, 'w', encoding='utf-8') as f:
            f.write(original)
        with mock.patch.object(corrections, 'get_user_app_data_path', return_value=folder), \
                mock.patch.object(settings_file.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                corrections.add_replacement('teh', 'the')
        with open(path, encoding='utf-8') as f:
            self.assertEqual(f.read(), original)
        self.assertEqual(os.listdir(folder), ['user_settings.yaml'])


if __name__ == '__main__':
    unittest.main()
