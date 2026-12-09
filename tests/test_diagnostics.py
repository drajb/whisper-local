# test_diagnostics.py
# Regression tests for the diagnostic commands (--selftest, --doctor) and for
# --serve honouring the same config as dictation. Heavy dependencies
# (faster-whisper, the platform layer, the real config) are faked, so these run
# in the lean CI environment on every OS.

import contextlib
import io
import json
import re
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock as mock
import urllib.request
import wave
from pathlib import Path

import numpy  # noqa: F401

from tests.test_smoke import fake_platform_modules, reimport_under
from whisper_key.utils import import_ctranslate2_without_optional_backends

# Load the native libraries once, up front. The tests below patch sys.modules,
# and the patch drops whatever was first imported under it; numpy (like
# ctranslate2) refuses to load a second time in one process.
import_ctranslate2_without_optional_backends()

# --doctor colours its output; assertions read the plain text.
ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*m')


# ── Shared fakes ──────────────────────────────────────────────────────────────

# A bare module carrying just the attributes a test hands it.
def _module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


# A whisper_key.config_manager stand-in serving fixed config sections, so a
# test never reads (or writes) the developer's real user_settings.yaml.
def _fake_config_module(sections: dict):
    class ConfigManager:
        # A readable settings file with nothing replaced (see #54, #52).
        settings_file_error = None
        config_warnings = []

        def __init__(self, quiet=False):
            pass

        def get_whisper_config(self):
            return dict(sections.get('whisper', {}))

        def get_vad_config(self):
            return {}

        def get_voice_commands_config(self):
            return dict(sections.get('voice_commands', {}))

        def get_hotkey_config(self):
            return {}

        def get_streaming_config(self):
            return {}

    return _module('whisper_key.config_manager', ConfigManager=ConfigManager)


# faster_whisper stand-in whose WhisperModel hands back `model`. The registry
# only needs faster_whisper.utils._MODELS.
def _fake_faster_whisper(model) -> dict:
    utils = _module('faster_whisper.utils', _MODELS={})
    package = _module('faster_whisper', WhisperModel=lambda *args, **kwargs: model, utils=utils)
    package.__path__ = []
    return {'faster_whisper': package, 'faster_whisper.utils': utils}


# The CTranslate2 model behind WhisperEngine: records the language each decode
# was asked for, and can raise mid-inference the way a CUDA fault does.
class FakeWhisperModel:
    def __init__(self, fail=False, device='cpu', text='', probabilities=None):
        self.fail = fail
        self.text = text
        self.probabilities = probabilities or {}
        self.model = types.SimpleNamespace(device=device, is_multilingual=True)
        self.languages_seen = []
        self.detect_calls = 0

    def transcribe(self, audio, **kwargs):
        if self.fail:
            raise RuntimeError('CUDA error: an illegal memory access was encountered')
        self.languages_seen.append(kwargs.get('language'))
        segments = [types.SimpleNamespace(text=self.text)] if self.text else []
        info = types.SimpleNamespace(language=kwargs.get('language') or 'en', language_probability=1.0)
        return iter(segments), info

    def detect_language(self, audio):
        self.detect_calls += 1
        top = max(self.probabilities, key=self.probabilities.get)
        return top, self.probabilities[top], list(self.probabilities.items())


# A registry where every model is a cached hub model, so the engine loads
# straight away without announcing a download.
class FakeRegistry:
    def __init__(self, whisper_models_config=None, streaming_models_config=None):
        pass

    def get_source(self, key):
        return key

    def get_model(self, key):
        return types.SimpleNamespace(source=key, is_local_path=False)

    def is_model_cached(self, key, cache_folder=None):
        return True


# VAD reported unavailable, so silence still reaches the model.
class FakeVadManager:
    def __init__(self, **kwargs):
        pass

    def is_available(self):
        return False


# Everything the real WhisperEngine needs around it, faked, so the engine's own
# error handling and language logic are what get tested.
def _install_engine_fakes(test, whisper_cfg: dict, model):
    fakes = fake_platform_modules()
    fakes.update(_fake_faster_whisper(model))
    fakes['whisper_key.config_manager'] = _fake_config_module({'whisper': whisper_cfg})
    fakes['whisper_key.model_registry'] = _module('whisper_key.model_registry', ModelRegistry=FakeRegistry)
    fakes['whisper_key.voice_activity_detection'] = _module(
        'whisper_key.voice_activity_detection', VadManager=FakeVadManager)
    reimport_under(test, fakes)


WHISPER_CFG = {
    'backend': 'faster_whisper', 'model': 'base', 'device': 'auto', 'compute_type': 'int8',
    'language': 'auto', 'beam_size': 1, 'languages': ['ru', 'en'],
}


# ── #43: --selftest must fail when the engine caught an inference error ──────

class SelftestTranscriptionStageTests(unittest.TestCase):
    def _run_stage(self, model):
        _install_engine_fakes(self, WHISPER_CFG, model)
        from whisper_key import selftest
        with contextlib.redirect_stdout(io.StringIO()):
            return selftest._test_end_to_end()

    def test_a_caught_inference_error_fails_the_stage(self):
        # The engine swallows the exception and returns None, exactly as it does
        # for silence; only last_error tells them apart.
        with self.assertLogs('whisper_key.whisper_engine', 'ERROR'):
            ok, msg = self._run_stage(FakeWhisperModel(fail=True))
        self.assertFalse(ok)
        reason, fix = msg
        self.assertIn('illegal memory access', reason)
        self.assertTrue(fix)

    def test_silence_without_an_error_passes_and_names_the_real_device(self):
        # device: auto in the config; the report names what CTranslate2 picked.
        ok, msg = self._run_stage(FakeWhisperModel(device='cpu'))
        self.assertIs(ok, True)
        self.assertIn('on cpu', msg)

    def test_the_command_exits_nonzero_on_an_inference_error(self):
        _install_engine_fakes(self, WHISPER_CFG, FakeWhisperModel(fail=True))
        from whisper_key import selftest
        passing = mock.MagicMock(return_value=(True, 'ok'))
        with mock.patch.object(selftest, '_test_audio_capture', passing), \
                mock.patch.object(selftest, '_test_model_loadable', passing), \
                mock.patch.object(selftest, '_test_clipboard', passing), \
                self.assertLogs('whisper_key.whisper_engine', 'ERROR'), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(selftest.run_selftest(), 1)


# ── #44: --selftest must not destroy what the user had copied ────────────────

# An in-memory clipboard behind a fake pyperclip. `on_paste` runs after each
# read, to simulate the user copying something mid-test.
class FakeClipboard:
    def __init__(self, text, on_paste=None, fail_on_copy_number=None):
        self.text = text
        self.on_paste = on_paste
        self.fail_on_copy_number = fail_on_copy_number
        self.copies = []
        self.pastes = 0

    def copy(self, text):
        self.copies.append(text)
        if self.fail_on_copy_number == len(self.copies):
            raise RuntimeError('clipboard busy')
        self.text = text

    def paste(self):
        self.pastes += 1
        value = self.text
        if self.on_paste:
            self.on_paste(self)
        return value


class SelftestClipboardStageTests(unittest.TestCase):
    def _run_stage(self, clipboard, formats=(13,)):
        from whisper_key import selftest
        fake_pyperclip = _module('pyperclip', copy=clipboard.copy, paste=clipboard.paste)
        with mock.patch.dict(sys.modules, {'pyperclip': fake_pyperclip}), \
                mock.patch.object(selftest, '_clipboard_formats', return_value=list(formats)), \
                mock.patch.object(selftest.time, 'sleep'):
            return selftest._test_clipboard()

    def test_rich_content_is_skipped_untouched_and_not_a_failure(self):
        from whisper_key import selftest
        clipboard = FakeClipboard('previous')
        html_format = 0xC0F1  # a registered format id, e.g. "HTML Format"
        ok, msg = self._run_stage(clipboard, formats=(13, html_format, 1, 7, 16))
        self.assertIs(ok, selftest.SKIPPED)
        self.assertIn("isn't lost", msg)
        self.assertEqual(clipboard.copies, [], 'the clipboard was written despite rich content')
        failures = []
        with contextlib.redirect_stdout(io.StringIO()):
            selftest._report(ok, msg, failures, 'clipboard')
        self.assertEqual(failures, [])

    def test_text_round_trip_restores_the_previous_text(self):
        clipboard = FakeClipboard('previous')
        ok, _msg = self._run_stage(clipboard)
        self.assertIs(ok, True)
        self.assertEqual(clipboard.text, 'previous')

    def test_something_copied_during_the_test_is_not_overwritten(self):
        # The user copies new text right after our round-trip read; restoring
        # the older text over it would lose the new copy.
        def user_copies_mid_test(clipboard):
            if clipboard.pastes == 2:
                clipboard.text = 'copied meanwhile'
        clipboard = FakeClipboard('previous', on_paste=user_copies_mid_test)
        self._run_stage(clipboard)
        self.assertEqual(clipboard.text, 'copied meanwhile')

    def test_a_failed_restore_is_reported(self):
        clipboard = FakeClipboard('previous', fail_on_copy_number=2)
        ok, msg = self._run_stage(clipboard)
        self.assertFalse(ok)
        self.assertIn('clipboard busy', msg[0])

    def test_only_the_text_formats_count_as_text(self):
        from whisper_key.selftest import _has_non_text_format
        self.assertFalse(_has_non_text_format([]))
        self.assertFalse(_has_non_text_format([1, 7, 13, 16]))
        self.assertTrue(_has_non_text_format([13, 2]))       # CF_BITMAP
        self.assertTrue(_has_non_text_format([15]))          # CF_HDROP (copied files)

    def test_windows_formats_are_enumerated_without_writing(self):
        # Read-only: opens, enumerates and closes the real clipboard.
        if sys.platform != 'win32':
            self.skipTest('Windows clipboard formats only')
        from whisper_key.selftest import _clipboard_formats
        formats = _clipboard_formats()
        self.assertIsInstance(formats, list)
        self.assertTrue(all(isinstance(fmt, int) and fmt > 0 for fmt in formats))


# ── #45: --serve honours whisper.languages; a request's language still wins ──

class ServerLanguagesTests(unittest.TestCase):
    PROBABILITIES = {'de': 0.90, 'ru': 0.06, 'en': 0.04}

    def _start_server(self, model):
        _install_engine_fakes(self, WHISPER_CFG, model)
        from http.server import ThreadingHTTPServer
        from whisper_key import local_server
        with contextlib.redirect_stdout(io.StringIO()):
            engine = local_server._build_engine()
        model.languages_seen.clear()   # forget the warmup decode
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), local_server._make_handler(engine))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1], engine

    # POST half a second of 16 kHz WAV the way the openai SDK does.
    def _post(self, port, language=None):
        wav = io.BytesIO()
        with wave.open(wav, 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b'\x00\x00' * 8000)
        boundary = 'diagnostics-boundary'
        parts = [(b'--' + boundary.encode() + b'\r\n'
                  b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
                  b'Content-Type: audio/wav\r\n\r\n' + wav.getvalue() + b'\r\n')]
        if language:
            parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\n'
                          f'{language}\r\n').encode())
        body = b''.join(parts) + f'--{boundary}--\r\n'.encode()
        request = urllib.request.Request(
            f'http://127.0.0.1:{port}/v1/audio/transcriptions', data=body,
            headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with contextlib.redirect_stdout(io.StringIO()):
            with opener.open(request, timeout=10) as response:
                return json.loads(response.read())['text']

    def test_a_request_without_language_is_detected_within_the_configured_list(self):
        model = FakeWhisperModel(text=' privet', probabilities=self.PROBABILITIES)
        port, _engine = self._start_server(model)
        self.assertEqual(self._post(port), 'privet')
        # German scored highest overall, but only ru/en are configured.
        self.assertEqual(model.languages_seen, ['ru'])

    def test_an_explicit_request_language_wins_over_the_list(self):
        model = FakeWhisperModel(text=' hallo', probabilities=self.PROBABILITIES)
        port, engine = self._start_server(model)
        self._post(port, language='de')
        self.assertEqual(model.languages_seen, ['de'])
        self.assertEqual(model.detect_calls, 0)
        # The override is per request: the next one is back on the list.
        self.assertIsNone(engine.language)
        self._post(port)
        self.assertEqual(model.languages_seen, ['de', 'ru'])


# ── #47: --doctor must not call disabled voice commands "in effect" ──────────

class DoctorVoiceCommandsTests(unittest.TestCase):
    def _config_section_output(self, voice_commands_cfg):
        fakes = fake_platform_modules()
        fakes['whisper_key.config_manager'] = _fake_config_module({
            'whisper': {'model': 'base', 'device': 'cpu'},
            'voice_commands': voice_commands_cfg,
        })
        reimport_under(self, fakes)
        from whisper_key import doctor
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as config_dir, \
                mock.patch('whisper_key.utils.get_user_app_data_path', return_value=config_dir), \
                contextlib.redirect_stdout(output):
            doctor._section_config()
        return ANSI_ESCAPE.sub('', output.getvalue())

    def test_disabled_commands_are_reported_as_disabled(self):
        out = self._config_section_output({'enabled': False})
        self.assertIn('Voice commands: DISABLED', out)
        self.assertIn('none will run', out)
        self.assertNotIn('in effect', out)

    def test_enabled_commands_are_counted_as_active(self):
        out = self._config_section_output({'enabled': True})
        self.assertRegex(out, r'Voice commands in effect\s+\d+ active')
        self.assertNotIn('DISABLED', out)

    def test_missing_setting_means_enabled_like_the_app(self):
        out = self._config_section_output({})
        self.assertIn('Voice commands in effect', out)


# ── #48: an incomplete local model folder is not "cached" ────────────────────

class LocalModelCompletenessTests(unittest.TestCase):
    COMPLETE_CT2 = {'model.bin': b'weights', 'config.json': b'{}', 'tokenizer.json': b'{}'}

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _folder(self, files: dict) -> Path:
        folder = self.root / 'whisper-local-model-x'
        folder.mkdir()
        for name, data in files.items():
            (folder / name).write_bytes(data)
        return folder

    def _registry(self, folder):
        fakes = fake_platform_modules()
        fakes.update(_fake_faster_whisper(None))
        reimport_under(self, fakes)
        from whisper_key.model_registry import ModelRegistry
        return ModelRegistry(whisper_models_config={'local-x': {'source': str(folder)}})

    def test_an_empty_model_bin_is_not_cached(self):
        registry = self._registry(self._folder({**self.COMPLETE_CT2, 'model.bin': b''}))
        self.assertFalse(registry.is_model_cached('local-x'))
        self.assertEqual(registry.local_model_problems('local-x'), ['model.bin is empty'])

    def test_missing_companion_files_are_named(self):
        registry = self._registry(self._folder({'model.bin': b'weights'}))
        problems = registry.local_model_problems('local-x')
        self.assertIn('config.json missing', problems)
        self.assertTrue(any(p.startswith('no tokenizer') for p in problems), problems)
        self.assertFalse(registry.is_model_cached('local-x'))

    def test_a_complete_folder_is_cached_with_either_tokenizer_file(self):
        self.assertTrue(self._registry(self._folder(self.COMPLETE_CT2)).is_model_cached('local-x'))
        other = self.root / 'other'
        other.mkdir()
        for name, data in {'model.bin': b'w', 'config.json': b'{}', 'vocabulary.txt': b'a'}.items():
            (other / name).write_bytes(data)
        from whisper_key.model_transfer import model_folder_problems
        self.assertEqual(model_folder_problems(other), [])

    def test_an_openvino_folder_is_judged_by_its_own_files(self):
        from whisper_key.model_transfer import model_folder_problems
        folder = self._folder({'openvino_encoder_model.xml': b'x', 'openvino_encoder_model.bin': b'w',
                               'openvino_decoder_model.xml': b'x', 'openvino_decoder_model.bin': b''})
        self.assertEqual(model_folder_problems(folder), ['openvino_decoder_model.bin is empty'])

    def test_doctor_reports_an_incomplete_folder_instead_of_ok(self):
        folder = self._folder({**self.COMPLETE_CT2, 'model.bin': b''})
        fakes = fake_platform_modules()
        fakes.update(_fake_faster_whisper(None))
        fakes['whisper_key.config_manager'] = _fake_config_module({'whisper': {
            'backend': 'faster_whisper', 'model': 'local-x', 'device': 'cpu',
            'models': {'local-x': {'source': str(folder)}},
        }})
        reimport_under(self, fakes)
        from whisper_key import doctor
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            failures = doctor._section_model()
        out = ANSI_ESCAPE.sub('', output.getvalue())
        self.assertEqual(failures, 1, out)
        self.assertIn("Model 'local-x' incomplete", out)
        self.assertIn('model.bin is empty', out)
        self.assertNotIn('cached', out)


if __name__ == '__main__':
    unittest.main()
