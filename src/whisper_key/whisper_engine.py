# whisper_engine.py
# The default speech-recognition backend, wrapping faster-whisper (CTranslate2).
# Loads the model once at startup and warms it with a dummy transcription so the
# user's first real recording isn't slowed by lazy initialisation. Model switches
# happen on a background thread with progress callbacks so the UI stays live.
# `whisper_engine_cpp.py` and `whisper_engine_openvino.py` mirror this class's
# API for the opt-in backends — the shared contract (including reading language/
# task/initial_prompt at transcribe time, since state_manager mutates them on
# the live engine) is enforced by EngineContractTests in tests/test_smoke.py.

import logging
import time
import threading
from typing import Optional, Callable

import numpy as np

from .utils import import_ctranslate2_without_optional_backends
# Before faster_whisper, which imports ctranslate2: see the helper for why.
import_ctranslate2_without_optional_backends()
from faster_whisper import WhisperModel  # noqa: E402

# Approximate on-disk download sizes for the standard Whisper models, shown in
# the first-run download message so the wait is expected, not mysterious. Keyed
# by the leading size token (handles ".en" and "large-v3" style keys). Unknown
# models just omit the size hint.
_MODEL_SIZE_HINTS = {
    'tiny': '~75 MB',
    'base': '~141 MB',
    'small': '~465 MB',
    'medium': '~1.5 GB',
    'large': '~3 GB',
    'distil': '~1.5 GB',
}


def _model_size_hint(model_key: str) -> str:
    key = (model_key or '').lower()
    for prefix, size in _MODEL_SIZE_HINTS.items():
        if key.startswith(prefix):
            return size
    return ''


class WhisperEngine:
    def __init__(self,
                 model_key: str = "tiny",
                 device: str = "cpu",
                 compute_type: str = "int8",
                 language: str = None,
                 beam_size: int = 5,
                 initial_prompt: str = "",
                 hotwords: list = None,
                 task: str = "transcribe",
                 vad_manager = None,
                 model_registry = None,
                 log_transcriptions: bool = False,
                 languages: list = None,
                 hallucination_guard: bool = True,
                 unload_after: float = 0,
                 unload_completely: bool = False):

        self.model_key = model_key
        self.device = device
        self.compute_type = compute_type
        self.language = None if language == 'auto' else language
        self.beam_size = beam_size
        self.initial_prompt = initial_prompt or None
        self.hotwords = ", ".join(hotwords) if hotwords else None
        self.task = task if task in ('transcribe', 'translate') else 'transcribe'
        self.model = None
        self.logger = logging.getLogger(__name__)
        self.registry = model_registry
        self.log_transcriptions = log_transcriptions

        self._loading_thread = None
        self._progress_callback = None

        self.unload_after = float(unload_after or 0)
        self.unload_completely = bool(unload_completely)
        self.vad_manager = vad_manager
        # Why the last transcribe_audio() returned nothing, when it was an
        # error rather than silence. The pipeline reads it so a CUDA fault
        # mid-session is reported as a failure, not as "no speech detected".
        self.last_error = None
        # The user's dictation languages (see dictation_languages.py). Only
        # consulted when `language` is auto; an explicit language or an app
        # rule's language always wins.
        from .dictation_languages import normalize_languages
        self.allowed_languages = normalize_languages(languages)
        # Set when the last recording was confidently in a language outside
        # that list; the pipeline offers to add it.
        self.last_language_outsider = None
        # Retries a result that looks invented (see hallucination_guard.py).
        self.hallucination_guard = hallucination_guard

        self._load_model()
        self._schedule_unload()
    
    def _get_model_source(self, model_key: str) -> str:
        if self.registry:
            return self.registry.get_source(model_key)
        return model_key

    def _is_model_cached(self, model_key: str = None) -> bool:
        if model_key is None:
            model_key = self.model_key
        if self.registry:
            return self.registry.is_model_cached(model_key)
        return False

    # A local folder is loaded where it is and never downloaded, so an
    # incomplete one must fail to load, not announce a download first.
    def _is_local_model(self) -> bool:
        model = self.registry.get_model(self.model_key) if self.registry else None
        return bool(model and getattr(model, 'is_local_path', False))

    # The device CTranslate2 actually picked, which differs from `device` when
    # the config says 'auto'. --selftest reports this one (issue #43).
    @property
    def active_device(self) -> str:
        return getattr(getattr(self.model, 'model', None), 'device', None) or self.device

    def _load_model(self):
        try:
            print(f"🧠 Loading Whisper AI model [{self.model_key}]...")

            was_cached = self._is_model_cached()
            if not was_cached and not self._is_local_model():
                size = _model_size_hint(self.model_key)
                size_note = f" ({size})" if size else ""
                print(f"⬇  Downloading the '{self.model_key}' model{size_note} — "
                      "first run only. This can take a few minutes; a progress bar "
                      "appears below.")

            if self.device == 'cuda':
                self._verify_gpu_runtime()

            model_source = self._get_model_source(self.model_key)
            self.model = WhisperModel(
                model_source,
                device=self.device,
                compute_type=self.compute_type
            )

            if not was_cached:
                print("\n")  # Workaround for download status bar misplacement

            print(f"   ✓ Whisper model [{self.model_key}] ready!")
            device_label = "GPU" if self.device == "cuda" else "CPU"
            print(f"   ✓ Running on {device_label} with {self.compute_type} precision")
            self._warmup()

        except Exception as e:
            self.logger.error(f"Failed to load Whisper model: {e}")
            raise

    # Fail fast when the CUDA runtime is incomplete. The model itself loads
    # without cuBLAS/cuDNN; their absence only shows on the first inference,
    # as a hang rather than an error (issue #15). Raising RuntimeError here
    # routes through the caller's GPU-failure path, which offers GPU setup or
    # CPU instead of freezing on the user's first dictation.
    def _verify_gpu_runtime(self):
        try:
            from .hardware_detection import missing_gpu_libraries
        except ImportError:
            return  # no platform backend (Linux CI): nothing to probe
        missing = missing_gpu_libraries()
        if missing:
            raise RuntimeError(
                f"CUDA libraries not found: {', '.join(missing)}. "
                "Re-run GPU setup to install them, or switch to CPU."
            )

    def _load_model_async(self,
                          new_model_key: str,
                          progress_callback: Optional[Callable[[str], None]] = None):
        def _background_loader():
            # Capture before any callback so the except handler can always restore
            # it (a progress_callback that raises must not cause UnboundLocalError).
            old_model_key = self.model_key
            try:
                if progress_callback:
                    progress_callback("Checking model cache...")

                was_cached = self._is_model_cached(new_model_key)

                if progress_callback:
                    if was_cached:
                        progress_callback("Loading cached model...")
                    else:
                        progress_callback("Downloading model...")

                self.logger.info(f"Loading Whisper model: {new_model_key} (async)")

                model_source = self._get_model_source(new_model_key)
                new_model = WhisperModel(
                    model_source,
                    device=self.device,
                    compute_type=self.compute_type
                )
                self.model = new_model

                self.model_key = new_model_key
                self.logger.info(f"Whisper model [{new_model_key}] loaded successfully (async)")
                self._schedule_unload()

                if progress_callback:
                    progress_callback("Model ready!")

            except Exception as e:
                self.model_key = old_model_key
                self.logger.error(f"Failed to load Whisper model async: {e}")
                if progress_callback:
                    progress_callback(f"Failed to load model: {e}")
                raise
            finally:
                self._loading_thread = None
                self._progress_callback = None

        if self._loading_thread and self._loading_thread.is_alive():
            self.logger.warning("Model loading already in progress, ignoring new request")
            return
        
        self._progress_callback = progress_callback
        self._loading_thread = threading.Thread(target=_background_loader, daemon=True)
        self._loading_thread.start()
    
    def is_loading(self) -> bool:
        return self._loading_thread is not None and self._loading_thread.is_alive()
    

    def _warmup(self):
        try:
            silent = np.zeros(16000, dtype=np.float32)
            t0 = time.time()
            segments, _ = self.model.transcribe(
                silent, language=self.language, beam_size=1, vad_filter=False
            )
            for _ in segments:
                pass
            self.logger.info(f"Whisper warmup completed in {time.time() - t0:.2f}s")
        except Exception as e:
            self.logger.debug(f"Whisper warmup skipped: {e}")

    # ── Memory only while dictating (whisper.unload_after_seconds) ──────────
    # A model nobody is using can hold gigabytes. After a quiet spell it is
    # unloaded, and loading it again starts with the next recording, so it is
    # normally back before the user has finished talking.
    unload_after = 0
    unload_completely = False
    _unload_timer = None
    _unload_due = 0.0
    _is_recording = None
    _model_lock = threading.RLock()

    # Called when a recording starts. Returns at once. is_recording() tells
    # whether it is still running: a long one must not be unloaded under.
    def prepare(self, is_recording=None):
        self._is_recording = is_recording
        if self.unload_after > 0:
            threading.Thread(target=self._prepare, daemon=True, name='whisper-reload').start()

    def _prepare(self):
        with self._model_lock:
            try:
                self._ensure_loaded()
            except Exception as e:
                # transcribe_audio() tries again and reports it if it still fails.
                self.logger.warning(f"Could not load the model yet: {e}")
            self._schedule_unload()

    def _ensure_loaded(self):
        ct2_model = getattr(self.model, 'model', None)
        if getattr(ct2_model, 'model_is_loaded', True) is False:
            t0 = time.time()
            ct2_model.load_model()
            self.logger.info(f"Model loaded again in {time.time() - t0:.2f}s")

    def _schedule_unload(self):
        if self.unload_after <= 0:
            return
        if self._unload_timer:
            self._unload_timer.cancel()
        self._unload_due = time.monotonic() + self.unload_after
        self._unload_timer = threading.Timer(self.unload_after, self._unload_if_idle)
        self._unload_timer.daemon = True
        self._unload_timer.start()

    # On a GPU the model moves to normal memory, from where it returns fastest;
    # with unload_completely, and always on the CPU, it is dropped and read from
    # disk again.
    def _unload_if_idle(self):
        with self._model_lock:
            # Used again while this timer was waiting for the lock.
            if time.monotonic() < self._unload_due - 0.05:
                return
            if self._is_recording and self._is_recording():
                self._schedule_unload()
                return
            ct2_model = getattr(self.model, 'model', None)
            if getattr(ct2_model, 'model_is_loaded', False) is not True:
                return
            keep = self.active_device == 'cuda' and not self.unload_completely
            try:
                ct2_model.unload_model(to_cpu=keep)
                self.logger.info("Model idle: " + ("moved to normal memory" if keep else "unloaded"))
            except Exception as e:
                self.logger.warning(f"Could not unload the idle model: {e}")

    # The model is loaded first if it was idle; see _transcribe() for the rest.
    def transcribe_audio(self, audio_data: np.ndarray) -> Optional[str]:
        with self._model_lock:
            try:
                self._ensure_loaded()
                return self._transcribe(audio_data)
            except Exception as e:
                # E.g. another program took the GPU's memory in the meantime.
                self.last_error = str(e) or e.__class__.__name__
                self.logger.error(f"Could not load the model again: {e}")
                return None
            finally:
                self._schedule_unload()

    # Mono float32 @ 16 kHz in, plain text out (None/'' when there's no speech).
    # An optional VAD pre-check short-circuits silent clips so we don't pay for a
    # full decode on an accidental hotkey press. Callers rely on this contract —
    # whisper_engine_cpp and system_audio both feed it the same array shape.
    # A short clip that comes back as a long paragraph, or as one phrase over
    # and over, is Whisper inventing text, usually from the initial prompt or
    # hotwords (issue #57). Decode it again without them, keep whichever result
    # is believable, and collapse any loop that is left.
    def _guard_against_invention(self, audio_data, text, info, transcribe_kwargs):
        from .hallucination_guard import suspicion, collapse_loops
        duration = len(audio_data) / 16000.0
        reason = suspicion(text, duration)
        if not reason:
            return text, info
        self.logger.warning(f"Transcript looks invented ({reason}); decoding again without "
                            "the prompt and hotwords")
        retry_kwargs = {k: v for k, v in transcribe_kwargs.items()
                        if k not in ('initial_prompt', 'hotwords')}
        try:
            segments, retry_info = self.model.transcribe(audio_data, **retry_kwargs)
            retry_text = "".join(segment.text for segment in segments).strip()
        except Exception as e:
            self.logger.warning(f"Retry failed, keeping the first result: {e}")
            retry_text, retry_info = '', info
        if retry_text and (not suspicion(retry_text, duration) or len(retry_text) < len(text)):
            text, info = retry_text, retry_info
        return collapse_loops(text), info

    def _transcribe(self,
                    audio_data: np.ndarray) -> Optional[str]:
        if self.model is None:
            return None
        
        if audio_data is None or len(audio_data) == 0:
            self.logger.warning("No audio data to transcribe")
            return None

        self.last_error = None
        self.last_language_outsider = None
        self.last_language = None
        try:
            speech_detected = True
            if self.vad_manager and self.vad_manager.is_available():
                speech_detected = self.vad_manager.check_audio_for_speech(audio_data)
            
            if not speech_detected:
                print("   ✗ No speech detected, skipping transcription")
                return None
                       
            start_time = time.time() # Time transcription for user feedback
            
            # Prep audio for faster-whisper
            if len(audio_data.shape) > 1:
                audio_data = audio_data.flatten()
            
            audio_data = audio_data.astype(np.float32)
            
            language = self.language
            if language is None and self.allowed_languages:
                language = self._language_from_allowed(audio_data)

            transcribe_kwargs = dict(
                beam_size=self.beam_size,
                language=language,
                task=self.task,
                condition_on_previous_text=False,
            )
            if self.initial_prompt:
                transcribe_kwargs["initial_prompt"] = self.initial_prompt
            if self.hotwords:
                transcribe_kwargs["hotwords"] = self.hotwords

            segments, info = self.model.transcribe(audio_data, **transcribe_kwargs)
            
            transcribed_text = "".join(segment.text for segment in segments).strip()
            if getattr(self, 'hallucination_guard', True) and transcribed_text:
                transcribed_text, info = self._guard_against_invention(
                    audio_data, transcribed_text, info, transcribe_kwargs)
            
            end_time = time.time()
            transcription_time = end_time - start_time
            print(f"   ✓ Transcription completed in {transcription_time:.1f} seconds")
            
            # Log some info about what we transcribed
            detected_language = info.language
            # Read by the pipeline: some cleanup (English filler words) only
            # makes sense for the language that was actually spoken.
            self.last_language = detected_language
            confidence = info.language_probability
            self.logger.info(f"Transcription complete. Language: {detected_language} (confidence: {confidence:.2f}) - Time: {transcription_time:.2f}s")
            if self.log_transcriptions:
                self.logger.info(f"Transcribed text: '{transcribed_text}'")
            else:
                self.logger.info(f"Transcribed {len(transcribed_text)} chars")
            
            if transcribed_text:
                print(f"   ✓ Transcribed: '{transcribed_text}'")
                return transcribed_text
            else:
                self.logger.info("Transcription was empty")
                return None
                
        except Exception as e:
            self.last_error = str(e) or e.__class__.__name__
            self.logger.error(f"Transcription failed: {e}", exc_info=True)
            return None


    # With `language: auto` and a list of the user's languages, detect the
    # language and keep the choice inside that list. One language is simply
    # used; several cost one extra detection pass over the first 30 s.
    # English-only models (*.en) have nothing to choose.
    def _language_from_allowed(self, audio_data: np.ndarray) -> Optional[str]:
        from .dictation_languages import choose_language
        if len(self.allowed_languages) == 1:
            return self.allowed_languages[0]
        if not getattr(getattr(self.model, 'model', None), 'is_multilingual', True):
            return None
        try:
            _top, _prob, all_probs = self.model.detect_language(audio_data)
        except Exception as e:
            self.logger.debug(f"Language detection failed, using auto: {e}")
            return None
        language, outsider = choose_language(dict(all_probs), self.allowed_languages)
        self.last_language_outsider = outsider
        self.logger.info(f"Dictation language: {language}"
                         + (f" (speech sounded like {outsider})" if outsider else ""))
        return language

    def change_model(self,
                     new_model_key: str,
                     progress_callback: Optional[Callable[[str], None]] = None):
        
        if new_model_key == self.model_key:
            if progress_callback:
                progress_callback("Model already loaded")
            return
        
        self._load_model_async(new_model_key, progress_callback)
    