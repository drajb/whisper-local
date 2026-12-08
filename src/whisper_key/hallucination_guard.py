# hallucination_guard.py
# Catches the two ways Whisper invents text on short clips (issue #57): far
# more words than anyone can say in the time (the initial prompt or hotwords
# leaking into the output as a made-up paragraph), and a decoder loop that
# repeats one phrase ("java.util, java.util, java.util"). The engine checks
# every result, retries a suspect one without the prompt and hotwords, and
# collapses any loop that survives.

import re

# Fast speech is about 15-20 characters a second (spaces included); 30 allows
# headroom for spoken punctuation and short words. Below MIN_CHARS the rate is
# too noisy to judge: one long word from a half-second clip is fine.
MAX_CHARS_PER_SECOND = 30.0
MIN_CHARS = 40
# A phrase of up to this many words, repeated this many times in a row. People
# do say short words three times ("no, no, no"), so a phrase shorter than
# SHORT_PHRASE_CHARS letters only counts as a loop from SHORT_LOOP_REPEATS.
MAX_PHRASE_WORDS = 6
LOOP_REPEATS = 3
SHORT_PHRASE_CHARS = 5
SHORT_LOOP_REPEATS = 5

_WORD = re.compile(r"\S+")


def _normalise(word: str) -> str:
    return re.sub(r"[^\w]", "", word.lower())


# The first run of a phrase repeated LOOP_REPEATS+ times in a row, as
# (start_word, phrase_length, repeats), or None.
def _find_loop(words):
    keys = [_normalise(w) for w in words]
    for size in range(1, MAX_PHRASE_WORDS + 1):
        for start in range(0, len(keys) - size * LOOP_REPEATS + 1):
            phrase = keys[start:start + size]
            if not any(phrase):
                continue
            repeats = 1
            while keys[start + repeats * size:start + (repeats + 1) * size] == phrase:
                repeats += 1
            needed = LOOP_REPEATS if len(''.join(phrase)) >= SHORT_PHRASE_CHARS else SHORT_LOOP_REPEATS
            if repeats >= needed:
                return start, size, repeats
    return None


# Why `text` looks invented for a clip of `duration_s` seconds, or None.
def suspicion(text: str, duration_s: float):
    text = (text or '').strip()
    if not text:
        return None
    if duration_s > 0 and len(text) >= MIN_CHARS and len(text) / duration_s > MAX_CHARS_PER_SECOND:
        return f"{len(text)} characters from {duration_s:.1f}s of audio"
    if _find_loop(_WORD.findall(text)):
        return "the same phrase repeats"
    return None


# Keeps one copy of every phrase that repeats like a loop (see _find_loop).
# "java.util, java.util, java.util." -> "java.util."
def collapse_loops(text: str) -> str:
    words = _WORD.findall(text or '')
    while True:
        loop = _find_loop(words)
        if not loop:
            break
        start, size, repeats = loop
        kept = words[start + (repeats - 1) * size:start + repeats * size]   # the last copy keeps the final punctuation
        words = words[:start] + kept + words[start + repeats * size:]
    return ' '.join(words)
