# edit_learning.py
# Learns from the user's own fixes (postprocess.learn_from_edits). After a
# dictation is pasted, the text box it went into is watched for a short while;
# a word changed to a similar-looking one becomes a dictionary word and/or a
# correction. Nothing read here is stored or logged except the learned words.
# The decisions are pure functions; the text box is read by platform/windows/textbox.py.

import json
import logging
import re
import threading
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import List, NamedTuple, Optional

from ruamel.yaml import YAML

from .settings_file import dump_yaml_atomically
from .utils import get_user_app_data_path

logger = logging.getLogger(__name__)

POLL_SECONDS = 0.5
FIND_SECONDS = 2.5        # how long the pasted text may take to show up
UNCHANGED_SECONDS = 60    # give up when nothing was edited
SETTLED_SECONDS = 8       # an edit left alone this long is finished
AWAY_SECONDS = 4          # focus elsewhere this long means the user left
LONGEST_WATCH_SECONDS = 300
MAX_LEARNED = 3           # per dictation; more is a rewrite, not a fix
COMMON_WORD = 3.0         # Zipf frequency from which a word is ordinary
MIN_SIMILARITY = 0.6

_WORD = re.compile(r"\w+(?:[-'’.+#]*\w+)*", re.UNICODE)


class Fix(NamedTuple):
    wrong: str
    right: str
    sentence_start: bool


class Lesson(NamedTuple):
    word: Optional[str]            # to add to the dictionary
    replacement: Optional[tuple]   # (wrong, right) to always correct


def words_of(text: str) -> List[str]:
    return _WORD.findall(unicodedata.normalize('NFC', text or ''))


# ── Which words did the user fix? ───────────────────────────────────────────

# Spelling differences that sound alike shouldn't count as differences.
def _sound(word: str) -> str:
    flat = ''.join(c for c in unicodedata.normalize('NFD', word.lower()) if not unicodedata.combining(c))
    flat = re.sub(r'[\W_]', '', flat)
    for a, b in (('ck', 'k'), ('ph', 'f'), ('c', 'k'), ('q', 'k'), ('w', 'v'), ('z', 's'), ('y', 'i')):
        flat = flat.replace(a, b)
    return flat


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, _sound(a), _sound(b), autojunk=False).ratio()


# "meeting" -> "meetings", "Vilnius" -> "Vilniaus": same word, other form.
def _only_the_ending_changed(a: str, b: str) -> bool:
    a, b = a.lower(), b.lower()
    if a == b:
        return False
    if a.startswith(b) or b.startswith(a):
        return True
    same = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    ends = sorted((len(a) - same, len(b) - same))
    return same >= 4 and ends[0] <= 2 and ends[1] <= 3


def _find_last(needle: list, haystack: list) -> int:
    for i in range(len(haystack) - len(needle), -1, -1):
        if haystack[i:i + len(needle)] == needle:
            return i
    return -1


# `before` is the text box right after pasting, `after` the same box later.
def find_fixes(pasted: str, before: str, after: str) -> List[Fix]:
    p, a, b = words_of(pasted), words_of(before), words_of(after)
    start = _find_last(p, a) if p else -1
    if start < 0 or not b:
        return []
    end = start + len(p)
    # Text around the edit is identical; dropping it keeps the diff small.
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    old, new = a[head:len(a) - tail], b[head:len(b) - tail]
    sentence_starts = _sentence_starts(before)
    fixes, touched = [], 0
    for op, i1, i2, j1, j2 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op == 'equal' or i1 == i2 or head + i1 < start or head + i2 > end:
            continue
        touched += i2 - i1
        if op != 'replace':
            continue
        for x1, x2, y1, y2 in _pair_up(old[i1:i2], new[j1:j2]):
            fixes.append(Fix(' '.join(old[i1 + x1:i1 + x2]), ' '.join(new[j1 + y1:j1 + y2]),
                             head + i1 + x1 in sentence_starts))
    if touched > max(3, 0.4 * len(p)) or len(fixes) > MAX_LEARNED:
        return []
    return fixes


# Matches changed words to their new versions: one to one when the counts
# agree, else the best-sounding group ("tale scale" -> "Tailscale").
def _pair_up(old: list, new: list) -> list:
    if len(old) == len(new):
        pairs = [(i, i + 1, i, i + 1) for i in range(len(old)) if old[i] != new[i]]
        if all(similarity(old[a], new[c]) >= MIN_SIMILARITY for a, _, c, _ in pairs):
            return pairs
    best, best_score = [], MIN_SIMILARITY
    for x1 in range(len(old)):
        for x2 in range(x1 + 1, min(len(old), x1 + 3) + 1):
            for y1 in range(len(new)):
                for y2 in range(y1 + 1, min(len(new), y1 + 3) + 1):
                    score = similarity(' '.join(old[x1:x2]), ' '.join(new[y1:y2]))
                    if score > best_score:
                        best, best_score = [(x1, x2, y1, y2)], score
    return best


def _sentence_starts(text: str) -> set:
    starts, count = {0}, 0
    text = unicodedata.normalize('NFC', text or '')
    matches = list(_WORD.finditer(text))
    for prev, match in zip(matches, matches[1:]):
        count += 1
        if re.search(r'[.!?…\n]', text[prev.end():match.start()]):
            starts.add(count)
    return starts


# ── What is worth remembering? ──────────────────────────────────────────────

# True when `word` is ordinary vocabulary in one of the user's languages.
# Without the word lists everything counts as ordinary: learn less, not wrongly.
def is_common(word: str, languages) -> bool:
    try:
        from wordfreq import zipf_frequency
    except ImportError:
        return True
    for language in languages or ['en']:
        try:
            if zipf_frequency(word, language) >= COMMON_WORD:
                return True
        except LookupError:
            continue
    return False


def _looks_like_a_name(word: str, sentence_start: bool) -> bool:
    return any(c.isupper() for c in word[1:]) or (word[:1].isupper() and not sentence_start)


def lesson_for(fix: Fix, common) -> Optional[Lesson]:
    wrong, right = fix.wrong, fix.right
    if len(right) < 3 or wrong == right or not any(c.isalpha() for c in right):
        return None
    if similarity(wrong, right) < MIN_SIMILARITY or _only_the_ending_changed(wrong, right):
        return None
    wrong_common = all(common(w) for w in wrong.split())
    # Only a capital first letter: a style fix, unless it is a name.
    if wrong.lower() == right.lower() and wrong[1:] == right[1:] and (fix.sentence_start or wrong_common):
        return None
    name = _looks_like_a_name(right, fix.sentence_start)
    right_common = all(common(w) for w in right.split())
    word = right if name or not right_common else None
    # Replacing a real word everywhere would break it where it was meant.
    replacement = None if wrong_common else (wrong, right)
    return Lesson(word, replacement) if word or replacement else None


# ── Saving and undoing ──────────────────────────────────────────────────────

def _settings_path() -> Path:
    return Path(get_user_app_data_path()) / 'user_settings.yaml'


def _ignored_path() -> Path:
    return Path(get_user_app_data_path()) / 'learning_ignored.json'


def _ignored() -> list:
    try:
        return json.loads(_ignored_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []


def _load():
    yaml, path = YAML(), _settings_path()
    data = {}
    if path.exists():
        with open(path, encoding='utf-8') as f:
            data = yaml.load(f) or {}
    words = list((data.get('whisper') or {}).get('hotwords') or [])
    rules = [dict(r) for r in ((data.get('postprocess') or {}).get('replacements') or []) if isinstance(r, dict)]
    return yaml, data, words, rules


def _store(yaml, data, words, rules):
    data.setdefault('whisper', {})['hotwords'] = words
    data.setdefault('postprocess', {})['replacements'] = rules
    dump_yaml_atomically(_settings_path(), yaml, data)


# Applies one lesson to the two lists. An entry the fix shows to be wrong is
# updated or dropped rather than left to fight with the new one.
def merge(fix: Fix, lesson: Optional[Lesson], words: list, rules: list) -> tuple:
    words, rules = list(words), [dict(r) for r in rules]
    wrong, right = fix.wrong, fix.right

    def key(rule):
        return str(rule.get('from', '')).lower()

    undone = [r for r in rules if key(r) == right.lower() and str(r.get('to')) == wrong]
    if undone:                                     # our own correction was the mistake
        return words, [r for r in rules if r not in undone]
    if lesson is None:
        return words, rules
    for rule in rules:
        if str(rule.get('to')) == wrong:
            rule['to'] = right
    if wrong in words:
        words[words.index(wrong)] = right
        words = list(dict.fromkeys(words))
    if lesson.word and lesson.word not in words:
        words.append(lesson.word)
    if lesson.replacement:
        same = [r for r in rules if key(r) == wrong.lower()]
        if same:
            same[0]['to'] = right
        else:
            rules.append({'from': wrong, 'to': right})
    return words, rules


# Returns [(what was learned, undo function)].
def learn(fixes: List[Fix], languages) -> list:
    learned = []
    ignored = _ignored()
    for fix in fixes:
        if [fix.wrong.lower(), fix.right] in ignored:
            continue
        lesson = lesson_for(fix, lambda w: is_common(w, languages))
        yaml, data, words, rules = _load()
        new_words, new_rules = merge(fix, lesson, words, rules)
        if (new_words, new_rules) == (words, rules):
            continue
        _store(yaml, data, new_words, new_rules)
        logger.info("Learned one correction from an edit")
        learned.append((fix.right, _undo(fix, (words, rules), (new_words, new_rules))))
    return learned


def _undo(fix: Fix, old: tuple, new: tuple):
    def undo():
        yaml, data, words, rules = _load()
        if (words, rules) == new:
            words, rules = old
        else:                                      # changed since: only take ours out
            words = [w for w in words if w in old[0] or w not in new[0]]
            rules = [r for r in rules if r in old[1] or r not in new[1]]
        _store(yaml, data, words, rules)
        _ignored_path().write_text(json.dumps(_ignored() + [[fix.wrong.lower(), fix.right]],
                                              ensure_ascii=False), encoding='utf-8')
        logger.info("Forgot a learned correction")
    return undo


# ── Watching ────────────────────────────────────────────────────────────────

class EditLearner:
    """Watches one text box at a time. open_box() returns an object with
    read() -> text or None and has_focus(), or None when there is nothing to
    watch; it is called, like everything else here, on the watching thread."""

    def __init__(self, open_box, on_learned, clock=time.monotonic, sleep=time.sleep):
        self.open_box = open_box
        self.on_learned = on_learned
        self._clock, self._sleep = clock, sleep
        self._current = None

    def watch(self, pasted: str, languages):
        self.finish()
        stop = self._current = threading.Event()
        threading.Thread(target=self._run, args=(pasted, list(languages or []), stop),
                         daemon=True, name='edit-learner').start()

    # A new recording starts: whatever was fixed so far counts.
    def finish(self):
        if self._current:
            self._current.set()

    def _run(self, pasted, languages, stop):
        try:
            before, after = self.observe(pasted, stop)
            if before and after and after != before:
                for what, undo in learn(find_fixes(pasted, before, after), languages):
                    self.on_learned(what, undo)
        except Exception as e:
            logger.warning(f"Learning from edits failed: {type(e).__name__}: {e}")

    # Returns the text box right after the paste and as the user left it.
    def observe(self, pasted, stop) -> tuple:
        target, began = words_of(pasted), self._clock()
        box = before = None
        while before is None:
            box = box or self.open_box()
            text = box.read() if box else None
            if text and _find_last(target, words_of(text)) >= 0:
                before = text
            elif stop.is_set() or self._clock() - began > FIND_SECONDS:
                logger.info("Edits can't be followed in this text box")
                return None, None
            else:
                self._sleep(0.15)
        enough = len(words_of(before)) / 2
        after, changed_at, focused_at = before, None, self._clock()
        while True:
            now = self._clock()
            text = box.read()
            # An emptied box is a sent message: keep what was there before.
            if text and text != after and len(words_of(text)) >= enough:
                after, changed_at = text, now
            if box.has_focus():
                focused_at = now
            if (stop.is_set() or text is None
                    or now - focused_at > AWAY_SECONDS
                    or now - began > LONGEST_WATCH_SECONDS
                    or (changed_at and now - changed_at > SETTLED_SECONDS)
                    or (not changed_at and now - began > UNCHANGED_SECONDS)):
                return before, after
            self._sleep(POLL_SECONDS)
