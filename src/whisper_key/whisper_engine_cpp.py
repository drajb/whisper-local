# whisper_engine_cpp.py
# Opt-in whisper.cpp backend (pip install 'whisper-local[whispercpp]'), selected
# via whisper.backend: whisper_cpp. Mirrors WhisperEngine's public API so the rest
# of the app is backend-agnostic. Better on Apple Silicon; uses GGUF models.

import logging
import os
import time
from typing import Callable, Optional

import numpy as np


# ── Decoder settings shared with file_transcription ──────────────────────────
# Dictation and file jobs build their whisper.cpp params here, so both honour
# whisper.beam_size, whisper.hotwords and the initial prompt the same way.

# pywhispercpp fixes the sampling strategy when a model is built, so beam
# search is chosen at load time. beam_size above 1 matches faster-whisper's
# beam search; 1 keeps whisper.cpp's greedy default.
def sampling_params(beam_size) -> dict:
    beam_size = int(beam_size or 1)
    if beam_size <= 1:
        return {}
    return {'params_sampling_strategy': 1,
            'beam_search': {'beam_size': beam_size, 'patience': -1.0}}


# whisper.cpp has no hotwords option, so hotwords go into the initial prompt
# ahead of any prompt text, the order faster-whisper uses. The prompt is sent
# on every call because pywhispercpp keeps params from the previous one, so an
# app rule's prompt would otherwise stick to later recordings.
# carry_initial_prompt repeats the prompt in every 30 s window, as
# faster-whisper does with hotwords. In testing, a 9-minute recording with
# hotwords looped (65 copies of a 20-passage text) or dropped passages
# without it, and came out clean with it.
def prompt_params(initial_prompt, hotwords) -> dict:
    parts = []
    if hotwords:
        parts.append(', '.join(str(word) for word in hotwords))
    if initial_prompt:
        parts.append(str(initial_prompt))
    prompt = ' '.join(parts).strip()
    return {'initial_prompt': prompt, 'carry_initial_prompt': bool(prompt)}


class WhisperEngineCpp:
    def __init__(self,
                 model_key: str = "base.en",
                 device: str = "cpu",
                 compute_type: str = "int8",
                 language: Optional[str] = None,
                 beam_size: int = 5,
                 initial_prompt: str = "",
                 hotwords: Optional[list] = None,
                 task: str = "transcribe",
                 vad_manager=None,
                 model_registry=None,
                 log_transcriptions: bool = False,
                 languages: Optional[list] = None,
                 hallucination_guard: bool = True):

        try:
            from pywhispercpp.model import Model
        except ImportError as e:
            raise RuntimeError(
                "whisper.cpp backend requested but pywhispercpp is not installed. "
                "Install with: pip install 'whisper-local[whispercpp]' "
                "or pip install pywhispercpp"
            ) from e

        self.model_key = model_key
        self.device = device
        self.compute_type = compute_type
        self.language = None if language in (None, 'auto') else language
        self.beam_size = beam_size
        self.initial_prompt = initial_prompt or None
        self.hotwords = hotwords or []
        self.task = task if task in ('transcribe', 'translate') else 'transcribe'
        self.log_transcriptions = log_transcriptions
        # Retries a result that looks invented (see hallucination_guard.py).
        self.hallucination_guard = hallucination_guard
        self.vad_manager = vad_manager
        self.registry = model_registry
        self.logger = logging.getLogger(__name__)
        self.model = None
        self._loading_thread = None
        self._progress_callback = None
        # Same contract as WhisperEngine: see dictation_languages.py.
        from .dictation_languages import normalize_languages
        self.allowed_languages = normalize_languages(languages)
        self.last_language_outsider = None

        self._Model = Model
        n_threads = max(1, (os.cpu_count() or 4) - 1)
        self._n_threads = n_threads

        self._load_model()

    def _load_model(self):
        print(f"🧠 Loading whisper.cpp model [{self.model_key}]...")
        print("   (Model files auto-download from ggerganov/whisper.cpp on first use)")
        try:
            self.model = self._Model(self.model_key, n_threads=self._n_threads,
                                     **sampling_params(self.beam_size))
            print(f"   ✓ whisper.cpp model [{self.model_key}] ready! (threads={self._n_threads})")
            self._warmup()
        except Exception as e:
            self.logger.error(f"Failed to load whisper.cpp model '{self.model_key}': {e}")
            raise

    # Mirror of WhisperEngine._language_from_allowed, using pywhispercpp's
    # auto_detect_language(), which returns probabilities for every language.
    def _language_from_allowed(self, audio_data):
        from .dictation_languages import choose_language
        if len(self.allowed_languages) == 1:
            return self.allowed_languages[0]
        try:
            _best, probabilities = self.model.auto_detect_language(audio_data)
        except Exception as e:
            self.logger.debug(f"Language detection failed, using auto: {e}")
            return None
        language, outsider = choose_language(dict(probabilities), self.allowed_languages)
        self.last_language_outsider = outsider
        return language

    def _warmup(self):
        try:
            silent = np.zeros(16000, dtype=np.float32)
            t0 = time.time()
            self.model.transcribe(silent)
            self.logger.info(f"whisper.cpp warmup in {time.time() - t0:.2f}s")
        except Exception as e:
            self.logger.debug(f"whisper.cpp warmup skipped: {e}")

    # Runs one decode and joins the segments into plain text.
    def _decode(self, audio_data, transcribe_kwargs) -> str:
        segments = self.model.transcribe(audio_data, **transcribe_kwargs)
        parts = []
        for s in segments:
            text_chunk = getattr(s, 'text', None) or (s if isinstance(s, str) else '')
            parts.append(text_chunk.strip())
        # whisper.cpp segments carry no leading space, unlike faster-whisper's
        return ' '.join(p for p in parts if p)

    # Same rule as WhisperEngine (issue #57): a short clip that comes back as a
    # long paragraph or a loop is usually the prompt or hotwords leaking in.
    # Decode it again with an empty prompt (sent explicitly, since pywhispercpp
    # keeps the last call's params), keep whichever result is believable, and
    # collapse any loop that is left.
    def _guard_against_invention(self, audio_data, text, transcribe_kwargs) -> str:
        from .hallucination_guard import suspicion, collapse_loops
        duration = len(audio_data) / 16000.0
        reason = suspicion(text, duration)
        if not reason:
            return text
        self.logger.warning(f"Transcript looks invented ({reason}); decoding again without "
                            "the prompt and hotwords")
        retry_kwargs = {**transcribe_kwargs, **prompt_params(None, None)}
        try:
            retry_text = self._decode(audio_data, retry_kwargs)
        except Exception as e:
            self.logger.warning(f"Retry failed, keeping the first result: {e}")
            retry_text = ''
        if retry_text and (not suspicion(retry_text, duration) or len(retry_text) < len(text)):
            text = retry_text
        return collapse_loops(text)

    def transcribe_audio(self,
                         audio_data: Optional[np.ndarray]) -> Optional[str]:
        if audio_data is None or len(audio_data) == 0:
            self.logger.warning("No audio data to transcribe")
            return None

        try:
            if self.vad_manager and self.vad_manager.is_available():
                if not self.vad_manager.check_audio_for_speech(audio_data):
                    print("   ✗ No speech detected, skipping transcription")
                    return None

            if len(audio_data.shape) > 1:
                audio_data = audio_data.flatten()
            audio_data = audio_data.astype(np.float32)

            # Always pass both: pywhispercpp defaults language to 'en' (which
            # translates any other language), and it keeps params set by a
            # previous call, so a per-app translate would stick otherwise.
            self.last_language_outsider = None
            language = self.language
            if language is None and self.allowed_languages:
                language = self._language_from_allowed(audio_data)
            kwargs = {
                'language': language or 'auto',
                'translate': self.task == 'translate',
                **prompt_params(self.initial_prompt, getattr(self, 'hotwords', None)),
            }

            t0 = time.time()
            transcribed_text = self._decode(audio_data, kwargs)
            if getattr(self, 'hallucination_guard', True) and transcribed_text:
                transcribed_text = self._guard_against_invention(audio_data, transcribed_text, kwargs)

            elapsed = time.time() - t0
            print(f"   ✓ Transcription completed in {elapsed:.1f} seconds")

            if self.log_transcriptions:
                self.logger.info(f"Transcribed: '{transcribed_text}'")
            else:
                self.logger.info(f"Transcribed {len(transcribed_text)} chars")

            return transcribed_text or None

        except Exception as e:
            self.logger.error(f"Transcription failed: {e}", exc_info=True)
            print(f"❌ Transcription failed: {e}")
            return None

    def change_model(self,
                      new_model_key: str,
                      progress_callback: Optional[Callable[[str], None]] = None) -> bool:
        if new_model_key == self.model_key:
            return False
        try:
            if progress_callback:
                progress_callback(f"Loading whisper.cpp model {new_model_key}...")
            self.model = self._Model(new_model_key, n_threads=self._n_threads,
                                     **sampling_params(self.beam_size))
            self.model_key = new_model_key
            self._warmup()
            if progress_callback:
                progress_callback(f"Model {new_model_key} ready")
            return True
        except Exception as e:
            self.logger.error(f"Model change failed: {e}")
            if progress_callback:
                progress_callback(f"Model change failed: {e}")
            return False

    def is_loading(self) -> bool:
        return False
