# tests/test_delivery_safety.py
# Regression tests for how dictated text is delivered: the global no-Enter veto
# and opt-in per-app auto-send (issue #41), and refusing to paste once focus has
# moved away from where the recording started (issue #42).

import contextlib
import copy
import io
import logging
import sys
import tempfile
import threading
import unittest
import unittest.mock as mock
from collections import deque
from pathlib import Path

from tests.test_smoke import ROOT, LF, fake_platform_modules, reimport_under, _stand_in_module


WINDOW_A = (100, 101)   # (foreground window, focused control) where recording began
WINDOW_B = (200, 201)   # somewhere else


# ── Harness ───────────────────────────────────────────────────────────────────
# A StateManager built without __init__ (as in test_smoke's
# WisprOctoberFeatureTests), but with a REAL ClipboardManager whose keyboard and
# pyperclip are mocks, so the assertions are about actual keystrokes: a paste
# hotkey sent or not, an Enter sent or not.
class DeliveryHarness:
    def __init__(self, test, allow_auto_send=True, paste_only_into_original_target=True,
                 delivery_method='paste', type_also_copy_to_clipboard=False,
                 rules_dir=None):
        try:
            import numpy  # noqa: F401
        except ImportError:
            test.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('PIL', 'PIL.Image', 'PIL.ImageDraw', 'pystray', 'sounddevice', 'soxr',
                     'faster_whisper', 'faster_whisper.utils', 'playsound3'):
            fakes[name] = _stand_in_module(name)
        reimport_under(test, fakes)
        import whisper_key.state_manager as smod
        import whisper_key.clipboard_manager as cmod
        import whisper_key.app_rules as ar
        self.smod, self.cmod = smod, cmod

        # The platform layer: where focus is, and which app it belongs to.
        self.foreground = sys.modules['whisper_key.platform.foreground']
        self.target = WINDOW_A
        self.foreground.get_input_target = lambda: self.target
        self.app = {'exe': 'notepad.exe', 'title': 'Untitled - Notepad'}
        self.foreground.get_foreground_app = lambda: dict(self.app)

        # Keystrokes and clipboard, observed.
        self.keyboard = mock.MagicMock()
        self.keyboard.validate_delivery_method.return_value = delivery_method
        self.clipboard = mock.MagicMock()
        self.clipboard.paste.return_value = ''
        for patcher in (mock.patch.object(cmod, 'keyboard', self.keyboard),
                        mock.patch.object(cmod, 'pyperclip', self.clipboard),
                        mock.patch.object(cmod.time, 'sleep'),
                        # Their console output (✓ marks) can't encode on a
                        # cp1252 Windows console, which fails the paste.
                        mock.patch.object(cmod, 'print', create=True),
                        mock.patch.object(smod, 'print', create=True),
                        # Stats, history and audit write to the user's data folder.
                        mock.patch.object(smod, 'record_transcription'),
                        mock.patch.object(smod, 'record_transcript'),
                        mock.patch.object(smod, 'audit_record'),
                        mock.patch.object(smod, 'postprocess', side_effect=lambda text, cfg: text)):
            patcher.start()
            test.addCleanup(patcher.stop)

        with contextlib.redirect_stdout(io.StringIO()):
            self.cm = cmod.ClipboardManager(
                auto_paste=True, delivery_method=delivery_method, paste_hotkey='ctrl+v',
                paste_pre_paste_delay=0, paste_preserve_clipboard=False,
                paste_clipboard_restore_delay=0,
                type_also_copy_to_clipboard=type_also_copy_to_clipboard,
                type_auto_enter_delay=0, type_auto_enter_delay_per_100_chars=0,
                macos_key_simulation_delay=0, allow_auto_send=allow_auto_send)
        self.cm._clipboard_test_pending = False

        # App rules: real ones, layered over a user file in a temp folder.
        self.rules_dir = Path(rules_dir or tempfile.mkdtemp(prefix='wl-delivery-'))
        with mock.patch.object(ar, 'get_user_app_data_path', return_value=str(self.rules_dir)):
            app_rules = ar.AppRules()

        sm = smod.StateManager.__new__(smod.StateManager)
        sm.logger = logging.getLogger('test')
        sm._state_lock = threading.Lock()
        sm._recorder_lock = threading.RLock()
        sm.is_processing = False
        sm.is_model_loading = False
        sm.is_paused = False
        sm._command_mode = False
        sm._rephrase_mode = False
        sm._rephrase_selection = ''
        sm._pending_model_change = None
        sm._pending_device_change = None
        sm._streaming_delivery_active = False
        sm.streaming_delivery = None
        sm.last_transcription = None
        sm.recent_transcriptions = deque(maxlen=10)
        sm.audio_recorder = mock.Mock(last_recording_was_silent=False, continuous_streaming=None)
        sm.audio_recorder.get_audio_duration.return_value = 2.0
        sm.whisper_engine = mock.Mock(last_language_outsider=None, last_error=None)
        sm.whisper_engine.transcribe_audio.return_value = 'hello there'
        sm.audio_feedback = mock.Mock()
        sm.system_tray = mock.Mock()
        sm.terminal_title = mock.Mock()
        sm.level_overlay = mock.Mock()
        sm.fallback_window = mock.Mock()
        sm.voice_command_manager = mock.Mock()
        sm.clipboard_manager = self.cm
        sm.app_rules = app_rules
        sm.config_manager = mock.Mock(config={
            'clipboard': {'allow_auto_send': allow_auto_send,
                          'paste_only_into_original_target': paste_only_into_original_target},
            'audio': {}, 'audit': {}, 'history': {},
        })
        sm.config_manager.get_postprocess_config.return_value = {}
        self.sm = sm

    # What a recording start does for delivery safety, then the release: the
    # transcription pipeline runs with the given auto-Enter request.
    def dictate(self, use_auto_enter=False, move_focus_to=None):
        self.sm._remember_input_target()
        if move_focus_to is not None:
            self.target = move_focus_to
        with contextlib.redirect_stdout(io.StringIO()):
            self.sm._transcription_pipeline(object(), use_auto_enter=use_auto_enter)

    def write_user_rules(self, text):
        (self.rules_dir / 'app_rules.yaml').write_text(text, encoding='utf-8')

    @property
    def enter_pressed(self) -> bool:
        return mock.call('enter') in self.keyboard.send_key.call_args_list

    @property
    def pasted(self) -> bool:
        return mock.call('ctrl', 'v') in self.keyboard.send_hotkey.call_args_list


# ── #41: Enter is opt-in and has a global veto ───────────────────────────────
class AutoSendSafetyTests(unittest.TestCase):

    def test_plain_push_to_talk_release_pastes_without_enter(self):
        h = DeliveryHarness(self)
        h.dictate(use_auto_enter=False)
        self.assertTrue(h.pasted)
        self.assertFalse(h.enter_pressed)

    def test_a_matching_chat_window_does_not_send(self):
        # The shipped chat rule no longer auto-sends, by exe or by window title.
        for app in ({'exe': 'slack.exe', 'title': 'general'},
                    {'exe': 'chrome.exe', 'title': 'Discord - Google Chrome'}):
            h = DeliveryHarness(self)
            h.app = app
            h.dictate(use_auto_enter=False)
            self.assertTrue(h.pasted, app)
            self.assertFalse(h.enter_pressed, app)

    def test_a_malformed_user_rules_file_does_not_send(self):
        rules_dir = Path(tempfile.mkdtemp(prefix='wl-delivery-'))
        (rules_dir / 'app_rules.yaml').write_text(
            'format: 2' + LF + 'rules:' + LF + '  - id: chat-apps' + LF +
            '    auto_send: [unclosed' + LF, encoding='utf-8')
        with self.assertLogs('whisper_key.defaults_merge', level='ERROR'):
            h = DeliveryHarness(self, rules_dir=rules_dir)
        h.app = {'exe': 'slack.exe', 'title': 'general'}
        h.dictate(use_auto_enter=False)
        self.assertTrue(h.pasted)
        self.assertFalse(h.enter_pressed, 'a broken override restored implicit sending')

    def test_global_veto_blocks_every_enter(self):
        h = DeliveryHarness(self, allow_auto_send=False)
        h.write_user_rules('format: 2' + LF + 'rules:' + LF + '  - id: chat-apps' + LF +
                           '    auto_send: true' + LF)
        h.app = {'exe': 'slack.exe', 'title': 'general'}
        h.dictate(use_auto_enter=False)              # the opted-in chat rule
        h.dictate(use_auto_enter=True)               # the auto-send key
        h.app = {'exe': 'notepad.exe', 'title': 'x'}
        h.dictate(use_auto_enter=True)
        self.assertTrue(h.pasted)
        self.assertFalse(h.enter_pressed)

    def test_global_veto_covers_voice_commands_and_streaming(self):
        h = DeliveryHarness(self, allow_auto_send=False)
        # A voice command's `type:` text goes through deliver_transcription.
        self.assertTrue(h.cm.deliver_transcription('canned text', use_auto_enter=True))
        # Streaming's Enter at the end of the recording.
        self.assertTrue(h.cm.send_auto_enter(10))
        self.assertFalse(h.enter_pressed)

    def test_global_veto_covers_streaming_finalize(self):
        h = DeliveryHarness(self, allow_auto_send=False)
        h.sm._streaming_held_segments = []
        h.sm.streaming_delivery = mock.Mock(had_failure=False)
        h.sm.streaming_delivery.stop.return_value = 'typed live'
        h.sm._remember_input_target()
        h.sm._finalize_streaming_delivery(True, 1.0, h.sm._recording_guard)
        self.assertFalse(h.enter_pressed)

    def test_auto_send_key_still_sends_when_allowed(self):
        h = DeliveryHarness(self, allow_auto_send=True)
        h.dictate(use_auto_enter=True)
        self.assertTrue(h.pasted)
        self.assertTrue(h.enter_pressed)

    def test_a_chat_rule_the_user_opted_into_sends(self):
        h = DeliveryHarness(self, allow_auto_send=True)
        h.write_user_rules('format: 2' + LF + 'rules:' + LF + '  - id: chat-apps' + LF +
                           '    auto_send: true' + LF)
        h.app = {'exe': 'slack.exe', 'title': 'general'}
        h.dictate(use_auto_enter=False)
        self.assertTrue(h.enter_pressed)

    # A pre-0.21 file is a full copy of the defaults of its day, when the chat
    # rule sent. That auto_send came from the defaults, not the user, so the
    # migration must not keep it as an edit.
    def test_an_old_full_copy_does_not_bring_sending_back(self):
        h = DeliveryHarness(self, rules_dir=self._old_full_copy_dir())
        chat = next(r for r in h.sm.app_rules.rules if r.get('id') == 'chat-apps')
        self.assertNotIn('auto_send', chat)
        h.app = {'exe': 'slack.exe', 'title': 'general'}
        h.dictate()
        self.assertFalse(h.enter_pressed)

    def _old_full_copy_dir(self):
        rules_dir = Path(tempfile.mkdtemp(prefix='wl-delivery-'))
        (rules_dir / 'app_rules.yaml').write_text(
            'rules:' + LF +
            '  - match: ["slack.exe", "discord.exe", "telegram.exe", "whatsapp.exe", "Slack", "Discord"]' + LF +
            '    auto_send: true' + LF +
            '    initial_prompt: "Casual chat message. Conversational tone."' + LF, encoding='utf-8')
        return rules_dir

    def test_no_shipped_rule_auto_sends(self):
        from ruamel.yaml import YAML
        rules = YAML(typ='safe').load(
            (ROOT / 'src' / 'whisper_key' / 'app_rules.defaults.yaml').read_text(encoding='utf-8'))['rules']
        self.assertEqual([r['id'] for r in rules if r.get('auto_send') is True], [])
        chat = next(r for r in rules if r['id'] == 'chat-apps')
        self.assertEqual(chat['style'], 'casual', 'the rest of the chat rule stays')

    # Fail closed: a value that isn't a real boolean becomes the safe setting
    # (no sending; paste only into the original target), not the default.
    # `allow_auto_send: no` reaches the app as the string "no" (YAML 1.2).
    def test_safety_switches_ship_on_and_fail_closed(self):
        from ruamel.yaml import YAML
        reimport_under(self, fake_platform_modules())
        from whisper_key.config_manager import validate_config
        with open(ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml', encoding='utf-8') as f:
            defaults = YAML().load(f)
        self.assertEqual(YAML().load('allow_auto_send: no')['allow_auto_send'], 'no',
                         'the case this guards against')
        for key, safe in (('allow_auto_send', False), ('paste_only_into_original_target', True)):
            self.assertIs(defaults['clipboard'][key], True, key)
            for bad in ('no', 'off', 0, None, 'false', 'yes'):
                config = copy.deepcopy(defaults)
                config['clipboard'][key] = bad
                with self.assertLogs('test', level='WARNING'):
                    validate_config(config, defaults, logging.getLogger('test'))
                self.assertIs(config['clipboard'][key], safe, (key, bad))
            config = copy.deepcopy(defaults)
            config['clipboard'][key] = False
            validate_config(config, defaults, logging.getLogger('test'))
            self.assertIs(config['clipboard'][key], False, 'a real false is kept')

    def test_main_passes_the_veto_to_the_clipboard_manager(self):
        src = (ROOT / 'src' / 'whisper_key' / 'main.py').read_text(encoding='utf-8')
        self.assertIn("allow_auto_send=clipboard_config['allow_auto_send']", src)


# ── #42: paste only into the window and field the recording started in ───────
class InputTargetSafetyTests(unittest.TestCase):

    def test_unchanged_target_pastes(self):
        h = DeliveryHarness(self)
        h.dictate()
        self.assertTrue(h.pasted)
        h.sm.fallback_window.show.assert_not_called()

    def test_changed_target_opens_the_capture_window_instead(self):
        h = DeliveryHarness(self)
        h.dictate(use_auto_enter=True, move_focus_to=WINDOW_B)
        self.assertFalse(h.pasted)
        self.assertFalse(h.enter_pressed)
        args, kwargs = h.sm.fallback_window.show.call_args
        self.assertEqual(args[0], 'hello there')
        self.assertIn("The window changed while you were dictating", kwargs['reason'])
        self.assertTrue(kwargs['allow_clipboard'])
        h.clipboard.copy.assert_called_with('hello there')
        self.assertEqual(h.sm.last_transcription, 'hello there', 'kept for paste-last / history')

    def test_changed_target_respects_clipboard_free_setups(self):
        h = DeliveryHarness(self, delivery_method='type', type_also_copy_to_clipboard=False)
        h.dictate(move_focus_to=WINDOW_B)
        h.keyboard.type_text.assert_not_called()
        h.clipboard.copy.assert_not_called()
        self.assertFalse(h.sm.fallback_window.show.call_args[1]['allow_clipboard'])

    def test_unknown_target_pastes_as_before(self):
        h = DeliveryHarness(self)
        h.target = None                      # macOS, or the probe failed
        h.dictate(move_focus_to=None)
        self.assertTrue(h.pasted)
        h.target = None
        h.sm._remember_input_target()
        h.target = WINDOW_B                  # unknown at the start: nothing to compare
        h.keyboard.reset_mock()
        with contextlib.redirect_stdout(io.StringIO()):
            h.sm._transcription_pipeline(object())
        self.assertTrue(h.pasted)

    def test_setting_off_pastes_wherever_focus_is(self):
        h = DeliveryHarness(self, paste_only_into_original_target=False)
        h.dictate(move_focus_to=WINDOW_B)
        self.assertTrue(h.pasted)
        h.sm.fallback_window.show.assert_not_called()

    def test_focus_moving_between_copy_and_keystroke_is_caught(self):
        h = DeliveryHarness(self)
        reads = iter([WINDOW_A, WINDOW_A, WINDOW_B])   # start, pipeline check, pre-keystroke check
        h.foreground.get_input_target = lambda: next(reads)
        h.dictate()
        self.assertFalse(h.pasted)
        h.sm.fallback_window.show.assert_called_once()

    def test_focus_moving_after_the_paste_withholds_enter(self):
        h = DeliveryHarness(self)
        reads = iter([WINDOW_A, WINDOW_A, WINDOW_A, WINDOW_B])   # ... and the pre-Enter check
        h.foreground.get_input_target = lambda: next(reads)
        h.dictate(use_auto_enter=True)
        self.assertTrue(h.pasted)
        self.assertFalse(h.enter_pressed)

    def test_streaming_holds_phrases_after_focus_moves(self):
        h = DeliveryHarness(self)
        h.sm._remember_input_target()
        guard = h.sm._recording_guard
        h.sm._streaming_held_segments = []
        deliver = h.sm._make_streaming_deliver_fn(guard)
        deliver('first phrase ')
        h.target = WINDOW_B
        deliver('second phrase ')
        h.target = WINDOW_A                  # coming back doesn't resume mid-sentence
        deliver('third phrase ')
        self.assertEqual(h.keyboard.send_hotkey.call_count, 1, 'only the first phrase was typed')
        h.sm.streaming_delivery = mock.Mock(had_failure=False)
        h.sm.streaming_delivery.stop.return_value = 'first phrase second phrase third phrase'
        h.sm._finalize_streaming_delivery(True, 1.0, guard)
        self.assertFalse(h.enter_pressed)
        self.assertEqual(h.sm.fallback_window.show.call_args[0][0], 'second phrase third phrase')

    def test_rephrase_does_not_replace_a_selection_elsewhere(self):
        h = DeliveryHarness(self)
        h.sm._remember_input_target()
        h.target = WINDOW_B
        import whisper_key.text_postprocess as tp
        with mock.patch.object(tp, '_ollama_polish', return_value='Polished.'), \
             mock.patch('pyperclip.copy') as copy_, \
             mock.patch('whisper_key.platform.keyboard.send_paste', create=True) as paste, \
             contextlib.redirect_stdout(io.StringIO()):
            h.sm._handle_rephrase('rough text', 'make it formal', h.sm._recording_guard)
        paste.assert_not_called()
        self.assertEqual(h.sm.fallback_window.show.call_args[0][0], 'Polished.')

    def test_every_recording_start_remembers_the_target(self):
        src = (ROOT / 'src' / 'whisper_key' / 'state_manager.py').read_text(encoding='utf-8')
        for method in ('def start_rephrase_recording', 'def start_command_recording', 'def _begin_recording'):
            body = src[src.index(method):]
            body = body[:body.index('\n    def ', 10)]
            self.assertIn('self._remember_input_target()', body, method)

    def test_platform_modules_mirror_the_input_target_api(self):
        for os_name in ('windows', 'macos'):
            src = (ROOT / 'src' / 'whisper_key' / 'platform' / os_name / 'foreground.py').read_text(encoding='utf-8')
            self.assertIn('def get_input_target():', src, os_name)

    def test_windows_probe_returns_an_identity(self):
        if sys.platform != 'win32':
            self.skipTest('Windows only')
        import importlib.util
        # Loaded from its file: the platform package pulls in pywin32, which
        # the lean CI env doesn't have, and this module needs only ctypes.
        path = ROOT / 'src' / 'whisper_key' / 'platform' / 'windows' / 'foreground.py'
        spec = importlib.util.spec_from_file_location('foreground_under_test', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        target = module.get_input_target()
        if target is not None:               # None: no foreground window (headless CI)
            self.assertEqual(len(target), 2)
            self.assertTrue(all(isinstance(part, int) for part in target))
        self.assertEqual(module.get_input_target(), module.get_input_target(), 'stable while focus stays')


if __name__ == '__main__':
    unittest.main()
