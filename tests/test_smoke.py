import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LF = chr(10)  # newline, for readable assertions about layout
sys.path.insert(0, str(ROOT / "src"))


# ── Faking the platform layer ─────────────────────────────────────────────────
# whisper_key.platform imports the OS backend (pyobjc / pywin32 / PIL), which
# the lean CI env doesn't install, so a test that needs a module importing it
# swaps in a stand-in for the WHOLE package. Faking only a submodule is not
# enough: `from .platform import app` still runs the real package __init__.
# The real platform modules are never evicted either. On macOS, re-running
# platform/macos/app.py redefines an Objective-C class, which pyobjc refuses.
_PLATFORM_SUBMODULES = ('hotkeys', 'keyboard', 'foreground', 'app', 'console',
                        'permissions', 'icons', 'paths', 'instance_lock', 'gpu',
                        'audio_endpoints', 'mouse')


# A module whose every attribute is a MagicMock unless set explicitly.
def _stand_in_module(name):
    import types
    import unittest.mock as mock

    class StandIn(types.ModuleType):
        __path__ = []

        def __getattr__(self, attr):
            if attr.startswith('__'):
                raise AttributeError(attr)
            value = mock.MagicMock(name=f'{self.__name__}.{attr}')
            setattr(self, attr, value)
            return value
    return StandIn(name)


# sys.modules entries for a stand-in platform package. `app_attrs` are set on
# the fake platform.app (TK_MAIN_THREAD_ONLY defaults to False).
def fake_platform_modules(**app_attrs) -> dict:
    modules = {f'whisper_key.platform.{m}': _stand_in_module(f'whisper_key.platform.{m}')
               for m in _PLATFORM_SUBMODULES}
    package = _stand_in_module('whisper_key.platform')
    package.IS_MACOS = package.IS_WINDOWS = False
    package.PLATFORM = 'unsupported'
    for m in _PLATFORM_SUBMODULES:
        setattr(package, m, modules[f'whisper_key.platform.{m}'])
    app = modules['whisper_key.platform.app']
    app.TK_MAIN_THREAD_ONLY = False
    for key, value in app_attrs.items():
        setattr(app, key, value)
    # A MagicMock is truthy, which would start the default-microphone watcher
    # thread in any test that builds a StateManager under these fakes.
    modules['whisper_key.platform.audio_endpoints'].is_supported = lambda: False
    modules['whisper_key.platform.mouse'].is_supported = lambda: False
    modules['whisper_key.platform'] = package
    return modules


# Imports a module under whisper_key.ui (which needs tkinter), skipping the
# test where tkinter itself is missing.
def ui_module(test, name):
    import importlib
    try:
        import tkinter  # noqa: F401
    except ImportError:
        test.skipTest('tkinter not installed')
    return importlib.import_module(f'whisper_key.ui.{name}')


# For the rest of `test`: patch sys.modules with `fakes` and drop the app's own
# modules so they re-import against them. Everything (including the attributes
# the re-imports bind on the whisper_key package) is restored afterwards, so
# nothing faked leaks into later tests.
def reimport_under(test, fakes: dict):
    import unittest.mock as mock
    import whisper_key
    saved_attrs = dict(vars(whisper_key))
    patcher = mock.patch.dict(sys.modules, fakes)
    patcher.start()

    def restore():
        patcher.stop()
        for key in [k for k in vars(whisper_key) if k not in saved_attrs]:
            delattr(whisper_key, key)
        for key, value in saved_attrs.items():
            setattr(whisper_key, key, value)
    test.addCleanup(restore)
    for name in [n for n in sys.modules
                 if n.startswith('whisper_key.') and n not in fakes
                 and not n.startswith('whisper_key.platform') and n != 'whisper_key.utils']:
        sys.modules.pop(name)


class HotkeyParsingTests(unittest.TestCase):
    def test_parse_hotkey_splits_on_plus(self):
        from whisper_key.utils import parse_hotkey
        self.assertEqual(parse_hotkey("ctrl+a"), ["ctrl", "a"])
        self.assertEqual(parse_hotkey("Ctrl+Shift+F1"), ["ctrl", "shift", "f1"])

    def test_parse_hotkey_handles_empty(self):
        from whisper_key.utils import parse_hotkey
        self.assertEqual(parse_hotkey(""), [])
        self.assertEqual(parse_hotkey(None), [])

    def test_beautify_hotkey_uppercases(self):
        from whisper_key.utils import beautify_hotkey
        self.assertEqual(beautify_hotkey("ctrl+a"), "CTRL+A")
        self.assertEqual(beautify_hotkey(""), "")


class DocumentationStandardTests(unittest.TestCase):
    # CLAUDE.md mandates that every module opens with a 2-4 line header comment
    # describing its purpose. Enforced here so the standard can't silently decay
    # as new modules are added — a new file without a header fails the suite.
    def test_every_module_has_a_header_comment(self):
        pkg = ROOT / "src" / "whisper_key"
        missing = []
        for path in sorted(pkg.rglob("*.py")):
            if "__pycache__" in path.as_posix() or path.name == "__init__.py":
                continue
            header_lines = 0
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped:
                    if header_lines:
                        break
                    continue  # tolerate blank lines before the header starts
                if stripped.startswith("#"):
                    header_lines += 1
                else:
                    break  # hit code — header (if any) is over
            if header_lines < 2:
                missing.append(f"{path.relative_to(pkg).as_posix()} ({header_lines} line(s))")
        self.assertEqual(
            missing, [],
            "Modules missing a 2+ line header comment (see CLAUDE.md):\n  "
            + "\n  ".join(missing),
        )


class VersionMetadataTests(unittest.TestCase):
    def test_pyproject_has_local_name(self):
        import tomllib
        with open(ROOT / "pyproject.toml", "rb") as f:
            data = tomllib.load(f)
        self.assertEqual(data["project"]["name"], "whisper-local")
        self.assertIn("whisper-local", data["project"]["scripts"])
        self.assertIn("wl", data["project"]["scripts"])

    def test_no_orphan_update_checker(self):
        self.assertFalse((ROOT / "src" / "whisper_key" / "update_checker.py").exists())

    def test_main_does_not_import_update_checker(self):
        main_src = (ROOT / "src" / "whisper_key" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("update_checker", main_src)
        self.assertNotIn("check_for_updates", main_src)


class AvDependencyTests(unittest.TestCase):
    # faster-whisper 1.2.1 passes metadata_errors= to av.open(), which PyAV 19
    # removed, so decoding any file path raised a TypeError (#59). Keep the cap
    # in CI too so Dependabot cannot widen av to 19+ before faster-whisper is bumped.
    def test_av_capped_below_19(self):
        import re
        import tomllib
        with open(ROOT / "pyproject.toml", "rb") as f:
            deps = tomllib.load(f)["project"]["dependencies"]
        av = [d.replace(" ", "") for d in deps
              if re.match(r"av(?:\s|$|[<>=!~;\[])", d.strip(), re.IGNORECASE)]
        self.assertEqual(len(av), 1, f"expected one av requirement, got {av}")
        self.assertRegex(
            av[0], r"<19(?:[^\d]|$)",
            f"PyAV must stay <19 until faster-whisper ships SYSTRAN/faster-whisper#1495 (#59); got {av[0]}",
        )

    # Runs only where faster-whisper and PyAV are installed (not in the lean CI
    # job): decodes a short WAV by path, the call that failed in #59.
    def test_decode_audio_accepts_a_file_path(self):
        import tempfile
        import wave
        try:
            import numpy as np
            from faster_whisper.audio import decode_audio
        except ImportError:
            self.skipTest("faster-whisper / PyAV not installed")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tone.wav"
            t = np.arange(16000) / 16000
            pcm = (0.2 * np.sin(2 * np.pi * 440 * t) * 32767).astype(np.int16)
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(pcm.tobytes())
            audio = decode_audio(str(path), sampling_rate=16000)
        self.assertEqual(audio.shape, (16000,))
        self.assertEqual(audio.dtype, np.float32)
        self.assertGreater(float(np.abs(audio).max()), 0.1)


class VoiceCommandsDefaultsTests(unittest.TestCase):
    def test_no_registry_writes_in_defaults(self):
        defaults = (ROOT / "src" / "whisper_key" / "commands.defaults.yaml").read_text(encoding="utf-8")
        self.assertNotIn("reg add", defaults.lower())


class WhisperBackendTests(unittest.TestCase):
    def test_default_backend_is_faster_whisper(self):
        from ruamel.yaml import YAML
        path = ROOT / "src" / "whisper_key" / "config.defaults.yaml"
        with open(path, encoding="utf-8") as f:
            cfg = YAML().load(f)
        self.assertEqual(cfg["whisper"].get("backend"), "faster_whisper")

    def test_whisper_cpp_module_imports_lazily(self):
        # Import the module — the heavy pywhispercpp import is lazy inside __init__
        from whisper_key import whisper_engine_cpp
        self.assertTrue(hasattr(whisper_engine_cpp, 'WhisperEngineCpp'))

    def test_optional_dep_declared(self):
        import tomllib
        with open(ROOT / "pyproject.toml", "rb") as f:
            data = tomllib.load(f)
        extras = data.get("project", {}).get("optional-dependencies", {})
        self.assertIn("whispercpp", extras)
        self.assertTrue(any("pywhispercpp" in d for d in extras["whispercpp"]))


class WhisperCppTranscribeTests(unittest.TestCase):
    # A stand-in for pywhispercpp's Model: records each transcribe call's
    # kwargs and returns segments without the leading space whisper.cpp omits.
    def _make_engine(self, **engine_kwargs):
        import contextlib
        import io
        import types
        from unittest import mock
        import numpy as np
        # The engine prints emoji progress lines, and the Windows runner's
        # console is cp1252. The app itself switches stdout to UTF-8 first.
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

        calls = []

        class FakeModel:
            def __init__(self, *args, **kwargs):
                self.init_kwargs = kwargs  # sampling strategy is fixed at build time

            def transcribe(self, audio, **kwargs):
                calls.append(kwargs)
                return [types.SimpleNamespace(text="Bonjour."),
                        types.SimpleNamespace(text="Ensuite ")]

        fake_module = types.ModuleType("pywhispercpp.model")
        fake_module.Model = FakeModel
        with mock.patch.dict(sys.modules, {"pywhispercpp": types.ModuleType("pywhispercpp"),
                                           "pywhispercpp.model": fake_module}):
            from whisper_key.whisper_engine_cpp import WhisperEngineCpp
            engine = WhisperEngineCpp(model_key="small", **engine_kwargs)
        calls.clear()  # drop the warmup call
        return engine, calls, np.zeros(16000, dtype=np.float32)

    def test_auto_language_is_passed_explicitly(self):
        # pywhispercpp defaults to 'en', which silently translates French speech
        engine, calls, audio = self._make_engine(language="auto")
        engine.transcribe_audio(audio)
        self.assertEqual(calls[-1]["language"], "auto")

    def test_translate_is_reset_after_a_translated_call(self):
        # pywhispercpp keeps params between calls, so translate must be sent as False too
        engine, calls, audio = self._make_engine(task="translate")
        engine.transcribe_audio(audio)
        engine.task = "transcribe"
        engine.transcribe_audio(audio)
        self.assertEqual([c["translate"] for c in calls], [True, False])

    def test_segments_are_joined_with_spaces(self):
        engine, calls, audio = self._make_engine()
        self.assertEqual(engine.transcribe_audio(audio), "Bonjour. Ensuite")

    # Makes the fake model echo the hotwords as a loop while a prompt is set,
    # the way Whisper invents text on a short clip (issue #57).
    def _echo_prompt_as_loop(self, engine, calls):
        import types

        def transcribe(audio, **kwargs):
            calls.append(kwargs)
            if kwargs.get("initial_prompt"):
                return [types.SimpleNamespace(text="Kubernetes autoscaler. " * 4)]
            return [types.SimpleNamespace(text="Hello.")]
        engine.model.transcribe = transcribe

    def test_invented_text_is_decoded_again_without_the_prompt(self):
        engine, calls, audio = self._make_engine(hotwords=["Kubernetes autoscaler"])
        self._echo_prompt_as_loop(engine, calls)
        self.assertEqual(engine.transcribe_audio(audio), "Hello.")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["initial_prompt"], "")
        self.assertFalse(calls[-1]["carry_initial_prompt"])

    def test_hallucination_guard_can_be_switched_off(self):
        engine, calls, audio = self._make_engine(hotwords=["Kubernetes autoscaler"],
                                                 hallucination_guard=False)
        self._echo_prompt_as_loop(engine, calls)
        self.assertIn("Kubernetes autoscaler. Kubernetes", engine.transcribe_audio(audio))
        self.assertEqual(len(calls), 1)

    def test_beam_size_above_one_builds_a_beam_search_model(self):
        # pywhispercpp defaults to greedy decoding, ignoring whisper.beam_size
        engine, _calls, _audio = self._make_engine(beam_size=5)
        self.assertEqual(engine.model.init_kwargs['params_sampling_strategy'], 1)
        self.assertEqual(engine.model.init_kwargs['beam_search']['beam_size'], 5)

    def test_beam_size_one_keeps_greedy_decoding(self):
        engine, _calls, _audio = self._make_engine(beam_size=1)
        self.assertNotIn('params_sampling_strategy', engine.model.init_kwargs)

    def test_hotwords_and_prompt_reach_whisper_cpp(self):
        # Hotwords go ahead of the prompt, the order faster-whisper uses
        engine, calls, audio = self._make_engine(hotwords=["LLMs", "MSR"],
                                                 initial_prompt="Chapter notes.")
        engine.transcribe_audio(audio)
        self.assertEqual(calls[-1]["initial_prompt"], "LLMs, MSR Chapter notes.")
        # Without carrying, long recordings with hotwords looped or dropped passages
        self.assertTrue(calls[-1]["carry_initial_prompt"])

    def test_an_app_rule_prompt_does_not_stick(self):
        # state_manager sets initial_prompt per recording, and pywhispercpp keeps
        # params between calls, so an empty prompt must be sent explicitly
        engine, calls, audio = self._make_engine()
        engine.initial_prompt = "Slack message."
        engine.transcribe_audio(audio)
        engine.initial_prompt = None
        engine.transcribe_audio(audio)
        self.assertEqual([c["initial_prompt"] for c in calls], ["Slack message.", ""])
        self.assertFalse(calls[-1]["carry_initial_prompt"])


class FileTranscriptionTests(unittest.TestCase):
    # Files are decoded once with PyAV, then the array goes to the configured
    # backend. decode_audio is faked here (CI has no PyAV), except in the one
    # test that skips without it.
    def _transcribe(self, backend, model, seconds=2.0, whisper_settings=None, **kwargs):
        import tempfile
        from unittest import mock
        import numpy as np
        from whisper_key import file_transcription
        with tempfile.NamedTemporaryFile(suffix='.m4a', delete=False) as f:
            path = f.name
        self.addCleanup(os.unlink, path)
        audio = np.zeros(int(seconds * 16000), dtype=np.float32)
        config = {'whisper': {'backend': backend, 'language': 'auto', **(whisper_settings or {})}}
        with mock.patch.object(file_transcription, 'decode_audio', return_value=audio):
            return file_transcription.transcribe_file(path, config, model=model, **kwargs)

    # A stand-in for pywhispercpp's Model: times in centiseconds, reports each
    # segment through new_segment_callback as it decodes, and records kwargs.
    class FakeCppModel:
        def __init__(self):
            self.calls = []

        def transcribe(self, audio, **kwargs):
            import types
            self.calls.append((audio, kwargs))
            raw = [types.SimpleNamespace(t0=0, t1=100, text='Hello there.'),
                   types.SimpleNamespace(t0=100, t1=200, text='Second line.')]
            for segment in raw:
                kwargs['new_segment_callback'](segment)
            return raw

    def test_whisper_cpp_gets_an_array_and_times_become_seconds(self):
        import numpy as np
        model = self.FakeCppModel()
        progress = []
        segments = self._transcribe('whisper_cpp', model, on_progress=lambda f, s: progress.append(f))
        audio, kwargs = model.calls[0]
        self.assertIsInstance(audio, np.ndarray)  # a path would make pywhispercpp run system ffmpeg
        self.assertEqual([(s.start, s.end) for s in segments], [(0.0, 1.0), (1.0, 2.0)])
        self.assertEqual(progress, [0.5, 1.0, 1.0])

    def test_whisper_cpp_always_sends_language_and_translate(self):
        # pywhispercpp defaults to 'en' and keeps params between calls
        model = self.FakeCppModel()
        self._transcribe('whisper_cpp', model)
        _audio, kwargs = model.calls[0]
        self.assertEqual((kwargs['language'], kwargs['translate']), ('auto', False))

    def test_whisper_cpp_cancel_aborts_and_raises(self):
        import threading
        from whisper_key.file_transcription import Cancelled
        cancel = threading.Event()
        cancel.set()
        model = self.FakeCppModel()
        with self.assertRaises(Cancelled):
            self._transcribe('whisper_cpp', model, cancel=cancel)
        self.assertTrue(model.calls[0][1]['abort_callback']())

    def test_faster_whisper_gets_an_array_not_a_path(self):
        # A path would go through faster-whisper's av.open(), which PyAV 19 rejects
        import types
        import numpy as np
        calls = []

        class FakeFasterWhisperModel:
            def transcribe(self, audio, **kwargs):
                calls.append(audio)
                return iter([types.SimpleNamespace(start=0.0, end=1.5, text=' Hi.')]), None

        segments = self._transcribe('faster_whisper', FakeFasterWhisperModel())
        self.assertIsInstance(calls[0], np.ndarray)
        self.assertEqual([(s.start, s.end, s.text) for s in segments], [(0.0, 1.5, ' Hi.')])

    def test_load_model_follows_the_configured_backend(self):
        import types
        from unittest import mock
        from whisper_key.file_transcription import load_model
        loaded = []
        fake_module = types.ModuleType('pywhispercpp.model')
        fake_module.Model = lambda key, **kwargs: loaded.append((key, kwargs)) or 'cpp-model'
        with mock.patch.dict(sys.modules, {'pywhispercpp': types.ModuleType('pywhispercpp'),
                                           'pywhispercpp.model': fake_module}):
            model = load_model({'whisper': {'backend': 'whisper_cpp', 'model': 'large-v3-turbo',
                                            'beam_size': 5}})
        key, kwargs = loaded[0]
        self.assertEqual((model, key), ('cpp-model', 'large-v3-turbo'))
        self.assertEqual(kwargs['beam_search']['beam_size'], 5)  # same beam search as dictation

    def test_whisper_cpp_file_jobs_get_hotwords(self):
        model = self.FakeCppModel()
        self._transcribe('whisper_cpp', model, whisper_settings={'hotwords': ['CTranslate2', 'LLMs']})
        _audio, kwargs = model.calls[0]
        self.assertEqual(kwargs['initial_prompt'], 'CTranslate2, LLMs')
        self.assertTrue(kwargs['carry_initial_prompt'])  # keeps them past the first 30 s window

    @unittest.skipUnless(__import__('importlib').util.find_spec('av'), 'PyAV not installed')
    def test_decode_audio_returns_16k_mono_float32(self):
        import tempfile
        import wave
        import numpy as np
        from whisper_key.file_transcription import decode_audio
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
            path = f.name
        self.addCleanup(os.unlink, path)
        # One second of 44.1 kHz stereo, which must come back as 16 kHz mono
        tone = (np.sin(np.linspace(0, 440 * 2 * np.pi, 44100)) * 16000).astype(np.int16)
        with wave.open(path, 'wb') as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(44100)
            w.writeframes(np.repeat(tone, 2).tobytes())
        audio = decode_audio(path)
        self.assertEqual((audio.dtype, audio.ndim), (np.float32, 1))
        self.assertAlmostEqual(len(audio) / 16000, 1.0, delta=0.01)


class TranscribeCliTests(unittest.TestCase):
    def _parse(self, argv):
        from unittest import mock
        with mock.patch.dict(sys.modules, fake_platform_modules()):
            from whisper_key.main import build_arg_parser
            return build_arg_parser().parse_args(argv)

    def test_transcribe_is_not_read_as_transcribe_system(self):
        # Before --transcribe existed, argparse prefix-matched it to
        # --transcribe-system, so `--transcribe 5` started a loopback capture
        args = self._parse(['--transcribe', '5'])
        self.assertEqual((args.transcribe, args.transcribe_system), ('5', None))

    def test_transcribe_system_still_parses(self):
        args = self._parse(['--transcribe-system', '3'])
        self.assertEqual((args.transcribe, args.transcribe_system), (None, 3))

    def test_format_and_output_are_parsed(self):
        args = self._parse(['--transcribe', 'meeting.m4a', '--format', 'srt', '--output', 'out.srt'])
        self.assertEqual((args.format, args.output), ('srt', 'out.srt'))


class InstanceManagerTests(unittest.TestCase):
    def test_exposes_cleanup_pid_file(self):
        src = (ROOT / "src" / "whisper_key" / "instance_manager.py").read_text(encoding="utf-8")
        self.assertIn("def cleanup_pid_file", src)
        self.assertIn("os.kill", src)
        self.assertIn("_wait_for_lock", src)

    def test_main_calls_cleanup_pid_file(self):
        main_src = (ROOT / "src" / "whisper_key" / "main.py").read_text(encoding="utf-8")
        self.assertIn("cleanup_pid_file(instance_name)", main_src)


class TextPostprocessTests(unittest.TestCase):
    def test_strip_filler_words(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'strip_filler_words': True}
        # "like" is a real word far more often than a filler and stays; only
        # sounds that are never words go ("um", "uh", "erm", "hmm").
        self.assertEqual(postprocess("um, hello like world", cfg), "hello like world")
        self.assertEqual(postprocess("uh, erm, hmm, hello", cfg), "hello")

    def test_capitalize_first(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'capitalize_first': True}
        self.assertEqual(postprocess("hello world", cfg), "Hello world")

    def test_ensure_punctuation(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'ensure_punctuation': True}
        self.assertEqual(postprocess("hello world", cfg), "hello world.")
        self.assertEqual(postprocess("hello world.", cfg), "hello world.")

    def test_postprocess_passthrough_when_empty(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess("hello", {}), "hello")
        self.assertEqual(postprocess("", {'capitalize_first': True}), "")

    def test_strip_trailing_period(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'strip_trailing_period': True}
        self.assertEqual(postprocess("hello world.", cfg), "hello world")
        self.assertEqual(postprocess("done.\n", cfg), "done\n")
        self.assertEqual(postprocess("e.g..", cfg), "e.g..")  # don't touch ellipsis-like
        self.assertEqual(postprocess("no period here", cfg), "no period here")

    def test_inline_formatting_basics(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'inline_formatting': True}
        self.assertEqual(postprocess("hello comma world period", cfg), "hello, world.")
        self.assertEqual(postprocess("what time is it question mark", cfg), "what time is it?")

    def test_inline_formatting_custom_replaces_defaults(self):
        # Custom list replaces the English defaults (non-English use case).
        from whisper_key.text_postprocess import postprocess
        cfg = {
            'inline_formatting': True,
            'inline_formatting_replacements': [
                {'phrase': 'przecinek', 'replacement': ','},
                {'phrase': 'strzałka', 'replacement': '→'},
            ],
        }
        self.assertEqual(postprocess("tekst przecinek dalej", cfg), "tekst, dalej")
        self.assertEqual(postprocess("a strzałka b", cfg), "a → b")
        # English defaults are NOT active in replace mode.
        self.assertEqual(postprocess("hello comma world", cfg), "hello comma world")

    def test_inline_formatting_extend_keeps_defaults(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {
            'inline_formatting': True,
            'inline_formatting_extend': True,
            'inline_formatting_replacements': [{'phrase': 'arrow', 'replacement': '→'}],
        }
        # both the English default AND the custom phrase apply
        self.assertEqual(postprocess("hello comma arrow there", cfg), "hello, → there")

    def test_absorb_cleans_whisper_prosody_punctuation(self):
        # Whisper adds its own commas/periods around spoken cue words; absorb should
        # eat them so the output isn't polluted (Discussion #1 bug report).
        from whisper_key.text_postprocess import postprocess
        cfg = {
            'inline_formatting': True,
            'inline_formatting_absorb_punctuation': True,
            'inline_formatting_replacements': [
                {'phrase': 'comma', 'replacement': ', '},
                {'phrase': 'arrow', 'replacement': ' → '},
            ],
        }
        whisper_out = "Hello, comma, and welcome, arrow. Common greeting."
        self.assertEqual(postprocess(whisper_out, cfg),
                         "Hello, and welcome → Common greeting.")

    def test_absorb_off_leaves_prosody_artifacts(self):
        # Documents that WITHOUT absorb the artifacts remain (opt-in, no regression).
        from whisper_key.text_postprocess import postprocess
        cfg = {
            'inline_formatting': True,
            'inline_formatting_replacements': [{'phrase': 'comma', 'replacement': ','}],
        }
        self.assertIn(",,", postprocess("a, comma, b", cfg))

    def test_absorb_with_builtins_does_not_glue_or_eat_breaks(self):
        # SEC #4: absorb + built-in English cue words must keep spacing and newlines.
        from whisper_key.text_postprocess import postprocess
        cfg = {'inline_formatting': True, 'inline_formatting_absorb_punctuation': True}
        self.assertEqual(postprocess("Hello, comma, world.", cfg), "Hello, world.")
        # "new paragraph" break must survive a following cue's absorb
        out = postprocess("first new paragraph second period", cfg)
        self.assertIn("\n\n", out)

    def test_absorb_respects_word_boundary(self):
        # "comma" must not fire inside "commander"/"Common".
        from whisper_key.text_postprocess import postprocess
        cfg = {
            'inline_formatting': True,
            'inline_formatting_absorb_punctuation': True,
            'inline_formatting_replacements': [{'phrase': 'comma', 'replacement': ', '}],
        }
        out = postprocess("the commander said comma done", cfg)
        self.assertIn("commander", out)
        self.assertNotIn("commaander", out)

    def test_inline_formatting_replacement_is_literal(self):
        # A replacement containing regex-special chars must be inserted literally.
        from whisper_key.text_postprocess import postprocess
        cfg = {
            'inline_formatting': True,
            'inline_formatting_replacements': [{'phrase': 'backref', 'replacement': r'\1\g<0>'}],
        }
        self.assertEqual(postprocess("x backref y", cfg), r"x \1\g<0> y")

    def test_ollama_polish_handles_curly_braces_in_text(self):
        from whisper_key.text_postprocess import _ollama_polish
        cfg = {'enabled': True, 'endpoint': 'http://127.0.0.1:0', 'timeout': 0.1,
               'prompt': 'Polish:\n\n{text}'}
        result = _ollama_polish("config = {a: 1, b: 2}", cfg)
        self.assertEqual(result, '')

    def test_ollama_polish_handles_curly_braces_in_prompt(self):
        from whisper_key.text_postprocess import _ollama_polish
        cfg = {'enabled': True, 'endpoint': 'http://127.0.0.1:0', 'timeout': 0.1,
               'prompt': 'Format: {format_var} not a placeholder. {text}'}
        result = _ollama_polish("hi", cfg)
        self.assertEqual(result, '')

    # --- Post-transcription replacements (correction-learning backing store) ---
    def test_replacement_literal_whole_word(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'replacements': [{'from': 'see translate two', 'to': 'CTranslate2'}]}
        self.assertEqual(postprocess("we use see translate two here", cfg),
                         "we use CTranslate2 here")

    def test_replacement_whole_word_does_not_match_substring(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'replacements': [{'from': 'cat', 'to': 'dog'}]}
        self.assertEqual(postprocess("the category cat", cfg), "the category dog")

    def test_replacement_case_insensitive_by_default(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'replacements': [{'from': 'my sequel', 'to': 'MySQL'}]}
        self.assertEqual(postprocess("I love My Sequel", cfg), "I love MySQL")

    def test_replacement_to_text_is_literal(self):
        # Replacement text with regex-special chars is inserted verbatim.
        from whisper_key.text_postprocess import postprocess
        cfg = {'replacements': [{'from': 'foo', 'to': r'\1$&'}]}
        self.assertEqual(postprocess("a foo b", cfg), r"a \1$& b")

    def test_replacement_invalid_regex_is_skipped(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'replacements': [{'from': '(unclosed', 'to': 'x', 'regex': True}]}
        # Must not raise; text passes through unchanged.
        self.assertEqual(postprocess("hello (unclosed world", cfg),
                         "hello (unclosed world")

    def test_replacement_matches_punctuation_edged_terms(self):
        # Regression: \b…\b silently dropped C++ / C# / .NET (non-word edges).
        from whisper_key.text_postprocess import postprocess
        cfg = {'replacements': [
            {'from': 'C++', 'to': 'CPP'},
            {'from': '.NET', 'to': 'dotnet'},
        ]}
        self.assertEqual(postprocess("I love C++ and .NET here", cfg),
                         "I love CPP and dotnet here")

    def test_replacement_whole_word_still_holds_for_normal_terms(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'replacements': [{'from': 'cat', 'to': 'dog'}]}
        self.assertEqual(postprocess("category cat scatter", cfg),
                         "category dog scatter")

    # --- Deterministic smart formatting ---
    def test_smart_formatting_times(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'smart_formatting': {'times': True}}
        self.assertEqual(postprocess("meet at 3 p.m. sharp", cfg), "meet at 3 PM sharp")
        self.assertEqual(postprocess("call at 3:30pm", cfg), "call at 3:30 PM")

    def test_smart_formatting_times_does_not_touch_words(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'smart_formatting': {'times': True}}
        self.assertEqual(postprocess("spam and jam", cfg), "spam and jam")

    def test_smart_formatting_times_ignores_digit_suffixed_token(self):
        # Regression: "pm2.5" must not be mangled into a time.
        from whisper_key.text_postprocess import postprocess
        cfg = {'smart_formatting': {'times': True}}
        self.assertEqual(postprocess("pm2.5 was high at 3 pm2 station", cfg),
                         "pm2.5 was high at 3 pm2 station")

    def test_smart_formatting_email(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'smart_formatting': {'emails': True}}
        self.assertEqual(postprocess("email john at example dot com please", cfg),
                         "email john@example.com please")

    def test_smart_formatting_email_ignores_plain_prose(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'smart_formatting': {'emails': True}}
        self.assertEqual(postprocess("let us meet at noon", cfg), "let us meet at noon")

    def test_smart_formatting_url(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'smart_formatting': {'urls': True}}
        self.assertEqual(postprocess("go to example dot com now", cfg),
                         "go to example.com now")

    def test_smart_formatting_off_by_default(self):
        from whisper_key.text_postprocess import postprocess
        # No smart_formatting key → spoken forms left untouched.
        self.assertEqual(postprocess("john at example dot com", {'inline_formatting': False}),
                         "john at example dot com")

    # --- Voice editing ("scratch that") ---
    def test_voice_editing_scratch_that(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'voice_editing': True}
        self.assertEqual(postprocess("book the flight. scratch that cancel it", cfg),
                         "book the flight. cancel it")

    def test_voice_editing_delete_and_strike_variants(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'voice_editing': True}
        self.assertEqual(postprocess("hello world delete that", cfg), "")  # nothing survives
        self.assertEqual(postprocess("first. junk here strike that", cfg), "first.")

    def test_voice_editing_off_leaves_phrase(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess("please scratch that itch", {'voice_editing': False}),
                         "please scratch that itch")

    def test_malformed_config_sections_do_not_crash(self):
        # A hand-edited user_settings.yaml can put a scalar where a mapping/list
        # belongs. That's a config mistake, but it must never take down the
        # transcription pipeline — degrade to "feature off" instead.
        from whisper_key.text_postprocess import postprocess
        for bad in (
            {'smart_formatting': 'not-a-dict'},
            {'smart_formatting': True},
            {'ollama': 'not-a-dict'},
            {'replacements': 'not-a-list'},
            {'replacements': [None, 42, 'str', {'no_from_key': 1}]},
            {'inline_formatting': True, 'inline_formatting_replacements': 'nope'},
        ):
            self.assertEqual(postprocess("some text here", bad), "some text here",
                             f"malformed config mishandled: {bad}")

    def test_long_transcript_postprocesses_quickly(self):
        # Regression: both the absorb pass and voice editing used to be O(n^2)
        # (a lazy leading scan / a re-scanned leading run), taking 6-13 s on a
        # long dictation and appearing to freeze the app. Both are linear now;
        # this budget is ~100x the measured time, so it only fires on a genuine
        # complexity regression, not on slow CI hardware.
        import time
        from whisper_key.text_postprocess import postprocess
        text = "comma " * 3000 + "scratch that " * 200 + "word " * 3000
        cfg = {
            'inline_formatting': True,
            'inline_formatting_absorb_punctuation': True,
            'voice_editing': True,
            'smart_formatting': {'times': True, 'emails': True, 'urls': True},
        }
        started = time.perf_counter()
        postprocess(text, cfg)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.0,
                        f"post-processing a {len(text)}-char transcript took {elapsed:.2f}s "
                        "— suspect an O(n^2) regression in absorb or voice editing")

    def test_absorb_equivalence_on_representative_inputs(self):
        # The absorb pass was rewritten from a regex to find-then-expand; these
        # pin the exact behaviour that rewrite had to preserve.
        from whisper_key.text_postprocess import postprocess
        cfg = {'inline_formatting': True, 'inline_formatting_absorb_punctuation': True,
               'inline_formatting_replacements': [{'phrase': 'comma', 'replacement': ', '},
                                                  {'phrase': 'arrow', 'replacement': ' -> '}]}
        self.assertEqual(postprocess("Hello, comma, world.", cfg), "Hello, world.")
        self.assertEqual(postprocess("a arrow b", cfg), "a -> b")
        # Two spoken cues in a row yield two symbols — matches the pre-rewrite
        # behaviour exactly (verified by differential test against the old impl).
        self.assertEqual(postprocess("x comma comma y", cfg), "x,, y")
        self.assertEqual(postprocess("a,,, comma ,,, b", cfg), "a, b")
        self.assertEqual(postprocess("no cues here", cfg), "no cues here")

    def test_voice_editing_preserves_line_break_after_command(self):
        # Regression: the trailing class must not eat the newline separating the
        # scratched clause from the next line.
        from whisper_key.text_postprocess import postprocess
        cfg = {'voice_editing': True}
        self.assertEqual(postprocess("alpha. beta scratch that\ngamma", cfg),
                         "alpha.\ngamma")


class AppRulesShapeTests(unittest.TestCase):
    def test_defaults_yaml_is_valid(self):
        from ruamel.yaml import YAML
        path = ROOT / "src" / "whisper_key" / "app_rules.defaults.yaml"
        self.assertTrue(path.exists())
        with open(path, encoding="utf-8") as f:
            data = YAML().load(f)
        self.assertIn('rules', data)
        self.assertIsInstance(data['rules'], list)
        for rule in data['rules']:
            self.assertIn('match', rule)


class AppRulesFormattingTests(unittest.TestCase):
    def test_formatting_overrides_extracts_only_format_keys(self):
        from whisper_key.app_rules import formatting_overrides
        rule = {
            'match': ['code.exe'],
            'auto_paste': False,          # delivery key, not a formatting key
            'capitalize_first': False,
            'ensure_punctuation': False,
        }
        self.assertEqual(
            formatting_overrides(rule),
            {'capitalize_first': False, 'ensure_punctuation': False},
        )

    def test_formatting_overrides_empty_and_none(self):
        from whisper_key.app_rules import formatting_overrides
        self.assertEqual(formatting_overrides(None), {})
        self.assertEqual(formatting_overrides({'match': ['x'], 'auto_send': True}), {})

    def test_merge_overrides_global_postprocess(self):
        # Simulate the pipeline merge: rule formatting overrides global config.
        from whisper_key.app_rules import formatting_overrides
        global_cfg = {'capitalize_first': True, 'ensure_punctuation': True, 'inline_formatting': True}
        rule = {'capitalize_first': False, 'ensure_punctuation': False}
        merged = {**global_cfg, **formatting_overrides(rule)}
        self.assertFalse(merged['capitalize_first'])
        self.assertFalse(merged['ensure_punctuation'])
        self.assertTrue(merged['inline_formatting'])  # untouched key inherited


class TransformsShapeTests(unittest.TestCase):
    def test_defaults_yaml_is_valid(self):
        from ruamel.yaml import YAML
        path = ROOT / "src" / "whisper_key" / "transforms.defaults.yaml"
        self.assertTrue(path.exists())
        with open(path, encoding="utf-8") as f:
            data = YAML().load(f)
        self.assertIn('transforms', data)
        for t in data['transforms']:
            self.assertIn('name', t)
            self.assertIn('prompt', t)

    def test_transforms_manager_loads(self):
        # Against a throwaway config dir, never the developer's own: the
        # manager writes to it now (it seeds and migrates transforms.yaml),
        # and a test has no business touching a real install.
        import tempfile
        import unittest.mock as mock
        import whisper_key.transforms as tr
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(tr, 'get_user_app_data_path', return_value=tmp):
                manager = tr.TransformsManager()
            names = [t.get('name') for t in manager.list_transforms()]
        self.assertIn('polish', names)
        self.assertIn('prompt-engineer', names)


class StreakComputationTests(unittest.TestCase):
    def test_streak_basic(self):
        import datetime
        from whisper_key.stats import _compute_streaks
        today = datetime.date(2026, 5, 18)
        active = {
            '2026-05-18', '2026-05-17', '2026-05-16',
            '2026-05-10', '2026-05-09',
        }
        current, longest = _compute_streaks(active, today)
        self.assertEqual(current, 3)
        self.assertEqual(longest, 3)

    def test_streak_breaks_yesterday(self):
        import datetime
        from whisper_key.stats import _compute_streaks
        today = datetime.date(2026, 5, 18)
        active = {'2026-05-10'}
        current, longest = _compute_streaks(active, today)
        self.assertEqual(current, 0)
        self.assertEqual(longest, 1)


class MinutesSavedTests(unittest.TestCase):
    def test_uses_given_typing_speed(self):
        from whisper_key.stats import _minutes_saved
        # 600 words: 15 min at 40 wpm, 7.5 min at 80 wpm, minus 1 min spoken.
        self.assertEqual(_minutes_saved(600, 60, 40), 14.0)
        self.assertEqual(_minutes_saved(600, 60, 80), 6.5)

    def test_never_negative(self):
        from whisper_key.stats import _minutes_saved
        self.assertEqual(_minutes_saved(10, 600, 40), 0.0)

    def test_out_of_range_typing_speed_falls_back_to_default(self):
        import copy
        import logging
        from ruamel.yaml import YAML
        # config_manager imports the platform package, whose OS backend
        # (pywin32 / PIL) the lean CI env doesn't install.
        reimport_under(self, fake_platform_modules())
        from whisper_key.config_manager import validate_config
        with open(ROOT / "src" / "whisper_key" / "config.defaults.yaml", encoding="utf-8") as f:
            defaults = YAML().load(f)
        for bad in (0, -5, 'fast', 1000):
            config = copy.deepcopy(defaults)
            config['stats']['typing_wpm'] = bad
            validate_config(config, defaults, logging.getLogger('test'))
            self.assertEqual(config['stats']['typing_wpm'], 40, bad)


class ProfilesShapeTests(unittest.TestCase):
    def test_defaults_yaml_is_valid(self):
        from ruamel.yaml import YAML
        path = ROOT / "src" / "whisper_key" / "profiles.defaults.yaml"
        self.assertTrue(path.exists())
        with open(path, encoding="utf-8") as f:
            data = YAML().load(f)
        self.assertIn('profiles', data)
        self.assertIn('dictation', data['profiles'])


class UtilsTests(unittest.TestCase):
    def test_resolve_asset_path_relative(self):
        from whisper_key.utils import resolve_asset_path
        result = resolve_asset_path("config.defaults.yaml")
        self.assertTrue(result.endswith("config.defaults.yaml"))

    def test_resolve_asset_path_absolute_passthrough(self):
        from whisper_key.utils import resolve_asset_path
        absolute = os.path.abspath(__file__)
        self.assertEqual(resolve_asset_path(absolute), absolute)


class NoiseSuppresionTests(unittest.TestCase):
    def test_passthrough_without_noisereduce(self):
        import sys
        import unittest.mock as mock
        import numpy as np
        sys.modules.pop('whisper_key.noise_suppression', None)
        import importlib
        with mock.patch.dict(sys.modules, {'noisereduce': None}):
            import whisper_key.noise_suppression as ns_mod
            importlib.reload(ns_mod)
            audio = np.zeros(16000, dtype=np.float32)
            result = ns_mod.apply_noise_reduction(audio, 16000, 0.75)
            np.testing.assert_array_equal(result, audio)

    def test_config_in_defaults(self):
        from ruamel.yaml import YAML
        path = ROOT / "src" / "whisper_key" / "config.defaults.yaml"
        with open(path, encoding="utf-8") as f:
            cfg = YAML().load(f)
        ns = cfg["audio"]["noise_suppression"]
        self.assertFalse(ns["enabled"])
        self.assertAlmostEqual(float(ns["strength"]), 0.75, places=2)


class UpdateCheckTests(unittest.TestCase):
    def test_is_newer_basic(self):
        from whisper_key.update_check import _is_newer
        self.assertTrue(_is_newer("1.0.0", "0.9.0"))
        self.assertFalse(_is_newer("0.9.0", "1.0.0"))
        self.assertFalse(_is_newer("0.9.0", "0.9.0"))

    def test_no_network_when_disabled(self):
        import unittest.mock as mock
        from whisper_key.update_check import maybe_check_for_update
        with mock.patch('whisper_key.update_check._check_in_background') as m:
            maybe_check_for_update(lambda _: None, {'enabled': False})
            m.assert_not_called()

    def test_update_check_in_config_defaults(self):
        from ruamel.yaml import YAML
        path = ROOT / "src" / "whisper_key" / "config.defaults.yaml"
        with open(path, encoding="utf-8") as f:
            cfg = YAML().load(f)
        self.assertIn("update_check", cfg)
        self.assertFalse(cfg["update_check"]["enabled"])


class TranscriptLogTests(unittest.TestCase):
    def test_record_and_load(self):
        import tempfile
        import unittest.mock as mock
        from whisper_key import transcript_log
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch('whisper_key.transcript_log.get_user_app_data_path', return_value=tmpdir):
                transcript_log.record_transcript("Hello world", app="test.exe", duration_s=1.5)
                entries = transcript_log.load_transcripts()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["text"], "Hello world")
        self.assertEqual(entries[0]["app"], "test.exe")

    def test_empty_text_not_logged(self):
        import tempfile
        import unittest.mock as mock
        from whisper_key import transcript_log
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch('whisper_key.transcript_log.get_user_app_data_path', return_value=tmpdir):
                transcript_log.record_transcript("", app="test.exe")
                entries = transcript_log.load_transcripts()
        self.assertEqual(len(entries), 0)


class HubModuleTests(unittest.TestCase):
    # Every sidebar entry has a page module with a Page class and a title.
    def test_every_page_is_importable(self):
        hub = ui_module(self, 'hub')
        self.assertTrue(callable(hub.open_hub))
        from whisper_key.ui.icons import ICONS
        for key, label, icon, module in hub.PAGES + hub.FOOTER_PAGES:
            page = ui_module(self, f'pages.{module}')
            self.assertTrue(page.Page.title, key)
            self.assertIn(icon, ICONS, f'{key} uses a missing icon')

    def test_cli_and_tray_open_hub_pages(self):
        main = (ROOT / 'src' / 'whisper_key' / 'main.py').read_text(encoding='utf-8')
        self.assertIn('open_hub(hub_page)', main)
        tray = (ROOT / 'src' / 'whisper_key' / 'system_tray.py').read_text(encoding='utf-8')
        for page in ('notes', 'transcribe', 'settings', 'history', 'shortcuts'):
            self.assertIn(f"_open_hub('{page}')", tray)

    def test_old_windows_are_gone(self):
        for name in ('settings_ui', 'history_window', 'cheat_sheet', 'ui_theme'):
            self.assertFalse((ROOT / 'src' / 'whisper_key' / f'{name}.py').exists(), name)


class ModelTransferTests(unittest.TestCase):
    # Offline model transfer for locked-down networks where huggingface.co is
    # blocked. These use a stub model folder so they never need a real download.
    def _stub_model(self, root, name="whisper-local-model-base"):
        from pathlib import Path
        folder = Path(root) / name
        folder.mkdir(parents=True)
        (folder / "model.bin").write_bytes(b"weights")
        (folder / "config.json").write_text('{"model_type":"whisper"}', encoding="utf-8")
        (folder / "tokenizer.json").write_text("{}", encoding="utf-8")
        return folder

    def test_export_destination_with_a_dot_is_not_rewritten(self):
        # Regression: an earlier version treated any dot in DEST as a file
        # extension and stripped it, so "D:\transfer.v2" silently became
        # "D:\transfer" and the model landed in the wrong directory.
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import model_transfer
        # export_model pulls ModelRegistry -> faster_whisper, absent in lean CI.
        try:
            import faster_whisper  # noqa: F401
        except Exception:
            self.skipTest("faster_whisper not installed")
        with tempfile.TemporaryDirectory() as root:
            dest = Path(root) / "transfer.v2"
            snapshot = self._stub_model(root, name="snap")
            with mock.patch.object(model_transfer, '_find_cached_snapshot', return_value=snapshot):
                with mock.patch('whisper_key.config_manager.ConfigManager') as CM:
                    CM.return_value.get_whisper_config.return_value = {'model': 'base', 'models': {}}
                    rc = model_transfer.export_model(str(dest))
            # Assert INSIDE the context — the temp tree is gone once it exits.
            self.assertEqual(rc, 0)
            self.assertTrue((dest / "whisper-local-model-base" / "model.bin").exists(),
                            "export must land inside the dotted destination, not a truncated one")
            self.assertFalse((Path(root) / "transfer").exists(),
                             "must not create a truncated path")

    def test_export_to_missing_drive_explains_itself(self):
        # Reported in use: `--export-model D:\transfer` on a machine with no D:
        # drive produced a raw "[WinError 3] cannot find the path", which doesn't
        # tell the user the actual problem. The message must name the drive and
        # offer a destination that exists.
        import io
        import contextlib
        from pathlib import Path
        from whisper_key import model_transfer
        if sys.platform != 'win32':
            self.skipTest("drive-letter validation is Windows-only")
        # Find a drive letter that genuinely doesn't exist on this machine.
        import os
        import string
        free = [d for d in string.ascii_uppercase if not os.path.exists(d + ':' + os.sep)]
        if not free:
            self.skipTest("no unused drive letter to test with")
        problem = model_transfer._validate_destination(Path(f"{free[0]}:\\transfer"))
        self.assertTrue(problem, "missing drive must be reported as a problem")
        self.assertIn(f"{free[0]}:", problem)
        self.assertIn("Drives on this machine", problem)
        self.assertIn("--export-model", problem)  # actionable suggestion

    def test_export_default_destination_is_usable(self):
        from pathlib import Path
        from whisper_key import model_transfer
        default = model_transfer._default_export_dir()
        self.assertTrue(Path(default).is_dir(), "default export dir must exist")
        self.assertEqual(model_transfer._validate_destination(Path(default)), "")

    def test_import_rejects_non_model_folder(self):
        import tempfile
        from whisper_key import model_transfer
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(model_transfer.import_model(d), 1)  # empty dir
            self.assertEqual(model_transfer.import_model(d + "/nope"), 1)  # missing

    def test_import_registers_and_activates_model(self):
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from ruamel.yaml import YAML
        from whisper_key import model_transfer
        with tempfile.TemporaryDirectory() as src_root, tempfile.TemporaryDirectory() as appdata:
            bundle = self._stub_model(src_root)
            with mock.patch.object(model_transfer, 'get_user_app_data_path', return_value=appdata):
                rc = model_transfer.import_model(str(bundle))
            self.assertEqual(rc, 0)
            settings = Path(appdata) / "user_settings.yaml"
            data = YAML().load(settings.read_text(encoding="utf-8"))
            key = data["whisper"]["model"]
            self.assertEqual(key, "local-base")
            entry = data["whisper"]["models"][key]
            self.assertTrue(Path(entry["source"]).is_dir())
            # Model files must have been copied, not just referenced.
            self.assertTrue((Path(entry["source"]) / "model.bin").exists())

    def test_import_keep_in_place_does_not_copy(self):
        # The network-share case: IT hosts one copy, every machine points at it.
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from ruamel.yaml import YAML
        from whisper_key import model_transfer
        with tempfile.TemporaryDirectory() as src_root, tempfile.TemporaryDirectory() as appdata:
            bundle = self._stub_model(src_root)
            with mock.patch.object(model_transfer, 'get_user_app_data_path', return_value=appdata):
                rc = model_transfer.import_model(str(bundle), keep_in_place=True)
            self.assertEqual(rc, 0)
            data = YAML().load((Path(appdata) / "user_settings.yaml").read_text(encoding="utf-8"))
            entry = data["whisper"]["models"][data["whisper"]["model"]]
            self.assertEqual(Path(entry["source"]), bundle)
            self.assertFalse((Path(appdata) / "models").exists())

    def test_imported_model_is_seen_as_cached_by_registry(self):
        # The whole point: a local path must count as "already downloaded" so the
        # app never tries to reach huggingface.co for it.
        import tempfile
        try:
            from whisper_key.model_registry import ModelRegistry
        except Exception:
            self.skipTest("model_registry not importable (faster_whisper absent)")
        with tempfile.TemporaryDirectory() as d:
            bundle = self._stub_model(d)
            reg = ModelRegistry(whisper_models_config={
                'local-base': {'source': str(bundle), 'label': 'x', 'group': 'custom'}})
            self.assertTrue(reg.get_model('local-base').is_local_path)
            self.assertTrue(reg.is_model_cached('local-base'))
            self.assertEqual(reg.get_source('local-base'), str(bundle))

    def test_registered_settings_survive_existing_content(self):
        # Registering must not wipe the user's other settings/comments.
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from ruamel.yaml import YAML
        from whisper_key import model_transfer
        with tempfile.TemporaryDirectory() as src_root, tempfile.TemporaryDirectory() as appdata:
            settings = Path(appdata) / "user_settings.yaml"
            settings.write_text(
                "# my header\nwhisper:\n  hotwords:\n    - Kubernetes\naudio:\n  max_duration: 90\n",
                encoding="utf-8")
            bundle = self._stub_model(src_root)
            with mock.patch.object(model_transfer, 'get_user_app_data_path', return_value=appdata):
                model_transfer.import_model(str(bundle))
            data = YAML().load(settings.read_text(encoding="utf-8"))
            self.assertEqual(list(data["whisper"]["hotwords"]), ["Kubernetes"])
            self.assertEqual(data["audio"]["max_duration"], 90)
            self.assertEqual(data["whisper"]["model"], "local-base")


class SystemAudioTests(unittest.TestCase):
    # The real capture path needs audio hardware (verified separately); here we
    # test the plumbing: graceful absence of soundcard, and mono/rate shaping.
    def test_capture_without_soundcard_returns_none(self):
        import io
        import contextlib
        # Simulate soundcard being ABSENT even when it's actually installed:
        # binding the name to None in sys.modules makes `import soundcard` raise
        # ImportError (documented CPython behaviour). Merely popping it would let
        # a real installed copy be re-imported, so this test would pass only on
        # machines without the optional extra.
        saved = sys.modules.get('soundcard')
        sys.modules['soundcard'] = None
        try:
            from whisper_key import system_audio
            self.assertFalse(system_audio.is_available())
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                out = system_audio.capture_loopback(1)
            self.assertIsNone(out)
            self.assertIn('loopback', buf.getvalue().lower())
        finally:
            # Restore exactly: put back a real module, or REMOVE the None
            # sentinel entirely — leaving it would break soundcard imports for
            # every later test in this process.
            if saved is not None:
                sys.modules['soundcard'] = saved
            else:
                sys.modules.pop('soundcard', None)

    def test_capture_with_mock_soundcard_returns_mono_float32(self):
        import types
        import numpy as np

        class _Rec:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def record(self, numframes):
                return np.full((numframes, 2), 0.5, dtype=np.float32)  # stereo

        class _Mic:
            def recorder(self, samplerate, channels):
                return _Rec()

        class _Spk:
            name = 'Speakers'

        fake = types.ModuleType('soundcard')
        fake.default_speaker = lambda: _Spk()
        fake.get_microphone = lambda id, include_loopback=False: _Mic()
        sys.modules['soundcard'] = fake
        try:
            from whisper_key import system_audio
            out = system_audio.capture_loopback(1, samplerate=16000)
            self.assertIsNotNone(out)
            self.assertEqual(out.ndim, 1)              # collapsed to mono
            self.assertEqual(str(out.dtype), 'float32')
            self.assertEqual(len(out), 16000)          # 1s @ 16 kHz
        finally:
            del sys.modules['soundcard']


class ModelDownloadHintTests(unittest.TestCase):
    # First-run UX: the download message names an approximate size per model.
    def test_size_hint_for_known_models(self):
        try:
            from whisper_key.whisper_engine import _model_size_hint
        except Exception:
            self.skipTest("whisper_engine not importable (faster_whisper absent)")
        self.assertEqual(_model_size_hint('base'), '~141 MB')
        self.assertEqual(_model_size_hint('base.en'), '~141 MB')
        self.assertEqual(_model_size_hint('large-v3'), '~3 GB')
        self.assertEqual(_model_size_hint('unknown-model'), '')


class InstanceManagerNoConsoleTests(unittest.TestCase):
    # The silent-close fix must import cleanly and print on all platforms.
    def test_notify_no_console_prints(self):
        import io
        import contextlib
        import unittest.mock as mock
        # instance_manager pulls `.platform`, which eagerly imports the OS backend
        # (win32api / AppKit) — absent in the lean CI env, so skip there.
        try:
            from whisper_key import instance_manager
        except Exception:
            self.skipTest("instance_manager not importable on this platform")
        buf = io.StringIO()
        # Force "console attached" so the blocking MessageBox path can never run
        # (this process may itself be headless).
        with mock.patch.object(instance_manager, '_console_attached', return_value=True):
            with contextlib.redirect_stdout(buf):
                instance_manager._notify_no_console("T", "already running message")
        self.assertIn("already running message", buf.getvalue())


class CorrectionsTests(unittest.TestCase):
    # Correction persistence (postprocess.replacements) — the learning-loop store.
    def _with_temp_settings(self):
        import tempfile
        import unittest.mock as mock
        d = tempfile.mkdtemp()
        from whisper_key import corrections as cmod
        patcher = mock.patch.object(cmod, 'get_user_app_data_path', return_value=d)
        patcher.start()
        self.addCleanup(patcher.stop)
        return cmod, d

    def test_add_and_list_replacement(self):
        cmod, _ = self._with_temp_settings()
        self.assertTrue(cmod.add_replacement('see translate two', 'CTranslate2'))
        items = cmod.list_replacements()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['from'], 'see translate two')
        self.assertEqual(items[0]['to'], 'CTranslate2')

    def test_add_replacement_rejects_empty_and_noop(self):
        cmod, _ = self._with_temp_settings()
        self.assertFalse(cmod.add_replacement('', 'x'))
        self.assertFalse(cmod.add_replacement('same', 'same'))
        self.assertEqual(cmod.list_replacements(), [])

    def test_add_replacement_updates_existing_from(self):
        cmod, _ = self._with_temp_settings()
        cmod.add_replacement('foo', 'bar')
        self.assertTrue(cmod.add_replacement('foo', 'baz'))  # same from, new to → update
        items = cmod.list_replacements()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['to'], 'baz')

    def test_add_replacement_dedupes_identical(self):
        cmod, _ = self._with_temp_settings()
        cmod.add_replacement('foo', 'bar')
        self.assertFalse(cmod.add_replacement('foo', 'bar'))  # exact dup → no-op
        self.assertEqual(len(cmod.list_replacements()), 1)

    def test_add_replacement_updates_case_insensitively(self):
        # "teh" and "Teh" must not create two rules that both fire (matching is
        # case-insensitive), so adding a case variant updates in place.
        cmod, _ = self._with_temp_settings()
        cmod.add_replacement('Teh', 'The')
        self.assertTrue(cmod.add_replacement('teh', 'THE'))
        items = cmod.list_replacements()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['to'], 'THE')

    def test_saved_correction_is_applied_by_postprocess(self):
        # End-to-end: what corrections.py writes must be consumable by postprocess.
        cmod, _ = self._with_temp_settings()
        cmod.add_replacement('my sequel', 'MySQL')
        from whisper_key.text_postprocess import postprocess
        cfg = {'replacements': cmod.list_replacements()}
        self.assertEqual(postprocess('I use my sequel daily', cfg), 'I use MySQL daily')


class HotwordSuggestTests(unittest.TestCase):
    def test_suggest_picks_frequent_proper_nouns(self):
        from whisper_key.dictionary import suggest_hotwords
        texts = [
            "We deployed Kubernetes today.",
            "The Kubernetes cluster is fine. Kubernetes again.",
            "I love Kubernetes and also PostgreSQL.",
        ]
        got = dict(suggest_hotwords(texts, min_count=3))
        self.assertIn('Kubernetes', got)
        self.assertEqual(got['Kubernetes'], 3)  # sentence-initial one not counted

    def test_suggest_excludes_known_hotwords(self):
        from whisper_key.dictionary import suggest_hotwords
        texts = ["Use Redis now.", "Redis is great with Redis.", "More Redis here."]
        got = dict(suggest_hotwords(texts, known={'redis'}, min_count=2))
        self.assertNotIn('Redis', got)

    def test_suggest_ignores_plain_sentence_starts(self):
        from whisper_key.dictionary import suggest_hotwords
        texts = ["Today was good.", "Today is better.", "Today we ship."]
        # "Today" only ever appears sentence-initial → not a suggestion.
        self.assertEqual(suggest_hotwords(texts, min_count=2), [])


class OnboardingBannerTests(unittest.TestCase):
    # UX #4b: the first-launch banner must reflect the user's ACTUAL configured
    # hotkeys (and notify message), not hardcoded Windows defaults.
    def test_banner_uses_supplied_hotkeys(self):
        import io
        import contextlib
        import unittest.mock as mock
        from whisper_key import onboarding_tutorial
        seen = {}

        def fake_notify(msg):
            seen['notify'] = msg

        buf = io.StringIO()
        with mock.patch.object(onboarding_tutorial, 'mark_complete', lambda: None):
            with contextlib.redirect_stdout(buf):
                onboarding_tutorial.show_console_welcome(
                    hotkeys={'record': 'F9', 'rephrase': 'F10', 'command': 'F11',
                             'cancel': 'F12', 'pause': 'F8'},
                    notify=fake_notify,
                )
        out = buf.getvalue()
        self.assertIn('F9', out)
        self.assertIn('F10', out)
        self.assertNotIn('Ctrl+Win', out)  # no leaked default
        self.assertEqual(seen.get('notify'), 'Welcome! Hold F9 to start dictating.')


class PostprocessHotReloadTests(unittest.TestCase):
    # UX #1/#3: editing postprocess in user_settings.yaml applies on next dictation
    # (get_postprocess_config) without an app restart.
    def test_postprocess_reloads_on_file_change(self):
        import os
        import tempfile
        import unittest.mock as mock
        from ruamel.yaml import YAML
        # Import the submodule object so patch.object resolves it without relying
        # on it already being an attribute of the package (string-target patches
        # fail under a fresh `unittest` run where nothing imported it first).
        # config_manager pulls `.platform`, which eagerly imports the OS-specific
        # backend (win32api / AppKit) — absent in the lean CI env, so skip there.
        try:
            from whisper_key import config_manager as cm_mod
        except Exception:
            self.skipTest("config_manager not importable on this platform")
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(cm_mod, 'get_user_app_data_path', return_value=d):
                cm = cm_mod.ConfigManager(quiet=True)
                self.assertFalse(cm.get_postprocess_config().get('strip_filler_words'))
                sp = os.path.join(d, 'user_settings.yaml')
                base = cm._postprocess_mtime or os.path.getmtime(sp)
                with open(sp, 'w', encoding='utf-8') as f:
                    YAML().dump({'postprocess': {'strip_filler_words': True}}, f)
                os.utime(sp, (base + 10, base + 10))  # guarantee a newer mtime
                self.assertTrue(cm.get_postprocess_config().get('strip_filler_words'))


class SettingsResetTests(unittest.TestCase):
    # SEC #1: "Reset to defaults" promises hotwords survive — verify they do.
    def test_reset_preserves_hotwords(self):
        import tempfile, os
        from ruamel.yaml import YAML
        reset_settings_preserving_hotwords = ui_module(self, 'pages.settings').reset_settings_preserving_hotwords
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'user_settings.yaml')
            with open(path, 'w', encoding='utf-8') as f:
                YAML().dump({'whisper': {'model': 'small', 'hotwords': ['Kubernetes', 'drajb']},
                             'clipboard': {'auto_paste': False}}, f)
            preserved = reset_settings_preserving_hotwords(path)
            self.assertEqual(preserved, ['Kubernetes', 'drajb'])
            with open(path, encoding='utf-8') as f:
                after = YAML().load(f)
            # hotwords kept, everything else gone (back to defaults)
            self.assertEqual(list(after['whisper']['hotwords']), ['Kubernetes', 'drajb'])
            self.assertNotIn('clipboard', after)
            self.assertNotIn('model', after['whisper'])

    def test_reset_with_no_hotwords_removes_file(self):
        import tempfile, os
        from ruamel.yaml import YAML
        reset_settings_preserving_hotwords = ui_module(self, 'pages.settings').reset_settings_preserving_hotwords
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'user_settings.yaml')
            with open(path, 'w', encoding='utf-8') as f:
                YAML().dump({'clipboard': {'auto_paste': False}}, f)
            self.assertEqual(reset_settings_preserving_hotwords(path), [])
            self.assertFalse(os.path.exists(path))  # clean wipe when nothing to keep


class ReleaseWorkflowTests(unittest.TestCase):
    def test_release_workflow_exists(self):
        self.assertTrue((ROOT / ".github" / "workflows" / "release.yml").exists())

    def test_release_workflow_triggers_on_tag(self):
        with open(ROOT / ".github" / "workflows" / "release.yml", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("tags:", content)
        self.assertIn("v*", content)
        self.assertIn("pypa/gh-action-pypi-publish", content)


class PyprojectOptionalDepsTests(unittest.TestCase):
    def test_noise_optional_dep(self):
        import tomllib
        with open(ROOT / "pyproject.toml", "rb") as f:
            data = tomllib.load(f)
        extras = data.get("project", {}).get("optional-dependencies", {})
        self.assertIn("noise", extras)
        self.assertTrue(any("noisereduce" in d for d in extras["noise"]))


class SelftestModuleTests(unittest.TestCase):
    def test_module_importable(self):
        from whisper_key import selftest
        self.assertTrue(hasattr(selftest, 'run_selftest'))

    def test_report_helper(self):
        import io
        import sys
        from whisper_key.selftest import _report
        failures = []
        old_stdout = sys.stdout
        sys.stdout = io.StringIO()
        try:
            _report(True, "looks good", failures, "fake")
            _report(False, ("uh oh", "fix-me"), failures, "fake-2")
        finally:
            sys.stdout = old_stdout
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0][0], "fake-2")


class FirstRunTests(unittest.TestCase):
    def test_flag_file_lifecycle(self):
        import tempfile
        import unittest.mock as mock
        from whisper_key import first_run

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch('whisper_key.first_run.get_user_app_data_path', return_value=tmpdir):
                self.assertTrue(first_run.is_first_run())
                first_run.mark_first_run_complete()
                self.assertFalse(first_run.is_first_run())

    def test_show_welcome_module_importable(self):
        from whisper_key import first_run
        self.assertTrue(hasattr(first_run, 'show_welcome_window'))


class ShortcutsPageTests(unittest.TestCase):
    def test_rows_follow_the_configured_hotkeys(self):
        shortcuts = ui_module(self, 'pages.shortcuts')
        rows = shortcuts.hotkey_rows({'recording_hotkey': 'ctrl+win', 'stop_key': 'ctrl',
                                      'mouse_button': 'x2', 'double_tap_to_lock': True},
                                     [{'name': 'polish', 'hotkey': 'win+alt+1', 'prompt': 'Fix it'}])
        labels = [r[1] for r in rows]
        self.assertEqual(labels[:3], ['Record', 'Record with the mouse', 'Stop and paste'])
        self.assertIn('Double-tap', rows[0][3])
        self.assertEqual(rows[-1][:3], ('AI transforms', 'Polish', 'win+alt+1'))
        self.assertNotIn('Pause hotkeys and microphone', labels, 'unset hotkeys are left out')


class BundleLogsTests(unittest.TestCase):
    def test_redaction_replaces_usernames(self):
        from whisper_key.bundle_logs import _redact
        sample = "Path: C:\\Users\\rohit\\AppData\\Roaming and email me at test@example.com"
        red = _redact(sample)
        self.assertNotIn("rohit", red.lower())
        self.assertNotIn("test@example.com", red)
        self.assertIn("<USER>", red)
        self.assertIn("<EMAIL>", red)

    def test_redaction_macos_linux_paths(self):
        from whisper_key.bundle_logs import _redact
        self.assertIn("<USER>", _redact("/Users/alice/.whisperkey/"))
        self.assertIn("<USER>", _redact("/home/bob/log.txt"))

    def test_bundle_creates_zip(self):
        import io
        import sys
        import tempfile
        import unittest.mock as mock
        import zipfile
        from whisper_key import bundle_logs

        with tempfile.TemporaryDirectory() as appdata:
            with tempfile.TemporaryDirectory() as out:
                output = f"{out}/bundle.zip"
                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    with mock.patch('whisper_key.bundle_logs.get_user_app_data_path', return_value=appdata), \
                         mock.patch('whisper_key.bundle_logs._capture_doctor', return_value='[doctor mocked]'):
                        rc = bundle_logs.bundle_logs(output)
                finally:
                    sys.stdout = old_stdout
                self.assertEqual(rc, 0)
                with zipfile.ZipFile(output) as zf:
                    names = zf.namelist()
                self.assertIn('about.txt', names)
                self.assertIn('doctor.txt', names)


class LocalServerTests(unittest.TestCase):
    def test_module_importable(self):
        from whisper_key import local_server
        self.assertTrue(hasattr(local_server, 'run_server'))
        self.assertEqual(local_server.DEFAULT_PORT, 7777)

    def test_decode_wav_fallback(self):
        import io
        import wave
        import numpy as np
        from whisper_key.local_server import _decode_wav_fallback

        with io.BytesIO() as buf:
            with wave.open(buf, 'wb') as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                samples = (np.sin(2 * np.pi * 440 * np.arange(16000) / 16000) * 32767).astype(np.int16)
                wf.writeframes(samples.tobytes())
            wav_bytes = buf.getvalue()

        decoded = _decode_wav_fallback(wav_bytes)
        self.assertEqual(decoded.dtype, np.float32)
        self.assertEqual(len(decoded), 16000)
        self.assertGreater(float(np.max(np.abs(decoded))), 0.5)


class MainCliFlagsTests(unittest.TestCase):
    def test_main_registers_new_flags(self):
        main_src = (ROOT / "src" / "whisper_key" / "main.py").read_text(encoding="utf-8")
        for flag in ('--selftest', '--cheat-sheet', '--bundle-logs', '--serve'):
            self.assertIn(flag, main_src, f"main.py should register {flag}")


class TroubleshootingDocTests(unittest.TestCase):
    def test_docs_exist(self):
        self.assertTrue((ROOT / "docs" / "troubleshooting.md").exists())
        self.assertTrue((ROOT / "docs" / "faq.md").exists())


class VersionBumpTests(unittest.TestCase):
    def test_pyproject_version(self):
        import tomllib
        with open(ROOT / "pyproject.toml", "rb") as f:
            data = tomllib.load(f)
        version = data["project"]["version"]
        major, minor = version.split('.')[:2]
        self.assertGreaterEqual((int(major), int(minor)), (0, 10))

    def test_citation_matches_pyproject(self):
        import tomllib
        with open(ROOT / "pyproject.toml", "rb") as f:
            pyproject_version = tomllib.load(f)["project"]["version"]
        citation = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
        self.assertIn(f"version: {pyproject_version}", citation,
                      "CITATION.cff version must match pyproject.toml")


class _FakeHandler:
    """Minimal stand-in for BaseHTTPRequestHandler for parser tests."""
    def __init__(self, body: bytes, boundary: str, content_length=None):
        import io
        self.headers = {
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'Content-Length': str(content_length if content_length is not None else len(body)),
        }
        self.rfile = io.BytesIO(body)


def _build_multipart(boundary: str, file_bytes: bytes) -> bytes:
    b = boundary.encode()
    return (
        b'--' + b + b'\r\n'
        b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        b'Content-Type: application/octet-stream\r\n\r\n'
        + file_bytes + b'\r\n'
        b'--' + b + b'--\r\n'
    )


class LocalServerSecurityTests(unittest.TestCase):
    # SRV-1: binary audio ending in 0x2D ('-') must NOT be truncated.
    def test_parse_multipart_preserves_trailing_dashes(self):
        from whisper_key.local_server import _parse_multipart
        audio = b'\x00\x01\x02\x2d\x2d\x2d'  # ends in three dashes
        body = _build_multipart('BoUnDaRy123', audio)
        fields = _parse_multipart(_FakeHandler(body, 'BoUnDaRy123'))
        self.assertEqual(fields['file']['data'], audio)

    # SRV-2: oversized Content-Length is rejected before the body is read.
    def test_oversized_content_length_rejected(self):
        from whisper_key import local_server
        huge = local_server.MAX_UPLOAD_BYTES + 1
        handler = _FakeHandler(b'x', 'B', content_length=huge)
        with self.assertRaises(ValueError):
            local_server._parse_multipart(handler)

    # SEC #3: negative Content-Length must be rejected (read(-1) would drain socket).
    def test_negative_content_length_rejected(self):
        from whisper_key import local_server
        handler = _FakeHandler(b'x', 'B', content_length=-1)
        with self.assertRaises(ValueError):
            local_server._parse_multipart(handler)


class BundleRedactionTests(unittest.TestCase):
    # SEC #2: URL credentials + secret query params masked in ALL bundled files
    # (this is what protects doctor.txt, not just user_settings.yaml).
    def test_redact_masks_url_credentials_and_tokens(self):
        from whisper_key.bundle_logs import _redact
        out = _redact("Ollama post-edit: http://user:s3cret@ollama.host:11434 reachable")
        self.assertNotIn("s3cret", out)
        self.assertIn("<REDACTED>@", out)
        out2 = _redact("GET https://api.example.com/x?token=abc123&z=1")
        self.assertNotIn("abc123", out2)
        self.assertIn("<REDACTED>", out2)

    # PRIV-1: sensitive config fields are masked in user_settings.yaml.
    def test_redact_yaml_masks_sensitive_fields(self):
        from whisper_key.bundle_logs import _redact_yaml
        sample = (
            "whisper:\n"
            "  hotwords: [SecretName, CodeWord]\n"
            "  initial_prompt: my private context\n"
            "postprocess:\n"
            "  ollama:\n"
            "    endpoint: http://user:pass@host:11434\n"
        )
        out = _redact_yaml(sample)
        self.assertNotIn('SecretName', out)
        self.assertNotIn('CodeWord', out)
        self.assertNotIn('private context', out)
        self.assertNotIn('user:pass', out)
        self.assertIn('<REDACTED>', out)

    def test_redact_yaml_masks_block_hotwords(self):
        from whisper_key.bundle_logs import _redact_yaml
        sample = "whisper:\n  hotwords:\n    - Alpha\n    - Bravo\n  model: tiny\n"
        out = _redact_yaml(sample)
        self.assertNotIn('Alpha', out)
        self.assertNotIn('Bravo', out)
        self.assertIn('model: tiny', out)  # non-sensitive keys untouched


class VoiceCommandQuotingTests(unittest.TestCase):
    # VC-1: clipboard content is shell-quoted when expanded into a run: command.
    def test_shell_safe_quotes_clipboard(self):
        try:
            from whisper_key.voice_commands import VoiceCommandManager
        except Exception:
            self.skipTest("voice_commands not importable on this platform")
        import shlex
        import unittest.mock as mock
        vc = VoiceCommandManager.__new__(VoiceCommandManager)
        with mock.patch('whisper_key.voice_commands.pyperclip.paste', return_value='; rm -rf ~'):
            safe = vc._expand_template('echo ${clipboard}', shell_safe=True)
            raw = vc._expand_template('echo ${clipboard}', shell_safe=False)
        self.assertEqual(safe, 'echo ' + shlex.quote('; rm -rf ~'))
        self.assertEqual(raw, 'echo ; rm -rf ~')


class AutostartTests(unittest.TestCase):
    def test_module_and_api(self):
        from whisper_key import autostart
        for fn in ('is_supported', 'is_enabled', 'enable', 'disable', 'toggle'):
            self.assertTrue(callable(getattr(autostart, fn, None)), f"missing {fn}")

    def test_is_supported_matches_platform(self):
        import sys
        from whisper_key import autostart
        self.assertEqual(autostart.is_supported(), sys.platform in ('win32', 'darwin'))

    def test_launch_command_nonempty(self):
        from whisper_key import autostart
        cmd = autostart._launch_command()
        self.assertIsInstance(cmd, list)
        self.assertTrue(cmd and cmd[0])

    def test_pyapp_autostart_uses_exe_not_bare_interpreter(self):
        # Regression for issue #2. Under pyapp, sys.executable is the private
        # unpacked CPython, NOT whisper-local.exe. Using it put a bare interpreter
        # in the Run key, so boot opened an interactive Python console instead of
        # the app. $PYAPP carries the real .exe path (PYAPP_PASS_LOCATION=1).
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import autostart
        with tempfile.TemporaryDirectory() as d:
            fake_exe = Path(d) / "whisper-local.exe"
            fake_exe.write_text("stub", encoding="utf-8")
            unpacked_python = str(Path(d) / "python.exe")
            with mock.patch.dict(os.environ, {"PYAPP": str(fake_exe)}):
                with mock.patch.object(autostart.sys, 'executable', unpacked_python):
                    cmd = autostart._launch_command()
        self.assertEqual(cmd, [str(fake_exe)],
                         "pyapp autostart must launch the .exe, not sys.executable")
        # The whole failure mode was "a bare interpreter with no script".
        self.assertFalse(cmd[0].endswith("python.exe"))

    def test_broken_bare_interpreter_detection(self):
        # The repair must fire on the broken issue-#2 value and on nothing else,
        # so it can never clobber a healthy or user-customised Run entry.
        from whisper_key.autostart import _is_broken_bare_interpreter as broken
        # Broken: a lone interpreter, no script to run.
        self.assertTrue(broken(r"C:\pyapp\python.exe"))
        self.assertTrue(broken(r'"C:\Program Files\pyapp\python.exe"'))
        self.assertTrue(broken(r"C:\x\pythonw.exe"))
        self.assertTrue(broken(r"C:\x\python3.exe"))
        # Healthy: has arguments, or is the app executable itself.
        self.assertFalse(broken(r"C:\x\pythonw.exe -m whisper_key.main"))
        self.assertFalse(broken(r'"C:\Program Files\py\pythonw.exe" -m whisper_key.main'))
        self.assertFalse(broken(r"C:\apps\whisper-local.exe"))
        self.assertFalse(broken(""))
        self.assertFalse(broken("   "))

    def test_repair_is_noop_when_not_enabled(self):
        import unittest.mock as mock
        from whisper_key import autostart
        with mock.patch.object(autostart, '_win_is_enabled', return_value=False):
            self.assertFalse(autostart.repair_if_broken())

    def test_repair_rewrites_only_broken_entry(self):
        import unittest.mock as mock
        from whisper_key import autostart
        if sys.platform != 'win32':
            self.skipTest("registry repair is Windows-only")
        good = r"C:\x\pythonw.exe -m whisper_key.main"
        with mock.patch.object(autostart, '_win_is_enabled', return_value=True):
            # Healthy entry -> untouched.
            with mock.patch.object(autostart, '_win_stored_command', return_value=good):
                with mock.patch.object(autostart, '_win_enable') as enable:
                    self.assertFalse(autostart.repair_if_broken())
                    enable.assert_not_called()
            # Broken entry -> rewritten.
            with mock.patch.object(autostart, '_win_stored_command', return_value=r"C:\p\python.exe"):
                with mock.patch.object(autostart, '_win_command_string', return_value=good):
                    with mock.patch.object(autostart, '_win_enable') as enable:
                        self.assertTrue(autostart.repair_if_broken())
                        enable.assert_called_once()

    def test_pip_install_autostart_prefers_windowless_interpreter(self):
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import autostart
        if sys.platform != 'win32':
            self.skipTest("pythonw.exe selection is Windows-only")
        with tempfile.TemporaryDirectory() as d:
            py = Path(d) / "python.exe"
            pyw = Path(d) / "pythonw.exe"
            py.write_text("stub", encoding="utf-8")
            pyw.write_text("stub", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != 'PYAPP'}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(autostart.sys, 'executable', str(py)):
                    cmd = autostart._launch_command()
        self.assertEqual(cmd, [str(pyw), "-m", "whisper_key.main"])

    def test_missing_pythonw_falls_back_without_crashing(self):
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import autostart
        if sys.platform != 'win32':
            self.skipTest("pythonw.exe selection is Windows-only")
        with tempfile.TemporaryDirectory() as d:
            py = Path(d) / "python.exe"
            py.write_text("stub", encoding="utf-8")  # no pythonw beside it
            env = {k: v for k, v in os.environ.items() if k != 'PYAPP'}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(autostart.sys, 'executable', str(py)):
                    with mock.patch.object(autostart.sys, '_base_executable', str(py)):
                        cmd = autostart._launch_command()
        # Falls back to console python, but still passes -m so the APP runs.
        self.assertEqual(cmd, [str(py), "-m", "whisper_key.main"])

    def test_macos_plist_roundtrip(self):
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import autostart
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'agent.plist'
            with mock.patch('whisper_key.autostart._mac_plist_path', return_value=p), \
                 mock.patch('whisper_key.autostart._mac_launcher_dir', return_value=Path(d) / 'support'), \
                 mock.patch('whisper_key.autostart._mac_build_launcher', return_value=None):
                self.assertFalse(autostart._mac_is_enabled())
                autostart._mac_enable()
                self.assertTrue(autostart._mac_is_enabled())
                content = p.read_text(encoding='utf-8')
                self.assertIn('RunAtLoad', content)
                self.assertIn('com.drajb.whisper-local', content)
                autostart._mac_disable()
                self.assertFalse(autostart._mac_is_enabled())

    def test_main_registers_autostart_flags(self):
        main_src = (ROOT / "src" / "whisper_key" / "main.py").read_text(encoding="utf-8")
        self.assertIn('--enable-autostart', main_src)
        self.assertIn('--disable-autostart', main_src)

    # --- #19: macOS checked login-time permissions against bare Python ---
    # A throwaway folder in place of ~/Library/Application Support/Whisper Local.
    def _launcher_dir(self):
        import tempfile
        from pathlib import Path
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Path(folder.name) / 'Whisper Local'

    # Stands in for xcode-select, xcrun and codesign. Records each tool it runs;
    # "clang" writes a fake executable; `fail` names a tool that fails.
    def _fake_toolchain(self, calls, fail=None, signed=True):
        import subprocess
        from pathlib import Path

        def run(args, check=False, timeout=60):
            tool = ' '.join(args[:2]) if args[0] == '/usr/bin/codesign' else args[0]
            calls.append(tool)
            if tool == fail:
                raise subprocess.CalledProcessError(1, args)
            if args[0] == '/usr/bin/xcode-select':
                return subprocess.CompletedProcess(args, 0, stdout='/', stderr='')
            if args[0] == '/usr/bin/xcrun':
                Path(args[args.index('-o') + 1]).write_bytes(b'launcher')
            code = 1 if tool == '/usr/bin/codesign --verify' and not signed else 0
            return subprocess.CompletedProcess(args, code, stdout='', stderr='')
        return run

    def test_macos_agent_starts_the_app_through_the_launcher(self):
        import plistlib
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import autostart
        launcher = Path('/Users/me/Library/Application Support/Whisper Local/'
                        'Whisper Local.app/Contents/MacOS/Whisper Local')
        with tempfile.TemporaryDirectory() as d:
            plist = Path(d) / 'agent.plist'
            with mock.patch.object(autostart, '_mac_plist_path', return_value=plist):
                # The command is compiled into the launcher. Without the launcher
                # (no Command Line Tools), Python runs directly, as before.
                for built, expected in ((launcher, [str(launcher)]),
                                        (None, autostart._launch_command())):
                    with mock.patch.object(autostart, '_mac_build_launcher', return_value=built):
                        autostart._mac_enable()
                    agent = plistlib.loads(plist.read_bytes())
                    self.assertEqual(agent['ProgramArguments'], expected)

    def test_launcher_build_stops_without_the_command_line_tools(self):
        # Running xcrun or clang without the tools opens an install dialog, so
        # nothing may run after the xcode-select check fails.
        import subprocess
        import unittest.mock as mock
        from whisper_key import autostart
        missing = subprocess.CompletedProcess(['/usr/bin/xcode-select', '-p'], 2, stdout='', stderr='')
        with mock.patch.object(autostart, '_mac_launcher_dir', return_value=self._launcher_dir()), \
             mock.patch.object(autostart, '_mac_run', return_value=missing) as run:
            self.assertIsNone(autostart._mac_build_launcher(['/usr/bin/python3', '-m', 'whisper_key.main']))
        self.assertEqual([c.args[0][0] for c in run.call_args_list], ['/usr/bin/xcode-select'])

    def test_launcher_is_rebuilt_only_when_its_inputs_change(self):
        import unittest.mock as mock
        from whisper_key import autostart
        folder = self._launcher_dir()
        command = ['/usr/bin/python3', '-m', 'whisper_key.main']
        calls = []
        with mock.patch.object(autostart, '_mac_launcher_dir', return_value=folder), \
             mock.patch.object(autostart, '_LSREGISTER', '/usr/bin/true'), \
             mock.patch.object(autostart, '_mac_run', side_effect=self._fake_toolchain(calls)):
            executable = autostart._mac_build_launcher(command)
            self.assertTrue(executable.is_file())
            self.assertIn('/usr/bin/xcrun', calls)
            calls.clear()
            self.assertEqual(autostart._mac_build_launcher(command), executable)
            self.assertEqual(calls, ['/usr/bin/codesign --verify'], 'an unchanged launcher is reused')
            calls.clear()
            autostart._mac_build_launcher(['/opt/other/python3', '-m', 'whisper_key.main'])
            self.assertIn('/usr/bin/xcrun', calls, 'a new command needs a new launcher')
            calls.clear()
            with mock.patch.dict(autostart._MAC_LAUNCHER_ENTITLEMENTS, {'com.apple.security.device.audio-input': False}):
                autostart._mac_build_launcher(['/opt/other/python3', '-m', 'whisper_key.main'])
            self.assertIn('/usr/bin/xcrun', calls, 'changed entitlements must rebuild the launcher')

    def test_failed_rebuild_keeps_the_working_launcher(self):
        # For example, Xcode was updated and its license not yet accepted.
        import unittest.mock as mock
        from whisper_key import autostart
        folder = self._launcher_dir()
        working = folder / 'Whisper Local.app' / 'Contents' / 'MacOS' / 'Whisper Local'
        working.parent.mkdir(parents=True)
        working.write_bytes(b'granted launcher')
        calls = []
        toolchain = self._fake_toolchain(calls, fail='/usr/bin/xcrun', signed=False)
        with mock.patch.object(autostart, '_mac_launcher_dir', return_value=folder), \
             mock.patch.object(autostart, '_mac_run', side_effect=toolchain):
            self.assertIsNone(autostart._mac_build_launcher(['/usr/bin/python3', '-m', 'whisper_key.main']))
        self.assertEqual(working.read_bytes(), b'granted launcher')
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ['Whisper Local.app'],
                         'no half-built app or temporary folder may be left behind')

    def test_launcher_builds_as_a_signed_app(self):
        # Compiles the real launcher.c, so it needs a Mac with the Command Line
        # Tools, like the macOS CI runner.
        import plistlib
        import re
        import subprocess
        import unittest.mock as mock
        from whisper_key import autostart
        if sys.platform != 'darwin' or subprocess.run(['/usr/bin/xcode-select', '-p'],
                                                      capture_output=True).returncode:
            self.skipTest('needs macOS with the Command Line Tools')
        command = [sys.executable, '-m', 'whisper_key.main']
        cdhashes = []
        for _ in range(2):
            folder = self._launcher_dir()
            with mock.patch.object(autostart, '_mac_launcher_dir', return_value=folder), \
                 mock.patch.object(autostart, '_LSREGISTER', '/usr/bin/true'):
                executable = autostart._mac_build_launcher(command)
            app = folder / 'Whisper Local.app'
            self.assertEqual(executable, app / 'Contents' / 'MacOS' / 'Whisper Local')
            verify = subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(app)],
                                    capture_output=True, text=True)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            # macOS files the permissions under this identifier and signature.
            details = subprocess.run(['/usr/bin/codesign', '-dvvv', str(app)],
                                     capture_output=True, text=True).stderr
            self.assertIn('Identifier=' + autostart._MAC_LABEL, details)
            self.assertRegex(details, r'flags=0x\w+\([^)]*runtime', 'hardened runtime')
            cdhashes.append(re.search(r'CDHash=(\w+)', details).group(1))
            info = plistlib.loads((app / 'Contents' / 'Info.plist').read_bytes())
            self.assertTrue(info['LSUIElement'])
            self.assertIn('NSMicrophoneUsageDescription', info)
            ent = subprocess.run(['/usr/bin/codesign', '-d', '--entitlements', '-', '--xml', str(app)],
                                 capture_output=True)
            self.assertEqual(ent.returncode, 0, ent.stderr.decode(errors='replace'))
            self.assertTrue(plistlib.loads(ent.stdout).get('com.apple.security.device.audio-input'))
        # Turning Start on login off deletes the app. Turning it back on must give
        # the same signature, or macOS asks for both permissions again.
        self.assertEqual(cdhashes[0], cdhashes[1])

    def test_launcher_runs_only_its_built_in_command(self):
        # A build with the Accessibility check stubbed out, since this process may
        # not be trusted, around a stand-in for Whisper Local.
        import json
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from whisper_key import autostart
        if sys.platform != 'darwin' or subprocess.run(['/usr/bin/xcode-select', '-p'],
                                                      capture_output=True).returncode:
            self.skipTest('needs macOS with the Command Line Tools')
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            report, mode = d / 'report', d / 'mode'
            (d / 'child.py').write_text(
                'import json, os, signal, subprocess, sys, time\n'
                'report, mode = sys.argv[1], open(sys.argv[2]).read()\n'
                'if mode == "report":\n'
                '    json.dump({"argv": sys.argv[1:], "env": sorted(k for k in os.environ\n'
                '               if k.startswith(("DYLD_", "PYTHON")))}, open(report, "w"))\n'
                '    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])\n'
                '    sys.exit(3)\n'
                'signal.signal(signal.SIGTERM, lambda *_: (open(report, "w").write("stopped"), sys.exit(0)))\n'
                'open(report, "w").write("ready")\n'
                'time.sleep(30)\n')
            (d / 'command.h').write_bytes(autostart._mac_command_header(
                [sys.executable, str(d / 'child.py'), str(report), str(mode)]))
            (d / 'ax_stub.c').write_text(
                '#include <ApplicationServices/ApplicationServices.h>\n'
                '#define AXIsProcessTrusted() ((Boolean)1)\n'
                '#define AXIsProcessTrustedWithOptions(options) ((Boolean)1)\n'
                f'#include "{autostart._MAC_LAUNCHER_SOURCE}"\n')
            launcher = str(d / 'launcher')
            subprocess.run(['/usr/bin/xcrun', 'clang', '-O2', '-I', str(d), '-framework',
                            'ApplicationServices', '-o', launcher, str(d / 'ax_stub.c')],
                           check=True, capture_output=True)

            # Arguments and code-loading variables must not reach the app, the
            # launcher exits with the app's code, and it waits for an instance
            # started the way the tray's Restart item starts one.
            mode.write_text('report')
            env = dict(os.environ, DYLD_FALLBACK_LIBRARY_PATH='/nonexistent', PYTHONSTARTUP='/nonexistent')
            started = time.monotonic()
            result = subprocess.run([launcher, '/bin/sh', '-c', 'exit 9'], env=env, timeout=30)
            self.assertEqual(result.returncode, 3)
            self.assertGreaterEqual(time.monotonic() - started, 1.0)
            seen = json.loads(report.read_text())
            self.assertEqual(seen['argv'], [str(report), str(mode)])
            self.assertEqual(seen['env'], [])

            # launchd stops the job with SIGTERM to the launcher alone.
            mode.write_text('term')
            report.unlink()
            running = subprocess.Popen([launcher])
            deadline = time.monotonic() + 10
            while not (report.exists() and report.read_text() == 'ready') and time.monotonic() < deadline:
                time.sleep(0.05)
            running.terminate()
            running.wait(timeout=10)
            self.assertEqual(report.read_text(), 'stopped')


class DefaultsTests(unittest.TestCase):
    def test_default_model_and_recording_mode(self):
        from ruamel.yaml import YAML
        path = ROOT / "src" / "whisper_key" / "config.defaults.yaml"
        with open(path, encoding="utf-8") as f:
            cfg = YAML().load(f)
        self.assertEqual(cfg["whisper"]["model"], "base")
        self.assertEqual(cfg["hotkey"]["recording_mode"], "push_to_talk")

    def test_profiles_no_tiny_downgrade(self):
        from ruamel.yaml import YAML
        path = ROOT / "src" / "whisper_key" / "profiles.defaults.yaml"
        with open(path, encoding="utf-8") as f:
            data = YAML().load(f)
        for name, prof in data["profiles"].items():
            model = (prof.get("overrides", {}).get("whisper") or {}).get("model")
            self.assertNotEqual(model, "tiny", f"profile '{name}' still pins tiny")

    def test_export_covers_all_user_files(self):
        # backup/restore must include every user-editable config file.
        from whisper_key.settings_io import EXPORTABLE_FILES
        for f in ("user_settings.yaml", "commands.yaml", "profiles.yaml",
                  "app_rules.yaml", "transforms.yaml"):
            self.assertIn(f, EXPORTABLE_FILES)


class ReviewFixTests(unittest.TestCase):
    # update_check must not crash on a "-dev" suffixed local version.
    def test_is_newer_handles_dev_suffix(self):
        from whisper_key.update_check import _is_newer
        self.assertTrue(_is_newer("0.12.0", "0.11.0-dev"))
        self.assertFalse(_is_newer("0.11.0", "0.11.0-dev"))   # same core, not newer
        self.assertFalse(_is_newer("1.2", "1.2.0"))           # padded equal
        self.assertTrue(_is_newer("v1.3.0", "1.2.9"))         # leading v tolerated

    # The Settings page coerces by the control's declared type, never by
    # guessing from the text: a prompt of "2024" must stay a string.
    def test_coerce_is_type_aware(self):
        coerce = ui_module(self, 'pages.settings').coerce
        self.assertEqual(coerce('whisper.initial_prompt', 'text', '2024'), '2024')
        self.assertEqual(coerce('postprocess.ollama.model', 'text', '3'), '3')
        self.assertEqual(coerce('whisper.beam_size', 'number', '5'), 5)
        self.assertAlmostEqual(coerce('postprocess.ollama.timeout', 'number', '0.75'), 0.75)
        self.assertIsNone(coerce('history.retention_days', 'numberblank', ' '))
        self.assertEqual(coerce('hotkey.recording_hotkey', 'mono', 'Ctrl + Win'), 'ctrl+win')
        with self.assertRaises(ValueError):
            coerce('whisper.beam_size', 'number', 'five')

    # autostart.toggle returns the achieved state (macOS path, temp plist).
    def test_autostart_toggle_returns_state(self):
        import sys
        if sys.platform != "darwin":
            self.skipTest("toggle round-trip exercised via macOS plist path only")
        import tempfile, unittest.mock as mock
        from pathlib import Path
        from whisper_key import autostart
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("whisper_key.autostart._mac_plist_path", return_value=Path(d) / "a.plist"), \
                 mock.patch("whisper_key.autostart._mac_launcher_dir", return_value=Path(d) / "support"), \
                 mock.patch("whisper_key.autostart._mac_build_launcher", return_value=None):
                self.assertTrue(autostart.toggle())
                self.assertFalse(autostart.toggle())


class StreamingDeliveryDecisionTests(unittest.TestCase):
    def _cfg(self, on=True):
        return {'deliver_to_cursor': on}

    def test_off_by_default(self):
        from whisper_key.streaming_delivery import decide_stream_delivery
        self.assertFalse(decide_stream_delivery({}, True, True, True, None))

    def test_all_conditions_met(self):
        from whisper_key.streaming_delivery import decide_stream_delivery
        self.assertTrue(decide_stream_delivery(self._cfg(), True, True, True, None))

    def test_requires_streaming_available(self):
        from whisper_key.streaming_delivery import decide_stream_delivery
        self.assertFalse(decide_stream_delivery(self._cfg(), False, True, True, None))

    def test_requires_auto_paste(self):
        from whisper_key.streaming_delivery import decide_stream_delivery
        self.assertFalse(decide_stream_delivery(self._cfg(), True, False, True, None))

    def test_requires_textable_foreground(self):
        from whisper_key.streaming_delivery import decide_stream_delivery
        self.assertFalse(decide_stream_delivery(self._cfg(), True, True, False, None))

    def test_respects_app_rule_suppress_and_copyonly(self):
        from whisper_key.streaming_delivery import decide_stream_delivery
        self.assertFalse(decide_stream_delivery(self._cfg(), True, True, True, {'suppress': True}))
        self.assertFalse(decide_stream_delivery(self._cfg(), True, True, True, {'auto_paste': False}))
        # a rule that doesn't touch delivery is fine
        self.assertTrue(decide_stream_delivery(self._cfg(), True, True, True, {'initial_prompt': 'x'}))


class StreamingDeliveryWorkerTests(unittest.TestCase):
    def test_segments_delivered_in_order_and_recorded(self):
        from whisper_key.streaming_delivery import StreamingDelivery
        delivered = []
        sd = StreamingDelivery(deliver_fn=delivered.append)
        sd.start()
        sd.submit_final("hello")
        sd.submit_final("world")
        full = sd.stop()
        self.assertEqual(delivered, ["hello ", "world "])
        self.assertEqual(full, "hello world")
        self.assertTrue(sd.submitted_any)

    def test_blank_segments_ignored(self):
        from whisper_key.streaming_delivery import StreamingDelivery
        delivered = []
        sd = StreamingDelivery(deliver_fn=delivered.append)
        sd.start()
        sd.submit_final("   ")
        sd.submit_final("")
        self.assertEqual(sd.stop(), "")
        self.assertEqual(delivered, [])
        self.assertFalse(sd.submitted_any)

    def test_stop_is_idempotent(self):
        from whisper_key.streaming_delivery import StreamingDelivery
        sd = StreamingDelivery(deliver_fn=lambda s: None)
        sd.start()
        sd.submit_final("x")
        self.assertEqual(sd.stop(), "x")
        self.assertEqual(sd.stop(), "x")  # second stop returns same, no error

    def test_deliver_fn_exception_does_not_crash_and_flags_failure(self):
        from whisper_key.streaming_delivery import StreamingDelivery
        def boom(_):
            raise RuntimeError("boom")
        sd = StreamingDelivery(deliver_fn=boom)
        sd.start()
        sd.submit_final("x")
        # stop() must still return cleanly even though delivery raised
        self.assertEqual(sd.stop(), "")
        self.assertTrue(sd.had_failure)

    def test_no_failure_flag_on_clean_delivery(self):
        from whisper_key.streaming_delivery import StreamingDelivery
        sd = StreamingDelivery(deliver_fn=lambda s: None)
        sd.start()
        sd.submit_final("ok")
        sd.stop()
        self.assertFalse(sd.had_failure)

    def test_submit_after_stop_is_ignored(self):
        # Closes the submit/stop race: a late segment after stop is dropped, not enqueued.
        from whisper_key.streaming_delivery import StreamingDelivery
        delivered = []
        sd = StreamingDelivery(deliver_fn=delivered.append)
        sd.start()
        sd.submit_final("a")
        sd.stop()
        sd.submit_final("late")
        self.assertEqual(delivered, ["a "])


class OpenVinoBackendTests(unittest.TestCase):
    # The Intel GPU backend (whisper.backend: openvino). Catalog/config logic is
    # testable everywhere; anything touching openvino_genai skips when absent.
    def test_optional_dep_declared_with_exact_pin(self):
        import tomllib
        with open(ROOT / "pyproject.toml", "rb") as f:
            data = tomllib.load(f)
        extras = data.get("project", {}).get("optional-dependencies", {})
        self.assertIn("openvino", extras)
        # The openvino/genai/tokenizers trio is ABI-locked; a range pin here
        # would eventually install a mismatched trio and fail at import time.
        self.assertTrue(any(d.startswith("openvino-genai==") for d in extras["openvino"]))

    def test_model_catalog_covers_standard_models_only(self):
        try:
            from whisper_key.whisper_engine_openvino import (_PRECISION_SUFFIX,
                                                             _SUPPORTED_MODELS)
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")
        for key in ("tiny", "base", "small", "medium", "large", "large-v3-turbo",
                    "tiny.en", "base.en", "small.en", "medium.en"):
            self.assertIn(key, _SUPPORTED_MODELS)
        # 'large' means large-v3, matching faster-whisper's convention
        self.assertEqual(_SUPPORTED_MODELS["large"], "whisper-large-v3")
        # distil models have no OpenVINO twin — must NOT be silently mapped
        self.assertNotIn("distil-small.en", _SUPPORTED_MODELS)
        self.assertEqual(_PRECISION_SUFFIX["int8"], "int8")
        self.assertEqual(_PRECISION_SUFFIX["float16"], "fp16")

    def test_device_map_tolerates_leftover_cuda(self):
        try:
            from whisper_key.whisper_engine_openvino import _DEVICE_MAP
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")
        self.assertEqual(_DEVICE_MAP["gpu"], "GPU")
        self.assertEqual(_DEVICE_MAP["cuda"], "GPU")  # backend switch, old device value
        self.assertEqual(_DEVICE_MAP["npu"], "NPU")
        self.assertEqual(_DEVICE_MAP["auto"], "AUTO")

    def test_unsupported_model_raises_with_supported_list(self):
        try:
            import openvino_genai  # noqa: F401
            from whisper_key.whisper_engine_openvino import WhisperEngineOpenVino
        except Exception:
            self.skipTest("openvino-genai not installed")
        # ValueError (config problem), NOT RuntimeError — main.py routes
        # RuntimeError into the GPU-failure recovery UX, which would misdiagnose
        # a catalog miss as a broken GPU and offer a pointless CPU retry.
        with self.assertRaises(ValueError) as ctx:
            WhisperEngineOpenVino(model_key="distil-small.en", device="cpu")
        self.assertIn("no pre-converted OpenVINO variant", str(ctx.exception))
        self.assertIn("medium", str(ctx.exception))  # names the alternatives

    def test_config_defaults_document_openvino_backend(self):
        text = (ROOT / "src" / "whisper_key" / "config.defaults.yaml").read_text(encoding="utf-8")
        self.assertIn("openvino", text)

    def test_intel_gpu_classification(self):
        if sys.platform != "win32":
            self.skipTest("Windows-only platform module")
        try:
            from whisper_key.platform.windows.gpu import _classify_gpu
        except ImportError as e:   # the lean CI env has no pywin32
            self.skipTest(f"Windows platform package not importable: {e}")
        self.assertEqual(_classify_gpu("intel", "Intel(R) Arc(TM) Pro 140T GPU (16GB)"), "intel")
        self.assertEqual(_classify_gpu("intel", "Intel(R) Iris(R) Xe Graphics"), "intel")
        # Old UHD iGPUs run OpenVINO too slowly to promote via onboarding
        self.assertIsNone(_classify_gpu("intel", "Intel(R) UHD Graphics 630"))
        # NVIDIA/AMD classification untouched
        self.assertEqual(_classify_gpu("nvidia", "NVIDIA GeForce RTX 4070"), "nvidia")
        self.assertEqual(_classify_gpu("amd", "AMD Radeon RX 6800"), "amd_rdna2+")

    def test_onboarding_intel_config_flip(self):
        # onboarding imports the platform package, which needs pywin32/pyobjc.
        reimport_under(self, fake_platform_modules())
        from whisper_key.onboarding import _enable_gpu_config

        class FakeCM:
            def __init__(self):
                self.settings = {}

            def update_user_setting(self, section, key, value):
                self.settings[(section, key)] = value

        cm = FakeCM()
        _enable_gpu_config('intel', cm)
        self.assertEqual(cm.settings[('whisper', 'backend')], 'openvino')
        self.assertEqual(cm.settings[('whisper', 'device')], 'gpu')
        self.assertEqual(cm.settings[('whisper', 'compute_type')], 'int8')
        cm2 = FakeCM()
        _enable_gpu_config('nvidia', cm2)
        self.assertEqual(cm2.settings[('whisper', 'device')], 'cuda')
        self.assertNotIn(('whisper', 'backend'), cm2.settings)  # backend untouched


class OpenVinoLongFormSplitTests(unittest.TestCase):
    # openvino-genai's internal >30s sliding window drops or loops the final
    # short window (reproduced on 2026.3.0), so the engine splits long audio at
    # quiet points itself and decodes each chunk on the single-window path.
    def _audio_with_pauses(self, seconds):
        import numpy as np
        rng_free = np.tile(
            np.sin(np.linspace(0, 300.0, 16000)).astype("float32") * 0.3, seconds)
        # Carve a distinct quiet pause every ~9s so the splitter has real minima
        for pause_at in range(9, seconds, 9):
            start = pause_at * 16000
            rng_free[start:start + 8000] = 0.001
        return rng_free

    def test_short_audio_untouched(self):
        try:
            import numpy as np
            from whisper_key.whisper_engine_openvino import _split_at_quiet_points
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")
        audio = np.ones(30 * 16000, dtype="float32")
        chunks = _split_at_quiet_points(audio)
        self.assertEqual(len(chunks), 1)
        self.assertIs(chunks[0], audio)  # no copy for the common case

    def test_long_audio_splits_at_quiet_points_without_loss(self):
        try:
            from whisper_key.whisper_engine_openvino import _split_at_quiet_points
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")
        for seconds in (31, 35, 61, 95):
            audio = self._audio_with_pauses(seconds)
            chunks = _split_at_quiet_points(audio)
            self.assertTrue(all(len(c) <= 30 * 16000 for c in chunks),
                            f"{seconds}s produced an over-long chunk")
            self.assertTrue(all(len(c) >= int(0.3 * 16000) for c in chunks),
                            f"{seconds}s produced a sub-word sliver")
            # No samples may be lost between chunks (except a dropped sliver)
            total = sum(len(c) for c in chunks)
            self.assertGreaterEqual(total, len(audio) - int(0.3 * 16000))

    def test_cut_lands_in_a_pause(self):
        try:
            import numpy as np
            from whisper_key.whisper_engine_openvino import _split_at_quiet_points
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")
        audio = self._audio_with_pauses(35)
        chunks = _split_at_quiet_points(audio)
        self.assertEqual(len(chunks), 2)
        # The cut must land inside the quiet region at ~27s, not blindly at 30s
        cut_sample = len(chunks[0])
        cut_second = cut_sample / 16000.0
        self.assertLess(abs(cut_second - 27.25), 1.0,
                        f"cut at {cut_second:.1f}s missed the engineered pause")


class OpenVinoModelTransferTests(unittest.TestCase):
    # Offline export/import must handle OpenVINO IR bundles like CT2 ones.
    def _stub_openvino_model(self, root, name="whisper-local-model-medium"):
        from pathlib import Path
        folder = Path(root) / name
        folder.mkdir(parents=True)
        for f in ("openvino_encoder_model.xml", "openvino_encoder_model.bin",
                  "openvino_decoder_model.xml", "openvino_decoder_model.bin",
                  "config.json"):
            (folder / f).write_bytes(b"stub")
        return folder

    def test_detect_model_format(self):
        import tempfile
        from pathlib import Path
        from whisper_key.model_transfer import _detect_model_format
        with tempfile.TemporaryDirectory() as d:
            ov = self._stub_openvino_model(d)
            self.assertEqual(_detect_model_format(ov), "openvino")
            ct2 = Path(d) / "ct2"
            ct2.mkdir()
            (ct2 / "model.bin").write_bytes(b"w")
            (ct2 / "config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(_detect_model_format(ct2), "ct2")
            empty = Path(d) / "empty"
            empty.mkdir()
            self.assertIsNone(_detect_model_format(empty))

    def test_import_accepts_openvino_bundle(self):
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from ruamel.yaml import YAML
        from whisper_key import model_transfer
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as appdata:
            bundle = self._stub_openvino_model(src)
            with mock.patch.object(model_transfer, 'get_user_app_data_path', return_value=appdata):
                rc = model_transfer.import_model(str(bundle))
            self.assertEqual(rc, 0)
            data = YAML().load((Path(appdata) / "user_settings.yaml").read_text(encoding="utf-8"))
            self.assertEqual(data["whisper"]["model"], "local-medium")
            source = Path(data["whisper"]["models"]["local-medium"]["source"])
            self.assertTrue((source / "openvino_encoder_model.xml").exists())

    def test_openvino_cache_folder_derivation(self):
        from whisper_key import model_transfer
        try:
            folder = model_transfer._openvino_cache_folder(
                "medium", {"compute_type": "int8"})
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")
        self.assertEqual(folder, "models--OpenVINO--whisper-medium-int8-ov")
        self.assertEqual(
            model_transfer._openvino_cache_folder("base", {"compute_type": "float16"}),
            "models--OpenVINO--whisper-base-fp16-ov")
        # distil models have no OpenVINO variant → export must refuse, not guess
        self.assertIsNone(
            model_transfer._openvino_cache_folder("distil-small.en", {}))

    def test_imported_openvino_model_is_seen_as_cached_by_registry(self):
        # An imported OpenVINO folder has no model.bin; it must still count as
        # present, or --doctor reports a model that is on disk as a download.
        import tempfile
        try:
            from whisper_key.model_registry import ModelRegistry
        except Exception:
            self.skipTest("model_registry not importable (faster_whisper absent)")
        with tempfile.TemporaryDirectory() as d:
            bundle = self._stub_openvino_model(d)
            reg = ModelRegistry(whisper_models_config={
                'local-medium': {'source': str(bundle), 'label': 'x', 'group': 'custom'}})
            self.assertTrue(reg.is_model_cached('local-medium'))

    def test_cache_check_can_ask_about_the_openvino_download(self):
        # "medium" is two different downloads: the registry's faster-whisper
        # folder and the openvino backend's own. Having one says nothing about
        # the other, so the caller names the folder it means.
        import os
        import tempfile
        import unittest.mock as mock
        try:
            from whisper_key.model_registry import ModelRegistry
            from whisper_key.whisper_engine_openvino import hf_cache_folder
        except Exception:
            self.skipTest("model_registry not importable (faster_whisper absent)")
        with tempfile.TemporaryDirectory() as hub:
            reg = ModelRegistry(whisper_models_config={})
            os.makedirs(os.path.join(hub, reg.get_cache_folder("medium")))
            openvino_folder = hf_cache_folder("medium", "int8")
            self.assertEqual(openvino_folder, "models--OpenVINO--whisper-medium-int8-ov")
            with mock.patch.object(reg, "get_hf_cache_path", return_value=hub):
                self.assertTrue(reg.is_model_cached("medium"))
                self.assertFalse(reg.is_model_cached("medium", cache_folder=openvino_folder))
                os.makedirs(os.path.join(hub, openvino_folder))
                self.assertTrue(reg.is_model_cached("medium", cache_folder=openvino_folder))


class EngineFactoryTests(unittest.TestCase):
    # Every command that loads a model (the app, --selftest, --serve,
    # --transcribe-system) builds its engine through engine_factory, so a
    # backend is wired up in one place. Before this, each command had its own
    # "whisper_cpp, else faster-whisper" branch and handed the openvino
    # backend's `device: gpu` to faster-whisper, which rejects it.

    CONFIG = {
        "model": "medium", "device": "gpu", "compute_type": "int8",
        "language": "auto", "beam_size": 5, "languages": ["de", "en"],
    }

    # Stand-ins for the three engine modules, so routing is tested without
    # faster-whisper, pywhispercpp or openvino-genai being installed.
    def _create_with_fake_backends(self, config):
        import types
        import unittest.mock as mock
        built = {}

        def fake_module(module_name, class_name):
            module = types.ModuleType(module_name)

            def construct(**kwargs):
                built["class"] = class_name
                built["kwargs"] = kwargs
                return class_name

            setattr(module, class_name, construct)
            return module

        fakes = {
            "whisper_key.whisper_engine": fake_module("whisper_key.whisper_engine", "WhisperEngine"),
            "whisper_key.whisper_engine_cpp": fake_module("whisper_key.whisper_engine_cpp", "WhisperEngineCpp"),
            "whisper_key.whisper_engine_openvino": fake_module(
                "whisper_key.whisper_engine_openvino", "WhisperEngineOpenVino"),
        }
        with mock.patch.dict(sys.modules, fakes):
            from whisper_key.engine_factory import create_whisper_engine
            create_whisper_engine(config, vad_manager="vad", model_registry="registry")
        return built

    def test_each_backend_gets_its_own_engine(self):
        for backend, expected in (("openvino", "WhisperEngineOpenVino"),
                                  ("whisper_cpp", "WhisperEngineCpp"),
                                  ("faster_whisper", "WhisperEngine")):
            built = self._create_with_fake_backends({**self.CONFIG, "backend": backend})
            self.assertEqual(built["class"], expected)
            self.assertEqual(built["kwargs"]["device"], "gpu")
            self.assertEqual(built["kwargs"]["model_registry"], "registry")

    def test_missing_backend_key_means_faster_whisper(self):
        built = self._create_with_fake_backends(self.CONFIG)
        self.assertEqual(built["class"], "WhisperEngine")

    def test_language_list_only_reaches_backends_that_support_it(self):
        built = self._create_with_fake_backends({**self.CONFIG, "backend": "faster_whisper"})
        self.assertEqual(built["kwargs"]["languages"], ["de", "en"])
        built = self._create_with_fake_backends({**self.CONFIG, "backend": "whisper_cpp"})
        self.assertEqual(built["kwargs"]["languages"], ["de", "en"])
        # WhisperEngineOpenVino takes no `languages` argument: passing one
        # would be a TypeError at startup for every openvino user. The list is
        # dropped with a warning, so the user can see why it has no effect.
        with self.assertLogs("whisper_key.engine_factory", level="WARNING") as logs:
            built = self._create_with_fake_backends({**self.CONFIG, "backend": "openvino"})
        self.assertNotIn("languages", built["kwargs"])
        self.assertIn("whisper.languages is not supported", logs.output[0])
        # No list configured: nothing to warn about.
        with self.assertNoLogs("whisper_key.engine_factory", level="WARNING"):
            self._create_with_fake_backends({**self.CONFIG, "backend": "openvino", "languages": []})

    def test_gpu_recovery_is_offered_per_backend(self):
        from whisper_key.engine_factory import gpu_failure_is_recoverable
        self.assertTrue(gpu_failure_is_recoverable("faster_whisper", "cuda"))
        self.assertFalse(gpu_failure_is_recoverable("faster_whisper", "cpu"))
        self.assertTrue(gpu_failure_is_recoverable("openvino", "gpu"))
        self.assertTrue(gpu_failure_is_recoverable("openvino", "auto"))
        self.assertTrue(gpu_failure_is_recoverable("openvino", "cuda"))
        self.assertFalse(gpu_failure_is_recoverable("openvino", "cpu"))
        self.assertFalse(gpu_failure_is_recoverable("whisper_cpp", "cuda"))

    def test_no_command_builds_an_engine_by_hand(self):
        import re
        package = ROOT / "src" / "whisper_key"
        allowed = {"engine_factory.py", "whisper_engine.py",
                   "whisper_engine_cpp.py", "whisper_engine_openvino.py"}
        constructs_engine = re.compile(r"\bWhisperEngine(Cpp|OpenVino)?\(")
        offenders = [path.name for path in sorted(package.glob("*.py"))
                     if path.name not in allowed
                     and constructs_engine.search(path.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [], "build engines with engine_factory.create_whisper_engine")


class EngineContractTests(unittest.TestCase):
    # All backends share one implicit contract: state_manager mutates language /
    # task / initial_prompt on the LIVE engine before recordings (profiles,
    # per-app rules, selection seeding, language voice commands), so every
    # engine must read those attributes at transcribe time — never bake them in
    # at load time. Each test drives an engine with a fake underlying model and
    # asserts a post-construction mutation reaches the actual decode call.
    # A new backend gets a test here or it WILL silently drop those features.

    def _mutate(self, engine):
        engine.language = "de"
        engine.task = "translate"
        engine.initial_prompt = "Grüezi"

    # The engines print unicode progress marks (✓/⚠) meant for the app's UTF-8
    # console; captured here so a cp1252 test pipe can't turn them into
    # UnicodeEncodeError — and so the suite output stays clean.
    def _transcribe(self, engine, audio):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            return engine.transcribe_audio(audio)

    def test_faster_whisper_reads_attributes_at_transcribe_time(self):
        import logging
        try:
            import numpy as np
            from whisper_key.whisper_engine import WhisperEngine
        except Exception:
            self.skipTest("faster-whisper not importable")

        captured = {}

        class FakeModel:
            def transcribe(self, audio, **kwargs):
                captured.update(kwargs)
                seg = type("Seg", (), {"text": "hallo"})()
                info = type("Info", (), {"language": "de", "language_probability": 1.0})()
                return [seg], info

        engine = WhisperEngine.__new__(WhisperEngine)
        engine.model = FakeModel()
        engine.model_key = "base"
        engine.vad_manager = None
        engine.logger = logging.getLogger("test")
        engine.log_transcriptions = False
        engine.beam_size = 1
        engine.hotwords = None
        self._mutate(engine)

        self.assertIsNone(self._transcribe(engine, None))
        self.assertEqual(self._transcribe(engine, np.ones(16000, dtype="float32")), "hallo")
        self.assertEqual(captured["language"], "de")
        self.assertEqual(captured["task"], "translate")
        self.assertEqual(captured["initial_prompt"], "Grüezi")
        self.assertFalse(engine.change_model("base"))  # same key: falsy no-op

    def test_whisper_cpp_reads_attributes_at_transcribe_time(self):
        import logging
        try:
            import numpy as np
            from whisper_key.whisper_engine_cpp import WhisperEngineCpp
        except Exception:
            self.skipTest("whisper_engine_cpp not importable (numpy absent)")

        captured = {}

        class FakeModel:
            def transcribe(self, audio, **kwargs):
                captured.update(kwargs)
                return ["hallo"]

        engine = WhisperEngineCpp.__new__(WhisperEngineCpp)
        engine.model = FakeModel()
        engine.model_key = "base"
        engine.vad_manager = None
        engine.logger = logging.getLogger("test")
        engine.log_transcriptions = False
        self._mutate(engine)

        self.assertIsNone(self._transcribe(engine, None))
        self.assertEqual(self._transcribe(engine, np.ones(16000, dtype="float32")), "hallo")
        self.assertEqual(captured["language"], "de")
        self.assertTrue(captured["translate"])
        self.assertEqual(captured["initial_prompt"], "Grüezi")
        self.assertFalse(engine.change_model("base"))  # same key: falsy no-op

    def test_openvino_rebuilds_generation_config_each_call(self):
        import logging
        try:
            import numpy as np
            from whisper_key.whisper_engine_openvino import WhisperEngineOpenVino
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")

        captured = {}

        class FakePipeline:
            def get_generation_config(self):
                return type("Cfg", (), {})()  # fresh, attribute-less config

            def generate(self, audio, config):
                captured["config"] = config
                return type("R", (), {"texts": ["hallo"]})()

        engine = WhisperEngineOpenVino.__new__(WhisperEngineOpenVino)
        engine.pipeline = FakePipeline()
        engine.model_key = "base"
        engine.vad_manager = None
        engine.logger = logging.getLogger("test")
        engine.log_transcriptions = False
        engine.hotwords = None
        self._mutate(engine)

        self.assertIsNone(self._transcribe(engine, None))
        self.assertEqual(self._transcribe(engine, np.ones(16000, dtype="float32")), "hallo")
        cfg = captured["config"]
        self.assertEqual(cfg.language, "<|de|>")
        self.assertEqual(cfg.task, "translate")
        self.assertEqual(cfg.initial_prompt, "Grüezi")
        self.assertFalse(engine.change_model("base"))  # same key: falsy no-op

        # A second call must track a mid-session change — the config is rebuilt
        # per call, not frozen at load (the bug that motivated this suite).
        engine.language = "en"
        engine.task = "transcribe"
        self._transcribe(engine, np.ones(16000, dtype="float32"))
        cfg2 = captured["config"]
        self.assertEqual(cfg2.language, "<|en|>")
        self.assertEqual(cfg2.task, "transcribe")

    def test_openvino_delivers_partial_text_on_timeout(self):
        import logging
        try:
            import numpy as np
            from whisper_key.whisper_engine_openvino import WhisperEngineOpenVino
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")

        class FakePipeline:
            def get_generation_config(self):
                return type("Cfg", (), {})()

        engine = WhisperEngineOpenVino.__new__(WhisperEngineOpenVino)
        engine.pipeline = FakePipeline()
        engine.vad_manager = None
        engine.logger = logging.getLogger("test")
        engine.log_transcriptions = False
        engine.hotwords = None
        engine.language = None
        engine.task = "transcribe"
        engine.initial_prompt = None

        # First chunk decodes, second hits the watchdog timeout (returns None).
        # The user must still get the first chunk's text, not nothing.
        calls = {"n": 0}

        def fake_watchdog(chunk):
            calls["n"] += 1
            if calls["n"] == 1:
                return type("R", (), {"texts": ["first part"]})()
            return None

        engine._generate_with_watchdog = fake_watchdog
        audio = np.ones(35 * 16000, dtype="float32")  # splits into two chunks
        self.assertEqual(self._transcribe(engine, audio), "first part")
        self.assertEqual(calls["n"], 2)
        self.assertIsNone(engine.last_error)  # partial text was delivered: not a failure

    # A fake-pipeline engine for the failure-reporting tests below.
    def _openvino_engine(self, pipeline):
        import logging
        from whisper_key.whisper_engine_openvino import WhisperEngineOpenVino
        engine = WhisperEngineOpenVino.__new__(WhisperEngineOpenVino)
        engine.pipeline = pipeline
        engine.vad_manager = None
        engine.logger = logging.getLogger("test")
        engine.log_transcriptions = False
        engine.hotwords = None
        engine.language = None
        engine.task = "transcribe"
        engine.initial_prompt = None
        return engine

    def test_openvino_reports_a_failure_as_an_error_not_as_silence(self):
        # state_manager reads engine.last_error to tell "the engine failed"
        # from "nobody spoke". Without it a GPU fault shows as "no speech".
        import logging
        try:
            import numpy as np
            from whisper_key.whisper_engine_openvino import WhisperEngineOpenVino  # noqa: F401
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")

        class FakePipeline:
            fail = True

            def get_generation_config(self):
                return type("Cfg", (), {})()

            def generate(self, audio, config):
                if self.fail:
                    raise RuntimeError("GPU device lost")
                return type("R", (), {"texts": ["hallo"]})()

        pipeline = FakePipeline()
        engine = self._openvino_engine(pipeline)
        audio = np.ones(16000, dtype="float32")

        logging.disable(logging.CRITICAL)  # the expected error would clutter the run
        try:
            self.assertIsNone(self._transcribe(engine, audio))
        finally:
            logging.disable(logging.NOTSET)
        self.assertEqual(engine.last_error, "GPU device lost")

        # The next good recording must clear it, or one fault would turn every
        # later silent recording into a reported failure.
        pipeline.fail = False
        self.assertEqual(self._transcribe(engine, audio), "hallo")
        self.assertIsNone(engine.last_error)

    def test_openvino_reports_a_timeout_with_nothing_decoded_as_an_error(self):
        try:
            import numpy as np
            from whisper_key.whisper_engine_openvino import WhisperEngineOpenVino  # noqa: F401
        except Exception:
            self.skipTest("whisper_engine_openvino not importable (numpy absent)")

        class FakePipeline:
            def get_generation_config(self):
                return type("Cfg", (), {})()

        engine = self._openvino_engine(FakePipeline())
        engine._generate_with_watchdog = lambda chunk: None  # the watchdog's timeout result
        self.assertIsNone(self._transcribe(engine, np.ones(16000, dtype="float32")))
        self.assertIn("timed out", engine.last_error)


if __name__ == "__main__":
    unittest.main()


class MergedFeatureTests(unittest.TestCase):
    """Features merged in 0.18.0, pinned here so a
    future refactor can't quietly drop them."""

    # --- AMD GPU classification ---
    def test_amd_gpu_classification(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'wk_gpu', str(ROOT / 'src' / 'whisper_key' / 'platform' / 'windows' / 'gpu.py'))
        gpu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gpu)
        cases = [
            # RX 580 is Polaris, NOT RDNA. The old one-digit match classified it
            # as RDNA1 and offered a runtime that cannot drive it.
            ('AMD Radeon RX 580', None),
            ('AMD Radeon RX 5700 XT', 'amd_rdna1'),
            ('RX5700', 'amd_rdna1'),          # vendor strings omit the space
            ('AMD Radeon RX 7900 XTX', 'amd_rdna2+'),
            ('AMD Radeon RX 9070 XT', 'amd_rdna2+'),
            # Strix Halo / Ryzen AI MAX report no "RX" at all.
            ('AMD Radeon 8060S Graphics', 'amd_rdna2+'),
            ('AMD Radeon 8040S', 'amd_rdna2+'),
            ('AMD Radeon 780M', None),
        ]
        for name, expected in cases:
            self.assertEqual(gpu._classify_gpu('amd', name), expected, f"for {name!r}")
        self.assertEqual(gpu._classify_gpu('nvidia', 'GeForce RTX 4090'), 'nvidia')

    # --- Vocabulary corrections ---
    def test_corrections_map_many_variants_to_one_term(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'corrections': {'CAPEX': ['cap x', 'copics'], 'MySQL': ['my sequel']}}
        self.assertEqual(postprocess('the cap x budget', cfg), 'the CAPEX budget')
        self.assertEqual(postprocess('we use copics here', cfg), 'we use CAPEX here')
        self.assertEqual(postprocess('I love my sequel', cfg), 'I love MySQL')

    def test_corrections_prefer_longest_variant(self):
        # "cap" must not shadow "cap x" and leave a dangling "x".
        from whisper_key.text_postprocess import postprocess
        cfg = {'corrections': {'CAP': ['cap'], 'CAPEX': ['cap x']}}
        self.assertEqual(postprocess('the cap x budget', cfg), 'the CAPEX budget')

    def test_corrections_are_whole_word_and_case_insensitive(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'corrections': {'MySQL': ['my sequel']}}
        self.assertEqual(postprocess('MY SEQUEL rocks', cfg), 'MySQL rocks')
        cfg2 = {'corrections': {'DOG': ['cat']}}
        self.assertEqual(postprocess('category cat', cfg2), 'category DOG')

    def test_corrections_tolerate_malformed_config(self):
        from whisper_key.text_postprocess import postprocess
        for bad in ({'corrections': 'nope'}, {'corrections': {'A': None}},
                    {'corrections': {'A': 123}}, {'corrections': []},
                    {'corrections': {'A': {'not': 'a list'}}}):
            self.assertEqual(postprocess('some text', bad), 'some text', f"for {bad}")

    def test_corrections_and_replacements_coexist(self):
        # Our per-entry `replacements` must still work alongside the new map.
        from whisper_key.text_postprocess import postprocess
        cfg = {'corrections': {'CAPEX': ['cap x']},
               'replacements': [{'from': 'budget', 'to': 'spend'}]}
        self.assertEqual(postprocess('the cap x budget', cfg), 'the CAPEX spend')

    # --- Terminal tab title ---
    def test_terminal_title_parses_static_and_animated_states(self):
        from whisper_key.terminal_title import TerminalTitle
        t = TerminalTitle({'idle': '', 'recording': [['R', 0.1], ['  ', 0.2]],
                           'processing': '...'})
        self.assertEqual(t._frames['idle'], [('Whisper Local', 60.0)])
        self.assertEqual(t._frames['recording'],
                         [('R Whisper Local', 0.1), ('   Whisper Local', 0.2)])
        self.assertEqual(t._frames['processing'], [('... Whisper Local', 60.0)])

    def test_terminal_title_falls_back_on_bad_frames(self):
        from whisper_key.terminal_title import TerminalTitle
        t = TerminalTitle({'recording': [['R', 'not-a-number']], 'idle': {'bad': 1}})
        # Bad frames fall back to the shipped defaults rather than raising.
        self.assertTrue(t._frames['recording'])
        self.assertEqual(t._frames['idle'], [('Whisper Local', 60.0)])

    def test_terminal_title_lifecycle_is_safe_without_a_tty(self):
        from whisper_key.terminal_title import TerminalTitle
        t = TerminalTitle({})
        t.update_state('recording')
        t.start()
        t.stop()  # must not raise even when disabled

    # --- Startup ready sound ---
    def test_ready_sound_wired_and_asset_present(self):
        import inspect
        # The asset must ship regardless of whether the audio backend is
        # installed, so assert that before the import that may be skipped.
        asset = ROOT / 'src' / 'whisper_key' / 'assets' / 'sounds' / 'app_ready.wav'
        self.assertTrue(asset.is_file(), 'app_ready.wav must ship with the package')
        # audio_feedback pulls playsound3, which the lean CI env lacks.
        try:
            from whisper_key.audio_feedback import AudioFeedback
        except Exception:
            self.skipTest('audio_feedback not importable (playsound3 absent)')
        params = inspect.signature(AudioFeedback.__init__).parameters
        self.assertIn('ready_enabled', params)
        self.assertIn('ready_sound', params)
        self.assertTrue(hasattr(AudioFeedback, 'play_ready_sound'))

    # --- config defaults for all of the above ---
    def test_new_config_sections_present_and_inert(self):
        from ruamel.yaml import YAML
        with open(ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml', encoding='utf-8') as f:
            cfg = YAML().load(f)
        self.assertEqual(cfg['postprocess']['corrections'], {})
        self.assertTrue(cfg['audio_feedback']['ready_enabled'])
        self.assertEqual(cfg['audio_feedback']['ready_sound'],
                         'assets/sounds/app_ready.wav')
        self.assertIn('terminal_title', cfg)
        for state in ('idle', 'recording', 'processing'):
            self.assertIn(state, cfg['terminal_title'])
        # Shipping defaults must not alter ordinary text.
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('hello world', dict(cfg['postprocess'])), 'hello world')


class ReportedIssueTests(unittest.TestCase):
    """Bugs reported by users, pinned so they cannot come back."""

    # --- #6: pause hotkey permanently disabled every hotkey (Windows) ---
    def test_windows_register_replaces_bindings(self):
        # global-hotkeys keeps registrations across stop_checking_hotkeys(), so a
        # second register() raised "already registered". That exception aborted
        # the pause path before start() ran, leaving every hotkey dead — pause
        # included, so there was no way back short of restarting the app.
        if sys.platform != 'win32':
            self.skipTest('global-hotkeys is Windows-only')
        try:
            from whisper_key.platform.windows import hotkeys
        except Exception:
            self.skipTest('global_hotkeys not installed')
        full = [['ctrl+shift+f13', lambda: None, None],
                ['ctrl+alt+f14', lambda: None, None]]
        pause_only = [['ctrl+alt+f14', lambda: None, None]]
        try:
            # The exact sequence the pause hotkey performs, twice over.
            for _ in range(2):
                hotkeys.register(full)
                hotkeys.start()
                hotkeys.stop()
                hotkeys.register(pause_only)   # raised before the fix
                hotkeys.start()
                hotkeys.stop()
        finally:
            try:
                hotkeys.stop()
            except Exception:
                pass

    def test_windows_register_clears_first(self):
        # The mechanism behind the fix: register() must have replace semantics,
        # matching the macOS mirror, per docs/platform-abstraction.md.
        source = (ROOT / 'src' / 'whisper_key' / 'platform' / 'windows' / 'hotkeys.py').read_text(encoding='utf-8')
        self.assertIn('clear_hotkeys()', source,
                      'register() must clear before registering (issue #6)')

    # --- #3: tray Restart broke on pip installs (Windows) ---
    def test_relaunch_command_never_uses_argv(self):
        # argv[0] for a pip console script is the launcher path, and pip ships
        # only a compiled .exe stub there — handing it to python.exe fails with
        # "can't open file". The command must invoke the module instead.
        from whisper_key.utils import build_relaunch_command
        import os
        saved = os.environ.pop('PYAPP', None)
        try:
            cmd = build_relaunch_command()
        finally:
            if saved is not None:
                os.environ['PYAPP'] = saved
        self.assertIn('-m', cmd)
        self.assertIn('whisper_key.main', cmd)
        for part in cmd:
            self.assertFalse(
                part.endswith('Scripts\\whisper-local') or part.endswith('Scripts/whisper-local'),
                f'relaunch command must not reference the console script: {cmd}')

    def test_relaunch_command_prefers_pyapp_executable(self):
        # The standalone build must relaunch the .exe, not pyapp's private
        # interpreter (the issue #2 failure mode, shared by this code path).
        import os
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import utils
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / 'whisper-local.exe'
            fake.write_text('stub', encoding='utf-8')
            with mock.patch.dict(os.environ, {'PYAPP': str(fake)}):
                with mock.patch.object(utils.sys, 'executable', str(Path(d) / 'python.exe')):
                    self.assertEqual(utils.build_relaunch_command(), [str(fake)])

    def test_windowless_variant_used_only_for_autostart(self):
        # Autostart wants pythonw (no console at login); the tray restart wants
        # the console-visible interpreter so a terminal user keeps their console.
        import os
        if sys.platform != 'win32':
            self.skipTest('pythonw selection is Windows-only')
        from whisper_key.utils import build_relaunch_command
        saved = os.environ.pop('PYAPP', None)
        try:
            windowed = build_relaunch_command(windowless=False)
            hidden = build_relaunch_command(windowless=True)
        finally:
            if saved is not None:
                os.environ['PYAPP'] = saved
        self.assertTrue(windowed[0].lower().endswith('python.exe'))
        self.assertTrue(hidden[0].lower().endswith('pythonw.exe'))

    def test_autostart_delegates_to_shared_builder(self):
        # The two call sites disagreed once (autostart fixed for #2, tray left
        # broken for #3). They must share one implementation now.
        try:
            from whisper_key import autostart
        except Exception:
            self.skipTest('autostart not importable on this platform')
        from whisper_key.utils import build_relaunch_command
        self.assertEqual(autostart._launch_command(), build_relaunch_command(windowless=True))

    # --- #4: macOS hotkeys must be able to suppress the underlying key ---
    def test_macos_hotkeys_use_event_tap_with_fallback(self):
        source = (ROOT / 'src' / 'whisper_key' / 'platform' / 'macos' / 'hotkeys.py').read_text(encoding='utf-8')
        self.assertIn('CGEventTapCreate', source, 'event tap needed to consume keystrokes')
        # The NSEvent monitor must survive as the no-permission fallback.
        self.assertIn('addGlobalMonitorForEventsMatchingMask_handler_', source)
        # A disabled tap must be re-enabled or hotkeys silently die after a timeout.
        self.assertIn('kCGEventTapDisabledByTimeout', source)


class ReportedIssueHandlerTests(unittest.TestCase):
    """Drive the real handlers, not just the primitives underneath them."""

    # --- #6: the actual pause handler must survive a full round trip ---
    def _listener(self):
        import unittest.mock as mock
        try:
            from whisper_key.hotkey_listener import HotkeyListener
        except Exception:
            self.skipTest('hotkey_listener not importable on this platform')
        # Build without __init__ so no real hotkeys are registered by construction.
        listener = HotkeyListener.__new__(HotkeyListener)
        listener.logger = __import__('logging').getLogger('test')
        listener.is_paused = False
        listener.pause_hotkey = 'ctrl+alt+f14'
        listener.hotkey_bindings = [
            ['ctrl+shift+f13', lambda: None, None],
            ['ctrl+alt+f14', lambda: None, None],
        ]
        listener.state_manager = mock.Mock()
        return listener

    def test_pause_never_touches_registrations(self):
        # Issue #7. Re-registering from inside a hotkey callback is unsafe with
        # global-hotkeys 0.1.7: the checker iterates a LIVE view of its bindings
        # dict and calls back from inside that loop, so clearing mid-iteration
        # raises RuntimeError and kills the thread; and its stop() never joins,
        # so restarting while the chord is still held re-fires pause instantly.
        # Pause must therefore only flip a flag.
        import io
        import contextlib
        import unittest.mock as mock
        listener = self._listener()
        try:
            from whisper_key.platform import hotkeys as hk
        except Exception:
            self.skipTest('platform hotkeys not importable')

        with mock.patch.object(hk, 'register') as reg, \
             mock.patch.object(hk, 'start') as start, \
             mock.patch.object(hk, 'stop') as stop:
            with contextlib.redirect_stdout(io.StringIO()):
                listener._pause_hotkey_pressed()   # pause
                listener._pause_hotkey_pressed()   # resume
        reg.assert_not_called()
        start.assert_not_called()
        stop.assert_not_called()
        self.assertFalse(listener.is_paused, 'second press must resume')

    def test_pause_gates_other_callbacks_but_not_itself(self):
        # The flag is only useful if it actually suppresses the other hotkeys —
        # and if pause itself stays live, otherwise you could never un-pause.
        import io
        import contextlib
        listener = self._listener()
        fired = []
        gated = listener._gated(lambda: fired.append('record'), is_pause=False)
        pause_cb = listener._gated(lambda: fired.append('pause'), is_pause=True)

        gated(); pause_cb()
        self.assertEqual(fired, ['record', 'pause'], 'both fire while running')

        fired.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            listener._pause_hotkey_pressed()          # now paused
        gated(); pause_cb()
        self.assertEqual(fired, ['pause'],
                         'while paused only the pause key may fire (issue #7)')

        fired.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            listener._pause_hotkey_pressed()          # resumed
        gated()
        self.assertEqual(fired, ['record'], 'resume must re-enable the others')

    def test_gate_passes_through_none_release_callbacks(self):
        # Bindings without a release callback must stay None, not become a
        # wrapper that the backend would try to call.
        listener = self._listener()
        self.assertIsNone(listener._gated(None, is_pause=False))
        self.assertIsNone(listener._gated(None, is_pause=True))

    def test_pause_state_is_reported_to_state_manager(self):
        import io
        import contextlib
        listener = self._listener()
        with contextlib.redirect_stdout(io.StringIO()):
            listener._pause_hotkey_pressed()
            listener._pause_hotkey_pressed()
        calls = [c.args[0] for c in listener.state_manager.set_paused.call_args_list]
        self.assertEqual(calls, [True, False])

    # --- #3: the actual tray handler must spawn a runnable command ---
    def test_tray_restart_spawns_a_runnable_command(self):
        import unittest.mock as mock
        try:
            from whisper_key.system_tray import SystemTray
        except Exception:
            self.skipTest('system_tray not importable on this platform')
        tray = SystemTray.__new__(SystemTray)
        tray.logger = __import__('logging').getLogger('test')
        tray.notify = lambda *a, **k: None

        spawned = {}
        with mock.patch('subprocess.Popen', side_effect=lambda cmd, *a, **k: spawned.update(cmd=cmd)), \
             mock.patch('os.kill') as killed:
            tray._restart_application_from_tray()
        cmd = spawned.get('cmd')
        self.assertTrue(cmd, 'restart must spawn something')
        self.assertTrue(killed.called, 'the old instance must exit after a successful spawn')
        # It must be runnable: either the app executable, or python -m.
        if len(cmd) > 1:
            self.assertIn('-m', cmd)
            self.assertIn('whisper_key.main', cmd)

    def test_tray_restart_does_not_exit_when_spawn_fails(self):
        # A failed relaunch must never leave the user with no app at all.
        import unittest.mock as mock
        try:
            from whisper_key.system_tray import SystemTray
        except Exception:
            self.skipTest('system_tray not importable on this platform')
        tray = SystemTray.__new__(SystemTray)
        tray.logger = __import__('logging').getLogger('test')
        notes = []
        tray.notify = lambda msg, *a, **k: notes.append(msg)
        with mock.patch('subprocess.Popen', side_effect=OSError('boom')), \
             mock.patch('os.kill') as killed:
            tray._restart_application_from_tray()
        self.assertFalse(killed.called, 'must NOT kill the running app if relaunch failed')
        self.assertTrue(notes, 'user must be told the restart failed')


class MacOSHotkeyTests(unittest.TestCase):
    """Real coverage for the #4 event-tap patch. Skips off macOS / without
    pyobjc, but CI installs pyobjc on the macOS runner so this actually runs."""

    def _module(self):
        if sys.platform != 'darwin':
            self.skipTest('macOS-only')
        try:
            from whisper_key.platform.macos import hotkeys
        except Exception as e:
            self.skipTest(f'pyobjc not available: {e}')
        return hotkeys

    def test_module_imports_and_quartz_symbols_resolve(self):
        # The main risk in code I could not run: a mistyped Quartz symbol would
        # only surface at import time on a real Mac.
        hotkeys = self._module()
        for name in ('CGEventTapCreate', 'CGEventTapEnable', 'CGEventMaskBit',
                     'CGEventGetIntegerValueField', 'CFMachPortCreateRunLoopSource',
                     'CFRunLoopAddSource', 'CFRunLoopGetCurrent', 'CFRunLoopStop',
                     'kCGEventKeyDown', 'kCGEventKeyUp', 'kCGEventFlagsChanged',
                     'kCGEventTapDisabledByTimeout', 'kCGSessionEventTap',
                     'kCGKeyboardEventKeycode'):
            self.assertTrue(hasattr(hotkeys, name), f'Quartz symbol missing: {name}')

    def test_register_and_stop_are_safe_without_permission(self):
        # stop() must be callable even when start() never created a tap, and
        # must not raise when there is nothing to tear down.
        hotkeys = self._module()
        hotkeys.register([['ctrl+shift+f13', lambda: None, None]])
        hotkeys.stop()
        hotkeys.stop()  # idempotent

    def test_key_down_dispatch_reports_whether_it_matched(self):
        # The patch changed _handle_key_down to return True/False so the tap can
        # decide whether to consume the event. A silent revert to None would make
        # every keystroke pass through again — the exact bug #4 reported.
        import inspect
        hotkeys = self._module()
        source = inspect.getsource(hotkeys._handle_key_down)
        self.assertIn('return True', source)
        self.assertIn('return False', source)


class UninstallSafetyTests(unittest.TestCase):
    """--uninstall is the only code here that deletes user data. These pin the
    safety properties, especially that a SHARED HuggingFace cache is respected."""

    def test_only_our_models_are_ever_selected(self):
        # The cache holds other tools' models (CLIP, diarization, ...). Selecting
        # one of those for deletion would destroy unrelated work.
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import uninstall
        with tempfile.TemporaryDirectory() as d:
            hub = Path(d) / 'hub'
            hub.mkdir()
            ours = ['models--Systran--faster-whisper-base',
                    'models--Systran--faster-distil-whisper-small.en',
                    'models--openai--whisper-tiny']
            theirs = ['models--openai--clip-vit-base-patch32',
                      'models--pyannote--speaker-diarization-community-1',
                      '.locks', 'models--meta-llama--Llama-3']
            for name in ours + theirs:
                (hub / name).mkdir()
                (hub / name / 'blob').write_bytes(b'x' * 10)
            with mock.patch.object(uninstall, '_hf_hub_root', return_value=hub):
                selected = {p.name for p, _ in uninstall._our_cached_models()}
        self.assertEqual(selected, set(ours))
        for name in theirs:
            self.assertNotIn(name, selected, f'must never select {name}')

    def test_no_models_selected_when_cache_absent(self):
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import uninstall
        with mock.patch.object(uninstall, '_hf_hub_root', return_value=Path('/nonexistent-xyz')):
            self.assertEqual(uninstall._our_cached_models(), [])

    def test_declining_removes_nothing(self):
        # Answering "no" at the first prompt must leave everything untouched.
        import io
        import contextlib
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import uninstall
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / 'whisperkey'
            cfg.mkdir()
            (cfg / 'user_settings.yaml').write_text('x', encoding='utf-8')
            with mock.patch.object(uninstall, 'get_user_app_data_path', return_value=str(cfg)),                  mock.patch.object(uninstall, '_our_cached_models', return_value=[]),                  mock.patch.object(uninstall, '_confirm', return_value=False):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = uninstall.run_uninstall()
            self.assertEqual(rc, 1)
            self.assertTrue(cfg.exists(), 'declining must not delete anything')
            self.assertTrue((cfg / 'user_settings.yaml').exists())

    def test_models_need_their_own_confirmation(self):
        # Never touch the real login item: run_uninstall() calls the live
        # autostart module, and on a Mac with Start on login on this test
        # used to delete ~/Library/LaunchAgents/com.drajb.whisper-local.plist.
        import unittest.mock as _mock
        self.enterContext(_mock.patch('whisper_key.autostart.is_enabled', return_value=False))
        self.enterContext(_mock.patch('whisper_key.autostart.disable'))
        # Confirming the settings removal must NOT imply consent to delete
        # gigabytes of models -- that is a second, separate decision.
        import io
        import contextlib
        import tempfile
        import unittest.mock as mock
        from pathlib import Path
        from whisper_key import uninstall
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / 'whisperkey'; cfg.mkdir()
            model = Path(d) / 'models--Systran--faster-whisper-base'; model.mkdir()
            (model / 'model.bin').write_bytes(b'x' * 100)
            answers = iter([True, False])   # yes to settings, NO to models
            with mock.patch.object(uninstall, 'get_user_app_data_path', return_value=str(cfg)),                  mock.patch.object(uninstall, '_our_cached_models', return_value=[(model, 100)]),                  mock.patch.object(uninstall, '_confirm', side_effect=lambda *a: next(answers)):
                with contextlib.redirect_stdout(io.StringIO()):
                    uninstall.run_uninstall()
            self.assertFalse(cfg.exists(), 'settings should have been removed')
            self.assertTrue(model.exists(), 'models must survive a "no" on the second prompt')

    def test_clean_machine_reports_nothing_to_do(self):
        # Never touch the real login item: run_uninstall() calls the live
        # autostart module, and on a Mac with Start on login on this test
        # used to delete ~/Library/LaunchAgents/com.drajb.whisper-local.plist.
        import unittest.mock as _mock
        self.enterContext(_mock.patch('whisper_key.autostart.is_enabled', return_value=False))
        self.enterContext(_mock.patch('whisper_key.autostart.disable'))
        import io
        import contextlib
        import unittest.mock as mock
        from whisper_key import uninstall
        with mock.patch.object(uninstall, 'get_user_app_data_path', return_value='/nonexistent-xyz'),              mock.patch.object(uninstall, '_our_cached_models', return_value=[]),              mock.patch.object(uninstall, '_confirm', side_effect=AssertionError('must not prompt')):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = uninstall.run_uninstall()
        self.assertEqual(rc, 0)
        self.assertIn('already clean', buf.getvalue())


class UserReportedSeptemberTests(unittest.TestCase):
    """Issues #9-#13, reported by users running 0.18.3."""

    # --- #9: filler stripping destroyed inline-formatting newlines ---
    def _fmt_cfg(self, **extra):
        cfg = {'inline_formatting': True, 'inline_formatting_absorb_punctuation': True,
               'inline_formatting_replacements': [
                   {'phrase': 'period', 'replacement': '. '},
                   {'phrase': 'new line', 'replacement': LF},
                   {'phrase': 'new paragraph', 'replacement': LF + LF}]}
        cfg.update(extra)
        return cfg

    def test_filler_stripping_preserves_line_structure(self):
        from whisper_key.text_postprocess import postprocess
        text = 'alpha um period new paragraph bravo new line charlie'
        without = postprocess(text, self._fmt_cfg(strip_filler_words=False))
        with_strip = postprocess(text, self._fmt_cfg(strip_filler_words=True))
        # The ONLY difference may be the filler word itself.
        self.assertEqual(without.replace(' um', ''), with_strip)
        self.assertIn(LF + LF, with_strip, 'paragraph break must survive (issue #9)')

    def test_filler_stripping_still_removes_fillers(self):
        from whisper_key.text_postprocess import postprocess
        got = postprocess('um hello uh there you know friend', {'strip_filler_words': True})
        for filler in ('um ', 'uh '):
            self.assertNotIn(filler, got)
        self.assertIn('hello', got)
        # "you know" is a real phrase far more often than a filler, and with
        # light cleanup on by default it has to survive.
        self.assertIn('you know', got)

    def test_filler_stripping_does_not_collapse_paragraphs(self):
        # The second half of the bug: even newlines that survived the filler
        # pattern were flattened by a blanket whitespace collapse.
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('one' + LF + LF + 'two', {'strip_filler_words': True}),
                         'one' + LF + LF + 'two')
        # Runs of plain spaces SHOULD still collapse.
        self.assertEqual(postprocess('one    two', {'strip_filler_words': True}), 'one two')

    # --- #10: --history killed its own window ---
    # The window now runs on the CLI's own main thread and returns only when
    # it closes, so there is no daemon thread for sys.exit to kill.
    def test_history_cli_blocks_until_the_window_closes(self):
        source = (ROOT / 'src' / 'whisper_key' / 'main.py').read_text(encoding='utf-8')
        start = source.index('hub_page = ')
        block = source[start:source.index('sys.exit(', start) + 40]
        self.assertIn('sys.exit(open_hub(hub_page))', block)
        hub = (ROOT / 'src' / 'whisper_key' / 'ui' / 'hub.py').read_text(encoding='utf-8')
        self.assertIn('Hub(page).run()', hub)
        self.assertNotIn('daemon=True', hub[hub.index('def open_hub'):hub.index('class Hub')])

    # --- #12: clipboard-free dictation leaked to the clipboard ---
    def _clipboard(self, method, also_copy):
        # clipboard_manager pulls the platform keyboard backend and PIL,
        # neither of which the lean CI env installs.
        try:
            from whisper_key.clipboard_manager import ClipboardManager
        except Exception:
            self.skipTest('clipboard_manager not importable in this env')
        c = ClipboardManager.__new__(ClipboardManager)
        c.delivery_method = method
        c.type_also_copy_to_clipboard = also_copy
        return c

    def test_silent_copy_policy(self):
        self.assertFalse(self._clipboard('type', False).silent_copy_allowed,
                         'clipboard-free dictation must stay clipboard-free (issue #12)')
        self.assertTrue(self._clipboard('type', True).silent_copy_allowed)
        # Paste delivery needs the clipboard by definition.
        self.assertTrue(self._clipboard('paste', False).silent_copy_allowed)

    def test_fallback_window_respects_clipboard_policy(self):
        import inspect
        from whisper_key import fallback_window
        params = inspect.signature(fallback_window.FallbackWindow.show).parameters
        self.assertIn('allow_clipboard', params)
        body = inspect.getsource(fallback_window.FallbackWindow._run_window)
        self.assertIn('if allow_clipboard:', body,
                      'the popup must not auto-copy when copying is off')
        # The explicit Copy button stays unconditional - that is the user asking.
        self.assertIn('def _copy_again', body)

    def test_recovery_paths_check_the_policy(self):
        source = (ROOT / 'src' / 'whisper_key' / 'state_manager.py').read_text(encoding='utf-8')
        # Every path that copies without the user asking: the suppress and
        # no-text-field recoveries, and Retry last dictation.
        self.assertEqual(source.count('silent_copy_allowed'), 3,
                         'every silent-copy path (suppress, no text field, retry) must check it')
        retry = source[source.index('def _retry_worker'):]
        self.assertIn('silent_copy_allowed', retry[:retry.index(LF + '    def ', 10)])

    # --- #11: an app rule silencing paste looked like a broken app ---
    def test_copy_only_is_announced_once_per_rule(self):
        import unittest.mock as mock
        try:
            from whisper_key.state_manager import StateManager
        except Exception:
            self.skipTest('state_manager not importable on this platform')
        sm = StateManager.__new__(StateManager)
        sm.logger = __import__('logging').getLogger('test')
        sm.system_tray = mock.Mock()
        rule = {'match': ['code.exe', 'cursor.exe'], 'auto_paste': False}
        sm._announce_copy_only(rule)
        sm._announce_copy_only(rule)                    # same rule again
        sm._announce_copy_only({'match': ['slack.exe']})
        self.assertEqual(sm.system_tray.notify.call_count, 2,
                         'once per rule, not once per dictation')
        said = sm.system_tray.notify.call_args_list[0].args[0]
        self.assertIn('code.exe', said)
        self.assertIn('app_rules.yaml', said, 'tell them where to change it')

    # --- #13: macOS 27 SIGTRAP from off-main-thread tray writes ---
    def test_platform_exposes_ui_thread_marshal(self):
        # Importing the platform package loads the OS backend (win32api /
        # AppKit), which the lean CI env doesn't install.
        try:
            from whisper_key.platform import app as platform_app
        except Exception:
            self.skipTest('platform backend not importable in this env')
        self.assertTrue(hasattr(platform_app, 'run_on_ui_thread'))
        ran = []
        platform_app.run_on_ui_thread(lambda: ran.append(1))
        self.assertEqual(ran, [1], 'must actually run the callable')

    def test_no_unguarded_tray_writes_remain(self):
        # Every AppKit-touching write must go through _on_ui_thread. A direct
        # assignment from a worker thread is an instant SIGTRAP on macOS 27.
        import re
        source = (ROOT / 'src' / 'whisper_key' / 'system_tray.py').read_text(encoding='utf-8')
        offenders = []
        for i, line in enumerate(source.splitlines(), 1):
            stripped = line.strip()
            if re.match(r'^self[.]icon[.](icon|menu|title)\s*=', stripped):
                offenders.append(str(i) + ': ' + stripped)
            if stripped.startswith('self.icon.notify(') and '_on_ui_thread' not in line:
                offenders.append(str(i) + ': ' + stripped)
        self.assertEqual(offenders, [],
                         'tray writes must be marshalled to the UI thread (issue #13)')

    def test_macos_marshal_uses_main_queue(self):
        source = (ROOT / 'src' / 'whisper_key' / 'platform' / 'macos' / 'app.py').read_text(encoding='utf-8')
        self.assertIn('NSThread.isMainThread()', source, 'fast path when already on main')
        self.assertIn('mainQueue', source, 'must dispatch to the main queue')


class UserReportedLateSeptemberTests(unittest.TestCase):
    """Issues #14 and #15, reported by users running 0.19.0."""

    # Load a platform backend file directly, so it can be exercised on any OS
    # with its OS-only dependencies faked out.
    def _load(self, relative_path, name):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            name, str(ROOT / 'src' / 'whisper_key' / relative_path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    # --- #15: pip-installed CUDA libraries were on no DLL search path ---
    def test_nvidia_dll_dirs_are_found_in_site_packages(self):
        import tempfile
        from whisper_key.utils import find_nvidia_dll_dirs
        with tempfile.TemporaryDirectory() as root:
            for lib in ('cublas', 'cudnn', 'cuda_runtime'):
                (Path(root) / 'nvidia' / lib / 'bin').mkdir(parents=True)
            (Path(root) / 'nvidia' / 'cudnn' / 'include').mkdir()
            found = find_nvidia_dll_dirs([root, root])  # duplicate root on purpose
        names = sorted(Path(d).parent.name for d in found)
        self.assertEqual(names, ['cublas', 'cuda_runtime', 'cudnn'], 'each bin dir exactly once')

    def test_nvidia_dll_path_registers_both_loaders_on_windows(self):
        import unittest.mock as mock
        from whisper_key import utils
        dirs = [os.path.join('sp', 'nvidia', 'cublas', 'bin'),
                os.path.join('sp', 'nvidia', 'cudnn', 'bin')]
        added = []
        with mock.patch.object(utils.sys, 'platform', 'win32'), \
             mock.patch.object(utils, 'find_nvidia_dll_dirs', return_value=dirs), \
             mock.patch.object(utils.os, 'add_dll_directory', added.append, create=True), \
             mock.patch.dict(os.environ, {'PATH': 'existing'}):
            utils.setup_nvidia_dll_path()
            utils.setup_nvidia_dll_path()  # idempotent: no PATH growth
            path_parts = os.environ['PATH'].split(os.pathsep)
        # add_dll_directory serves ctypes/extension loads; PATH serves the plain
        # LoadLibrary calls ctranslate2 and cuDNN make. Both are needed.
        self.assertEqual(added[:2], dirs)
        self.assertEqual(path_parts, dirs + ['existing'])

    def test_nvidia_dll_path_is_a_no_op_off_windows(self):
        import unittest.mock as mock
        from whisper_key import utils
        with mock.patch.object(utils.sys, 'platform', 'darwin'), \
             mock.patch.object(utils, 'find_nvidia_dll_dirs') as finder:
            utils.setup_nvidia_dll_path()
        finder.assert_not_called()

    def test_dll_path_is_set_up_before_the_ml_stack_imports(self):
        source = (ROOT / 'src' / 'whisper_key' / 'main.py').read_text(encoding='utf-8')
        # main reaches the engines (and with them ctranslate2) through
        # engine_factory, so that import is the one the DLL path must precede.
        self.assertLess(source.index('setup_nvidia_dll_path()'),
                        source.index('from .engine_factory import'))

    def _gpu_probe(self, loadable, compute_types=('float16',)):
        import types
        import unittest.mock as mock
        gpu = self._load('platform/windows/gpu.py', 'wk_gpu_probe')

        def win_dll(name, winmode=None):
            # winmode=0 means the plain LoadLibrary search (PATH included),
            # which is what ctranslate2 itself uses.
            self.assertEqual(winmode, 0)
            if name not in loadable:
                raise OSError(f'{name} not found')
        gpu.ctypes = types.SimpleNamespace(WinDLL=win_dll)
        ct2 = types.ModuleType('ctranslate2')
        ct2.get_supported_compute_types = lambda device: list(compute_types)
        patcher = mock.patch.dict(sys.modules, {'ctranslate2': ct2})
        patcher.start()
        self.addCleanup(patcher.stop)
        return gpu

    def test_gpu_probe_fails_without_cublas_and_cudnn(self):
        import io
        import contextlib
        # The reported machine: driver present, no cuBLAS/cuDNN anywhere. The
        # probe used to pass here and onboarding switched the app to CUDA.
        gpu = self._gpu_probe(loadable=())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertFalse(gpu._test_ct2_gpu('cuda'))
        self.assertIn('cublas64_12.dll', out.getvalue(), 'name what is missing')

    def test_gpu_probe_passes_when_every_library_loads(self):
        gpu = self._gpu_probe(loadable=('cublas64_12.dll', 'cublasLt64_12.dll', 'cudnn64_9.dll',
                                        'cudnn_ops64_9.dll', 'cudnn_cnn64_9.dll'))
        self.assertTrue(gpu._test_ct2_gpu('cuda'))
        self.assertEqual(gpu._missing_cuda_libraries(), [])

    def test_gpu_probe_reports_a_single_missing_cudnn_part(self):
        gpu = self._gpu_probe(loadable=('cublas64_12.dll', 'cublasLt64_12.dll',
                                        'cudnn64_9.dll', 'cudnn_ops64_9.dll'))
        self.assertEqual(gpu._missing_cuda_libraries(), ['cudnn_cnn64_9.dll'])

    def test_gpu_probe_accepts_cudnn_8(self):
        gpu = self._gpu_probe(loadable=('cublas64_12.dll', 'cublasLt64_12.dll', 'cudnn64_8.dll',
                                        'cudnn_ops_infer64_8.dll', 'cudnn_cnn_infer64_8.dll'))
        self.assertEqual(gpu._missing_cuda_libraries(), [])

    def test_rocm_builds_are_not_held_to_nvidia_libraries(self):
        import unittest.mock as mock
        gpu = self._gpu_probe(loadable=())
        self.assertTrue(gpu._test_ct2_gpu('rocm'))
        with mock.patch.object(gpu, '_detect_ct2_variant', return_value='rocm'):
            self.assertEqual(gpu.missing_gpu_libraries(), [])
        with mock.patch.object(gpu, '_detect_ct2_variant', return_value='cuda'):
            self.assertIn('cudnn64_9.dll', gpu.missing_gpu_libraries())

    def test_macos_gpu_mirror_has_the_same_api(self):
        mac = self._load('platform/macos/gpu.py', 'wk_gpu_mac')
        self.assertEqual(mac.missing_gpu_libraries(), [])

    # whisper_engine imports numpy, which refuses a second import per process.
    # Import it BEFORE patch.dict snapshots sys.modules so the restore keeps it.
    def _preload_numpy(self):
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest('numpy not installed')

    def _fake_hardware_detection(self, missing):
        import types
        fake = types.ModuleType('whisper_key.hardware_detection')
        fake.missing_gpu_libraries = lambda: list(missing)
        return fake

    def test_cuda_engine_fails_fast_instead_of_hanging(self):
        # Existing configs already say device: cuda. With the libraries absent the
        # model loads, then the first dictation hangs; the engine must refuse up
        # front so main's GPU-failure path can offer setup or CPU.
        self._preload_numpy()
        import contextlib
        import io
        import types
        import unittest.mock as mock
        fake_fw = types.ModuleType('faster_whisper')
        fake_fw.WhisperModel = mock.Mock(name='WhisperModel')
        with mock.patch.dict(sys.modules, {
                'faster_whisper': fake_fw,
                'whisper_key.hardware_detection': self._fake_hardware_detection(['cudnn_ops64_9.dll'])}):
            sys.modules.pop('whisper_key.whisper_engine', None)
            from whisper_key.whisper_engine import WhisperEngine
            # The engine prints emoji progress lines; main() switches stdout to
            # UTF-8 first, but a cp1252 test console (Windows CI) would choke.
            with self.assertRaises(RuntimeError) as ctx, contextlib.redirect_stdout(io.StringIO()):
                WhisperEngine(model_key='base', device='cuda', compute_type='float16')
            fake_fw.WhisperModel.assert_not_called()
        self.assertIn('cudnn_ops64_9.dll', str(ctx.exception))

    def test_cpu_engine_skips_the_gpu_check(self):
        self._preload_numpy()
        import contextlib
        import io
        import types
        import unittest.mock as mock
        fake_fw = types.ModuleType('faster_whisper')
        fake_fw.WhisperModel = mock.Mock(name='WhisperModel')
        with mock.patch.dict(sys.modules, {
                'faster_whisper': fake_fw,
                'whisper_key.hardware_detection': self._fake_hardware_detection(['cublas64_12.dll'])}):
            sys.modules.pop('whisper_key.whisper_engine', None)
            from whisper_key.whisper_engine import WhisperEngine
            with contextlib.redirect_stdout(io.StringIO()):  # emoji vs a cp1252 console
                WhisperEngine(model_key='base', device='cpu', compute_type='int8')
            fake_fw.WhisperModel.assert_called_once()

    def test_gpu_recovery_prompt_is_skipped_without_a_console(self):
        # The fail-fast check above lands in this prompt. Under pythonw/autostart
        # nobody can answer it, so it must fall back to CPU rather than wait.
        import types
        import io
        import contextlib
        import unittest.mock as mock
        reimport_under(self, fake_platform_modules(getch=lambda: self.fail('must not wait for a keypress')))
        from whisper_key import onboarding
        with mock.patch.object(onboarding.sys, 'stdin', None), \
             mock.patch.object(onboarding, 'prompt_choice') as prompt, \
             contextlib.redirect_stdout(io.StringIO()):
            onboarding.handle_gpu_failure(RuntimeError('CUDA libraries not found'), mock.Mock())
        prompt.assert_not_called()

    def test_missing_accessibility_under_launchd_asks_macos(self):
        # Issue #19: Start on login runs the app under launchd, with /dev/null
        # for stdin. The terminal prompt raised termios.error there, and the app
        # exited at every login.
        import io
        import unittest.mock as mock
        permissions = self._load('platform/macos/permissions.py', 'wk_mac_permissions')
        with mock.patch.object(permissions.sys, 'stdin', io.StringIO()), \
             mock.patch.object(permissions, 'request_accessibility_permission') as request:
            self.assertTrue(permissions.handle_missing_permission(mock.Mock()))
        request.assert_called_once()

    def test_missing_accessibility_in_a_terminal_still_asks_there(self):
        import types
        import unittest.mock as mock
        terminal_ui = types.ModuleType('whisper_key.terminal_ui')
        terminal_ui.prompt_choice = mock.Mock(return_value=2)  # "Disable auto-paste"
        permissions = self._load('platform/macos/permissions.py', 'whisper_key.platform.macos.permissions_tty')
        stdin = mock.Mock()
        stdin.isatty.return_value = True
        config = mock.Mock()
        with mock.patch.dict(sys.modules, {'whisper_key.terminal_ui': terminal_ui}), \
             mock.patch.object(permissions.sys, 'stdin', stdin), \
             mock.patch.object(permissions, 'request_accessibility_permission') as request:
            self.assertTrue(permissions.handle_missing_permission(config))
        terminal_ui.prompt_choice.assert_called_once()
        request.assert_not_called()
        config.update_user_setting.assert_called_once_with('clipboard', 'auto_paste', False)

    def test_doctor_flags_missing_cuda_libraries(self):
        import io
        import contextlib
        import unittest.mock as mock
        from whisper_key import doctor
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with mock.patch.dict(sys.modules, {
                    'whisper_key.hardware_detection': self._fake_hardware_detection(['cublas64_12.dll'])}):
                self.assertEqual(doctor._check_gpu_libraries(), 1)
            with mock.patch.dict(sys.modules, {
                    'whisper_key.hardware_detection': self._fake_hardware_detection([])}):
                self.assertEqual(doctor._check_gpu_libraries(), 0)
        self.assertIn('cublas64_12.dll', out.getvalue())

    # --- #14: macOS abort (exit 134) from Tk vs pyobjc's NSApplication ---
    def test_platform_app_mirrors_declare_the_tk_constraint(self):
        import re
        for plat, expected in (('macos', 'True'), ('windows', 'False')):
            source = (ROOT / 'src' / 'whisper_key' / 'platform' / plat / 'app.py').read_text(encoding='utf-8')
            self.assertRegex(source, r'(?m)^TK_MAIN_THREAD_ONLY = ' + re.escape(expected) + '$',
                             plat + ' app.py must declare TK_MAIN_THREAD_ONLY (mirrored API)')

    def test_tk_constraint_helper(self):
        import unittest.mock as mock
        from whisper_key.utils import tk_requires_main_thread
        for constraint in (True, False):
            with mock.patch.dict(sys.modules, fake_platform_modules(TK_MAIN_THREAD_ONLY=constraint)):
                self.assertIs(tk_requires_main_thread(), constraint)

    def test_macos_setup_lets_tk_create_the_shared_application(self):
        # Whoever calls sharedApplication() first decides NSApp's class. Tk must
        # win, or its drawing code sends TKApplication-only selectors to a plain
        # NSApplication and the process aborts.
        import types
        import unittest.mock as mock
        order = []

        class FakeNSObject:
            @classmethod
            def alloc(cls):
                return cls()

            def init(self):
                return self

        class FakeNSApp:
            def setActivationPolicy_(self, policy):
                pass

            def setDelegate_(self, delegate):
                pass

        class FakeNSApplication:
            @staticmethod
            def sharedApplication():
                order.append('sharedApplication')
                return FakeNSApp()

        class FakeTk:
            def __init__(self):
                order.append('tk.Tk')

            def withdraw(self):
                pass

        appkit = types.ModuleType('AppKit')
        appkit.NSApplication = FakeNSApplication
        appkit.NSApplicationActivationPolicyAccessory = 1
        appkit.NSEventMaskAny = 0
        appkit.NSDefaultRunLoopMode = 'default'
        foundation = types.ModuleType('Foundation')
        foundation.NSDate = foundation.NSOperationQueue = foundation.NSThread = mock.Mock()
        foundation.NSObject = FakeNSObject
        tkinter = types.ModuleType('tkinter')
        tkinter.Tk = FakeTk
        with mock.patch.dict(sys.modules, {'AppKit': appkit, 'Foundation': foundation, 'tkinter': tkinter}):
            mac_app = self._load('platform/macos/app.py', 'wk_mac_app')
            mac_app.setup()
        self.assertEqual(order, ['tk.Tk', 'sharedApplication'])
        self.assertIsNotNone(mac_app._tk_preload_root, 'the hidden root must stay alive')

    def test_overlay_stands_down_where_tk_is_main_thread_only(self):
        import unittest.mock as mock
        from whisper_key.level_overlay import LevelOverlay
        overlay = LevelOverlay(level_provider=lambda: 0.0)
        overlay._available = True  # as if tkinter were importable
        with mock.patch('whisper_key.utils.tk_requires_main_thread', return_value=True), \
             mock.patch('whisper_key.level_overlay.threading.Thread') as thread:
            overlay.start()
        thread.assert_not_called()
        self.assertFalse(overlay._available, 'every later overlay call must be a no-op')
        overlay.show_recording()
        overlay.flash_failure('still safe')

    def test_welcome_runs_inline_on_macos_and_threaded_elsewhere(self):
        import threading
        import unittest.mock as mock
        from whisper_key import first_run
        seen = []
        done = threading.Event()

        def fake_run(on_close, hotkey_label, shutdown_event):
            seen.append(threading.current_thread() is threading.main_thread())
            done.set()
        event = threading.Event()
        with mock.patch.object(first_run, '_run_welcome', fake_run):
            with mock.patch('whisper_key.utils.tk_requires_main_thread', return_value=True):
                first_run.show_welcome_window(shutdown_event=event)
            with mock.patch('whisper_key.utils.tk_requires_main_thread', return_value=False):
                done.clear()
                first_run.show_welcome_window(shutdown_event=event)
                self.assertTrue(done.wait(2))
        self.assertEqual(seen, [True, False])

    # Runs the real welcome window with mainloop() replaced by `drive(root)`.
    # The stand-in mainloop models the real one: it only returns once quit()
    # has been called, because with the macOS preload root alive, destroy()
    # alone never ends it. quit/destroy are recorded so the order is checked.
    def _run_welcome(self, drive, shutdown_event=None):
        import unittest.mock as mock
        try:
            import PIL  # noqa: F401  (the kit draws with Pillow, an app dependency)
            import tkinter
            probe = tkinter.Tk()
            probe.destroy()
        except Exception as e:
            self.skipTest(f'no usable Tk or Pillow here: {e}')
        calls = []
        real_destroy = tkinter.Tk.destroy

        def mainloop(root, n=0):
            calls.append('mainloop')
            drive(root)
            if 'quit' not in calls:
                raise AssertionError('mainloop() would never return: quit() was not called')
            calls.append('mainloop returned')

        def destroy(root):
            calls.append('destroy')
            real_destroy(root)
        on_close = mock.Mock()
        from whisper_key import first_run
        with mock.patch.object(tkinter.Misc, 'mainloop', mainloop), \
             mock.patch.object(tkinter.Misc, 'quit', lambda root: calls.append('quit')), \
             mock.patch.object(tkinter.Tk, 'destroy', destroy), \
             mock.patch.object(first_run, 'mark_first_run_complete') as mark:
            first_run._run_welcome(on_close, 'CTRL+WIN', shutdown_event)
        return calls, on_close, mark

    # Presses the window's close button, i.e. runs its WM_DELETE_WINDOW handler.
    @staticmethod
    def _close(root):
        root.tk.call(root.protocol('WM_DELETE_WINDOW'))

    @staticmethod
    def _widgets(root, kind):
        found, stack = [], [root]
        while stack:
            widget = stack.pop()
            if isinstance(widget, kind):
                found.append(widget)
            stack.extend(widget.winfo_children())
        return found

    def test_welcome_dismissal_quits_before_destroying(self):
        calls, on_close, mark = self._run_welcome(self._close)
        self.assertEqual(calls, ['mainloop', 'quit', 'mainloop returned', 'destroy'])
        mark.assert_called_once()
        on_close.assert_called_once()

    # The welcome window has a box to dictate into right away, so the first
    # launch proves the hotkey, the mic and the paste before it closes.
    def test_welcome_offers_a_box_to_try_dictation_in(self):
        import tkinter
        boxes = []

        def look_then_close(root):
            boxes.extend(self._widgets(root, tkinter.Text))
            hint = boxes[0].get('1.0', 'end')
            self.assertIn('CTRL+WIN', hint, 'the hint names the actual recording hotkey')
            self.assertIn('<<Paste>>', boxes[0].bind(),
                          'the hint must clear on paste, or the dictation lands after it')
            self._close(root)
        self._run_welcome(look_then_close)
        self.assertEqual(len(boxes), 1, 'exactly one try-it box')

    def test_welcome_closes_on_shutdown_without_counting_as_dismissed(self):
        import threading
        import time
        event = threading.Event()

        # Process events only once the shutdown poll is due, so nothing else
        # (a stray focus or close event) gets a chance to run in between.
        def drive(root):
            event.set()  # SIGTERM arrives while the window is open
            time.sleep(0.4)
            root.update()   # runs the due shutdown poll, which calls quit()
        calls, on_close, mark = self._run_welcome(drive, shutdown_event=event)
        self.assertIn('quit', calls)
        self.assertEqual(calls[-1], 'destroy')
        mark.assert_not_called()
        on_close.assert_not_called()

    def test_main_hands_the_welcome_window_the_shutdown_event(self):
        source = (ROOT / 'src' / 'whisper_key' / 'main.py').read_text(encoding='utf-8')
        call = source[source.index('show_welcome_window('):]
        call = call[:call.index(')\n')]
        self.assertIn('shutdown_event=shutdown_event', call)

    # --- #17: the welcome window's "start on login" box did nothing on macOS ---
    def test_welcome_autostart_tick_enables_autostart(self):
        import unittest.mock as mock
        from whisper_key.ui.kit import Toggle

        def tick_then_dismiss(root):
            toggles = self._widgets(root, Toggle)
            self.assertEqual(len(toggles), 1)
            toggles[0].flip()   # what clicking the switch does
            self._close(root)
        with mock.patch('whisper_key.autostart.is_supported', return_value=True), \
             mock.patch('whisper_key.autostart.enable') as enable:
            self._run_welcome(tick_then_dismiss)
        enable.assert_called_once()

    # --- #14 follow-through: every other Tk window on macOS ---
    def test_windows_stay_in_process_where_tk_threads_are_fine(self):
        import unittest.mock as mock
        from whisper_key import window_launcher
        with mock.patch('whisper_key.utils.tk_requires_main_thread', return_value=False), \
             mock.patch.object(window_launcher.subprocess, 'Popen') as popen:
            self.assertFalse(window_launcher.open_in_child_process('add-word'))
        popen.assert_not_called()

    def test_macos_windows_open_in_a_child_with_the_payload_on_stdin(self):
        import json
        import unittest.mock as mock
        from whisper_key import window_launcher
        child = mock.Mock()
        with mock.patch('whisper_key.utils.tk_requires_main_thread', return_value=True), \
             mock.patch.object(window_launcher.subprocess, 'Popen', return_value=child) as popen, \
             mock.patch.object(window_launcher.threading, 'Thread'):
            handled = window_launcher.open_in_child_process('fallback', {'transcript': 'secret words'})
        self.assertTrue(handled)
        command = popen.call_args.args[0]
        self.assertEqual(command[-2:], ['--window', 'fallback'])
        self.assertNotIn('secret words', ' '.join(command), 'transcripts must not go in argv')
        sent = json.loads(child.stdin.write.call_args.args[0].decode('utf-8'))
        self.assertEqual(sent['transcript'], 'secret words')
        child.stdin.close.assert_called_once()

    def test_failed_spawn_never_falls_back_to_in_process_tk(self):
        import unittest.mock as mock
        from whisper_key import window_launcher
        with mock.patch('whisper_key.utils.tk_requires_main_thread', return_value=True), \
             mock.patch.object(window_launcher.subprocess, 'Popen', side_effect=OSError('nope')):
            self.assertTrue(window_launcher.open_in_child_process('add-word'))

    def test_child_runs_each_window_blocking_on_its_main_thread(self):
        import io
        import unittest.mock as mock
        from whisper_key import window_launcher
        for name, target in (('add-word', 'whisper_key.dictionary.show_add_word_dialog'),):
            with mock.patch(target) as show:
                self.assertEqual(window_launcher.run_window(name, io.StringIO('')), 0)
            self.assertTrue(show.call_args.kwargs.get('blocking'), name + ' must run blocking')
        with mock.patch('whisper_key.fallback_window.FallbackWindow._run_window') as run:
            code = window_launcher.run_window(
                'fallback', io.StringIO('{"transcript": "hi", "reason": "r", "allow_clipboard": false}'))
        self.assertEqual(code, 0)
        run.assert_called_once_with('hi', 'r', False)
        self.assertEqual(window_launcher.run_window('fallback', io.StringIO('not json')), 1)

    def test_fallback_window_hands_off_instead_of_threading(self):
        import unittest.mock as mock
        from whisper_key.fallback_window import FallbackWindow
        window = FallbackWindow()
        window._available = True
        with mock.patch('whisper_key.window_launcher.open_in_child_process', return_value=True) as launch, \
             mock.patch('whisper_key.fallback_window.threading.Thread') as thread:
            window.show('dictated text', allow_clipboard=False)
        thread.assert_not_called()
        payload = launch.call_args.args[1]
        self.assertEqual(payload['transcript'], 'dictated text')
        self.assertFalse(payload['allow_clipboard'])
        self.assertTrue(payload['reason'], 'the default reason must travel with it')

    def test_window_flag_choices_match_the_launcher(self):
        from whisper_key.window_launcher import WINDOW_NAMES
        source = (ROOT / 'src' / 'whisper_key' / 'main.py').read_text(encoding='utf-8')
        line = source[source.index("'--window'"):]
        line = line[:line.index('\n')]
        for name in WINDOW_NAMES:
            self.assertIn(repr(name), line)

    # --- #18: SIGTRAP after the welcome window closed on macOS ---
    def test_welcome_window_is_freed_when_it_closes(self):
        # Tcl aborts the process if an interpreter is deleted off the thread
        # that created it. The window's root has to be freed when _run_welcome()
        # returns, on this thread. The garbage collector runs on whichever thread
        # happens to trigger it, so it must not be the one to free it.
        import gc
        import threading
        import weakref
        roots = []

        def dismiss(root):
            roots.append(weakref.ref(root))
            self._close(root)
        gc_was_enabled = gc.isenabled()
        gc.collect()
        gc.disable()
        try:
            self._run_welcome(dismiss, shutdown_event=threading.Event())
            self.assertIsNone(roots[0](), 'a reference cycle is keeping the closed window alive')
        finally:
            if gc_was_enabled:
                gc.enable()


class WisprStyleFeatureTests(unittest.TestCase):
    """Wispr Flow–style editing added in 0.20.0: backtrack, stutters, spoken
    lists, styles, snippets, paste-last, double-tap lock, whisper mode."""

    # --- Backtrack ---
    def test_backtrack_replaces_the_value_it_corrects(self):
        from whisper_key.dictation_cleanup import apply_backtrack
        cases = {
            "Let's meet at 2, actually 3 tomorrow.": "Let's meet at 3 tomorrow.",
            'Tuesday, no wait, Wednesday works.': 'Wednesday works.',
            'Send 5 dollars, I mean 6.': 'Send 6 dollars.',
            'I have 2 kids, sorry, 3 kids.': 'I have 3 kids.',
            'At 2pm, actually 3pm works.': 'At 3pm works.',
            'We ship in March, no wait, April. It costs 5, actually 7.': 'We ship in April. It costs 7.',
        }
        for spoken, typed in cases.items():
            self.assertEqual(apply_backtrack(spoken), typed, spoken)

    def test_backtrack_leaves_ordinary_prose_alone(self):
        from whisper_key.dictation_cleanup import apply_backtrack
        for text in ('I actually like it.', 'Sorry, 3 people are here.',
                     'It was 2. Actually 3 would be better.',   # never reaches across a sentence
                     'Meet Tuesday at 2, actually Friday.'):    # class mismatch picks the weekday
            expected = 'Meet Friday at 2.' if 'Friday' in text else text
            self.assertEqual(apply_backtrack(text), expected, text)

    def test_backtrack_is_linear_on_huge_dictations(self):
        import time
        from whisper_key.dictation_cleanup import apply_backtrack
        text = 'I actually think ' * 20000 + 'at 2 actually 3'
        start = time.monotonic()
        self.assertTrue(apply_backtrack(text).endswith('at 3'))
        self.assertLess(time.monotonic() - start, 2.0, 'must stay O(n)')

    def test_backtrack_runs_only_when_enabled(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('at 2 actually 3', {'voice_editing': False}), 'at 2 actually 3')
        self.assertEqual(postprocess('at 2 actually 3', {'backtrack': {'enabled': True}}), 'at 3')
        self.assertEqual(postprocess('at 2 swap 3', {'backtrack': {'enabled': True, 'cues': ['swap']}}), 'at 3')

    # --- Stutters ---
    def test_repeated_words_collapse_but_real_doubles_stay(self):
        from whisper_key.dictation_cleanup import remove_repeated_words
        self.assertEqual(remove_repeated_words('I I think the the cat'), 'I think the cat')
        self.assertEqual(remove_repeated_words('We, we should go'), 'We should go')
        for keep in ('I had had enough', 'very very good', 'Bye bye', '11 11'):
            self.assertEqual(remove_repeated_words(keep), keep)

    # --- Spoken lists ---
    def test_spoken_list_becomes_a_list(self):
        from whisper_key.dictation_cleanup import apply_list_formatting
        self.assertEqual(apply_list_formatting('My list: first, milk. Second, eggs. Third, bread.'),
                         'My list:\n1. Milk\n2. Eggs\n3. Bread')
        self.assertEqual(apply_list_formatting('One, buy milk. Two, call mom, and three, pay rent.'),
                         '1. Buy milk\n2. Call mom\n3. Pay rent')
        self.assertEqual(apply_list_formatting('first, milk. second, eggs', style='bullets'),
                         '- Milk\n- Eggs')

    def test_prose_that_counts_is_not_a_list(self):
        from whisper_key.dictation_cleanup import apply_list_formatting
        for text in ('One of the two options is fine.', 'First, we go.',
                     'First of all, hello. Second, world.'):
            self.assertEqual(apply_list_formatting(text), text)

    def test_list_takes_no_closing_period(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('first, milk. second, eggs.',
                                     {'list_formatting': True, 'ensure_punctuation': True}),
                         '1. Milk\n2. Eggs')

    # --- Lowercase / styles ---
    def test_lowercase_keeps_acronyms_mixed_case_and_taught_terms(self):
        from whisper_key.dictation_cleanup import apply_lowercase
        self.assertEqual(apply_lowercase('Hello There, NASA and iPhone and Rohit.', protected=['Rohit']),
                         'hello there, NASA and iPhone and Rohit.')

    def test_style_resolution(self):
        from whisper_key.styles import resolve_style
        self.assertTrue(resolve_style('very casual')['lowercase'])
        self.assertEqual(resolve_style('nope'), {}, 'unknown styles are ignored')
        self.assertEqual(resolve_style(''), {})
        custom = resolve_style('shouty', {'styles': {'shouty': {'capitalize_first': True, 'ollama': True}}})
        self.assertEqual(custom, {'capitalize_first': True}, 'a style can only set formatting toggles')

    def test_style_precedence(self):
        from whisper_key.app_rules import effective_postprocess_config
        global_cfg = {'style': 'formal', 'capitalize_first': False}
        cfg = effective_postprocess_config(global_cfg)
        self.assertTrue(cfg['capitalize_first'], 'the global style wins over global toggles')
        self.assertNotIn('style', cfg, 'resolved once, so postprocess() cannot re-apply it')
        cfg = effective_postprocess_config(global_cfg, {'style': 'very_casual'})
        self.assertTrue(cfg['lowercase'])
        self.assertFalse(cfg['ensure_punctuation'], "the app's style beats the global one")
        cfg = effective_postprocess_config(global_cfg, {'style': 'very_casual', 'lowercase': False})
        self.assertFalse(cfg['lowercase'], "a rule's own toggle beats its style")

    def test_postprocess_applies_a_style_key(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('Hello There', {'style': 'formal'}), 'Hello There.')
        self.assertEqual(postprocess('Hello There.', {'style': 'very_casual'}), 'hello there')

    def test_shipped_app_rules_use_known_styles(self):
        from ruamel.yaml import YAML
        from whisper_key.styles import STYLE_PRESETS
        rules = YAML().load((ROOT / 'src' / 'whisper_key' / 'app_rules.defaults.yaml').read_text(encoding='utf-8'))['rules']
        styles = [r['style'] for r in rules if 'style' in r]
        self.assertTrue(styles)
        for style in styles:
            self.assertIn(style, STYLE_PRESETS)

    # --- Snippets ---
    _SNIPPETS = [{'trigger': 'my signature', 'expansion': 'Best,\nRohit'},
                 {'trigger': 'my work signature', 'expansion': 'Rohit B.\nEngineer'},
                 {'trigger': 'my address', 'expansion': '1 Main St', 'mode': 'alone'},
                 {'trigger': 'weird', 'expansion': r'\1 $0 (.*)'},
                 {'nonsense': True}, 'not even a dict']

    def test_snippet_expands_inline(self):
        from whisper_key.snippets import expand_snippets
        self.assertEqual(expand_snippets('Thanks. My signature.', self._SNIPPETS), ('Thanks. Best,\nRohit', False))
        self.assertEqual(expand_snippets('Thanks. my work signature', self._SNIPPETS)[0],
                         'Thanks. Rohit B.\nEngineer', 'the longer trigger wins')

    def test_whole_utterance_snippet_is_delivered_verbatim(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'capitalize_first': True, 'ensure_punctuation': True, 'snippets': self._SNIPPETS}
        self.assertEqual(postprocess('My signature.', cfg), 'Best,\nRohit')
        self.assertEqual(postprocess('My address', cfg), '1 Main St')
        self.assertEqual(postprocess('send my address now', cfg), 'Send my address now.',
                         '"alone" snippets never fire mid-sentence')

    def test_snippet_expansion_is_literal_and_variables_fill_in(self):
        import datetime
        from whisper_key.snippets import expand_snippets
        self.assertEqual(expand_snippets('weird', self._SNIPPETS)[0], r'\1 $0 (.*)')
        today = datetime.date.today().strftime('%Y-%m-%d')
        text, _ = expand_snippets('stamp', [{'trigger': 'stamp', 'expansion': 'On ${date}'}])
        self.assertEqual(text, 'On ' + today)

    def test_lowercase_style_never_touches_a_snippet(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'style': 'very_casual', 'snippets': self._SNIPPETS}
        self.assertEqual(postprocess('Thanks. My signature.', cfg), 'thanks. Best,\nRohit')

    # --- Double-tap lock ---
    def _latch(self, recording=True):
        from whisper_key.hotkey_gestures import TapLatch
        now = [0.0]
        timers = []

        class FakeTimer:
            def __init__(self, seconds, callback):
                self.callback, self.cancelled = callback, False
                timers.append(self)

            def cancel(self):
                self.cancelled = True
        events = []
        latch = TapLatch(start=lambda: events.append('start'), stop=lambda: events.append('stop'),
                         window_ms=400, is_recording=lambda: recording,
                         clock=lambda: now[0], timer_factory=FakeTimer)
        return latch, events, now, timers

    def test_hold_is_plain_push_to_talk(self):
        latch, events, now, _ = self._latch()
        latch.press()
        now[0] = 2.0
        latch.release()
        self.assertEqual(events, ['start', 'stop'])
        self.assertEqual(latch.state, latch.IDLE)

    def test_single_quick_tap_stops_after_the_window(self):
        latch, events, now, timers = self._latch()
        latch.press()
        now[0] = 0.1
        latch.release()
        self.assertEqual(events, ['start'], 'must not stop inside the double-tap window')
        timers[-1].callback()
        self.assertEqual(events, ['start', 'stop'])

    def test_double_tap_locks_and_a_third_tap_stops(self):
        latch, events, now, timers = self._latch()
        latch.press(); now[0] = 0.1; latch.release()
        now[0] = 0.2; latch.press()
        self.assertTrue(timers[-1].cancelled)
        self.assertEqual(latch.state, latch.LATCHED)
        now[0] = 0.3; latch.release()
        self.assertEqual(events, ['start'], 'releasing while locked does nothing')
        now[0] = 9.0; latch.press()
        self.assertEqual(events, ['start', 'stop'])

    def test_lock_resyncs_when_recording_ended_elsewhere(self):
        latch, events, now, _ = self._latch(recording=False)
        latch.state = latch.LATCHED          # e.g. the silence timeout stopped it
        latch.press()
        self.assertEqual(events, ['start'], 'the next tap starts a new recording')

    # --- Paste-last and hotkey wiring (real classes, heavy deps faked) ---
    def _import_app_modules(self):
        import types
        import unittest.mock as mock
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
        from whisper_key.state_manager import StateManager
        return HotkeyListener, StateManager

    def _state_manager(self, last=None, state='idle'):
        import unittest.mock as mock
        _, StateManager = self._import_app_modules()
        sm = StateManager.__new__(StateManager)
        sm.logger = __import__('logging').getLogger('test')
        sm.last_transcription = last
        sm.clipboard_manager = mock.Mock()
        sm.system_tray = mock.Mock()
        sm.get_current_state = lambda: state
        sm._wait_for_modifiers_released = lambda: None
        return sm

    def test_paste_last_retypes_without_auto_send(self):
        sm = self._state_manager(last='hello world')
        self.assertTrue(sm.paste_last_transcription())
        sm.clipboard_manager.deliver_transcription.assert_called_once_with('hello world', use_auto_enter=False)

    def test_paste_last_with_nothing_to_paste_says_so(self):
        sm = self._state_manager(last=None)
        self.assertFalse(sm.paste_last_transcription())
        sm.clipboard_manager.deliver_transcription.assert_not_called()
        sm.system_tray.notify.assert_called_once()

    def test_paste_last_waits_while_recording(self):
        sm = self._state_manager(last='x', state='recording')
        self.assertFalse(sm.paste_last_transcription())
        sm.clipboard_manager.deliver_transcription.assert_not_called()

    def test_listener_registers_the_new_hotkeys(self):
        import unittest.mock as mock
        HotkeyListener, _ = self._import_app_modules()
        with mock.patch.object(HotkeyListener, 'start_listening'):
            listener = HotkeyListener(mock.Mock(), 'ctrl+win', 'ctrl', paste_last_hotkey='alt+shift+z',
                                      double_tap_to_lock=True, double_tap_window_ms=300)
        combos = [binding[0] for binding in listener.hotkey_bindings]
        self.assertIn('alt+shift+z', combos)
        self.assertIsNotNone(listener.tap_latch)
        self.assertAlmostEqual(listener.tap_latch.window, 0.3)
        paste = next(b for b in listener.hotkey_bindings if b[0] == 'alt+shift+z')
        # On press: the macOS backend only reports releases for modifier-only
        # chords, so a release-only binding never fired there.
        self.assertIsNotNone(paste[1])
        self.assertIsNone(paste[2])
        with mock.patch.object(HotkeyListener, 'start_listening'):
            plain = HotkeyListener(mock.Mock(), 'ctrl+win', 'ctrl', recording_mode='toggle',
                                   double_tap_to_lock=True)
        self.assertIsNone(plain.tap_latch, 'toggle mode is already hands-free')

    # --- Whisper mode ---
    def test_whisper_mode_boosts_only_quiet_speech(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('numpy not installed')
        from whisper_key.audio_gain import boost_quiet_audio, TARGET_PEAK
        t = np.linspace(0, 1, 16000, dtype=np.float32)
        quiet = (0.1 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)  # needs 6x, under the 8x cap
        boosted = boost_quiet_audio(quiet, max_gain=8.0)
        self.assertAlmostEqual(float(np.max(np.abs(boosted))), TARGET_PEAK, delta=0.02)
        self.assertEqual(boosted.dtype, np.float32)
        capped = boost_quiet_audio((0.01 * np.sin(2 * np.pi * 220 * t)).astype(np.float32), max_gain=4.0)
        self.assertAlmostEqual(float(np.max(np.abs(capped))), 0.04, delta=0.005)
        loud = (0.9 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        self.assertIs(boost_quiet_audio(loud), loud, 'never turns the volume down')
        silence = np.full(16000, 1e-5, dtype=np.float32)
        self.assertIs(boost_quiet_audio(silence), silence, 'never amplifies a muted mic')

    # --- Config & settings ---
    def test_new_settings_ship_with_safe_defaults(self):
        from ruamel.yaml import YAML
        cfg = YAML().load((ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml').read_text(encoding='utf-8'))
        pp = cfg['postprocess']
        self.assertFalse(pp['backtrack']['enabled'])
        self.assertFalse(pp['remove_repeated_words'])
        self.assertFalse(pp['list_formatting'])
        self.assertFalse(pp['lowercase'])
        self.assertEqual(pp['style'], '')
        self.assertEqual(list(pp['snippets']), [])
        self.assertFalse(cfg['hotkey']['double_tap_to_lock'])
        self.assertFalse(cfg['audio']['whisper_mode']['enabled'])
        self.assertIn('macos:', cfg['hotkey']['paste_last_hotkey'])


class ReleaseReviewFixTests(unittest.TestCase):
    """Findings from the pre-release review of 0.20.0, each pinned so it can't
    come back."""

    def test_backtrack_handles_decimals_and_money(self):
        from whisper_key.dictation_cleanup import apply_backtrack
        self.assertEqual(apply_backtrack('The rate is 2.5, actually 3'), 'The rate is 3')
        self.assertEqual(apply_backtrack('It costs $1.50, sorry, $2'), 'It costs $2')
        self.assertEqual(apply_backtrack('Version 3.1, I mean 4'), 'Version 4')

    def test_backtrack_am_pm_needs_a_word_end(self):
        from whisper_key.dictation_cleanup import apply_backtrack
        self.assertEqual(apply_backtrack('I have 2 amazing kids, actually 3'), 'I have 3 amazing kids')

    def test_backtrack_leaves_prose_after_a_cue_alone(self):
        from whisper_key.dictation_cleanup import apply_backtrack
        for text in ('We saw 3 movies, actually one of them was great',
                     'I have 2 questions, actually one more thing',
                     'Invite 2 guests, actually 3 amazing people'):
            self.assertEqual(apply_backtrack(text), text)

    def test_backtrack_string_cue_is_one_cue(self):
        from whisper_key.dictation_cleanup import apply_backtrack
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(apply_backtrack('I bought 2 apples and a 3 pack', 'actually'),
                         'I bought 2 apples and a 3 pack')
        self.assertEqual(postprocess('at 2 actually 3', {'backtrack': {'enabled': True, 'cues': 'actually'}}),
                         'at 3')

    def test_backtrack_stays_linear_with_many_corrections(self):
        import time
        from whisper_key.dictation_cleanup import apply_backtrack
        text = 'at 2 tomorrow actually 3. ' * 20000
        start = time.monotonic()
        result = apply_backtrack(text)
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertTrue(result.startswith('at 3 tomorrow. at 3 tomorrow.'))

    def test_stutter_removal_respects_contractions_and_clauses(self):
        from whisper_key.dictation_cleanup import remove_repeated_words
        for text in ("Thank you, you're welcome.", "You can, can't you?",
                     "If you want it, it's yours.", 'Whatever you choose, choose wisely.'):
            self.assertEqual(remove_repeated_words(text), text)
        self.assertEqual(remove_repeated_words('Ok. I, I think so'), 'Ok. I think so')

    def test_list_ends_at_its_last_sentence(self):
        from whisper_key.dictation_cleanup import apply_list_formatting
        self.assertEqual(apply_list_formatting('Groceries: first, milk. second, eggs. See you tonight.'),
                         'Groceries:\n1. Milk\n2. Eggs\n\nSee you tonight.')

    def test_odd_case_folding_never_raises(self):
        from whisper_key.dictation_cleanup import apply_list_formatting
        from whisper_key.snippets import expand_snippets
        self.assertEqual(apply_list_formatting('FİRST, milk. second, eggs.'), 'FİRST, milk. second, eggs.')
        expand_snippets('say fİve now', [{'trigger': 'five', 'expansion': '5'}])

    def test_snippet_keeps_sentence_punctuation_mid_text(self):
        from whisper_key.snippets import expand_snippets
        text, _ = expand_snippets('Send it to my email, then call me. My email.',
                                  [{'trigger': 'my email', 'expansion': 'me@x.com'}])
        self.assertEqual(text, 'Send it to me@x.com, then call me. me@x.com')

    def test_lowercase_keeps_contracted_i_and_multiword_terms(self):
        from whisper_key.dictation_cleanup import apply_lowercase
        self.assertEqual(apply_lowercase("I'm sure Rohit Burani and I'll Go", protected=['Rohit Burani']),
                         "I'm sure Rohit Burani and I'll go")

    def test_settings_save_keeps_custom_styles_and_corrections(self):
        reimport_under(self, fake_platform_modules())  # config_manager imports the platform layer
        from whisper_key.config_manager import _compute_overrides
        defaults = {'postprocess': {'styles': {}, 'corrections': {}, 'style': ''}}
        user = {'postprocess': {'styles': {'shouty': {'capitalize_first': True}},
                                'corrections': {'CAPEX': ['cap x']}, 'style': 'shouty'}}
        kept = _compute_overrides(user, defaults)['postprocess']
        self.assertIn('shouty', kept['styles'])
        self.assertIn('CAPEX', kept['corrections'])

    def test_verbatim_keeps_spoken_formatting(self):
        from whisper_key.styles import resolve_style
        self.assertNotIn('inline_formatting', resolve_style('verbatim'),
                         '"new line" / "comma" must keep working in code editors')

    def test_specific_app_rules_come_before_title_matches(self):
        from ruamel.yaml import YAML
        rules = YAML().load((ROOT / 'src' / 'whisper_key' / 'app_rules.defaults.yaml').read_text(encoding='utf-8'))['rules']
        order = [r['match'][0] for r in rules]
        self.assertLess(order.index('code.exe'), order.index('slack.exe'),
                        'a VS Code window titled "slack_bot.py" must not auto-send')
        self.assertLess(order.index('code.exe'), order.index('outlook.exe'))

    # --- Hands-free lock vs a stop key inside the record chord ---
    def _latch(self, recording=True):
        from whisper_key.hotkey_gestures import TapLatch
        now = [0.0]
        events = []

        class FakeTimer:
            def __init__(self, seconds, callback):
                self.callback = callback

            def cancel(self):
                pass
        latch = TapLatch(start=lambda: events.append('start'), stop=lambda: events.append('stop'),
                         window_ms=400, is_recording=lambda: recording,
                         clock=lambda: now[0], timer_factory=FakeTimer)
        return latch, events, now

    def test_stop_key_is_ignored_while_the_second_tap_begins(self):
        latch, events, now = self._latch()
        latch.press(); now[0] = 0.1; latch.release()
        now[0] = 0.2
        self.assertTrue(latch.intercept_stop_key(), 'Ctrl of the 2nd Ctrl+Win tap must not stop')
        latch.press()
        self.assertEqual(latch.state, latch.LATCHED)

    def test_stop_key_ends_a_lock_without_restarting(self):
        latch, events, now = self._latch()
        latch.state = latch.LATCHED
        self.assertFalse(latch.intercept_stop_key(), 'a real stop while locked')
        now[0] = 0.05
        latch.press()                    # the chord completing right after Ctrl
        self.assertEqual(events, [], 'must not start a junk recording')
        now[0] = 5.0
        latch.press()
        self.assertEqual(events, ['start'], 'later presses work normally')

    # --- Paste-last honours app rules ---
    def _paste_sm(self, rule):
        import unittest.mock as mock
        helper = WisprStyleFeatureTests('test_paste_last_retypes_without_auto_send')
        helper.addCleanup = self.addCleanup
        helper.skipTest = self.skipTest
        sm = helper._state_manager(last='rm -rf build\n')
        sm.app_rules = mock.Mock()
        sm.app_rules.match_for_foreground.return_value = rule
        return sm

    def test_paste_last_skips_suppressed_apps(self):
        sm = self._paste_sm({'match': ['1password.exe'], 'suppress': True})
        self.assertFalse(sm.paste_last_transcription())
        sm.clipboard_manager.deliver_transcription.assert_not_called()
        sm.clipboard_manager.copy_text.assert_not_called()

    def test_paste_last_only_copies_in_copy_only_apps(self):
        sm = self._paste_sm({'match': ['wt.exe'], 'auto_paste': False})
        self.assertTrue(sm.paste_last_transcription())
        sm.clipboard_manager.deliver_transcription.assert_not_called()
        sm.clipboard_manager.copy_text.assert_called_once()

    # --- Whisper mode config is validated, and boosts after the trims ---
    def test_whisper_mode_config_is_validated(self):
        helper = WisprStyleFeatureTests('test_paste_last_retypes_without_auto_send')
        helper.addCleanup = self.addCleanup
        helper.skipTest = self.skipTest
        helper._import_app_modules()
        from whisper_key.audio_recorder import AudioRecorder
        parse = AudioRecorder._parse_whisper_mode
        self.assertIsNone(parse(True))
        self.assertIsNone(parse({'enabled': False}))
        self.assertIsNone(parse({'enabled': 'no'}), 'YAML 1.2 "no" is a string, not an opt-in')
        self.assertEqual(parse({'enabled': True, 'max_gain': '8x'}), 8.0)
        self.assertEqual(parse({'enabled': True, 'max_gain': 4}), 4.0)

    def test_whisper_mode_boosts_after_silence_trimming(self):
        source = (ROOT / 'src' / 'whisper_key' / 'audio_recorder.py').read_text(encoding='utf-8')
        body = source[source.index('def _build_audio_array'):source.index('def _parse_whisper_mode')]
        self.assertLess(body.index('_trim_trailing_silence(audio_array)'), body.index('boost_quiet_audio('),
                        'a boosted noise floor would defeat the anti-hallucination trims')

    def test_settings_window_tolerates_non_mapping_sections(self):
        get_value = ui_module(self, 'pages.settings').get_value
        config = {'audio': {'whisper_mode': 'yes'}, 'postprocess': None}
        self.assertFalse(get_value(config, 'audio.whisper_mode.enabled', False))
        self.assertEqual(get_value(config, 'postprocess.ollama.model', 'x'), 'x')

    def test_bad_numeric_hotkey_setting_falls_back(self):
        source = (ROOT / 'src' / 'whisper_key' / 'main.py').read_text(encoding='utf-8')
        self.assertIn("_int_setting(hotkey_config.get('double_tap_window_ms'), 400)", source)

    def test_yaml_no_means_off(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('first, milk. second, eggs', {'list_formatting': 'no'}),
                         'first, milk. second, eggs')
        self.assertEqual(postprocess('first, milk. second, eggs', {'list_formatting': 'yes'}),
                         '1. Milk\n2. Eggs')
        self.assertEqual(postprocess('hello', {'capitalize_first': True}), 'Hello')


# ── Layered defaults (0.21.0) ────────────────────────────────────────────────
# Until 0.21 each of app_rules / commands / transforms / profiles was copied out
# of the package once, on first launch, and never touched again. Every later
# improvement to a shipped file reached new installs only: a machine set up in
# May still had May's rules eleven releases on, including the ordering bug that
# let a code editor showing "slack_bot.py" match the chat rule and auto-send.
# The shipped entries now load from the package every time, and the user's file
# holds only their own entries plus per-id overrides.
class LayeredDefaultsTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp(prefix='wl-layer-'))

    def _read(self, name):
        from ruamel.yaml import YAML
        with open(self.dir / name, encoding='utf-8') as f:
            return YAML().load(f) or {}

    def _write(self, name, text):
        (self.dir / name).write_text(text, encoding='utf-8')

    # A user file in the pre-0.21 shape: a full copy of the defaults as they
    # were, chat rules ahead of code editors, and no styles.
    def _write_old_app_rules(self):
        self._write('app_rules.yaml', (
            'rules:\n'
            '  - match: ["slack.exe", "discord.exe", "telegram.exe", "whatsapp.exe", "Slack", "Discord"]\n'
            '    auto_send: true\n'
            '    initial_prompt: "Casual chat message. Conversational tone."\n'
            '  - match: ["code.exe", "cursor.exe", "windsurf.exe", "rider64.exe", "pycharm64.exe", "idea64.exe"]\n'
            '    auto_paste: false\n'
            '    initial_prompt: "Programming context. Identifiers, snake_case, camelCase, file paths, regex."\n'
            '  - match: ["mytool.exe"]\n'
            '    suppress: true\n'))

    def _load_rules(self):
        import unittest.mock as mock
        import whisper_key.app_rules as ar
        with mock.patch.object(ar, 'get_user_app_data_path', return_value=str(self.dir)):
            return ar.AppRules().rules

    def test_shipped_rules_load_with_no_user_file(self):
        rules = self._load_rules()
        self.assertEqual([r.get('id') for r in rules],
                         ['password-managers', 'terminals', 'code-editors',
                          'chat-apps', 'email-clients'])
        self.assertEqual(self._read('app_rules.yaml').get('rules'), [],
                         'a fresh user file must start empty, not as a copy of the defaults')

    def test_every_shipped_rule_has_an_id(self):
        # An id-less shipped rule could never be overridden or disabled, and a
        # migration would keep re-adding the user's copy of it as a duplicate.
        from ruamel.yaml import YAML
        path = ROOT / 'src' / 'whisper_key' / 'app_rules.defaults.yaml'
        with open(path, encoding='utf-8') as f:
            shipped = YAML().load(f)['rules']
        ids = [r.get('id') for r in shipped]
        self.assertTrue(all(ids), f'shipped rule without an id: {ids}')
        self.assertEqual(len(ids), len(set(ids)), f'duplicate shipped ids: {ids}')

    def test_editors_are_matched_before_chat(self):
        # The slack_bot.py bug: window titles match by substring, so the code
        # editor rule has to come first.
        ids = [r.get('id') for r in self._load_rules()]
        self.assertLess(ids.index('code-editors'), ids.index('chat-apps'))

    def test_old_file_gains_later_shipped_rules_and_order(self):
        self._write_old_app_rules()
        rules = self._load_rules()
        ids = [r.get('id') for r in rules]
        self.assertIn('email-clients', ids, 'a rule added after the user first launched')
        self.assertLess(ids.index('code-editors'), ids.index('chat-apps'))
        editors = next(r for r in rules if r.get('id') == 'code-editors')
        self.assertEqual(editors.get('style'), 'verbatim',
                         'a key added to a shipped rule after the copy was made')

    def test_migration_keeps_the_users_own_rule_and_drops_the_copies(self):
        self._write_old_app_rules()
        rules = self._load_rules()
        own = [r for r in rules if not r.get('id')]
        self.assertEqual([r['match'] for r in own], [['mytool.exe']])
        self.assertEqual(self._read('app_rules.yaml').get('rules'),
                         [{'match': ['mytool.exe'], 'suppress': True}],
                         'unedited copies of shipped rules should not survive migration')

    def test_migration_backs_up_the_original(self):
        self._write_old_app_rules()
        before = (self.dir / 'app_rules.yaml').read_text(encoding='utf-8')
        self._load_rules()
        backups = list(self.dir.glob('app_rules.yaml.*.bak'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding='utf-8'), before)

    def test_migration_runs_once(self):
        self._write_old_app_rules()
        first = self._load_rules()
        second = self._load_rules()
        self.assertEqual([r.get('id') for r in first], [r.get('id') for r in second])
        self.assertEqual(len(list(self.dir.glob('*.bak'))), 1)

    def test_an_edited_shipped_rule_becomes_an_override(self):
        # Only the edited key is kept, so every other key keeps following the
        # shipped rule as it changes.
        self._write('app_rules.yaml', (
            'rules:\n'
            '  - match: ["outlook.exe", "thunderbird.exe", "Mail"]\n'
            '    style: casual\n'
            '    initial_prompt: "Professional email body. Polite, clear sentences."\n'))
        rules = self._load_rules()
        self.assertEqual(self._read('app_rules.yaml')['rules'],
                         [{'id': 'email-clients', 'style': 'casual'}])
        email = next(r for r in rules if r.get('id') == 'email-clients')
        self.assertEqual(email['style'], 'casual')
        self.assertEqual(email['match'], ['outlook.exe', 'thunderbird.exe', 'Mail'])

    def test_user_rules_are_matched_before_shipped_rules(self):
        self._write('app_rules.yaml',
                    'format: 2\nrules:\n  - match: ["code.exe"]\n    style: casual\n')
        rules = self._load_rules()
        self.assertEqual(rules[0]['match'], ['code.exe'])
        self.assertEqual(rules[0]['style'], 'casual')

    def test_disabled_drops_a_shipped_rule(self):
        self._write('app_rules.yaml',
                    'format: 2\nrules:\n  - id: terminals\n    disabled: true\n')
        rules = self._load_rules()
        self.assertNotIn('terminals', [r.get('id') for r in rules])
        self.assertTrue(all('disabled' not in r for r in rules))

    def test_override_inherits_the_keys_it_does_not_set(self):
        self._write('app_rules.yaml',
                    'format: 2\nrules:\n  - id: chat-apps\n    auto_send: false\n')
        chat = next(r for r in self._load_rules() if r.get('id') == 'chat-apps')
        self.assertIs(chat['auto_send'], False)
        self.assertEqual(chat['style'], 'casual')
        self.assertIn('slack.exe', chat['match'])

    def test_a_broken_package_falls_back_to_the_user_file(self):
        # Losing the shipped file must not throw the user's own rules away.
        import unittest.mock as mock
        import whisper_key.defaults_merge as dm
        self._write('app_rules.yaml', 'format: 2\nrules:\n  - match: ["mytool.exe"]\n')
        with mock.patch.object(dm, 'resolve_asset_path', return_value=str(self.dir / 'nope.yaml')):
            merged, _ = dm.load_layered('nope.yaml', self.dir / 'app_rules.yaml',
                                        'rules', '', id_key='id')
        self.assertEqual(merged, [{'match': ['mytool.exe']}])

    def test_profiles_active_falls_back_to_the_shipped_default(self):
        import unittest.mock as mock
        import whisper_key.profiles as pf
        with mock.patch.object(pf, 'get_user_app_data_path', return_value=str(self.dir)):
            manager = pf.ProfileManager(config_manager=mock.MagicMock())
        self.assertEqual(manager.active, 'dictation')
        self.assertEqual(sorted(manager.profiles),
                         ['chat', 'code', 'dictation', 'notes', 'translate'])

    def test_profiles_migration_preserves_the_active_choice(self):
        import unittest.mock as mock
        import whisper_key.profiles as pf
        self._write('profiles.yaml',
                    'active: code\nprofiles:\n  code:\n    description: Mine\n')
        with mock.patch.object(pf, 'get_user_app_data_path', return_value=str(self.dir)):
            manager = pf.ProfileManager(config_manager=mock.MagicMock())
        self.assertEqual(manager.active, 'code')
        self.assertEqual(manager.profiles['code']['description'], 'Mine')
        self.assertIn('overrides', manager.profiles['code'], 'the shipped body should survive')

    def test_transform_override_inherits_the_prompt(self):
        import unittest.mock as mock
        try:
            import whisper_key.transforms as tr
        except ImportError as e:
            self.skipTest(f'transforms needs deps the lean env lacks: {e}')
        self._write('transforms.yaml',
                    'format: 2\ntransforms:\n  - name: polish\n    hotkey: "win+alt+9"\n'
                    '  - name: expand\n    disabled: true\n')
        with mock.patch.object(tr, 'get_user_app_data_path', return_value=str(self.dir)):
            manager = tr.TransformsManager()
        names = [t.get('name') for t in manager.transforms]
        self.assertNotIn('expand', names)
        polish = next(t for t in manager.transforms if t['name'] == 'polish')
        self.assertEqual(polish['hotkey'], 'win+alt+9')
        self.assertTrue(polish.get('prompt'), 'the shipped prompt should still be there')

    def test_a_null_action_lets_an_override_swap_a_commands_action(self):
        # The merge keeps the shipped `hotkey` key, so clearing it has to mean
        # "no action here" to both the validator and the dispatcher.
        import unittest.mock as mock
        reimport_under(self, fake_platform_modules())
        try:
            import whisper_key.voice_commands as vc
        except ImportError as e:
            self.skipTest(f'voice_commands needs deps the lean env lacks: {e}')
        self._write('commands.yaml',
                    'format: 2\ncommands:\n  - trigger: "maximize"\n'
                    '    hotkey: null\n    type: "maximised"\n')
        with mock.patch.object(vc, 'get_user_app_data_path', return_value=str(self.dir)):
            manager = vc.VoiceCommandManager(enabled=True)
        swapped = next(c for c in manager.commands if c.get('trigger') == 'maximize')
        self.assertIsNone(swapped['hotkey'])
        self.assertEqual(swapped['type'], 'maximised')

    def test_dispatcher_tests_action_values_not_key_presence(self):
        source = (ROOT / 'src' / 'whisper_key' / 'voice_commands.py').read_text(encoding='utf-8')
        body = source[source.index('def _execute_action'):]
        body = body[:body.index('def ', 10)]
        for key in ('run', 'hotkey', 'type', 'rephrase'):
            self.assertIn("command.get('" + key + "') is not None", body,
                          f"a cleared '{key}' would still be dispatched")

    def test_doctor_reports_the_effective_counts(self):
        # The user file holds overrides only, so counting its entries would tell
        # someone they have 0 rules while five are in force.
        source = (ROOT / 'src' / 'whisper_key' / 'doctor.py').read_text(encoding='utf-8')
        self.assertIn('rules in effect', source)
        self.assertIn('Voice commands in effect', source)

    def test_an_edited_match_list_overrides_instead_of_duplicating(self):
        # Dropping an app from a shipped rule has to actually drop it. If the
        # edited rule were kept as a separate one, the shipped rule would sit
        # behind it and go on auto-sending in the app that was removed.
        self._write('app_rules.yaml',
                    'rules:' + LF +
                    '  - match: ["slack.exe", "telegram.exe"]' + LF +
                    '    auto_send: true' + LF)
        rules = self._load_rules()
        chat = [r for r in rules if r.get('id') == 'chat-apps']
        self.assertEqual(len(chat), 1, 'the edited rule and the shipped one both loaded')
        self.assertEqual(chat[0]['match'], ['slack.exe', 'telegram.exe'])
        self.assertEqual([r for r in rules if not r.get('id')], [],
                         'it should have become an override, not a rule of its own')
        import whisper_key.app_rules as ar
        matcher = ar.AppRules._matches
        self.assertFalse(any(matcher(None, r, 'discord.exe', '') for r in rules),
                         'discord was removed from the list but still matches')
        self.assertTrue(any(matcher(None, r, 'slack.exe', '') for r in rules))

    def test_broken_user_yaml_is_never_overwritten(self):
        # A typo in their file must not read as "no entries" and trigger the
        # migration, which would rewrite what they were in the middle of
        # editing. The app runs on the shipped rules until they fix it.
        broken = 'rules:' + LF + '  - match: ["a.exe"' + LF + '    style: casual' + LF
        self._write('app_rules.yaml', broken)
        rules = self._load_rules()
        self.assertEqual([r.get('id') for r in rules],
                         ['password-managers', 'terminals', 'code-editors',
                          'chat-apps', 'email-clients'])
        self.assertEqual((self.dir / 'app_rules.yaml').read_text(encoding='utf-8'), broken)
        self.assertEqual(list(self.dir.glob('*.bak')), [])

    def test_broken_package_hands_back_the_right_container(self):
        # A list-shaped section must not come back as a dict just because the
        # shipped file is unreadable: the callers iterate it.
        import unittest.mock as mock
        import whisper_key.defaults_merge as dm
        missing = str(self.dir / 'nope.yaml')
        with mock.patch.object(dm, 'resolve_asset_path', return_value=missing):
            commands, _ = dm.load_layered('nope.yaml', self.dir / 'commands.yaml',
                                          'commands', '', id_key='trigger')
            profiles, _ = dm.load_layered('nope.yaml', self.dir / 'profiles.yaml',
                                          'profiles', '', mapping=True)
        self.assertEqual(commands, [])
        self.assertEqual(profiles, {})

    def test_a_corrupt_shipped_file_does_not_crash_the_loader(self):
        import unittest.mock as mock
        import whisper_key.defaults_merge as dm
        bad = self.dir / 'bad.defaults.yaml'
        bad.write_text('rules:' + LF + '  - match: ["a.exe"' + LF, encoding='utf-8')
        self._write('app_rules.yaml', 'format: 2' + LF + 'rules: []' + LF)
        with mock.patch.object(dm, 'resolve_asset_path', return_value=str(bad)):
            merged, _ = dm.load_layered('bad.defaults.yaml', self.dir / 'app_rules.yaml',
                                        'rules', '', id_key='id')
        self.assertEqual(merged, [])


class DefaultInputFollowTests(unittest.TestCase):
    """The mic follows the OS default after a dock switch or wake-up at another desk."""

    # A StateManager with heavy deps faked; `default_id` is what Core Audio reports.
    def _state_manager(self, input_device='default', state='idle', capturing=True):
        import unittest.mock as mock
        try:
            import numpy  # noqa: F401  (must predate the sys.modules snapshot)
        except ImportError:
            self.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('PIL', 'PIL.Image', 'PIL.ImageDraw', 'pystray', 'sounddevice', 'soxr',
                     'faster_whisper', 'playsound3'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        from whisper_key.state_manager import StateManager
        import whisper_key.state_manager as state_manager_module
        sm = StateManager.__new__(StateManager)
        sm.logger = __import__('logging').getLogger('test')
        sm.config_manager = mock.Mock()
        sm.config_manager.get_setting = lambda section, key: input_device
        sm.audio_recorder = mock.Mock()
        sm.audio_recorder.is_capturing = lambda: capturing
        sm.audio_recorder.stream_is_stalled = lambda: False   # healthy unless a test says otherwise
        sm.is_paused = False
        sm.get_current_state = lambda: state
        sm._rebind_to_default_input = mock.Mock()
        self.endpoints = state_manager_module.audio_endpoints
        return sm

    def test_rebinds_when_the_default_mic_changes(self):
        sm = self._state_manager()
        self.endpoints.get_default_input_id = lambda: 'headset'
        self.assertEqual(sm._follow_default_input('webcam'), 'headset')
        sm._rebind_to_default_input.assert_called_once()

    def test_leaves_an_unchanged_working_mic_alone(self):
        sm = self._state_manager()
        self.endpoints.get_default_input_id = lambda: 'webcam'
        self.assertEqual(sm._follow_default_input('webcam'), 'webcam')
        sm._rebind_to_default_input.assert_not_called()

    # A stream that stopped calling back (headset off and on, #61) is dead too.
    def test_rebinds_when_the_capture_stream_stalled(self):
        sm = self._state_manager()
        sm.audio_recorder.stream_is_stalled = lambda: True
        self.endpoints.get_default_input_id = lambda: 'webcam'
        sm._follow_default_input('webcam')
        sm._rebind_to_default_input.assert_called_once()

    def test_rebinds_when_the_capture_stream_died(self):
        sm = self._state_manager(capturing=False)
        self.endpoints.get_default_input_id = lambda: 'webcam'
        sm._follow_default_input('webcam')
        sm._rebind_to_default_input.assert_called_once()

    def test_waits_while_recording_and_retries_later(self):
        sm = self._state_manager(state='recording')
        self.endpoints.get_default_input_id = lambda: 'headset'
        self.assertEqual(sm._follow_default_input('webcam'), 'webcam', 'change stays pending')
        sm._rebind_to_default_input.assert_not_called()

    def test_explicitly_chosen_mic_is_not_followed(self):
        sm = self._state_manager(input_device=3)
        self.endpoints.get_default_input_id = lambda: 'headset'
        sm._follow_default_input('webcam')
        sm._rebind_to_default_input.assert_not_called()

    # --- follow-through on #20 after review ---
    def test_no_mic_at_all_waits_instead_of_rebinding(self):
        # Unplugged, or none yet: rebinding would fail and log every two seconds.
        sm = self._state_manager(capturing=False)
        self.endpoints.get_default_input_id = lambda: None
        self.assertEqual(sm._follow_default_input('webcam'), 'webcam')
        sm._rebind_to_default_input.assert_not_called()

    def test_a_mic_arriving_later_is_followed(self):
        # The app started undocked with no mic (known None); the dock's arrives.
        sm = self._state_manager()
        self.endpoints.get_default_input_id = lambda: 'dock-mic'
        self.assertEqual(sm._follow_default_input(None), 'dock-mic')
        sm._rebind_to_default_input.assert_called_once()

    def test_watcher_starts_wherever_the_platform_supports_it(self):
        # Not only when a mic happens to be plugged in at launch.
        import unittest.mock as mock
        sm = self._state_manager()
        with mock.patch('threading.Thread') as thread:
            self.endpoints.is_supported = lambda: False
            sm._start_default_input_watcher()
            thread.assert_not_called()
            self.endpoints.is_supported = lambda: True
            sm._start_default_input_watcher()
            thread.assert_called_once()

    # --- pause releases the mic: a closed stream is not a dead stream ---
    def test_paused_mic_is_not_repaired_by_the_watcher(self):
        # Rebinding builds a new recorder, which would reopen the microphone
        # two seconds after the user paused to get it released.
        sm = self._state_manager(capturing=False)
        sm.is_paused = True
        self.endpoints.get_default_input_id = lambda: 'webcam'
        self.assertEqual(sm._follow_default_input('webcam'), 'webcam')
        sm._rebind_to_default_input.assert_not_called()

    def test_default_changed_during_a_pause_is_followed_after_resume(self):
        sm = self._state_manager(capturing=False)
        sm.is_paused = True
        self.endpoints.get_default_input_id = lambda: 'headset'
        known = sm._follow_default_input('webcam')
        self.assertEqual(known, 'webcam', 'the change stays pending while paused')
        sm._rebind_to_default_input.assert_not_called()
        sm.is_paused = False
        self.assertEqual(sm._follow_default_input(known), 'headset')
        sm._rebind_to_default_input.assert_called_once()


class MicReleaseOnPauseTests(unittest.TestCase):
    """Pausing releases the microphone, not only the hotkeys. An open capture
    stream keeps the OS mic indicator on and holds a Bluetooth headset in its
    telephone-quality hands-free profile for as long as the app runs."""

    def _recorder_class(self):
        try:
            import numpy  # noqa: F401  (must predate the sys.modules snapshot)
        except ImportError:
            self.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('sounddevice', 'soxr'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        from whisper_key.audio_recorder import AudioRecorder
        return AudioRecorder

    # A recorder without __init__ (which opens a real audio stream), carrying
    # only the state that release / resume / start_recording touch. The capture
    # loop is a stand-in that runs until told to stop, like the real one.
    def _recorder(self):
        import collections
        import threading
        import time
        recorder_class = self._recorder_class()
        rec = recorder_class.__new__(recorder_class)
        rec.logger = __import__('logging').getLogger('test')
        rec._buffer = collections.deque()
        rec._buffer_lock = threading.Lock()
        rec._capture_running = False
        rec._capture_thread = None
        rec._stream_error = None
        rec._stream_live = threading.Event()
        rec._stream_opening_since = None
        rec._current_level = 0.0
        rec._recording_peak = 0.0
        rec.is_recording = False
        rec.recording_start_time = None
        rec.continuous_vad = None
        rec.continuous_streaming = None
        rec._vad_blocksize = 256
        rec._recording_rate = 16000
        rec.stream_events = []
        rec.seconds_until_first_audio = 0.0  # a Bluetooth headset takes a while

        def stand_in_capture_loop():
            rec.stream_events.append('opened')
            time.sleep(rec.seconds_until_first_audio)
            rec._mark_stream_live()  # what the first audio chunk does
            while rec._capture_running:
                time.sleep(0.005)
            rec.stream_events.append('closed')
        rec._capture_loop = stand_in_capture_loop
        self.addCleanup(rec.shutdown)
        return rec

    def _wait_for(self, condition):
        import time
        deadline = time.time() + 2.0
        while not condition() and time.time() < deadline:
            time.sleep(0.005)
        self.assertTrue(condition(), 'timed out waiting for the capture thread')

    def test_release_closes_the_stream_and_resume_reopens_it(self):
        rec = self._recorder()
        rec._start_capture()
        self._wait_for(lambda: rec.stream_events == ['opened'])

        rec.release_capture()
        # Closed by the time release returns, not some time later: the caller
        # tells the user the microphone is released.
        self.assertEqual(rec.stream_events, ['opened', 'closed'])
        self.assertFalse(rec.is_capturing())
        self.assertFalse(rec._stream_live.is_set(), 'a closed stream is not live')

        rec.resume_capture()
        self._wait_for(lambda: rec.stream_events == ['opened', 'closed', 'opened'])
        self.assertTrue(rec.is_capturing())

    def test_release_drops_a_recording_in_progress(self):
        rec = self._recorder()
        rec._start_capture()
        rec.is_recording = True
        rec.recording_start_time = 123.0
        rec._buffer.append('chunk')
        rec._current_level = 0.5

        rec.release_capture()

        self.assertFalse(rec.is_recording, 'a recording flag without a stream blocks the next recording')
        self.assertEqual(len(rec._buffer), 0)
        self.assertIsNone(rec.recording_start_time)
        self.assertEqual(rec.get_current_level(), 0.0)

    def test_release_and_resume_are_safe_to_repeat(self):
        import unittest.mock as mock
        rec = self._recorder()
        rec.release_capture()  # never started: nothing to close, must not raise
        self.assertEqual(rec.stream_events, [])
        with mock.patch.object(rec, '_start_capture') as start:
            rec._capture_running = True
            rec.resume_capture()  # already capturing: no second stream
            start.assert_not_called()
            rec._capture_running = False
            rec.resume_capture()
            start.assert_called_once()

    def test_no_recording_starts_while_the_mic_is_released(self):
        import contextlib
        import io
        rec = self._recorder()
        self.assertFalse(rec.start_recording(), 'released: there is no stream to record from')
        self.assertFalse(rec.is_recording)
        rec.resume_capture()
        # Captured: start_recording() may print a waiting line with an emoji,
        # which a cp1252 Windows console can't encode.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(rec.start_recording())

    # --- a recording started right after resume waits for the microphone ---
    def test_recording_start_waits_until_the_mic_delivers_audio(self):
        # The start sound plays when start_recording() returns. If it returned
        # while the stream is still opening, the user would speak into nothing.
        import contextlib
        import io
        rec = self._recorder()
        rec.seconds_until_first_audio = 0.2
        rec.resume_capture()
        self.assertFalse(rec._stream_live.is_set(), 'still opening')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(rec.start_recording())
        self.assertTrue(rec._stream_live.is_set(), 'returned only once audio was arriving')

    def test_recording_start_does_not_wait_for_a_mic_that_will_not_come(self):
        import contextlib
        import io
        import time
        rec = self._recorder()
        rec._capture_running = True  # capture thread gave up: nothing to wait for
        started = time.time()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(rec.start_recording(), 'records anyway; the silent-mic warning tells the user')
        self.assertLess(time.time() - started, 1.0)

        # Thread alive but no audio: the wait is bounded.
        rec = self._recorder()
        rec.seconds_until_first_audio = 0.6
        rec.STREAM_OPEN_WAIT_SECONDS = 0.1
        rec.resume_capture()
        started = time.time()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(rec.start_recording())
        self.assertLess(time.time() - started, 0.5)

    def test_capture_thread_that_outlives_a_release_is_reused_not_doubled(self):
        # A stream that is slow to open cannot be stopped in time. Resuming
        # must not open a second stream next to it.
        import threading
        import time
        import unittest.mock as mock
        rec = self._recorder()
        let_go = threading.Event()
        rec._capture_loop = lambda: let_go.wait(5)  # stuck, ignores the stop flag
        self.addCleanup(let_go.set)
        rec.THREAD_JOIN_TIMEOUT = 0.05
        rec._start_capture()
        stuck_thread = rec._capture_thread

        rec.release_capture()
        self.assertIs(rec._capture_thread, stuck_thread, 'still running, so still known')

        with mock.patch.object(rec, '_start_capture') as start:
            rec.resume_capture()
            start.assert_not_called()
        self.assertTrue(rec._capture_running, 'the surviving thread carries on')

    def test_recorder_built_while_paused_does_not_open_the_mic(self):
        import unittest.mock as mock
        recorder_class = self._recorder_class()

        def no_device_lookup(recorder, device):
            recorder.device = None
            recorder.device_hostapi = None
            recorder.device_native_rate = 16000

        def build(**kwargs):
            vad_manager = mock.Mock()
            vad_manager.is_available.return_value = False
            with mock.patch.object(recorder_class, 'resolve_device', no_device_lookup), \
                 mock.patch.object(recorder_class, '_test_audio_source'), \
                 mock.patch.object(recorder_class, '_start_capture') as start:
                recorder_class(on_vad_event=lambda event: None, vad_manager=vad_manager, **kwargs)
            return start

        build(start_capture=False).assert_not_called()
        build().assert_called_once()

    # A StateManager with only what set_paused / a mic switch touch.
    def _state_manager(self):
        import threading
        import unittest.mock as mock
        try:
            import numpy  # noqa: F401  (must predate the sys.modules snapshot)
        except ImportError:
            self.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('PIL', 'PIL.Image', 'PIL.ImageDraw', 'pystray', 'sounddevice', 'soxr',
                     'faster_whisper', 'playsound3'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        from whisper_key.state_manager import StateManager
        sm = StateManager.__new__(StateManager)
        sm.logger = __import__('logging').getLogger('test')
        sm.audio_recorder = mock.Mock()
        sm.system_tray = mock.Mock()
        sm.config_manager = mock.Mock()
        sm.config_manager.config = {'audio': {}, 'hotkey': {'pause_discards_recording': False}}
        sm.config_manager.get_setting = lambda section, key: 'default'
        sm._recorder_lock = threading.RLock()
        sm.is_paused = False
        sm._known_default_input_id = 'headset'
        sm._rebind_to_default_input = mock.Mock()
        import whisper_key.state_manager as state_manager_module
        self.endpoints = state_manager_module.audio_endpoints
        self.endpoints.is_supported = lambda: True
        self.endpoints.get_default_input_id = lambda: 'headset'
        return sm

    # What happens to a recording in progress, in the order it happens.
    def _pause_mid_recording(self, discard):
        sm = self._state_manager()
        sm.config_manager.config['hotkey']['pause_discards_recording'] = discard
        order = []
        sm.audio_recorder.get_recording_status.return_value = True
        sm.audio_recorder.release_capture.side_effect = lambda: order.append('release')
        sm.cancel_active_recording = lambda: order.append('cancel')
        sm.stop_recording = lambda: order.append('stop and deliver')
        sm.set_paused(True)
        self.assertTrue(sm.is_paused)
        return order

    def test_pausing_mid_recording_delivers_what_was_said(self):
        # Ended like the stop key ends it, and before the stream closes, so
        # the pipeline gets the whole buffer.
        self.assertEqual(self._pause_mid_recording(discard=False), ['stop and deliver', 'release'])

    def test_pausing_mid_recording_can_throw_it_away_instead(self):
        self.assertEqual(self._pause_mid_recording(discard=True), ['cancel', 'release'])

    def test_pause_discard_setting_ships_off_and_rejects_non_booleans(self):
        import copy
        import logging
        from ruamel.yaml import YAML
        reimport_under(self, fake_platform_modules())
        from whisper_key.config_manager import validate_config
        with open(ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml', encoding='utf-8') as f:
            defaults = YAML().load(f)
        self.assertIs(defaults['hotkey']['pause_discards_recording'], False,
                      'by default nothing the user said is lost')
        config = copy.deepcopy(defaults)
        config['hotkey']['pause_discards_recording'] = 'yes'
        with self.assertLogs('test', level='WARNING'):
            validate_config(config, defaults, logging.getLogger('test'))
        self.assertIs(config['hotkey']['pause_discards_recording'], False)
        config['hotkey']['pause_discards_recording'] = True
        validate_config(config, defaults, logging.getLogger('test'))
        self.assertIs(config['hotkey']['pause_discards_recording'], True)

    # The pause sub-option is a Settings row of its own, always changeable:
    # the tray's pause item works without a pause hotkey, so it applies then too.
    def test_settings_offers_the_pause_suboption_and_explains_it(self):
        settings = ui_module(self, 'pages.settings')
        rows = {row[0]: row for _, section in settings.SECTIONS for row in section}
        path, label, help_text, control, _ = rows['hotkey.pause_discards_recording']
        self.assertEqual(control, 'toggle')
        # The two modes where "pause still transcribes" can surprise.
        self.assertIn('continuous mode', help_text)
        self.assertIn('command mode', help_text)
        self.assertIn('microphone', rows['hotkey.pause_hotkey'][1])

    def test_pausing_while_idle_releases_the_mic_and_resuming_reopens_it(self):
        import unittest.mock as mock
        sm = self._state_manager()
        sm.audio_recorder.get_recording_status.return_value = False
        sm.cancel_active_recording = mock.Mock()

        sm.set_paused(True)
        sm.cancel_active_recording.assert_not_called()
        sm.audio_recorder.release_capture.assert_called_once()
        sm.audio_recorder.resume_capture.assert_not_called()

        sm.set_paused(False)
        self.assertFalse(sm.is_paused)
        sm.audio_recorder.resume_capture.assert_called_once()

    # --- the default mic changed during the pause (headset switched off) ---
    def test_resume_opens_the_new_default_mic_straight_away(self):
        # Reopening the old stream would fail, and the watcher only repairs
        # while idle: the first dictation after the pause would be lost.
        sm = self._state_manager()
        self.endpoints.get_default_input_id = lambda: 'laptop-mic'
        sm.set_paused(False)
        sm._rebind_to_default_input.assert_called_once()
        sm.audio_recorder.resume_capture.assert_not_called()
        self.assertEqual(sm._known_default_input_id, 'laptop-mic',
                         'the watcher must not rebind a second time')

    def test_resume_keeps_an_explicitly_chosen_mic(self):
        sm = self._state_manager()
        sm.config_manager.get_setting = lambda section, key: 3
        self.endpoints.get_default_input_id = lambda: 'laptop-mic'
        sm.set_paused(False)
        sm._rebind_to_default_input.assert_not_called()
        sm.audio_recorder.resume_capture.assert_called_once()

    def test_resume_without_any_mic_just_reopens(self):
        sm = self._state_manager()
        self.endpoints.get_default_input_id = lambda: None
        sm.set_paused(False)
        sm._rebind_to_default_input.assert_not_called()
        sm.audio_recorder.resume_capture.assert_called_once()

    def test_pause_and_resume_say_what_happened_to_the_mic(self):
        sm = self._state_manager()
        sm.audio_recorder.get_recording_status.return_value = False
        sm.set_paused(True)
        self.assertIn('microphone released', sm.system_tray.notify.call_args.args[0])
        sm.set_paused(False)
        self.assertIn('microphone on', sm.system_tray.notify.call_args.args[0])
        # Pausing is not a state transition, so the tray has to be told.
        self.assertEqual(sm.system_tray.refresh_pause_indicator.call_count, 2)

    # --- the tray icon is grey while paused, so the state stays visible ---
    def _tray(self, paused):
        import unittest.mock as mock
        try:
            from PIL import Image
            from whisper_key.system_tray import SystemTray
            import whisper_key.system_tray as tray_module
        except Exception:
            self.skipTest('system_tray not importable on this platform')
        tray = SystemTray.__new__(SystemTray)
        tray.logger = __import__('logging').getLogger('test')
        tray.tray_config = {'tooltip': 'Whisper Local'}
        tray.state_manager = mock.Mock()
        tray.state_manager.is_hotkeys_paused.return_value = paused
        art = {'idle': Image.new('RGBA', (4, 4), (135, 128, 251, 200)),
               'recording': Image.new('RGBA', (4, 4), (244, 105, 120, 255)),
               'processing': Image.new('RGBA', (4, 4), (247, 161, 65, 255))}
        with mock.patch.object(tray_module.icons, 'get_tray_icons', return_value=dict(art)):
            tray._load_icons_to_cache()
        return tray, art

    def test_paused_icon_is_the_idle_icon_without_colour(self):
        tray, art = self._tray(paused=True)
        paused_icon = tray.icons['paused']
        self.assertEqual(paused_icon.size, art['idle'].size)
        red, green, blue, alpha = paused_icon.getpixel((0, 0))
        self.assertTrue(red == green == blue, 'no colour left')
        self.assertEqual(alpha, 200, 'shape and transparency are kept')
        self.assertEqual(art['idle'].getpixel((0, 0)), (135, 128, 251, 200), 'the idle art itself is untouched')

    def test_unreadable_icon_file_falls_back_and_paused_still_differs(self):
        # The image files are only decoded when the grey copy is made, so a
        # damaged one must land in the fallback, not stop the tray.
        import unittest.mock as mock
        tray, art = self._tray(paused=True)
        import whisper_key.system_tray as tray_module
        damaged = mock.Mock()
        damaged.convert.side_effect = OSError('image file is truncated')
        with mock.patch.object(tray_module.icons, 'get_tray_icons', return_value={'idle': damaged}), \
             self.assertLogs('test', level='ERROR'):
            tray._load_icons_to_cache()
        self.assertEqual(set(tray.icons), {'idle', 'recording', 'processing', 'paused'})
        self.assertNotEqual(tray.icons['paused'].getpixel((0, 0)), tray.icons['idle'].getpixel((0, 0)))

    def test_tray_is_grey_only_while_idle_and_paused(self):
        tray, art = self._tray(paused=True)
        self.assertIs(tray._icon_for('idle'), tray.icons['paused'])
        # A transcription still finishing when the user pauses keeps its icon.
        self.assertIs(tray._icon_for('processing'), tray.icons['processing'])
        self.assertEqual(tray._tooltip(), 'Whisper Local (paused)')

        tray, art = self._tray(paused=False)
        self.assertIs(tray._icon_for('idle'), tray.icons['idle'])
        self.assertEqual(tray._tooltip(), 'Whisper Local')

    def test_pause_refresh_redraws_the_state_the_tray_is_in(self):
        import unittest.mock as mock
        tray, art = self._tray(paused=True)
        tray.current_state = 'processing'
        tray.update_state = mock.Mock()
        tray.refresh_pause_indicator()
        tray.update_state.assert_called_once_with('processing')

    def test_switching_mics_while_paused_keeps_the_mic_closed(self):
        # The tray menu still works while paused. The new recorder must wait
        # for resume instead of opening the microphone straight away.
        import contextlib
        import io
        import unittest.mock as mock
        sm = self._state_manager()
        import whisper_key.state_manager as state_manager_module

        def switch_mic(paused):
            sm.is_paused = paused
            with mock.patch.object(state_manager_module, 'AudioRecorder') as recorder_class, \
                 contextlib.redirect_stdout(io.StringIO()):
                sm._execute_audio_device_change(3, 'Desk mic')
            return recorder_class.call_args.kwargs['start_capture'], recorder_class.return_value

        start_capture, new_recorder = switch_mic(paused=True)
        self.assertFalse(start_capture)
        # Settled again when it is swapped in, in case a pause or resume
        # landed while it was being built.
        new_recorder.release_capture.assert_called_once()
        new_recorder.resume_capture.assert_not_called()

        start_capture, new_recorder = switch_mic(paused=False)
        self.assertTrue(start_capture)
        new_recorder.resume_capture.assert_called_once()
        new_recorder.release_capture.assert_not_called()


class LoginItemRepairTests(unittest.TestCase):
    """Follow-through on #19: a macOS LaunchAgent written before the launcher
    existed runs Python directly and exits at every login. It is rewritten to go
    through the launcher, once, and only when the tools to build one exist."""

    LAUNCHER = ('Library', 'Application Support', 'Whisper Local', 'Whisper Local.app',
                'Contents', 'MacOS', 'Whisper Local')

    def _home_with_agent(self, home, args):
        import plistlib
        path = home / 'Library' / 'LaunchAgents' / 'com.drajb.whisper-local.plist'
        path.parent.mkdir(parents=True)
        with open(path, 'wb') as f:
            plistlib.dump({'Label': 'com.drajb.whisper-local', 'ProgramArguments': args}, f)
        return path

    def _repair(self, args=None, tools_present=True):
        import tempfile
        import unittest.mock as mock
        from whisper_key import autostart
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            launcher = home.joinpath(*self.LAUNCHER)
            path = self._home_with_agent(home, args) if args is not None else None

            # What a real _mac_enable() does once the launcher builds: point the
            # agent at it.
            def fake_enable():
                import plistlib
                with open(path, 'wb') as f:
                    plistlib.dump({'ProgramArguments': [str(launcher)]}, f)
                return True

            with mock.patch.object(Path, 'home', return_value=home), \
                 mock.patch.object(autostart, '_mac_run',
                                   return_value=mock.Mock(returncode=0 if tools_present else 1)) as run, \
                 mock.patch.object(autostart, '_mac_enable', side_effect=fake_enable) as enable:
                result = autostart._mac_repair_if_broken()
            return result, enable.call_count, run.call_count

    def test_python_agent_is_rewritten_when_the_tools_exist(self):
        repaired, enabled, _ = self._repair(['/usr/bin/python3', '-m', 'whisper_key.main'])
        self.assertTrue(repaired)
        self.assertEqual(enabled, 1)

    def test_python_agent_is_left_alone_without_the_tools(self):
        # Rewriting it would only produce the same Python command, and a warning
        # on every launch.
        repaired, enabled, _ = self._repair(['/usr/bin/python3', '-m', 'whisper_key.main'],
                                            tools_present=False)
        self.assertFalse(repaired)
        self.assertEqual(enabled, 0)

    def test_launcher_agent_is_not_touched(self):
        import tempfile
        home_marker = Path(tempfile.gettempdir())  # any path; replaced per call below
        launcher_args = [str(home_marker.joinpath(*self.LAUNCHER))]
        # The agent must name the launcher under the SAME home the test fakes,
        # so build the args inside _repair's home by passing a sentinel and
        # rewriting: simplest is to run the real check with a matching home.
        import unittest.mock as mock
        from whisper_key import autostart
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            self._home_with_agent(home, [str(home.joinpath(*self.LAUNCHER))])
            with mock.patch.object(Path, 'home', return_value=home), \
                 mock.patch.object(autostart, '_mac_run') as run, \
                 mock.patch.object(autostart, '_mac_enable') as enable:
                self.assertFalse(autostart._mac_repair_if_broken())
            run.assert_not_called()
            enable.assert_not_called()

    # --- #71: launchers from 0.24.1 were signed without the microphone ---
    # entitlement, so at login the mic recorded silence. Startup rebuilds such
    # a launcher once, and only one built for this same install.
    def _repair_existing_launcher(self, record_text):
        import tempfile
        import unittest.mock as mock
        from whisper_key import autostart
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            self._home_with_agent(home, [str(home.joinpath(*self.LAUNCHER))])
            with mock.patch.object(Path, 'home', return_value=home):
                text = record_text(autostart, autostart._launch_command())
                if text is not None:
                    record = autostart._mac_launcher_record()
                    record.parent.mkdir(parents=True, exist_ok=True)
                    record.write_text(text)
                with mock.patch.object(autostart, '_mac_build_launcher', return_value='/launcher') as build, \
                     mock.patch.object(autostart, '_mac_run') as run:
                    result = autostart._mac_repair_if_broken()
            return result, build.call_count, run.call_count

    def test_launcher_without_the_microphone_is_rebuilt_once(self):
        old = lambda autostart, command: autostart._mac_launcher_fingerprint(command, with_entitlements=False)
        repaired, built, _ = self._repair_existing_launcher(old)
        self.assertTrue(repaired)
        self.assertEqual(built, 1)

    def test_current_launcher_is_left_alone_without_spawning_anything(self):
        current = lambda autostart, command: autostart._mac_launcher_fingerprint(command)
        repaired, built, ran = self._repair_existing_launcher(current)
        self.assertFalse(repaired)
        self.assertEqual((built, ran), (0, 0))

    def test_launcher_built_for_another_install_is_not_retargeted(self):
        other = lambda autostart, command: autostart._mac_launcher_fingerprint(
            ['/opt/other/python3', '-m', 'whisper_key.main'], with_entitlements=False)
        repaired, built, _ = self._repair_existing_launcher(other)
        self.assertFalse(repaired)
        self.assertEqual(built, 0)

    def test_no_agent_means_nothing_to_repair(self):
        repaired, enabled, ran = self._repair(args=None)
        self.assertFalse(repaired)
        self.assertEqual(enabled, 0)
        self.assertEqual(ran, 0)

    def test_repair_is_wired_into_startup(self):
        source = (ROOT / 'src' / 'whisper_key' / 'autostart.py').read_text(encoding='utf-8')
        body = source[source.index('def repair_if_broken'):]
        self.assertIn('_mac_repair_if_broken()', body[:400],
                      'repair_if_broken() must dispatch to the macOS repair')


# ── October review ───────────────────────────────────────────────────────────
# A full pass over the product after 0.21.0: threading of the transcription
# pipeline, platform chords, startup time, the cleanup level, and history
# retention. Each test names the defect it pins.
class OctoberReviewTests(unittest.TestCase):

    def _source(self, rel):
        return (ROOT / 'src' / 'whisper_key' / rel).read_text(encoding='utf-8')

    # --- the copy/paste chord is Command on a Mac, not Control ---
    def test_copy_and_paste_chords_come_from_the_platform_layer(self):
        mac = self._source('platform/macos/keyboard.py')
        win = self._source('platform/windows/keyboard.py')
        self.assertIn("send_hotkey('cmd', 'c')", mac)
        self.assertIn("send_hotkey('cmd', 'v')", mac)
        self.assertIn("send_hotkey('ctrl', 'c')", win)
        self.assertIn("send_hotkey('ctrl', 'v')", win)
        state = self._source('state_manager.py')
        self.assertNotIn("send_hotkey('ctrl', 'c')", state,
                         'rephrase/selection-grab sent Control-C on macOS, which copies nothing')
        self.assertNotIn("send_hotkey('ctrl', 'v')", state)
        self.assertIn('kb.send_copy()', state)
        self.assertIn('kb.send_paste()', state)

    # --- the transcription never runs on the caller's thread ---
    def _bare_state_manager(self):
        import unittest.mock as mock
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('PIL', 'PIL.Image', 'PIL.ImageDraw', 'pystray', 'sounddevice', 'soxr',
                     'faster_whisper', 'faster_whisper.utils', 'playsound3'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        import threading
        from whisper_key.state_manager import StateManager
        sm = StateManager.__new__(StateManager)
        sm.logger = __import__('logging').getLogger('test')
        sm._state_lock = threading.Lock()
        sm._recorder_lock = threading.RLock()
        sm.is_processing = False
        sm.audio_recorder = mock.Mock()
        sm._clear_streaming_display = lambda: None
        return sm

    def test_stop_recording_returns_before_the_transcription_finishes(self):
        # On Windows the hotkey backend calls back from its polling thread; a
        # transcription run inline there left every hotkey dead until it ended.
        import threading
        sm = self._bare_state_manager()
        sm.audio_recorder.get_recording_status.return_value = True
        sm.audio_recorder.stop_recording.return_value = object()
        pipeline_may_finish = threading.Event()
        pipeline_started = threading.Event()

        def slow_pipeline(audio, use_auto_enter=False):
            pipeline_started.set()
            pipeline_may_finish.wait(timeout=5)
        sm._transcription_pipeline = slow_pipeline

        self.assertTrue(sm.stop_recording())
        self.assertTrue(pipeline_started.wait(timeout=2), 'the pipeline never started')
        self.assertTrue(sm.is_processing, 'busy from the moment the key is released')
        self.assertFalse(pipeline_may_finish.is_set(), 'stop_recording() waited for it')
        pipeline_may_finish.set()

    def test_every_pipeline_entry_point_hands_off_to_a_thread(self):
        state = self._source('state_manager.py')
        for method in ('def handle_max_recording_duration_reached', 'def handle_vad_event',
                       'def stop_recording'):
            body = state[state.index(method):]
            body = body[:body.index('\n    def ', 10)]
            self.assertIn('_run_pipeline_async(', body, method)
            self.assertNotIn('self._transcription_pipeline(', body, method)

    def test_recorder_swaps_and_recording_starts_share_a_lock(self):
        state = self._source('state_manager.py')
        self.assertIn('self._recorder_lock = threading.RLock()', state)
        for method in ('def _begin_recording', 'def _rebind_to_default_input',
                       'def _execute_audio_device_change', 'def stop_recording'):
            body = state[state.index(method):]
            body = body[:body.index('\n    def ', 10)]
            self.assertIn('with self._recorder_lock:', body, method)

    # --- a silent mic says so, with where to look ---
    def test_silent_recording_is_remembered_for_the_pipeline(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('sounddevice', 'soxr'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        from whisper_key.audio_recorder import AudioRecorder
        rec = AudioRecorder.__new__(AudioRecorder)
        rec.logger = __import__('logging').getLogger('test')
        rec._needs_resampling_cached = False
        rec._noise_suppression_config = {}
        rec._whisper_mode_gain = None
        rec.sample_rate = 16000
        rec._recording_rate = 16000
        rec.last_recording_was_silent = False
        import io, contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            rec._build_audio_array([np.zeros((1600, 1), dtype=np.float32)] * 10)
            self.assertTrue(rec.last_recording_was_silent)
            loud = np.zeros((1600, 1), dtype=np.float32); loud[100] = 0.5
            rec._build_audio_array([loud] * 10)
            self.assertFalse(rec.last_recording_was_silent)

    def test_silent_mic_message_names_the_permission_setting(self):
        state = self._source('state_manager.py')
        self.assertIn('last_recording_was_silent', state)
        self.assertIn('Privacy', state)

    # --- clipboard restore must not wipe a non-text clipboard ---
    def test_clipboard_restore_skips_an_unreadable_original(self):
        import unittest.mock as mock
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        cm = cmod.ClipboardManager.__new__(cmod.ClipboardManager)
        cm.logger = __import__('logging').getLogger('test')
        cm.paste_preserve_clipboard = True
        cm.paste_pre_paste_delay = 0
        cm.paste_clipboard_restore_delay = 0
        cm.paste_keys = ['ctrl', 'v']
        cm._clipboard_test_pending = False
        copies = []
        fake_clip = mock.Mock()
        fake_clip.paste.return_value = ''          # an image on the clipboard reads as ''
        fake_clip.copy.side_effect = copies.append
        import io, contextlib
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard'), contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cm._clipboard_paste('dictated words'))
        self.assertEqual(copies, ['dictated words'],
                         "restoring '' would have wiped the user's image")

    # --- cleanup levels ---
    def _cfg(self, **over):
        base = {'cleanup': 'light', 'strip_filler_words': None, 'remove_repeated_words': None,
                'voice_editing': None, 'backtrack': {'enabled': None, 'cues': ['actually']},
                'smart_formatting': {'times': None, 'emails': None, 'urls': None}}
        base.update(over)
        return base

    def test_light_cleanup_drops_stutters_and_fillers_only(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('um I I think at 2, actually 3', self._cfg()),
                         'I think at 2, actually 3')

    def test_medium_cleanup_adds_editing_commands(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('um I I think at 2, actually 3', self._cfg(cleanup='medium')),
                         'I think at 3')
        self.assertEqual(postprocess('book it, scratch that, cancel it', self._cfg(cleanup='medium')),
                         'cancel it')

    def test_high_cleanup_adds_smart_formatting(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('mail john at example dot com at 3 pm', self._cfg(cleanup='high')),
                         'mail john@example.com at 3 PM')

    def test_no_cleanup_types_what_was_heard(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('um I I think', self._cfg(cleanup='none')), 'um I I think')

    def test_an_explicit_toggle_wins_over_its_level(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('um I think', self._cfg(strip_filler_words=False)), 'um I think')
        self.assertEqual(postprocess('at 2, actually 3', self._cfg(backtrack={'enabled': True})),
                         'at 3', 'a pinned true applies even at light')

    def test_custom_backtrack_cues_survive_the_level(self):
        from whisper_key.text_postprocess import postprocess
        cfg = self._cfg(cleanup='medium', backtrack={'enabled': None, 'cues': ['scrap that']})
        self.assertEqual(postprocess('at 2, scrap that 3', cfg), 'at 3')
        self.assertEqual(postprocess('at 2, actually 3', cfg), 'at 2, actually 3',
                         'the default cue list must not come back')

    def test_unknown_cleanup_level_falls_back_to_light(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('um I I think', self._cfg(cleanup='maximum')), 'I think')

    def test_shipped_defaults_leave_cleanup_toggles_to_the_level(self):
        from ruamel.yaml import YAML
        with open(ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml', encoding='utf-8') as f:
            pp = YAML().load(f)['postprocess']
        self.assertEqual(pp['cleanup'], 'light')
        for key in ('strip_filler_words', 'remove_repeated_words', 'voice_editing'):
            self.assertIsNone(pp[key], f'{key} pinned in the defaults would mask the level')
        self.assertIsNone(pp['backtrack']['enabled'])
        self.assertTrue(all(v is None for v in pp['smart_formatting'].values()))

    def test_filler_removal_no_longer_eats_real_words(self):
        # "like" and "you know" were on the filler list; with light cleanup on
        # by default that would have turned "I like it" into "I it" for everyone.
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('I like it, you know, um, a lot', self._cfg()),
                         'I like it, you know, a lot')

    def test_settings_window_offers_the_level_not_the_pinning_toggles(self):
        self.assertIn("'postprocess.cleanup'", self._source('ui/pages/style.py'))
        settings = ui_module(self, 'pages.settings')
        paths = {row[0] for _, rows in settings.SECTIONS for row in rows}
        for pinned in ('postprocess.strip_filler_words', 'postprocess.voice_editing',
                       'postprocess.backtrack.enabled', 'postprocess.smart_formatting.times'):
            self.assertNotIn(pinned, paths, f'a toggle for {pinned} would pin it')

    # --- history retention ---
    def _journal(self, tmp, entries):
        import json
        path = Path(tmp) / 'transcripts.jsonl'
        with open(path, 'w', encoding='utf-8') as f:
            for stamp, text in entries:
                f.write(json.dumps({'timestamp': stamp, 'text': text}) + '\n')
        return path

    def test_zero_retention_stores_nothing(self):
        import tempfile
        import unittest.mock as mock
        from whisper_key import transcript_log
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(transcript_log, 'get_user_app_data_path', return_value=tmp):
            transcript_log.record_transcript('secret', retention_days=0)
            self.assertFalse((Path(tmp) / 'transcripts.jsonl').exists())
            self.assertEqual(transcript_log.load_transcripts(), [])

    def test_retention_in_days_prunes_old_entries_on_write(self):
        import datetime
        import tempfile
        import unittest.mock as mock
        from whisper_key import transcript_log
        old = (datetime.datetime.now() - datetime.timedelta(days=10)).isoformat(timespec='seconds')
        recent = (datetime.datetime.now() - datetime.timedelta(days=1)).isoformat(timespec='seconds')
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(transcript_log, 'get_user_app_data_path', return_value=tmp):
            self._journal(tmp, [(old, 'stale'), (recent, 'fresh')])
            transcript_log.record_transcript('new', retention_days=7)
            texts = [e['text'] for e in transcript_log.load_transcripts()]
        self.assertEqual(texts, ['new', 'fresh'])

    def test_no_retention_keeps_everything(self):
        import tempfile
        import unittest.mock as mock
        from whisper_key import transcript_log
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(transcript_log, 'get_user_app_data_path', return_value=tmp):
            self._journal(tmp, [('2020-01-01T00:00:00', 'ancient')])
            transcript_log.record_transcript('new', retention_days=None)
            transcript_log.record_transcript('also', retention_days='not a number')
            texts = [e['text'] for e in transcript_log.load_transcripts()]
        self.assertEqual(texts, ['also', 'new', 'ancient'])

    def test_pipeline_passes_the_retention_setting(self):
        state = self._source('state_manager.py')
        self.assertEqual(state.count('retention_days=self._history_retention_days()'), 2,
                         'both delivery paths must honour history.retention_days')

    # --- tray and windows ---
    def test_tray_offers_pause_and_opens_tk_windows_without_a_console(self):
        tray = self._source('system_tray.py')
        self.assertIn('"Pause hotkeys and microphone"', tray)
        self.assertIn("self._run_module_in_window(['--hub', page], windowless=True)", tray)
        self.assertIn("_open_hub('settings')", tray)
        self.assertIn("_open_hub('history')", tray)
        self.assertIn('build_relaunch_command', tray,
                      'the tray must relaunch the way autostart and Restart do')
        self.assertIn('"Microphone"', tray)

    def test_pause_from_the_tray_goes_through_the_hotkey_listener(self):
        self.assertIn('def toggle_pause', self._source('hotkey_listener.py'))
        self.assertIn('toggle_pause()', self._source('state_manager.py'))

    # --- startup time ---
    def test_ctranslate2_optional_backends_are_shielded(self):
        for rel in ('whisper_engine.py', 'model_registry.py'):
            src = self._source(rel)
            self.assertLess(src.index('import_ctranslate2_without_optional_backends()'),
                            src.index('from faster_whisper'), rel)

    def test_shield_blocks_torch_only_during_the_import(self):
        import subprocess
        import sys as _sys
        code = (
            "import sys; sys.path.insert(0, %r)\n"
            "from whisper_key.utils import import_ctranslate2_without_optional_backends as f\n"
            "f()\n"
            "print('ctranslate2' in sys.modules, sys.modules.get('torch', 'absent') is None)\n"
        ) % str(ROOT / 'src')
        try:
            import ctranslate2  # noqa: F401
        except ImportError:
            self.skipTest('ctranslate2 not installed')
        out = subprocess.run([_sys.executable, '-c', code], capture_output=True, text=True, timeout=300)
        self.assertEqual(out.stdout.split(), ['True', 'False'],
                         f'ctranslate2 loaded, and no torch sentinel left behind: {out.stderr[-300:]}')

    def test_light_cli_paths_do_not_import_the_model_stack(self):
        import re
        main_src = self._source('main.py')
        top_level = [l for l in main_src.splitlines() if re.match(r'from \.\w+ import', l)]
        for heavy in ('whisper_engine', 'model_registry', 'state_manager', 'system_tray',
                      'audio_recorder', 'hotkey_listener'):
            self.assertFalse(any(f'.{heavy} ' in l for l in top_level),
                             f'{heavy} must be imported where it is used, not at module level')

    def test_main_reports_a_config_error_rather_than_a_none_logger(self):
        main_src = self._source('main.py')
        tail = main_src[main_src.index('    except KeyboardInterrupt:'):]
        self.assertNotIn('logger.error(', tail.split('finally:')[0])
        self.assertIn('logging.getLogger(__name__).error(', tail)

    def test_pipeline_errors_are_logged_with_their_traceback(self):
        state = self._source('state_manager.py')
        self.assertIn('Error in processing workflow: {e}", exc_info=True', state)

    def test_log_filename_in_docs_matches_the_app(self):
        for rel in ('CONTRIBUTING.md', '.github/ISSUE_TEMPLATE/bug_report.yml'):
            text = (ROOT / rel).read_text(encoding='utf-8')
            self.assertNotIn('whisperkey.log', text, rel)
            self.assertIn('app.log', text, rel)

    # --- every Tk Variable names its window ---
    def test_every_tk_variable_names_its_window(self):
        # A Variable with no master binds to the first Tk root in the process,
        # which on Windows is the level overlay on another thread. The widget
        # then shows an empty value and get() reads the wrong interpreter: the
        # history search never filtered, "Fix this everywhere" always said
        # "Nothing saved", and the add-word dialog always said "Type a word
        # first". (#17 was the same bug in the welcome window.)
        import re
        offenders = []
        for path in sorted((ROOT / 'src' / 'whisper_key').rglob('*.py')):
            for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                if re.search(r'tk\.(String|Boolean|Int|Double)Var\(', line) and 'master=' not in line:
                    offenders.append(f'{path.name}:{n}')
        self.assertEqual(offenders, [])

    def test_a_variable_with_a_master_survives_a_second_root(self):
        # The behaviour the guard above protects, on real Tk: with a root
        # already open, a mastered Variable's value reaches its own window's
        # widget, and a ticked checkbox reads back as ticked.
        try:
            import tkinter as tk
            first = tk.Tk(); first.withdraw()
        except Exception as e:
            self.skipTest(f'no display for Tk: {e}')
        try:
            second = tk.Tk(); second.withdraw()
            text = tk.StringVar(master=second, value='reached')
            label = tk.Label(second, textvariable=text)
            self.assertEqual(label.cget('text'), 'reached')
            ticked = tk.BooleanVar(master=second, value=False)
            tk.Checkbutton(second, variable=ticked).invoke()
            self.assertTrue(ticked.get())
            second.destroy()
        finally:
            first.destroy()

    def test_selftest_records_at_the_devices_own_rate(self):
        src = self._source('selftest.py')
        self.assertIn('default_samplerate', src)
        self.assertNotIn('samplerate=16000, channels=1', src,
                         'a fixed 16 kHz request fails on many WASAPI devices')

    def test_update_notice_matches_how_the_app_was_installed(self):
        import unittest.mock as mock
        from whisper_key import update_check
        with mock.patch.dict('os.environ', {'PYAPP': r'C:\apps\whisper-local.exe'}):
            self.assertIn('whisper-local.exe', update_check._how_to_update())
        with mock.patch.dict('os.environ', {'PYAPP': ''}):
            self.assertIn('pip install --upgrade', update_check._how_to_update())

    def test_doctor_reports_the_cleanup_level_and_mac_accessibility(self):
        src = self._source('doctor.py')
        self.assertIn('resolve_cleanup', src)
        self.assertIn('Accessibility permission', src)

    def test_history_section_hot_reloads_with_postprocess(self):
        src = self._source('config_manager.py')
        self.assertIn("for section in ('postprocess', 'history'):", src)

    def test_bundle_redacts_forward_slash_user_paths_too(self):
        from whisper_key.bundle_logs import _redact
        self.assertEqual(_redact('file:///C:/Users/rohit/.cache/x'), 'file:///C:/Users/<USER>/.cache/x')
        self.assertEqual(_redact(r'C:\Users\rohit\AppData'), r'C:\Users\<USER>\AppData')

    # Help text wraps to the width it gets, so nothing is cut off on the right
    # whatever the window size (the old cheat sheet clipped its descriptions).
    def test_page_rows_wrap_to_their_width(self):
        hub = self._source('ui/hub.py')
        row = hub[hub.index('    def row('):hub.index('    def empty_state(')]
        self.assertIn('wrap=True', row)
        self.assertNotIn('wraplength=', row)

    # --- stutter removal runs on everyone now: it must keep real doubles ---
    def test_stutter_removal_keeps_emphasis_and_names(self):
        from whisper_key.dictation_cleanup import remove_repeated_words as strip
        for kept in ('a long long time ago', 'many many thanks', 'it was fifty fifty',
                     'we flew to Walla Walla', 'Duran Duran played', 'wait wait wait',
                     'that that is fine'):
            self.assertEqual(strip(kept), kept)
        self.assertEqual(strip('I I think the the end'), 'I think the end')
        self.assertEqual(strip('The the start'), 'The start',
                         'a sentence-start stutter has a lowercase second copy')

    def test_fillers_do_not_bite_hyphenated_words(self):
        from whisper_key.text_postprocess import postprocess
        cfg = {'strip_filler_words': True}
        self.assertEqual(postprocess('uh-huh, I see', cfg), 'uh-huh, I see')
        self.assertEqual(postprocess('mm-hmm, uh-oh', cfg), 'mm-hmm, uh-oh')
        self.assertEqual(postprocess('um, yes', cfg), 'yes')

    def test_an_engine_error_is_reported_as_a_failure_not_silence(self):
        engine = self._source('whisper_engine.py')
        self.assertIn('self.last_error = str(e)', engine)
        self.assertIn('self.last_error = None', engine)
        state = self._source('state_manager.py')
        self.assertIn("getattr(self.whisper_engine, 'last_error', None)", state)
        self.assertIn('Transcription failed:', state)


class ClipboardLazySelfTestTests(unittest.TestCase):
    def _bare_manager(self, cmod, pending=True):
        cm = cmod.ClipboardManager.__new__(cmod.ClipboardManager)
        cm.logger = __import__('logging').getLogger('test')
        cm.delivery_method = 'paste'
        cm.paste_preserve_clipboard = False
        cm.paste_pre_paste_delay = 0
        cm.paste_clipboard_restore_delay = 0
        cm.paste_keys = ['ctrl', 'v']
        cm._clipboard_test_pending = pending
        return cm

    def test_construction_defers_clipboard_test(self):
        import unittest.mock as mock
        import contextlib, io
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        fake_clip = mock.Mock()
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard') as fake_kb, \
             contextlib.redirect_stdout(io.StringIO()):
            fake_kb.validate_delivery_method.return_value = 'paste'
            cm = cmod.ClipboardManager(
                auto_paste=True, delivery_method='paste', paste_hotkey='ctrl+v',
                paste_pre_paste_delay=0, paste_preserve_clipboard=False,
                paste_clipboard_restore_delay=0, type_also_copy_to_clipboard=False,
                type_auto_enter_delay=0, type_auto_enter_delay_per_100_chars=0,
                macos_key_simulation_delay=0)
        fake_clip.paste.assert_not_called()
        self.assertTrue(cm._clipboard_test_pending)

    def test_first_paste_retries_and_succeeds(self):
        import unittest.mock as mock
        import contextlib, io
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        cm = self._bare_manager(cmod)
        fake_clip = mock.Mock()
        fake_clip.paste.side_effect = [RuntimeError('busy'), RuntimeError('busy'), 'ok']
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard'), \
             mock.patch.object(cmod.time, 'sleep') as fake_sleep, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cm._clipboard_paste('dictated words'))
        self.assertEqual(fake_clip.paste.call_count, 3)
        self.assertEqual(fake_sleep.call_count, 3)
        self.assertFalse(cm._clipboard_test_pending)

    def test_first_paste_degrades_after_final_failure(self):
        import unittest.mock as mock
        import contextlib, io
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        cm = self._bare_manager(cmod)
        fake_clip = mock.Mock()
        fake_clip.paste.side_effect = RuntimeError('busy')
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard'), \
             mock.patch.object(cmod.time, 'sleep'), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(cm._clipboard_paste('dictated words'))
        self.assertEqual(fake_clip.paste.call_count, cmod._CLIPBOARD_TEST_MAX_ATTEMPTS)
        fake_clip.copy.assert_not_called()
        self.assertFalse(cm._clipboard_test_pending)

    def test_later_pastes_skip_the_retry(self):
        import unittest.mock as mock
        import contextlib, io
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        cm = self._bare_manager(cmod, pending=False)
        fake_clip = mock.Mock()
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard'), \
             mock.patch.object(cmod.time, 'sleep') as fake_sleep, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cm._clipboard_paste('dictated words'))
        fake_clip.paste.assert_not_called()
        self.assertEqual(fake_sleep.call_count, 1)


# ── The standalone .exe (#27, #28) ───────────────────────────────────────────
class StandaloneExeTests(unittest.TestCase):
    """The .exe is built and published by release.yml, so these pin the
    workflow itself: what the build embeds, what it proves before publishing,
    and what it signs."""

    def _workflow(self):
        from ruamel.yaml import YAML
        path = ROOT / '.github' / 'workflows' / 'release.yml'
        text = path.read_text(encoding='utf-8')
        return text, YAML(typ='safe').load(text)

    def _build_exe_env(self, workflow):
        steps = workflow['jobs']['build-exe']['steps']
        build = next(s for s in steps if s.get('name') == 'Build whisper-local.exe')
        return build['env']

    def test_python_is_embedded_in_the_exe(self):
        # #27: the first launch downloaded Python from github.com and timed out.
        _, workflow = self._workflow()
        self.assertEqual(str(self._build_exe_env(workflow).get('PYAPP_DISTRIBUTION_EMBED')).lower(), 'true')

    def test_the_exe_is_launched_offline_and_online_before_publishing(self):
        text, workflow = self._workflow()
        names = [s.get('name') for s in workflow['jobs']['build-exe']['steps']]
        self.assertIn('Smoke-test whisper-local.exe', names)
        self.assertIn('python-build-standalone', text, 'the offline launch must check for the old download')
        self.assertIn("HTTPS_PROXY = 'http://127.0.0.1:9'", text)
        needs = workflow['jobs']['publish-pypi']['needs']
        self.assertIn('build-exe', needs, 'a version whose .exe failed must not reach PyPI')

    def test_release_exe_carries_a_build_provenance_attestation(self):
        # #28: a heuristic can't tell a genuine build from a tampered one; this can.
        _, workflow = self._workflow()
        job = workflow['jobs']['build-exe']
        self.assertEqual(job['permissions'].get('attestations'), 'write')
        self.assertEqual(job['permissions'].get('id-token'), 'write')
        attest = [s for s in job['steps'] if 'attest-build-provenance' in str(s.get('uses', ''))]
        self.assertEqual(len(attest), 1)
        self.assertEqual(attest[0]['with']['subject-path'], 'exe/whisper-local.exe')

    def test_manual_runs_never_publish(self):
        _, workflow = self._workflow()
        triggers = workflow.get('on') or workflow.get(True)
        self.assertIn('workflow_dispatch', triggers)
        for job in ('publish-pypi', 'github-release'):
            self.assertIn("startsWith(github.ref, 'refs/tags/v')", workflow['jobs'][job]['if'], job)

    def test_users_are_told_how_to_verify_a_download(self):
        for rel in ('README.md', 'docs/faq.md', 'docs/troubleshooting.md'):
            text = (ROOT / rel).read_text(encoding='utf-8')
            self.assertIn('gh attestation verify whisper-local.exe --repo drajb/whisper-local', text, rel)


# ── Windows on ARM (#32) ─────────────────────────────────────────────────────
class WindowsOnArmTests(unittest.TestCase):
    """ten_vad chooses its DLL from platform.machine(), which on Python 3.12+
    reports the PC's CPU, not the interpreter's. On a Snapdragon PC running x64
    Python that loaded a 32-bit DLL into a 64-bit process (WinError 193)."""

    def _vad(self):
        try:
            import numpy  # noqa: F401
            from whisper_key import voice_activity_detection as vad
        except ImportError as e:
            self.skipTest(f'needs numpy: {e}')
        return vad

    def test_ten_vad_is_given_the_interpreters_architecture(self):
        import unittest.mock as mock
        vad = self._vad()
        seen = []

        class FakeTenVad:
            def __init__(self):
                import platform
                seen.append(platform.machine())
        with mock.patch.object(vad, 'TenVad', FakeTenVad), \
             mock.patch('sys.platform', 'win32'), \
             mock.patch('sysconfig.get_platform', return_value='win-amd64'), \
             mock.patch('platform.machine', return_value='ARM64'):
            vad._create_ten_vad()
            import platform
            self.assertEqual(platform.machine(), 'ARM64', 'must be restored afterwards')
        self.assertEqual(seen, ['AMD64'])

    def test_a_vad_that_cannot_load_disables_vad_instead_of_crashing(self):
        import io
        import contextlib
        import unittest.mock as mock
        vad = self._vad()

        def broken():
            raise OSError('[WinError 193] %1 is not a valid Win32 application')
        with mock.patch.object(vad, 'HAS_TEN_VAD', True), \
             mock.patch.object(vad, '_create_ten_vad', broken), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            manager = vad.VadManager(vad_precheck_enabled=True, vad_realtime_enabled=True)
        self.assertFalse(manager.is_available())
        self.assertIsNone(manager.create_continuous_detector())
        self.assertIn('unavailable', out.getvalue())

    def test_native_arm64_python_is_refused_cleanly(self):
        import unittest.mock as mock
        vad = self._vad()
        with mock.patch('sys.platform', 'win32'), \
             mock.patch('sysconfig.get_platform', return_value='win-arm64'):
            with self.assertRaises(OSError):
                vad._create_ten_vad()

    def test_doctor_reports_whether_vad_loads(self):
        src = (ROOT / 'src' / 'whisper_key' / 'doctor.py').read_text(encoding='utf-8')
        self.assertIn('Voice activity detection', src)
        self.assertIn('_create_ten_vad()', src)


# ── Wispr Flow parity, October 2026 ──────────────────────────────────────────
# Three items from Wispr Flow's changelog: a mic that hears nothing is called
# out while you're still talking; dictation languages restrict auto-detection
# and flag speech in another language; the last recording can be retried.
class WisprOctoberFeatureTests(unittest.TestCase):

    def _state_manager(self):
        import logging
        import threading
        import unittest.mock as mock
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('PIL', 'PIL.Image', 'PIL.ImageDraw', 'pystray', 'sounddevice', 'soxr',
                     'faster_whisper', 'faster_whisper.utils', 'playsound3'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        from whisper_key.state_manager import StateManager
        sm = StateManager.__new__(StateManager)
        sm.logger = logging.getLogger('test')
        sm._state_lock = threading.Lock()
        sm._recorder_lock = threading.RLock()
        sm.is_processing = False
        sm.is_model_loading = False
        sm.audio_recorder = mock.Mock()
        sm.system_tray = mock.Mock()
        sm.level_overlay = mock.Mock()
        sm.whisper_engine = mock.Mock()
        return sm

    # --- silent mic, caught one second in ---
    def test_silent_mic_warns_while_still_recording(self):
        import unittest.mock as mock
        sm = self._state_manager()
        sm.config_manager = mock.Mock(config={'notifications': {'silent_microphone': True}})
        sm._recording_session = 7
        sm.audio_recorder.get_recording_status.return_value = True
        sm.audio_recorder.get_recording_peak.return_value = 0.0
        with mock.patch.object(sm, '_watch_for_sound'):
            sm._check_silent_mic(7, sm.audio_recorder)
        sm.level_overlay.show_notice.assert_called_once()
        self.assertIn('No sound is reaching the microphone', sm.system_tray.notify.call_args[0][0])

    def test_a_working_quiet_mic_is_not_flagged(self):
        sm = self._state_manager()
        sm._recording_session = 1
        sm.audio_recorder.get_recording_status.return_value = True
        sm.audio_recorder.get_recording_peak.return_value = 0.0004   # a quiet room's noise floor
        sm._check_silent_mic(1, sm.audio_recorder)
        sm.system_tray.notify.assert_not_called()

    def test_a_finished_or_superseded_recording_says_nothing(self):
        import unittest.mock as mock
        sm = self._state_manager()
        sm.audio_recorder.get_recording_peak.return_value = 0.0
        sm._recording_session = 2
        sm.audio_recorder.get_recording_status.return_value = True
        sm._check_silent_mic(1, sm.audio_recorder)                 # an older recording's timer
        sm.audio_recorder.get_recording_status.return_value = False
        sm._check_silent_mic(2, sm.audio_recorder)                 # this one already stopped
        sm._check_silent_mic(2, mock.Mock())                       # the mic was swapped meanwhile
        sm.system_tray.notify.assert_not_called()

    def test_every_recording_start_schedules_the_check(self):
        src = (ROOT / 'src' / 'whisper_key' / 'state_manager.py').read_text(encoding='utf-8')
        for method in ('def start_rephrase_recording', 'def start_command_recording', 'def _begin_recording'):
            body = src[src.index(method):]
            body = body[:body.index('\n    def ', 10)]
            self.assertIn('self._schedule_silent_mic_check()', body, method)

    def test_recorder_tracks_the_peak_of_the_current_recording_only(self):
        src = (ROOT / 'src' / 'whisper_key' / 'audio_recorder.py').read_text(encoding='utf-8')
        start = src[src.index('def start_recording'):]
        start = start[:start.index('\n    def ', 10)]
        self.assertIn('self._recording_peak = 0.0', start, 'reset per recording')

    # --- dictation languages ---
    def test_language_list_is_normalized(self):
        from whisper_key.dictation_languages import normalize_languages
        self.assertEqual(normalize_languages('en, FR fr auto'), ['en', 'fr'])
        self.assertEqual(normalize_languages(['de', 'english', 'x']), ['de'])
        self.assertEqual(normalize_languages(None), [])

    def test_detection_stays_inside_the_users_languages(self):
        from whisper_key.dictation_languages import choose_language
        # Whisper's own top guess (Welsh) is ignored; French is the best listed one.
        self.assertEqual(choose_language({'en': .1, 'fr': .3, 'cy': .55}, ['en', 'fr']), ('fr', None))
        self.assertEqual(choose_language({'en': .9}, ['en']), ('en', None))

    def test_confident_speech_in_another_language_is_flagged(self):
        from whisper_key.dictation_languages import choose_language
        self.assertEqual(choose_language({'en': .05, 'fr': .1, 'de': .85}, ['en', 'fr']), ('fr', 'de'))
        self.assertEqual(choose_language({'en': .2, 'fr': .25, 'de': .5}, ['en', 'fr'])[1], None,
                         'a weak guess is not worth a notice')

    def test_engine_detects_only_with_auto_and_several_languages(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('numpy not installed')
        import types
        import unittest.mock as mock
        fakes = fake_platform_modules()
        fake_fw = _stand_in_module('faster_whisper')
        fakes['faster_whisper'] = fake_fw
        reimport_under(self, fakes)
        from whisper_key import whisper_engine as we
        eng = we.WhisperEngine.__new__(we.WhisperEngine)
        eng.logger = __import__('logging').getLogger('test')
        eng.model = mock.Mock()
        eng.model.model = types.SimpleNamespace(is_multilingual=True)
        eng.model.detect_language.return_value = ('de', .9, [('en', .02), ('fr', .05), ('de', .9)])
        eng.allowed_languages = ['en', 'fr']
        eng.last_language_outsider = None
        self.assertEqual(eng._language_from_allowed(np.zeros(16000, dtype=np.float32)), 'fr')
        self.assertEqual(eng.last_language_outsider, 'de')
        eng.allowed_languages = ['fr']
        eng.model.detect_language.reset_mock()
        self.assertEqual(eng._language_from_allowed(np.zeros(16000, dtype=np.float32)), 'fr')
        eng.model.detect_language.assert_not_called()

    def test_outsider_language_is_offered_once(self):
        sm = self._state_manager()
        sm.whisper_engine.last_language_outsider = 'de'
        sm._offer_outsider_language()
        sm._offer_outsider_language()
        self.assertEqual(sm.system_tray.notify.call_count, 1)
        self.assertIn('Speaking German?', sm.system_tray.notify.call_args[0][0])

    def test_settings_saves_languages_as_a_list(self):
        try:
            import tkinter as tk
            root = tk.Tk(); root.withdraw()
        except Exception as e:
            self.skipTest(f'no Tk: {e}')
        root.destroy()
        coerce = ui_module(self, 'pages.settings').coerce
        self.assertEqual(coerce('whisper.languages', 'list', 'en, fr'), ['en', 'fr'])
        self.assertEqual(coerce('whisper.languages', 'list', ''), [])

    def test_whisper_cpp_engine_mirrors_the_language_api(self):
        src = (ROOT / 'src' / 'whisper_key' / 'whisper_engine_cpp.py').read_text(encoding='utf-8')
        self.assertIn('languages: Optional[list] = None', src)
        self.assertIn('def _language_from_allowed', src)
        self.assertIn('auto_detect_language', src)

    # --- retry last dictation ---
    def test_retry_with_nothing_recorded_says_so(self):
        sm = self._state_manager()
        sm._last_audio = None
        self.assertFalse(sm.retry_last_dictation())
        self.assertIn('Nothing to retry', sm.system_tray.notify.call_args[0][0])

    def test_retry_retranscribes_and_opens_the_capture_window(self):
        import unittest.mock as mock
        sm = self._state_manager()
        sm._last_audio = object()
        sm.whisper_engine.transcribe_audio.return_value = 'hello there'
        sm.config_manager = mock.Mock()
        sm.config_manager.get_postprocess_config.return_value = {}
        sm.clipboard_manager = mock.Mock(silent_copy_allowed=True)
        sm.fallback_window = mock.Mock()
        sm.recent_transcriptions = __import__('collections').deque(maxlen=10)
        sm.terminal_title = mock.Mock()
        sm._retry_worker(sm._last_audio)
        sm.whisper_engine.transcribe_audio.assert_called_once_with(sm._last_audio)
        self.assertEqual(sm.fallback_window.show.call_args[0][0], 'hello there')
        sm.clipboard_manager.copy_text.assert_called_once_with('hello there')
        self.assertFalse(sm.is_processing, 'must release the busy flag')

    def test_tray_offers_retry(self):
        src = (ROOT / 'src' / 'whisper_key' / 'system_tray.py').read_text(encoding='utf-8')
        self.assertIn('"Retry last dictation"', src)
        self.assertIn('has_last_recording()', src)

    def test_pipeline_keeps_the_last_recording_in_memory_only(self):
        src = (ROOT / 'src' / 'whisper_key' / 'state_manager.py').read_text(encoding='utf-8')
        self.assertIn('self._last_audio = audio_data', src)
        body = src[src.index('def retry_last_dictation'):]
        body = body[:body.index('# Types the last dictation again')]
        for writes_to_disk in ('open(', 'np.save', 'write_bytes', 'wave.'):
            self.assertNotIn(writes_to_disk, body)


# v0.24.0: the invisible level overlay (#35), mouse-button dictation (#36,
# Wispr Flow's Mouse Flow) and light / dark / system window themes.
class MouseFlowAndThemeTests(unittest.TestCase):

    # ── #35: the overlay drew nothing on Windows ────────────────────────────
    def test_click_through_styles_the_frame_not_the_inner_window(self):
        src = (ROOT / 'src' / 'whisper_key' / 'level_overlay.py').read_text(encoding='utf-8')
        body = src[src.index('def _make_click_through'):]
        body = body[:body.index('\n    def ', 10)]
        self.assertIn('wm_frame()', body)
        self.assertNotIn('winfo_id()', body, 'a layered inner window paints nothing (#35)')
        self.assertIn('logger.warning', body, 'a failure must reach app.log')

    def test_click_through_on_a_real_window(self):
        if sys.platform != 'win32':
            self.skipTest('Windows only')
        try:
            import tkinter as tk
            root = tk.Tk()
        except Exception as e:
            self.skipTest(f'no Tk: {e}')
        import ctypes
        import types
        try:
            root.overrideredirect(True)
            root.attributes('-alpha', 0.9)
            root.geometry('40x20+0+0')
            from whisper_key.level_overlay import LevelOverlay
            LevelOverlay._make_click_through(types.SimpleNamespace(root=root, click_through=True))
            get_style = ctypes.windll.user32.GetWindowLongW
            frame_style = get_style(int(root.wm_frame(), 16), -20)
            inner_style = get_style(root.winfo_id(), -20)
            self.assertTrue(frame_style & 0x20, 'frame is click-through')
            self.assertFalse(inner_style & 0x80000, 'inner window must not be layered')
        finally:
            root.destroy()

    # ── #36: mouse-button dictation ─────────────────────────────────────────
    def _listener(self, mode='push_to_talk', double_tap=False, supported=True, trigger_cls=None):
        import logging
        import unittest.mock as mock
        # hotkey_listener imports StateManager, and with it numpy. Import numpy
        # outside the patched sys.modules: a module first loaded inside it is
        # dropped on cleanup, and numpy refuses to load a second time.
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest('numpy not installed')
        fakes = fake_platform_modules()
        for name in ('PIL', 'PIL.Image', 'PIL.ImageDraw', 'pystray', 'sounddevice', 'soxr',
                     'faster_whisper', 'faster_whisper.utils', 'playsound3'):
            fakes[name] = _stand_in_module(name)
        fake_mouse = fakes['whisper_key.platform.mouse']
        fake_mouse.BUTTONS = {'middle': (), 'x1': (), 'x2': (), 'both': ()}
        fake_mouse.is_supported = lambda: supported
        if trigger_cls:
            fake_mouse.MouseButtonTrigger = trigger_cls
        reimport_under(self, fakes)
        from whisper_key.hotkey_listener import HotkeyListener
        from whisper_key.hotkey_gestures import TapLatch
        listener = HotkeyListener.__new__(HotkeyListener)
        listener.logger = logging.getLogger('test')
        listener.state_manager = mock.Mock()
        listener.recording_mode = mode
        listener.recording_hotkey = 'ctrl+win'
        listener.keys_armed = True
        listener.is_paused = False
        listener.mouse_button = 'x1'
        listener._mouse_trigger = None
        listener.tap_latch = None
        if double_tap:
            listener.tap_latch = TapLatch(start=listener._standard_hotkey_pressed,
                                          stop=listener._push_to_talk_released,
                                          is_recording=lambda: False)
        return listener

    def test_push_to_talk_holds_like_the_hotkey(self):
        listener = self._listener()
        press, release = listener._mouse_callbacks()
        press()
        listener.state_manager.start_recording.assert_called_once()
        release()
        listener.state_manager.stop_recording.assert_called_once()

    def test_double_tap_to_lock_drives_the_mouse_too(self):
        listener = self._listener(double_tap=True)
        press, release = listener._mouse_callbacks()
        self.assertEqual((press, release), (listener.tap_latch.press, listener.tap_latch.release))

    def test_toggle_click_starts_then_stops_and_rearms_the_stop_keys(self):
        listener = self._listener(mode='toggle')
        press, release = listener._mouse_callbacks()
        listener.state_manager.audio_recorder.get_recording_status.return_value = False
        press()
        listener.state_manager.start_recording.assert_called_once()
        self.assertFalse(listener.keys_armed)
        release()
        self.assertTrue(listener.keys_armed, 'Ctrl must still stop a mouse-started recording')
        listener.state_manager.audio_recorder.get_recording_status.return_value = True
        press()
        listener.state_manager.stop_recording.assert_called_once()

    def test_trigger_is_gated_by_pause(self):
        made = {}

        class FakeTrigger:
            def __init__(self, button, on_press, on_release, is_active):
                made.update(button=button, on_press=on_press, is_active=is_active)

            def start(self):
                return True
        listener = self._listener(trigger_cls=FakeTrigger)
        listener._start_mouse_trigger()
        self.assertEqual(made['button'], 'x1')
        self.assertIsNotNone(listener._mouse_trigger)
        listener.is_paused = True
        self.assertFalse(made['is_active'](), 'paused: the button works normally again')
        made['on_press']()
        listener.state_manager.start_recording.assert_not_called()

    def test_unsupported_platform_or_bad_name_starts_nothing(self):
        listener = self._listener(supported=False)
        listener._start_mouse_trigger()
        self.assertIsNone(listener._mouse_trigger)
        listener = self._listener()
        listener.mouse_button = 'left'      # never hijack the primary button
        listener._start_mouse_trigger()
        self.assertIsNone(listener._mouse_trigger)

    def test_config_rejects_unknown_buttons_and_themes(self):
        import copy
        import logging
        from ruamel.yaml import YAML
        reimport_under(self, fake_platform_modules())
        from whisper_key.config_manager import validate_config
        with open(ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml', encoding='utf-8') as f:
            defaults = YAML().load(f)
        self.assertEqual(defaults['hotkey']['mouse_button'], '')
        self.assertEqual(defaults['ui']['theme'], 'system')
        config = copy.deepcopy(defaults)
        config['hotkey']['mouse_button'] = 'left'
        config['ui']['theme'] = 'neon'
        validate_config(config, defaults, logging.getLogger('test'))
        self.assertEqual(config['hotkey']['mouse_button'], '')
        self.assertEqual(config['ui']['theme'], 'system')
        config['hotkey']['mouse_button'] = 'both'
        config['ui']['theme'] = 'dark'
        validate_config(config, defaults, logging.getLogger('test'))
        self.assertEqual((config['hotkey']['mouse_button'], config['ui']['theme']), ('both', 'dark'))

    def test_settings_saves_off_as_empty(self):
        try:
            import tkinter as tk
            root = tk.Tk(); root.withdraw()
        except Exception as e:
            self.skipTest(f'no Tk: {e}')
        root.destroy()
        settings = ui_module(self, 'pages.settings')
        self.assertEqual(settings.coerce('hotkey.mouse_button', 'select', settings.MOUSE_OFF), '')
        self.assertEqual(settings.coerce('hotkey.mouse_button', 'select', 'x2'), 'x2')
        options = dict(next(row[4] for _, rows in settings.SECTIONS for row in rows
                            if row[0] == 'notifications.silent_microphone'))
        self.assertEqual(set(options), {'auto', True, False}, 'saves real booleans, not strings')

    def test_platform_modules_mirror_the_mouse_api(self):
        for os_name in ('windows', 'macos'):
            src = (ROOT / 'src' / 'whisper_key' / 'platform' / os_name / 'mouse.py').read_text(encoding='utf-8')
            for name in ('BUTTONS', 'def is_supported', 'class MouseButtonTrigger'):
                self.assertIn(name, src, f'{os_name}: {name}')
        init = (ROOT / 'src' / 'whisper_key' / 'platform' / '__init__.py').read_text(encoding='utf-8')
        self.assertEqual(init.count('mouse'), 2, 'imported for both platforms')

    # The real hook procedure, fed hand-built events: presses and releases of
    # the chosen button are swallowed, others pass through, and a release is
    # swallowed whenever its press was, even if pause flipped in between.
    def test_hook_swallows_only_the_chosen_button(self):
        if sys.platform != 'win32':
            self.skipTest('Windows only')
        import ctypes
        import importlib.util
        import threading
        import unittest.mock as mock
        # Loaded from its file: the platform package pulls in pywin32, which
        # the lean CI env doesn't have, and this module needs only ctypes.
        path = ROOT / 'src' / 'whisper_key' / 'platform' / 'windows' / 'mouse.py'
        spec = importlib.util.spec_from_file_location('mouse_under_test', path)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        pressed, released = threading.Event(), threading.Event()
        active = [True]
        trigger = m.MouseButtonTrigger('x2', pressed.set, released.set, is_active=lambda: active[0])

        def event(message, xbutton=0):
            info = m.MSLLHOOKSTRUCT()
            info.mouseData = xbutton << 16
            event.keep = info
            return trigger._hook_proc(0, message, ctypes.addressof(info))
        with mock.patch.object(m.user32, 'CallNextHookEx', return_value=0) as passed_on:
            self.assertEqual(event(m.WM_XBUTTONDOWN, m.XBUTTON1), 0, 'x1 is not ours')
            self.assertEqual(event(m.WM_MBUTTONDOWN), 0)
            self.assertEqual(event(m.WM_XBUTTONDOWN, m.XBUTTON2), 1)
            self.assertTrue(pressed.wait(2))
            active[0] = False
            self.assertEqual(event(m.WM_XBUTTONUP, m.XBUTTON2), 1, 'its press was swallowed')
            self.assertTrue(released.wait(2))
            self.assertEqual(event(m.WM_XBUTTONDOWN, m.XBUTTON2), 0, 'paused: passes through')
            self.assertEqual(passed_on.call_count, 3)

    def test_left_and_right_buttons_are_never_offered(self):
        src = (ROOT / 'src' / 'whisper_key' / 'platform' / 'windows' / 'mouse.py').read_text(encoding='utf-8')
        buttons = src[src.index('BUTTONS = {'):src.index('}', src.index('BUTTONS = {'))]
        self.assertNotIn("'left'", buttons)
        self.assertNotIn("'right'", buttons)

    # ── #38: silent-mic warning false positives and toast pile-up ───────────
    def _silent_sm(self, setting='auto', overlay=True):
        import unittest.mock as mock
        sm = WisprOctoberFeatureTests._state_manager(self)
        sm.config_manager = mock.Mock(config={'notifications': {'silent_microphone': setting}})
        if not overlay:
            sm.level_overlay = None
        sm._recording_session = 1
        sm.audio_recorder.get_recording_status.return_value = True
        sm.audio_recorder.get_recording_peak.return_value = 0.0
        return sm

    def _first_second(self, sm):
        import unittest.mock as mock
        with mock.patch.object(sm, '_watch_for_sound'):
            sm._check_silent_mic(1, sm.audio_recorder)

    def test_auto_leaves_it_to_the_overlay(self):
        sm = self._silent_sm('auto')
        self._first_second(sm)
        sm.level_overlay.show_notice.assert_called_once()
        sm.system_tray.notify.assert_not_called()

    def test_auto_notifies_when_there_is_no_overlay(self):
        sm = self._silent_sm('auto', overlay=False)
        self._first_second(sm)
        sm.system_tray.notify.assert_called_once()

    def test_false_never_notifies_and_true_is_rate_limited(self):
        sm = self._silent_sm(False, overlay=False)
        self._first_second(sm)
        sm.system_tray.notify.assert_not_called()
        sm = self._silent_sm(True)
        for _ in range(3):
            self._first_second(sm)
        self.assertEqual(sm.system_tray.notify.call_count, 1, 'no pile of identical toasts')

    def test_notice_clears_once_the_mic_delivers_sound(self):
        import unittest.mock as mock
        sm = self._silent_sm()

        class ImmediateTimer:
            def __init__(self, _delay, fn, args=()):
                self.fn, self.args = fn, args
                self.daemon = True

            def start(self):
                self.fn(*self.args)
        peaks = iter([0.0, 0.0, 0.2])
        sm.audio_recorder.get_recording_peak.side_effect = lambda: next(peaks)
        with mock.patch('whisper_key.state_manager.threading.Timer', ImmediateTimer):
            sm._check_silent_mic(1, sm.audio_recorder)
        sm.level_overlay.show_notice.assert_called_once()
        sm.level_overlay.clear_notice.assert_called_once()
        self.assertTrue(sm._mic_has_proven_itself(sm.audio_recorder))

    def test_a_mic_that_has_worked_is_not_flagged_for_a_pause(self):
        sm = self._silent_sm(True)
        sm._mark_mic_proven(sm.audio_recorder)
        self._first_second(sm)
        sm.level_overlay.show_notice.assert_not_called()
        sm.system_tray.notify.assert_not_called()

    def test_empty_recording_flashes_the_pill_without_a_toast(self):
        src = (ROOT / 'src' / 'whisper_key' / 'state_manager.py').read_text(encoding='utf-8')
        body = src[src.index('if not transcribed_text:'):]
        body = body[:body.index('if command_mode:')]
        self.assertIn('_notify_silent_mic()', body)
        self.assertIn('not self._mic_has_proven_itself', body)
        empty = body[body.index('No speech detected') - 300:]
        self.assertIn("level_overlay", empty)

    def test_notification_setting_is_validated(self):
        import copy
        import logging
        from ruamel.yaml import YAML
        reimport_under(self, fake_platform_modules())
        from whisper_key.config_manager import validate_config
        with open(ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml', encoding='utf-8') as f:
            defaults = YAML().load(f)
        self.assertEqual(defaults['notifications']['silent_microphone'], 'auto')
        for value, expected in ((False, False), (True, True), ('loud', 'auto')):
            config = copy.deepcopy(defaults)
            config['notifications']['silent_microphone'] = value
            validate_config(config, defaults, logging.getLogger('test'))
            self.assertEqual(config['notifications']['silent_microphone'], expected)

    # ── Light / dark / system theme ─────────────────────────────────────────
    def test_both_themes_define_the_same_roles(self):
        from whisper_key.ui import theme
        self.assertEqual(set(theme.DARK), set(theme.LIGHT))
        self.assertEqual(theme.palette('dark'), theme.DARK)
        self.assertEqual(theme.palette('light'), theme.LIGHT)
        theme.palette('dark')['bg'] = 'changed'
        self.assertNotEqual(theme.DARK['bg'], 'changed', 'callers get a copy')

    def test_system_follows_the_os(self):
        import unittest.mock as mock
        from whisper_key.ui import theme
        with mock.patch.object(theme, 'system_prefers_dark', return_value=True):
            self.assertEqual(theme.resolve('system'), 'dark')
        with mock.patch.object(theme, 'system_prefers_dark', return_value=False):
            self.assertEqual(theme.resolve('system'), 'light')
        self.assertEqual(theme.resolve('light'), 'light')

    def test_theme_is_read_from_the_users_settings(self):
        import tempfile
        import unittest.mock as mock
        from whisper_key.ui import theme
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch('whisper_key.utils.get_user_app_data_path', return_value=folder):
                self.assertEqual(theme.configured_theme(), 'system', 'no file yet')
                Path(folder, 'user_settings.yaml').write_text('ui:' + LF + '  theme: Light' + LF, encoding='utf-8')
                self.assertEqual(theme.configured_theme(), 'light')
                Path(folder, 'user_settings.yaml').write_text('ui:' + LF + '  theme: neon' + LF, encoding='utf-8')
                self.assertEqual(theme.configured_theme(), 'system')

    # WCAG AA (4.5:1) for every text role people need to read, in both themes.
    def test_both_palettes_are_readable(self):
        from whisper_key.ui import theme

        def luminance(hex_colour):
            channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            linear = [ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4 for ch in channels]
            return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

        def contrast(a, b):
            high, low = sorted((luminance(a), luminance(b)), reverse=True)
            return (high + 0.05) / (low + 0.05)
        for name in ('dark', 'light'):
            p = theme.palette(name)
            pairs = (('text', 'bg'), ('text', 'surface'), ('text', 'sidebar'), ('text', 'field'),
                     ('text_muted', 'bg'), ('text_muted', 'surface'), ('text_muted', 'sidebar'),
                     ('accent_text', 'accent'), ('accent_strong', 'accent_soft'),
                     ('accent_strong', 'surface'), ('danger', 'danger_soft'))
            pairs += ((('bg', 'danger'),) if name == 'dark' else (('accent_text', 'danger'),))
            for fg, bg in pairs:
                ratio = contrast(p[fg], p[bg])
                self.assertGreaterEqual(ratio, 4.5, f'{name}: {fg} on {bg} = {ratio:.2f}')

    # Windows take colours from the palette, so the two themes can't drift.
    def test_windows_have_no_raw_colours(self):
        import re
        files = list((ROOT / 'src' / 'whisper_key' / 'ui' / 'pages').glob('*.py'))
        files += [ROOT / 'src' / 'whisper_key' / f'{m}.py' for m in ('first_run', 'fallback_window', 'dictionary')]
        files += [ROOT / 'src' / 'whisper_key' / 'ui' / f'{m}.py' for m in ('hub', 'kit')]
        for path in files:
            src = path.read_text(encoding='utf-8')
            raw = [m.group(0) for m in re.finditer(r"'#[0-9a-fA-F]{6}'", src)]
            allowed = ["'#ffffff'"] if path.name == 'kit.py' else []   # the toggle's white knob
            self.assertEqual([r for r in raw if r not in allowed], [], f'{path.name} has unthemed colours')

    # ── Hub pages: the logic behind them ─────────────────────────────────────
    def test_history_groups_and_filters(self):
        import datetime
        history = ui_module(self, 'pages.history')
        today = datetime.date(2026, 11, 30)
        self.assertEqual(history.day_label(today, today), 'Today')
        self.assertEqual(history.day_label(datetime.date(2026, 11, 29), today), 'Yesterday')
        self.assertEqual(history.day_label(datetime.date(2026, 11, 27), today), 'Friday')
        self.assertEqual(history.day_label(datetime.date(2026, 10, 3), today), 'Sat, Oct 3, 2026')
        entries = [{'text': 'Ship the build', 'app': 'slack.exe'}, {'text': 'lunch?', 'app': 'teams.exe'}]
        self.assertEqual(len(history.filter_entries(entries, 'SHIP')), 1)
        self.assertEqual(len(history.filter_entries(entries, 'teams')), 1, 'app names are searchable')
        self.assertEqual(len(history.filter_entries(entries, '  ')), 2)
        exported = history.export_text([{'timestamp': '2026-11-30T09:15:00', 'text': 'Hi', 'app': ''}], True)
        self.assertIn('**2026-11-30 09:15**', exported)

    def test_snippet_list_editing(self):
        snippets = ui_module(self, 'pages.snippets')
        current = [{'trigger': 'my email', 'expansion': 'a@b.c'}]
        updated = snippets.with_snippet(current, '  My   Email ', 'new@b.c')
        self.assertEqual(updated, [{'trigger': 'my email', 'expansion': 'new@b.c'}], 'same trigger replaces')
        self.assertIsNone(snippets.with_snippet(current, 'x', '   '))
        self.assertEqual(snippets.without_snippet(updated, 'MY EMAIL'), [])

    # Every Settings row must name a real setting: ConfigManager silently
    # ignores unknown keys, so a typo would make a control that saves nothing.
    def test_every_settings_row_is_a_real_setting(self):
        from ruamel.yaml import YAML
        settings = ui_module(self, 'pages.settings')
        defaults = YAML(typ='safe').load((ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml').read_text(encoding='utf-8'))
        for _, rows in settings.SECTIONS:
            for path, *_ in rows:
                if path.startswith('_'):
                    continue
                node = defaults
                for key in path.split('.'):
                    self.assertIn(key, node, path)
                    node = node[key]
        self.assertFalse(settings.needs_restart('postprocess.cleanup'))
        self.assertFalse(settings.needs_restart('ui.theme'))
        self.assertTrue(settings.needs_restart('hotkey.recording_hotkey'))

    def test_home_numbers_read_naturally(self):
        import datetime
        home = ui_module(self, 'pages.home')
        self.assertEqual(home.greeting(datetime.datetime(2026, 1, 1, 9)), 'Good morning')
        self.assertEqual(home.greeting(datetime.datetime(2026, 1, 1, 21)), 'Good evening')
        self.assertEqual(home.compact_number(1234), '1,234')
        self.assertEqual(home.compact_number(48200), '48.2k')
        self.assertEqual(home.duration_label(45), '45 min')
        self.assertEqual(home.duration_label(150), '2.5 h')

    def test_stats_summary_for_the_dashboard(self):
        import datetime
        from whisper_key.stats import compute_summary
        today = datetime.date(2026, 11, 30)
        entries = [{'ts': '2026-11-29T10:00:00', 'chars': 500, 'duration_s': 30, 'app': 'slack.exe'},
                   {'ts': '2026-11-30T10:00:00', 'chars': 250, 'duration_s': 15, 'app': 'slack.exe'}]
        summary = compute_summary(40, entries=entries, today=today)
        self.assertEqual(summary['words'], 150)
        self.assertEqual(summary['streak'], 2)
        self.assertEqual(len(summary['week']), 7)
        self.assertEqual(summary['week'][-1], (today, 50))
        self.assertEqual(summary['top_apps'][0], ('slack.exe', 2))
        self.assertAlmostEqual(summary['avg_wpm'], 200.0)
        self.assertEqual(compute_summary(40, entries=[], today=today)['avg_wpm'], 0.0)

    def test_notes_store_round_trip(self):
        import tempfile
        import unittest.mock as mock
        from whisper_key import notes
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch('whisper_key.notes.get_user_app_data_path', return_value=folder):
            note_id = notes.new_note_id()
            notes.save_note(note_id, '# Launch plan' + LF + LF + 'Ship Friday.')
            listed = notes.list_notes()
            self.assertEqual(listed[0]['title'], 'Launch plan')
            self.assertEqual(notes.read_note(note_id), '# Launch plan' + LF + LF + 'Ship Friday.')
            self.assertTrue(notes.delete_note(note_id))
            self.assertEqual(notes.list_notes(), [])
            self.assertTrue((Path(folder) / 'notes' / 'trash' / f'{note_id}.md').exists(),
                            'deleting moves to trash, it never erases')
            with self.assertRaises(ValueError):
                notes.read_note('../user_settings')

    def test_file_transcription_exports(self):
        from whisper_key.file_transcription import Segment, render, is_supported_file
        segments = [Segment(0.0, 2.5, ' Hello there. '), Segment(3661.2, 3663.0, 'Second line'),
                    Segment(4.0, 4.5, '   ')]
        self.assertEqual(render(segments, 'txt'), 'Hello there.' + LF + 'Second line' + LF)
        srt = render(segments, 'srt')
        self.assertIn('1' + LF + '00:00:00,000 --> 00:00:02,500' + LF + 'Hello there.', srt)
        self.assertIn('01:01:01,200 --> 01:01:03,000', srt)
        self.assertNotIn('3' + LF, srt, 'blank segments are skipped')
        self.assertTrue(render(segments, 'vtt').startswith('WEBVTT'))
        self.assertIn('00:00:00.000 --> 00:00:02.500', render(segments, 'vtt'))
        self.assertIn('**[61:01]** Second line', render(segments, 'md', title='Call'))
        self.assertTrue(is_supported_file('meeting.MP4'))
        self.assertFalse(is_supported_file('notes.docx'))

    def test_removing_a_correction(self):
        import tempfile
        import unittest.mock as mock
        from whisper_key import corrections
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch('whisper_key.corrections.get_user_app_data_path', return_value=folder):
            corrections.add_replacement('cooper netties', 'Kubernetes')
            corrections.add_replacement('jason', 'JSON')
            self.assertTrue(corrections.remove_replacement('Cooper Netties'))
            self.assertEqual([r['from'] for r in corrections.list_replacements()], ['jason'])
            self.assertFalse(corrections.remove_replacement('missing'))

    # A cancelled recording of any real length stays recoverable through
    # "Retry last dictation", so a slip of the finger loses nothing.
    def test_cancelled_audio_is_kept_for_retry(self):
        sm = WisprOctoberFeatureTests._state_manager(self)
        sm.audio_recorder.get_audio_duration.return_value = 12.0
        sm._last_audio = None
        self.assertTrue(sm._keep_cancelled_audio('audio'))
        self.assertEqual(sm._last_audio, 'audio')
        sm.audio_recorder.get_audio_duration.return_value = 0.4
        self.assertFalse(sm._keep_cancelled_audio('blip'), 'an accidental tap is not worth keeping')
        self.assertFalse(sm._keep_cancelled_audio(None))

    # Other threads must never call into Tk: the overlay queues work for its
    # own thread (a cross-thread call froze the pill when another program
    # asked it to repaint).
    def test_overlay_never_calls_tk_from_other_threads(self):
        import inspect
        from whisper_key.level_overlay import LevelOverlay
        overlay = LevelOverlay(level_provider=lambda: 0.0)
        overlay.root = object()   # anything Tk-like would raise if touched
        overlay._call(lambda: None)
        self.assertEqual(overlay._queue.qsize(), 1)
        for name in ('_call', 'shutdown'):
            self.assertNotIn('.after(', inspect.getsource(getattr(LevelOverlay, name)), name)

    def test_icons_and_brand_mark_render(self):
        try:
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest('Pillow not installed')
        from whisper_key.ui.icons import ICONS, render
        from whisper_key.ui.brand import render_mark
        for name in ICONS:
            image = render(name, 20, '#112233')
            self.assertEqual(image.size, (20, 20), name)
            self.assertGreater(image.getchannel('A').getextrema()[1], 0, f'{name} drew nothing')
        for state in ('idle', 'recording', 'processing'):
            self.assertEqual(render_mark(32, state).size, (32, 32))

    # ── The add-word dialog clipped its buttons at 150% scaling ─────────────
    def test_add_word_dialog_uses_the_scaled_kit_window(self):
        src = (ROOT / 'src' / 'whisper_key' / 'dictionary.py').read_text(encoding='utf-8')
        body = src[src.index('def show_add_word_dialog'):]
        self.assertNotIn('w, h = 380, 160', body, 'fixed pixel sizes clipped at 150% scaling')
        self.assertIn('new_window(', body)
        self.assertIn('entry_var = tk.StringVar(master=root)', body)
