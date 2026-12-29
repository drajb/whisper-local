# tests/test_edit_learning.py
# What is and isn't learned when the user edits a dictation after pasting it.

import tempfile
import threading
import unittest
import unittest.mock as mock
from pathlib import Path

from tests.test_smoke import fake_platform_modules, reimport_under

ORDINARY = set('we use cloud for the there their meeting meetings at last tale scale and claude '
               'receive please deploy today hello world big small house now it to ship'.split())


class EditLearningTests(unittest.TestCase):
    def setUp(self):
        reimport_under(self, fake_platform_modules())
        from whisper_key import edit_learning
        self.el = edit_learning
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for patch in (mock.patch.object(edit_learning, 'get_user_app_data_path', lambda: str(self.folder)),
                      mock.patch.object(edit_learning, 'is_common', lambda w, langs: w.lower() in ORDINARY)):
            patch.start()
            self.addCleanup(patch.stop)

    def _lesson(self, pasted, edited, around=('', '')):
        before, after = (around[0] + t + around[1] for t in (pasted, edited))
        fixes = self.el.find_fixes(pasted, before, after)
        return [self.el.lesson_for(f, lambda w: w.lower() in ORDINARY) for f in fixes]

    def test_misheard_name_becomes_word_and_correction(self):
        self.assertEqual(self._lesson('We use cavearnets today.', 'We use Kubernetes today.', ('Hi. ', ' Bye')),
                         [('Kubernetes', ('cavearnets', 'Kubernetes'))])

    def test_a_real_word_is_never_replaced_everywhere(self):
        self.assertEqual(self._lesson('We use cloud today', 'We use Claude today'), [('Claude', None)])
        self.assertEqual(self._lesson('We use tale scale now', 'We use Tailscale now'), [('Tailscale', None)])

    def test_misspelling_of_an_ordinary_word_is_only_a_correction(self):
        self.assertEqual(self._lesson('please recieve it', 'please receive it'),
                         [(None, ('recieve', 'receive'))])

    def test_ordinary_edits_teach_nothing(self):
        for old, new in (('we use their house', 'we use there house'),       # both real words
                         ('the meeting today', 'the meetings today'),       # another form
                         ('Vilnius today', 'Vilniaus today'),
                         ('hello world', 'Hello world'),                    # style
                         ('a big house', 'a small house')):                 # other meaning
            with self.subTest(new=new):
                self.assertEqual([x for x in self._lesson(old, new) if x], [])

    def test_rewrites_and_edits_elsewhere_are_ignored(self):
        self.assertEqual(self._lesson('we deploy it today', 'please ship the big house now to world'), [])
        fixes = self.el.find_fixes('hello world', 'We use cavearnets. hello world', 'We use Kubernetes. hello world')
        self.assertEqual(fixes, [])

    def test_typing_on_after_the_paste_is_fine(self):
        self.assertEqual(self._lesson('We use cavearnets', 'We use Kubernetes and the cloud'),
                         [('Kubernetes', ('cavearnets', 'Kubernetes'))])

    def test_learn_updates_the_lists_and_undo_restores_and_remembers(self):
        fix = self.el.Fix('cavearnets', 'Kubernetes', False)
        [(what, undo)] = self.el.learn([fix], ['en'])
        self.assertEqual(what, 'Kubernetes')
        self.assertEqual(self.el._load()[2:], (['Kubernetes'], [{'from': 'cavearnets', 'to': 'Kubernetes'}]))
        undo()
        self.assertEqual(self.el._load()[2:], ([], []))
        self.assertEqual(self.el.learn([fix], ['en']), [])

    def test_a_fix_to_a_learned_word_updates_or_drops_it(self):
        rules = [{'from': 'hetsnar', 'to': 'Hetzmer'}]
        fix = self.el.Fix('Hetzmer', 'Hetzner', False)
        lesson = self.el.lesson_for(fix, lambda w: False)
        words, new = self.el.merge(fix, lesson, ['Hetzmer'], rules)
        self.assertEqual(words, ['Hetzner'])
        self.assertEqual(new[0], {'from': 'hetsnar', 'to': 'Hetzner'})
        back = self.el.Fix('Hetzner', 'hetsnar', False)
        self.assertEqual(self.el.merge(back, None, [], new[:1]), ([], []))

    # A chat box that empties on send must still yield the fix made before it.
    def test_sent_message_counts_as_it_was_before_sending(self):
        texts = iter(['fix cavearnets now', 'fix Kubernetes now', '', '', None])
        box = mock.Mock(read=lambda: next(texts), has_focus=lambda: True)
        learner = self.el.EditLearner(lambda: box, None, sleep=lambda s: None)
        self.assertEqual(learner.observe('fix cavearnets now', threading.Event()),
                         ('fix cavearnets now', 'fix Kubernetes now'))


if __name__ == '__main__':
    unittest.main()
