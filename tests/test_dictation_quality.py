# tests/test_dictation_quality.py
# Regression tests for dictation output quality: the hallucination guard
# (issue #57), language-aware filler removal and the spoken final period
# (issue #56), and the tray's overlay-position tick (issue #49).

import unittest

from tests.test_smoke import ROOT, fake_platform_modules, reimport_under, _stand_in_module


class HallucinationGuardTests(unittest.TestCase):
    # The reporter's two failures: a long invented paragraph from a 2.6 s clip,
    # and a phrase repeated in a loop.
    def test_flags_text_too_long_for_the_clip_and_loops(self):
        from whisper_key.hallucination_guard import suspicion
        self.assertIn('characters', suspicion('x' * 242, 2.64))
        self.assertEqual(suspicion('java.util, java.util, java.util.', 2.58), 'the same phrase repeats')

    def test_leaves_normal_speech_alone(self):
        from whisper_key.hallucination_guard import suspicion, collapse_loops
        sentence = 'Let us meet at three tomorrow to go over the quarterly numbers'
        self.assertIsNone(suspicion(sentence, 3.5))
        self.assertIsNone(suspicion('Hi', 0.2), 'too short to judge by rate')
        # People really do say short words three or four times.
        self.assertIsNone(suspicion('I said no, no, no, no way', 2.0))
        self.assertEqual(collapse_loops('I said no, no, no, no way'), 'I said no, no, no, no way')

    def test_collapses_a_loop_to_one_copy(self):
        from whisper_key.hallucination_guard import collapse_loops
        self.assertEqual(collapse_loops('java.util, java.util, java.util.'), 'java.util.')
        self.assertEqual(collapse_loops('ok ok ok ok ok ok fine'), 'ok fine')

    # The engine decodes a suspect result again without the prompt and
    # hotwords (the usual source of leaked text) and keeps the believable one.
    def test_engine_retries_without_prompt_and_hotwords(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('numpy not installed')
        import logging
        import types
        import unittest.mock as mock
        fakes = fake_platform_modules()
        fakes['faster_whisper'] = _stand_in_module('faster_whisper')
        reimport_under(self, fakes)
        from whisper_key import whisper_engine as we
        engine = we.WhisperEngine.__new__(we.WhisperEngine)
        engine.logger = logging.getLogger('test')
        info = types.SimpleNamespace(language='en', language_probability=0.9)
        calls = []

        def transcribe(audio, **kwargs):
            calls.append(kwargs)
            text = 'Invented paragraph ' * 20 if 'initial_prompt' in kwargs else 'java util'
            return [types.SimpleNamespace(text=text)], info
        engine.model = mock.Mock(transcribe=transcribe)
        audio = np.zeros(int(2.6 * 16000), dtype=np.float32)
        text, _ = engine._guard_against_invention(
            audio, 'Invented paragraph ' * 20, info,
            {'beam_size': 5, 'initial_prompt': 'long prompt', 'hotwords': 'Java'})
        self.assertEqual(text, 'java util')
        self.assertNotIn('initial_prompt', calls[-1])
        self.assertNotIn('hotwords', calls[-1])

    def test_guard_is_a_setting_that_defaults_on(self):
        from ruamel.yaml import YAML
        defaults = YAML(typ='safe').load((ROOT / 'src' / 'whisper_key' / 'config.defaults.yaml').read_text(encoding='utf-8'))
        self.assertIs(defaults['whisper']['hallucination_guard'], True)


class LanguageAwareCleanupTests(unittest.TestCase):
    # "um" is an English filler but a German word ("um 15 Uhr"): fillers go
    # only when the dictation was English or its language is unknown.
    def test_fillers_only_removed_from_english(self):
        from whisper_key.text_postprocess import postprocess
        self.assertEqual(postprocess('Wir deployen um 15 Uhr.', {'cleanup': 'light', '_language': 'de'}),
                         'Wir deployen um 15 Uhr.')
        self.assertEqual(postprocess('So um I think so.', {'cleanup': 'light', '_language': 'en'}),
                         'So I think so.')
        self.assertEqual(postprocess('So um I think so.', {'cleanup': 'light'}), 'So I think so.')

    # Whisper's automatic final period is stripped before spoken cues, so a
    # period the user said at the end survives.
    def test_a_spoken_final_period_survives(self):
        from whisper_key.text_postprocess import postprocess
        config = {'strip_trailing_period': True, 'inline_formatting': True}
        self.assertEqual(postprocess('Send it.', config), 'Send it')
        self.assertTrue(postprocess('Send it period.', config).endswith('.'))


class OverlayMenuTests(unittest.TestCase):
    # The tick follows the live position, and choosing an entry rebuilds the
    # menu (it used to keep the old entry ticked until something else redrew it).
    def test_tick_follows_the_current_position(self):
        import unittest.mock as mock
        fakes = fake_platform_modules()
        fake_pystray = _stand_in_module('pystray')
        fake_pystray.MenuItem = lambda label, action, radio=False, checked=None: (label, action, checked)
        fakes['pystray'] = fake_pystray
        for name in ('PIL', 'PIL.Image'):
            fakes[name] = _stand_in_module(name)
        reimport_under(self, fakes)
        from whisper_key import system_tray
        system_tray.pystray = fake_pystray
        tray = system_tray.SystemTray.__new__(system_tray.SystemTray)
        position = {'value': 'bottom-center'}
        tray.state_manager = mock.Mock(
            get_overlay_position=lambda: position['value'],
            set_overlay_position=lambda p: position.update(value=p))
        tray.refresh_menu = mock.Mock()
        items = {label: (action, checked) for label, action, checked in tray._build_overlay_menu()}
        labels = list(items)
        first, second = items[labels[0]], items[labels[1]]
        second[0](None, None)              # choose another position
        tray.refresh_menu.assert_called_once()
        self.assertTrue(second[1](None))
        self.assertFalse(first[1](None) and position['value'] != 'bottom-center')



class SnippetImportTests(unittest.TestCase):
    # Snippets can be imported from a local CSV (header optional) or from
    # "phrase -> text" lines, the two formats people keep shortcut lists in.
    def _parse(self, text):
        try:
            import tkinter  # noqa: F401
        except ImportError:
            self.skipTest('tkinter not installed')
        from whisper_key.ui.pages.snippets import parse_import
        return parse_import(text)

    def test_csv_with_and_without_a_header(self):
        rows = self._parse('trigger,expansion' + chr(10) + 'my email,a@b.c' + chr(10) + '"sign off","Best,' + chr(10) + 'Alex"' + chr(10))
        self.assertEqual(rows, [('my email', 'a@b.c'), ('sign off', 'Best,' + chr(10) + 'Alex')])
        self.assertEqual(self._parse('my site,https://x.y'), [('my site', 'https://x.y')])

    def test_arrow_lines(self):
        rows = self._parse('my email -> a@b.c' + chr(10) + 'my linkedin → https://l.in/x' + chr(10))
        self.assertEqual(rows, [('my email', 'a@b.c'), ('my linkedin', 'https://l.in/x')])
        self.assertEqual(self._parse(''), [])


if __name__ == '__main__':
    unittest.main()
