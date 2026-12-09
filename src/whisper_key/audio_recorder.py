# audio_recorder.py
# Continuous-stream audio capture with a pre-roll ring buffer. Key design choices:
#
#   • A single sd.InputStream runs continuously from app startup. We do NOT
#     open/close streams per recording — that was the source of "first word
#     clipped" bugs and added 100-200ms of warmup latency on every press.
#     The one exception is pausing the app, which closes the stream until
#     resume (see release_capture) so the OS sees no microphone in use.
#
#   • The buffer is a deque trimmed to ~500ms when idle. When the user presses
#     record, the buffer already contains the recent past, so anything they
#     started saying before the OS finished routing the hotkey is captured.
#
#   • WASAPI on Windows runs at native rate (typically 48 kHz); we resample to
#     Whisper's 16 kHz only at stop time. This avoids resampling per chunk during
#     a recording, which would burn CPU.
#
#   • Mid-recording USB disconnects trigger a 3-retry recovery loop that falls
#     back to the system default input. Silent-mic (peak amplitude near zero)
#     surfaces a console warning on stop.

import collections
import logging
import threading
import time
from typing import Optional, Callable

import numpy as np
import sounddevice as sd
import soxr

from .voice_activity_detection import VadEvent, VAD_CHUNK_SIZE


class AudioRecorder:
    WHISPER_SAMPLE_RATE = 16000
    THREAD_JOIN_TIMEOUT = 2.0
    # Longest a recording start waits for a stream that is still opening. A
    # Bluetooth headset needs a moment to switch into its hands-free mode.
    STREAM_OPEN_WAIT_SECONDS = 3.0
    LOOP_SLEEP_MS = 100
    STREAM_DTYPE = np.float32
    PREROLL_SECONDS = 0.5
    TRAILING_SILENCE_TRIM_SECONDS = 0.4
    SILENCE_RMS_THRESHOLD = 0.005
    LONG_PAUSE_SECONDS = 2.0
    LONG_PAUSE_REPLACEMENT_SECONDS = 0.4

    def __init__(self,
                 on_vad_event: Callable[[VadEvent], None],
                 channels: int = 1,
                 dtype: str = "float32",
                 max_duration: int = 30,
                 on_max_duration_reached: callable = None,
                 vad_manager=None,
                 streaming_manager=None,
                 on_streaming_result: Callable[[str, bool], None] = None,
                 device=None,
                 noise_suppression_config: Optional[dict] = None,
                 whisper_mode_config: Optional[dict] = None,
                 start_capture: bool = True):

        self.sample_rate = self.WHISPER_SAMPLE_RATE
        self.channels = channels
        self.dtype = dtype
        self.max_duration = max_duration
        self.on_max_duration_reached = on_max_duration_reached
        self.is_recording = False
        self.recording_start_time = None
        self.logger = logging.getLogger(__name__)
        self._noise_suppression_config = noise_suppression_config or {}
        self._whisper_mode_gain = self._parse_whisper_mode(whisper_mode_config)

        self.vad_manager = vad_manager
        self.on_vad_event = on_vad_event
        self.continuous_vad = self._setup_continuous_vad_monitoring()

        self.streaming_manager = streaming_manager
        self.on_streaming_result = on_streaming_result

        self.resolve_device(device)
        self._test_audio_source()

        self.continuous_streaming = self._setup_continuous_streaming()

        self._recording_rate = self._get_recording_sample_rate()
        self._needs_resampling_cached = self._needs_resampling()
        if self._needs_resampling_cached:
            self._vad_blocksize = int(VAD_CHUNK_SIZE * self._recording_rate / self.WHISPER_SAMPLE_RATE)
        else:
            self._vad_blocksize = VAD_CHUNK_SIZE

        chunk_seconds = self._vad_blocksize / self._recording_rate
        self._preroll_max_chunks = max(1, int(self.PREROLL_SECONDS / chunk_seconds))
        self._buffer = collections.deque()
        # Guards the ring buffer. The PortAudio callback appends/trims on its own
        # thread while stop/cancel/max-duration snapshot+clear from other threads;
        # list(deque) raises RuntimeError if the deque mutates mid-iteration, so
        # every buffer access is serialized through this lock. Held only for fast
        # ops (append, snapshot, clear), so it won't stall the audio callback.
        self._buffer_lock = threading.Lock()

        self._capture_running = False
        self._capture_thread = None
        self._stream_error = None
        # Set by the first audio chunk after the stream opens, cleared when it
        # closes or is lost: "the microphone is delivering audio right now".
        self._stream_live = threading.Event()
        self._stream_opening_since = None
        self._current_level = 0.0
        self.last_recording_was_silent = False
        # Loudest sample since the current recording began, so the state
        # manager can warn within a second that the mic is delivering nothing.
        self._recording_peak = 0.0
        # A recorder built while the app is paused (mic switched from the tray)
        # must not open the microphone; resume_capture() opens it on resume.
        if start_capture:
            self._start_capture()

    def _setup_continuous_vad_monitoring(self):
        if self.vad_manager.is_available():
            return self.vad_manager.create_continuous_detector(event_callback=self._handle_vad_event)
        return None

    def _setup_continuous_streaming(self):
        if self.streaming_manager and self.streaming_manager.is_available():
            recognizer = self.streaming_manager.create_continuous_recognizer(
                result_callback=self._handle_streaming_result
            )
            recognizer.set_recording_rate(self._get_recording_sample_rate())
            return recognizer
        return None

    def _handle_streaming_result(self, text: str, is_final: bool):
        if self.on_streaming_result:
            self.on_streaming_result(text, is_final)

    def resolve_device(self, device):
        if device == "default" or device is None:
            self.device = None
            self._resolve_hostapi(None)
        elif isinstance(device, int):
            try:
                device_info = sd.query_devices(device)
                if device_info.get('max_input_channels', 0) > 0:
                    self.device = device
                    self._resolve_hostapi(device_info)
                else:
                    self.logger.warning(f"Selected device {device} has no input channels; using default input instead")
                    self.device = None
                    self._resolve_hostapi(None)
            except Exception as e:
                self.logger.warning(f"Failed to load device {device}: {e}. Falling back to default input")
                self.device = None
                self._resolve_hostapi(None)
        else:
            self.logger.warning(f"Invalid device parameter: {device}, using default")
            self.device = None
            self._resolve_hostapi(None)

    def _resolve_hostapi(self, device_info):
        try:
            if device_info is None:
                device_info = sd.query_devices(kind='input')
            hostapi_index = device_info['hostapi']
            self.device_hostapi = sd.query_hostapis(hostapi_index)['name']
            self.device_native_rate = int(device_info['default_samplerate'])
        except Exception as e:
            self.logger.debug(f"Could not determine host API: {e}")
            self.device_hostapi = None
            self.device_native_rate = self.WHISPER_SAMPLE_RATE

    def _needs_resampling(self) -> bool:
        return self.device_hostapi and 'wasapi' in self.device_hostapi.lower()

    def _get_recording_sample_rate(self) -> int:
        if self._needs_resampling():
            return self.device_native_rate
        return self.WHISPER_SAMPLE_RATE

    def _resample_audio(self, audio: np.ndarray, orig_rate: int, target_rate: int) -> np.ndarray:
        if orig_rate == target_rate or len(audio) == 0:
            return audio
        return soxr.resample(audio.flatten(), orig_rate, target_rate).astype(np.float32)

    def _handle_vad_event(self, event: VadEvent):
        self.on_vad_event(event)

    def _test_audio_source(self):
        try:
            if self.device is not None:
                device_info = sd.query_devices(self.device)
                self.logger.info(f"Using device: {device_info['name']}")
            else:
                default_input = sd.query_devices(kind='input')
                self.logger.info(f"Default source: {default_input['name']}")
        except Exception as e:
            self.logger.error(f"Audio source test failed: {e}")
            raise

    def _start_capture(self):
        self._capture_running = True
        self._mark_stream_opening()
        self._capture_thread = threading.Thread(target=self._capture_loop, daemon=True, name="audio-capture")
        self._capture_thread.start()

    def _capture_loop(self):
        retry_count = 0
        max_retries = 3
        while self._capture_running and retry_count <= max_retries:
            try:
                with sd.InputStream(samplerate=self._recording_rate,
                                    channels=self.channels,
                                    callback=self._audio_callback,
                                    dtype=self.STREAM_DTYPE,
                                    blocksize=self._vad_blocksize if self.continuous_vad else None,
                                    device=self.device,
                                    latency='low'):
                    retry_count = 0
                    while self._capture_running:
                        if self.is_recording:
                            self._check_max_duration_exceeded()
                        sd.sleep(self.LOOP_SLEEP_MS)
                    return
            except Exception as e:
                if not self._capture_running:
                    return
                retry_count += 1
                self._stream_error = e
                self._mark_stream_opening()
                msg = str(e).lower()
                is_disconnect = any(s in msg for s in (
                    'unanticipated', 'invalid device', 'device unavailable',
                    'no default input', 'errno -9999', 'errno -9988',
                ))
                if is_disconnect and retry_count <= max_retries:
                    self.logger.warning(f"Audio stream lost ({e}); recovering to default device (attempt {retry_count}/{max_retries})")
                    print("⚠ Audio device disconnected — falling back to default input")
                    if self.is_recording:
                        with self._buffer_lock:
                            self.is_recording = False
                            self._buffer.clear()
                    self.device = None
                    try:
                        self._resolve_hostapi(None)
                        self._recording_rate = self._get_recording_sample_rate()
                        self._needs_resampling_cached = self._needs_resampling()
                    except Exception as resolve_err:
                        self.logger.error(f"Could not resolve default device: {resolve_err}")
                    time.sleep(0.5)
                    continue
                self.logger.error(f"Audio capture stream error: {e}")
                print(f"Audio capture failed: {e}")
                return

    # ── Stream readiness ────────────────────────────────────────────────────
    # Opening the stream is not instant, least of all on a Bluetooth headset.
    # A recording started in that gap would play its start sound and then miss
    # the first words. So the first audio chunk marks the stream as live, and
    # start_recording() waits for that mark: the start sound means "speak now".

    def _mark_stream_opening(self):
        self._stream_live.clear()
        self._stream_opening_since = time.time()

    def _mark_stream_live(self):
        self._stream_live.set()
        if self._stream_opening_since is not None:
            self.logger.info(f"Microphone live {time.time() - self._stream_opening_since:.2f}s after opening the stream")

    # True once audio is arriving. False when the wait ran out or the capture
    # thread is gone; the caller records anyway, as it always did, and the
    # silent-microphone warning tells the user.
    def _wait_for_live_stream(self) -> bool:
        if self._stream_live.is_set():
            return True
        print("⏳ Waiting for the microphone to open...")
        deadline = time.time() + self.STREAM_OPEN_WAIT_SECONDS
        while time.time() < deadline and self.is_capturing():
            if self._stream_live.wait(0.05):
                return True
        self.logger.warning("Microphone stream is not delivering audio; recording anyway")
        return False

    def _audio_callback(self, audio_data, frames, _time, status):
        # When audio last arrived: a stream whose callbacks stop without an
        # error (a Bluetooth headset switched off, issue #61) is caught by
        # stream_is_stalled() instead of recording silence forever.
        self._last_audio_time = time.monotonic()
        if not self._stream_live.is_set():
            self._mark_stream_live()
        chunk = audio_data.copy()
        recording = self.is_recording

        if recording:
            self._current_level = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2)))
            peak = float(np.max(np.abs(chunk))) if chunk.size else 0.0
            if peak > self._recording_peak:
                self._recording_peak = peak
        else:
            self._current_level = 0.0

        with self._buffer_lock:
            self._buffer.append(chunk)
            # Trim to pre-roll size while idle. (VAD/streaming below operate on the
            # local `chunk` copy, not the buffer, so they stay outside the lock.)
            if not recording:
                while len(self._buffer) > self._preroll_max_chunks:
                    self._buffer.popleft()

        if recording:
            if self.continuous_vad and frames == self._vad_blocksize:
                if self._needs_resampling_cached:
                    chunk_16k = self._resample_audio(chunk, self._recording_rate, self.WHISPER_SAMPLE_RATE)
                    self.continuous_vad.process_chunk(chunk_16k.reshape(-1, 1))
                else:
                    self.continuous_vad.process_chunk(chunk)

            if self.continuous_streaming:
                self.continuous_streaming.process_chunk(chunk)

        if status:
            self.logger.debug(f"Audio callback status: {status}")

    def start_recording(self):
        if self.is_recording:
            return False
        # No stream, no audio: a recording started while the microphone is
        # released would stay empty and block the next one.
        if not self._capture_running:
            self.logger.warning("Recording not started: the microphone is released")
            return False
        # Right after a resume the stream may still be opening.
        self._wait_for_live_stream()

        self.logger.info("Starting audio recording...")
        self.recording_start_time = time.time()

        if self.continuous_vad:
            self.continuous_vad.reset()
        if self.continuous_streaming:
            self.continuous_streaming.reset()

        preroll_chunks = len(self._buffer)
        self._recording_peak = 0.0
        self.is_recording = True
        self.logger.debug(f"Recording started with {preroll_chunks} preroll chunks (~{preroll_chunks * self._vad_blocksize / self._recording_rate:.2f}s)")
        return True

    def stop_recording(self) -> Optional[np.ndarray]:
        if not self.is_recording:
            return None
        with self._buffer_lock:
            snapshot = list(self._buffer)
            self.is_recording = False
            self._buffer.clear()
        return self._build_audio_array(snapshot)

    def _build_audio_array(self, chunks) -> Optional[np.ndarray]:
        if not chunks:
            print("   ✗ No audio data recorded!")
            return None

        audio_array = np.concatenate(chunks, axis=0)
        peak = float(np.max(np.abs(audio_array))) if len(audio_array) else 0.0
        # Remembered so the pipeline can tell "the mic delivered nothing" (mute
        # switch, OS permission) apart from "nothing was said".
        self.last_recording_was_silent = peak < 1e-5
        if self.last_recording_was_silent:
            self.logger.warning(f"Recorded audio is silent (peak={peak:.2e}) — mic may be muted or permission denied")
            print("   ⚠ Recording captured pure silence — mic muted, unplugged, or OS permission denied?")

        if self._needs_resampling_cached:
            self.logger.info(f"Resampling from {self._recording_rate} Hz to {self.WHISPER_SAMPLE_RATE} Hz")
            audio_array = self._resample_audio(audio_array, self._recording_rate, self.WHISPER_SAMPLE_RATE)

        if self._noise_suppression_config.get('enabled'):
            from .noise_suppression import apply_noise_reduction
            strength = float(self._noise_suppression_config.get('strength', 0.75))
            audio_array = apply_noise_reduction(audio_array, self.WHISPER_SAMPLE_RATE, strength)


        audio_array = self._trim_long_pauses(audio_array)
        audio_array = self._trim_trailing_silence(audio_array)

        # Whisper mode boosts last: the trims above judge silence against an
        # absolute level, and a boosted noise floor would read as speech,
        # switching off the anti-hallucination trimming.
        if self._whisper_mode_gain:
            from .audio_gain import boost_quiet_audio
            audio_array = boost_quiet_audio(audio_array, self._whisper_mode_gain)

        duration = self.get_audio_duration(audio_array)
        self.logger.info(f"Recorded {duration:.2f}s (incl. preroll, mid-pauses + trailing silence trimmed)")
        return audio_array

    # The whisper-mode max gain, or None when it's off. Validated once here: a
    # hand-edited `whisper_mode: true` or `max_gain: 8x` must not break every
    # recording, so bad values fall back to the default boost.
    @staticmethod
    def _parse_whisper_mode(config) -> Optional[float]:
        if not isinstance(config, dict) or config.get('enabled') is not True:
            return None
        try:
            gain = float(config.get('max_gain', 8.0))
        except (TypeError, ValueError):
            gain = 8.0
        return gain if gain > 1.0 else None

    def _trim_long_pauses(self, audio: np.ndarray) -> np.ndarray:
        if audio.ndim > 1:
            mono = audio.mean(axis=1)
        else:
            mono = audio
        win = int(0.05 * self.WHISPER_SAMPLE_RATE)
        if win < 1:
            return audio
        long_silence = int(self.LONG_PAUSE_SECONDS / 0.05)
        keep_windows = max(1, int(self.LONG_PAUSE_REPLACEMENT_SECONDS / 0.05))
        n = len(mono) // win
        if n < long_silence * 2:
            return audio

        voiced = np.empty(n, dtype=bool)
        for i in range(n):
            block = mono[i * win:(i + 1) * win]
            voiced[i] = float(np.sqrt(np.mean(block ** 2))) > self.SILENCE_RMS_THRESHOLD

        pieces = []
        i = 0
        modified = False
        while i < n:
            if voiced[i]:
                j = i
                while j < n and voiced[j]:
                    j += 1
                pieces.append(audio[i * win:j * win])
                i = j
            else:
                j = i
                while j < n and not voiced[j]:
                    j += 1
                run_windows = j - i
                if run_windows > long_silence:
                    pieces.append(audio[i * win:(i + keep_windows) * win])
                    modified = True
                else:
                    pieces.append(audio[i * win:j * win])
                i = j

        if not modified:
            return audio
        if (len(mono) % win) > 0:
            pieces.append(audio[n * win:])
        return np.concatenate(pieces, axis=0) if pieces else audio

    def _trim_trailing_silence(self, audio: np.ndarray) -> np.ndarray:
        if audio.ndim > 1:
            mono = audio.mean(axis=1)
        else:
            mono = audio
        window = int(0.02 * self.WHISPER_SAMPLE_RATE)
        if window < 1 or len(mono) < window * 4:
            return audio
        trim_samples = int(self.TRAILING_SILENCE_TRIM_SECONDS * self.WHISPER_SAMPLE_RATE)
        last_voice = len(mono)
        i = len(mono) - window
        while i > 0:
            block = mono[i:i + window]
            rms = float(np.sqrt(np.mean(block ** 2)))
            if rms > self.SILENCE_RMS_THRESHOLD:
                last_voice = i + window
                break
            i -= window
        keep_until = min(len(mono), last_voice + trim_samples)
        if keep_until >= len(mono) - window:
            return audio
        return audio[:keep_until]

    def get_current_level(self) -> float:
        return self._current_level

    # Loudest sample of the recording in progress (0.0 when none). A mic that
    # is muted, blocked by an OS permission or dead delivers exact zeros.
    def get_recording_peak(self) -> float:
        return self._recording_peak

    # Stops without transcribing, but hands the audio back so a cancel made by
    # mistake can still be recovered ("Retry last dictation"). None when
    # nothing was recording.
    def cancel_recording(self) -> Optional[np.ndarray]:
        if not self.is_recording:
            return None
        with self._buffer_lock:
            snapshot = list(self._buffer)
            self.is_recording = False
            self._buffer.clear()
        self.recording_start_time = None
        if not snapshot:
            return None
        try:
            return self._build_audio_array(snapshot)
        except Exception as e:
            self.logger.debug(f"Could not keep the cancelled audio: {e}")
            return None

    # ── Pause support: release and reopen the microphone ────────────────────
    # An open input stream is a microphone in use, even when nothing is being
    # recorded: the OS shows its mic indicator, and a Bluetooth headset is held
    # in the telephone-quality hands-free profile, so music sounds like a phone
    # call for as long as the app runs. Pausing closes the stream; resuming
    # opens it again and the pre-roll buffer refills within ~500ms.

    def release_capture(self):
        if not self._capture_running:
            return
        self.logger.info("Releasing the microphone: closing the capture stream")
        self._stop_capture_thread()
        self._stream_live.clear()
        # The caller cancels a recording in progress first. Cleared here as
        # well, because is_recording=True without a stream would block every
        # later recording.
        with self._buffer_lock:
            self.is_recording = False
            self._buffer.clear()
        self.recording_start_time = None
        self._current_level = 0.0

    def resume_capture(self):
        if self._capture_running:
            return
        if self._capture_thread and self._capture_thread.is_alive():
            # The last release timed out waiting for this thread (a stream
            # that was slow to open), so it never stopped. Let it carry on
            # rather than open a second stream next to it.
            self.logger.info("Reopening the microphone: keeping the capture stream that never closed")
            self._capture_running = True
            return
        self.logger.info("Reopening the microphone: starting the capture stream")
        self._start_capture()

    # Clearing the flag ends _capture_loop, whose `with` block closes the
    # stream. The join is what guarantees the stream is closed on return.
    def _stop_capture_thread(self):
        self._capture_running = False
        if self._capture_thread:
            self._capture_thread.join(timeout=self.THREAD_JOIN_TIMEOUT)
            if self._capture_thread.is_alive():
                # Keep the reference: resume_capture() must know it is still there.
                self.logger.warning("Capture thread still running after "
                                    f"{self.THREAD_JOIN_TIMEOUT}s; the microphone closes when it exits")
            else:
                self._capture_thread = None

    def shutdown(self):
        self._stop_capture_thread()

    def _check_max_duration_exceeded(self) -> bool:
        if self.max_duration <= 0 or not self.recording_start_time:
            return False
        if time.time() - self.recording_start_time < self.max_duration:
            return False

        self.logger.info(f"Maximum recording duration of {self.max_duration}s reached")
        print(f"⏰ Maximum recording duration of {self.max_duration}s reached - stopping recording")

        with self._buffer_lock:
            snapshot = list(self._buffer)
            self.is_recording = False
            self._buffer.clear()
        audio_data = self._build_audio_array(snapshot)
        if self.on_max_duration_reached:
            self.on_max_duration_reached(audio_data)
        return True

    def get_recording_status(self) -> bool:
        return self.is_recording

    # False once the capture thread gave up (e.g. stream still dead after the
    # disconnect retries), so the owner can rebind to a working device.
    # True when the stream has delivered audio before but nothing has arrived
    # for `seconds`. A live input stream calls back many times a second, so
    # silence from the callback (not silent audio) means the device is gone.
    def stream_is_stalled(self, seconds: float = 2.0) -> bool:
        last = getattr(self, '_last_audio_time', None)
        if not self._capture_running or last is None:
            return False
        return time.monotonic() - last > seconds

    def is_capturing(self) -> bool:
        return self._capture_thread is not None and self._capture_thread.is_alive()

    def get_audio_duration(self, audio_data: np.ndarray) -> float:
        if audio_data is None or len(audio_data) == 0:
            return 0.0
        return len(audio_data) / self.sample_rate

    def get_device_id(self) -> Optional[int]:
        if self.device is not None:
            return self.device
        return sd.query_devices(kind='input')['index']

    @staticmethod
    def get_available_audio_devices(host_filter: Optional[str] = None):
        try:
            all_devices = sd.query_devices()
            hostapis = sd.query_hostapis()
        except Exception as e:
            logging.getLogger(__name__).error(f"Failed to enumerate audio devices: {e}")
            return []

        devices = []
        host_filter_lower = host_filter.lower() if host_filter else None

        for idx, device in enumerate(all_devices):
            if device.get('max_input_channels', 0) <= 0:
                continue

            hostapi_index = device['hostapi']
            hostapi_info = hostapis[hostapi_index]
            hostapi_name = hostapi_info['name']

            if host_filter_lower and hostapi_name.lower() != host_filter_lower:
                continue

            devices.append({
                'id': idx,
                'name': device['name'],
                'input_channels': device['max_input_channels'],
                'sample_rate': device['default_samplerate'],
                'hostapi': hostapi_name
            })

        return devices
