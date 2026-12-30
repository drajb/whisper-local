# dictation_languages.py
# "Languages you speak", like Wispr Flow's Dictation Languages. With
# `whisper.language: auto`, Whisper picks from all ~100 languages, and on a
# short or accented clip it sometimes picks one the user never speaks (English
# heard as Welsh or Malay). Listing the languages you dictate in restricts the
# choice to those. Speech that is clearly in some other language is reported,
# so the user can add it, instead of being silently forced into the wrong one.
# Pure functions; both engines (faster-whisper and whisper.cpp) use them.

import re
import time

# How sure detection must be before speech outside the list is called out.
# Below this the top guess is noise, and nagging about it would be worse than
# saying nothing.
OUTSIDER_CONFIDENCE = 0.7

# Names for the notice. Anything missing is shown by its code.
LANGUAGE_NAMES = {
    'en': 'English', 'es': 'Spanish', 'fr': 'French', 'de': 'German',
    'it': 'Italian', 'pt': 'Portuguese', 'nl': 'Dutch', 'pl': 'Polish',
    'ru': 'Russian', 'uk': 'Ukrainian', 'ja': 'Japanese', 'zh': 'Chinese',
    'ko': 'Korean', 'hi': 'Hindi', 'ar': 'Arabic', 'tr': 'Turkish',
    'sv': 'Swedish', 'da': 'Danish', 'no': 'Norwegian', 'fi': 'Finnish',
    'cs': 'Czech', 'el': 'Greek', 'he': 'Hebrew', 'id': 'Indonesian',
    'ms': 'Malay', 'vi': 'Vietnamese', 'th': 'Thai', 'ro': 'Romanian',
    'hu': 'Hungarian', 'cy': 'Welsh', 'ca': 'Catalan', 'bn': 'Bengali',
    'ta': 'Tamil', 'ur': 'Urdu', 'fa': 'Persian', 'tl': 'Tagalog',
}


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


# The configured list as clean codes. Accepts a YAML list or the Settings
# window's "en, fr" string; drops blanks, "auto" and duplicates, keeps order.
def normalize_languages(value) -> list:
    if value is None:
        return []
    items = re.split(r'[,\s]+', value) if isinstance(value, str) else list(value)
    codes = []
    for item in items:
        code = str(item).strip().lower()
        if code and code != 'auto' and re.fullmatch(r'[a-z]{2,3}', code) and code not in codes:
            codes.append(code)
    return codes


# Chooses the language to transcribe in from detection results.
#   probabilities: {code: probability} over every language the model knows
#   allowed:       the user's languages (normalized)
# Returns (language, outsider): language is the most likely of the allowed
# ones, and outsider is the code of a language outside the list that the
# speech was confidently in (else None), so the caller can offer to add it.
def choose_language(probabilities: dict, allowed: list):
    if not allowed:
        return None, None
    if len(allowed) == 1:
        language = allowed[0]
    else:
        language = max(allowed, key=lambda code: probabilities.get(code, 0.0))
    outsider = None
    if probabilities:
        top = max(probabilities, key=probabilities.get)
        if top not in allowed and probabilities[top] >= OUTSIDER_CONFIDENCE:
            outsider = top
    return language, outsider


# Which language a SHORT dictation is in. A second of speech is often too little
# to tell (87% right on native speakers, less with an accent; 98% at 2.5 s), so
# two things the user does count as well: the language they were just using, and
# deleting a dictation to say it again, which means the last guess was wrong.
class LanguageMemory:
    SHORT_SECONDS = 3.0
    REDO_SECONDS = 6.0        # longer clips are recognised reliably
    RECENT_SECONDS = 15 * 60
    RECENT_BOOST = 8.0
    # Detection this sure is believed once even against a redo: the user may
    # only be saying a misheard word again in the same language.
    SURE = 0.97

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._last = None         # (language, seconds) of the last dictation
        self._recent = None       # (language, when) the user last kept
        self._rejected = []       # languages tried in this run of redos

    # What became of the last dictation: 'kept', 'redo' (deleted and now said
    # again), 'deleted' (not said again soon) or None (nothing was delivered).
    def judge_last(self, verdict):
        last, self._last = self._last, None
        if verdict == 'redo' and last and last[1] < self.REDO_SECONDS:
            self._rejected.append(last[0])
            return
        self._rejected = []
        if verdict == 'kept' and last:
            self._recent = (last[0], self._clock())

    def pick(self, probabilities: dict, allowed: list, seconds: float):
        def score(code):
            value = max(probabilities.get(code, 0.0), 1e-6)
            fresh = self._recent and self._clock() - self._recent[1] < self.RECENT_SECONDS
            if seconds < self.SHORT_SECONDS and fresh and code == self._recent[0]:
                value *= self.RECENT_BOOST
            return value

        choice = max(allowed, key=score)
        if choice in self._rejected and seconds < self.REDO_SECONDS:
            total = sum(probabilities.get(code, 0.0) for code in allowed) or 1.0
            sure = probabilities.get(choice, 0.0) / total >= self.SURE
            others = [code for code in allowed if code not in self._rejected]
            if others and not (sure and len(self._rejected) == 1):
                choice = max(others, key=score)
            elif not others:
                self._rejected = []     # every language was tried: start over
        self._last = (choice, seconds)
        return choice
