# tests/test_idle_unload.py
# Freeing the model's memory between dictations (whisper.unload_after_seconds).

import types
import unittest

from tests.test_delivery_safety import DeliveryHarness


# Stands in for the CTranslate2 model inside faster-whisper's WhisperModel.
class FakeCt2:
    def __init__(self, device):
        self.device, self.model_is_loaded, self.kept, self.full = device, True, None, False

    def unload_model(self, to_cpu=False):
        self.kept, self.model_is_loaded = to_cpu, False

    def load_model(self):
        if self.full:
            raise RuntimeError('CUDA failed with error out of memory')
        self.model_is_loaded = True


class IdleUnloadTests(unittest.TestCase):
    def _engine(self, device='cuda', **attrs):
        self.harness = DeliveryHarness(self)   # imports the app with heavy parts faked
        from whisper_key.whisper_engine import WhisperEngine
        import logging
        engine = WhisperEngine.__new__(WhisperEngine)
        engine.logger = logging.getLogger('test')
        engine.device, engine.unload_after = device, 60
        engine.model = types.SimpleNamespace(model=FakeCt2(device))
        engine._transcribe = lambda audio: 'hi' if engine.model.model.model_is_loaded else None
        for name, value in attrs.items():
            setattr(engine, name, value)
        self.addCleanup(lambda: engine._unload_timer and engine._unload_timer.cancel())
        return engine, engine.model.model

    def test_an_idle_model_is_unloaded_and_loaded_again_when_needed(self):
        for device, completely, kept in (('cuda', False, True), ('cuda', True, False), ('cpu', False, False)):
            with self.subTest(device=device, completely=completely):
                engine, model = self._engine(device, unload_completely=completely)
                engine._unload_if_idle()
                self.assertFalse(model.model_is_loaded)
                self.assertEqual(model.kept, kept)
                self.assertEqual(engine.transcribe_audio(b'audio'), 'hi')

    def test_a_model_in_use_stays(self):
        engine, model = self._engine()
        engine._schedule_unload()
        engine._unload_if_idle()                # a timer that fired just before
        self.assertTrue(model.model_is_loaded)
        engine._unload_due = 0.0
        engine._is_recording = lambda: True     # talking for longer than the limit
        engine._unload_if_idle()
        self.assertTrue(model.model_is_loaded)

    def test_off_by_default(self):
        engine, _ = self._engine(unload_after=0)
        engine.prepare()
        engine.transcribe_audio(b'audio')
        self.assertIsNone(engine._unload_timer)

    def test_a_failed_reload_is_reported_not_raised(self):
        engine, model = self._engine()
        engine._unload_if_idle()
        model.full = True
        engine._prepare()
        self.assertIsNone(engine.transcribe_audio(b'audio'))
        self.assertIn('out of memory', engine.last_error)

    def test_starting_to_record_brings_the_model_back(self):
        engine, _ = self._engine()
        manager, asked = self.harness.sm, []
        manager.whisper_engine = types.SimpleNamespace(prepare=asked.append)
        manager.audio_recorder.get_recording_status.return_value = True
        manager._update_ui_state('processing')
        self.assertEqual(asked, [])
        manager._update_ui_state('recording')
        self.assertTrue(asked[0]())


if __name__ == '__main__':
    unittest.main()
