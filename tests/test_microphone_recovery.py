# tests/test_microphone_recovery.py
# Regression tests for issue #61: after a Bluetooth headset is switched off
# and on, the input stream can stop calling back without raising an error.
# The recorder reports that as "stalled", and a recording start reopens the
# microphone first instead of recording silence.

import contextlib
import io
import time
import unittest
import unittest.mock as mock


class StalledStreamTests(unittest.TestCase):
    def _recorder(self):
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest('numpy not installed')
        from tests.test_smoke import fake_platform_modules, reimport_under, _stand_in_module
        fakes = fake_platform_modules()
        for name in ('sounddevice', 'soxr', 'PIL', 'PIL.Image'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        from whisper_key.audio_recorder import AudioRecorder
        recorder = AudioRecorder.__new__(AudioRecorder)
        recorder._capture_running = True
        return recorder

    def test_a_stream_that_never_delivered_is_not_stalled(self):
        recorder = self._recorder()
        self.assertFalse(recorder.stream_is_stalled(), 'still opening is not the same as gone')

    def test_callbacks_that_stop_mean_a_stall(self):
        recorder = self._recorder()
        recorder._last_audio_time = time.monotonic()
        self.assertFalse(recorder.stream_is_stalled())
        recorder._last_audio_time = time.monotonic() - 5
        self.assertTrue(recorder.stream_is_stalled())
        recorder._capture_running = False
        self.assertFalse(recorder.stream_is_stalled(), 'a released mic (paused) is not stalled')


class RecoverOnRecordingStartTests(unittest.TestCase):
    def _state_manager(self, input_device='default'):
        # Imported here, not at module level, so discovery doesn't run that class twice.
        from tests.test_smoke import WisprOctoberFeatureTests
        sm = WisprOctoberFeatureTests._state_manager(self)
        sm.is_paused = False
        sm.config_manager = mock.Mock()
        sm.config_manager.get_setting.return_value = input_device
        sm._rebind_to_default_input = mock.Mock()
        sm._reopen_chosen_input = mock.Mock()
        return sm

    def test_healthy_stream_is_left_alone(self):
        sm = self._state_manager()
        sm.audio_recorder.stream_is_stalled.return_value = False
        sm._recover_stalled_microphone()
        sm._rebind_to_default_input.assert_not_called()
        sm._reopen_chosen_input.assert_not_called()

    def test_stalled_default_mic_is_rebound(self):
        sm = self._state_manager('default')
        sm.audio_recorder.stream_is_stalled.return_value = True
        with contextlib.redirect_stdout(io.StringIO()):   # its status line has an emoji
            sm._recover_stalled_microphone()
        sm._rebind_to_default_input.assert_called_once()

    def test_stalled_chosen_mic_is_reopened(self):
        sm = self._state_manager(3)
        sm.audio_recorder.stream_is_stalled.return_value = True
        with contextlib.redirect_stdout(io.StringIO()):
            sm._recover_stalled_microphone()
        sm._reopen_chosen_input.assert_called_once()
        sm._rebind_to_default_input.assert_not_called()

    def test_every_dictation_start_checks_first(self):
        from pathlib import Path
        source = (Path(__file__).resolve().parent.parent / 'src' / 'whisper_key' / 'state_manager.py').read_text(encoding='utf-8')
        body = source[source.index('    def _begin_recording(self):'):]
        body = body[:body.index('\n    def ', 10)]
        self.assertIn('self._recover_stalled_microphone()', body)


if __name__ == '__main__':
    unittest.main()
