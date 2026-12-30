# tests/test_language_memory.py
# Choosing the language of a dictation too short to recognise: recent use, and
# deleting a dictation to say it again.

import unittest

from tests.test_delivery_safety import DeliveryHarness


class LanguageMemoryTests(unittest.TestCase):
    MINE = ['en', 'ru', 'lt', 'es']

    def setUp(self):
        from whisper_key.dictation_languages import LanguageMemory
        self.now = 0.0
        self.memory = LanguageMemory(clock=lambda: self.now)

    def _say(self, probabilities, seconds=1.2, verdict='kept'):
        self.memory.judge_last(verdict)
        return self.memory.pick(probabilities, self.MINE, seconds)

    def test_an_unclear_word_follows_the_language_in_use(self):
        unclear = {'ru': .6, 'en': .2, 'lt': .1}
        self.assertEqual(self._say(unclear), 'ru', 'nothing known yet')
        self.memory = type(self.memory)(clock=lambda: self.now)
        self._say({'en': .99}, seconds=9)
        self.assertEqual(self._say(unclear), 'en')
        self.assertEqual(self._say({'ru': .98, 'en': .01}), 'ru', 'a clear word still switches')
        self.assertEqual(self._say({'es': .6, 'ru': .3}, seconds=8), 'es', 'long speech speaks for itself')
        self.now += 3600
        self.assertEqual(self._say(unclear), 'ru', 'an hour later it no longer counts')

    def test_each_redo_tries_another_language(self):
        said = {'ru': .7, 'es': .2, 'lt': .06, 'en': .04}
        tried = [self._say(said)] + [self._say(said, verdict='redo') for _ in range(3)]
        self.assertEqual(tried, ['ru', 'es', 'lt', 'en'])
        self.assertEqual(self._say(said, verdict='redo'), 'ru', 'all tried: listens afresh')
        self.assertEqual(self.memory._rejected, [])

    def test_deleting_a_long_dictation_says_nothing_about_its_language(self):
        said = {'ru': .7, 'es': .3}
        self._say(said, seconds=12)
        self.assertEqual(self._say(said, verdict='redo'), 'ru')

    # Saying a misheard word again must not jump to another language at once.
    def test_a_sure_language_survives_the_first_redo(self):
        sure = {'en': .99, 'lt': .01}
        self.assertEqual([self._say(sure), self._say(sure, verdict='redo'), self._say(sure, verdict='redo')],
                         ['en', 'en', 'lt'])

    def test_the_language_a_redo_settled_on_is_remembered(self):
        self._say({'ru': .7, 'lt': .3})
        self._say({'ru': .7, 'lt': .3}, verdict='redo')
        self.assertEqual(self._say({'ru': .7, 'lt': .3}), 'lt')


class RedoTests(unittest.TestCase):
    # Two dictations through the real pipeline, `gap` seconds apart. Returns
    # what the engine was told about the first one.
    def _verdict(self, deleted, gap, first_text='hello there'):
        harness = DeliveryHarness(self)
        manager = harness.sm
        from whisper_key.dictation_languages import LanguageMemory
        memory, verdicts = LanguageMemory(), []
        memory.judge_last = verdicts.append
        manager.whisper_engine.language_memory = memory
        manager._delete_key_used = lambda: False
        manager.whisper_engine.transcribe_audio.return_value = first_text
        harness.dictate()
        manager._delete_key_used = lambda: deleted
        if manager._delivered_at is not None:
            manager._delivered_at -= gap
        harness.dictate()
        return verdicts[1]

    def test_only_a_quick_repeat_after_deleting_is_a_redo(self):
        self.assertEqual(self._verdict(deleted=True, gap=4), 'redo')
        self.assertEqual(self._verdict(deleted=True, gap=40), 'kept')
        self.assertEqual(self._verdict(deleted=False, gap=4), 'kept')
        self.assertIsNone(self._verdict(deleted=True, gap=4, first_text=None), 'nothing was typed')


if __name__ == '__main__':
    unittest.main()
