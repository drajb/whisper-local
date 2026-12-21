# file_transcription.py
# Transcribes meetings, voice memos and other audio or video files offline for
# `--transcribe FILE` and the Transcribe page. PyAV decodes the file with its
# bundled FFmpeg, the dictation backend transcribes it, and the timestamped
# segments export as plain text, Markdown, SRT or WebVTT.

import logging
import threading
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = ('.mp3', '.wav', '.m4a', '.aac', '.flac', '.ogg', '.opus', '.wma', '.webm')
VIDEO_EXTENSIONS = ('.mp4', '.mov', '.mkv', '.avi', '.m4v', '.wmv')
FORMATS = ('txt', 'srt', 'vtt', 'md')
SAMPLE_RATE = 16000  # what every Whisper backend expects


@dataclass
class Segment:
    start: float
    end: float
    text: str


class Cancelled(Exception):
    pass


# ── Export formats ───────────────────────────────────────────────────────────

def _clock(seconds: float, separator: str) -> str:
    millis = int(round(max(0.0, seconds) * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{separator}{millis:03d}"


def to_txt(segments) -> str:
    return '\n'.join(s.text.strip() for s in segments if s.text.strip()) + '\n'


def to_srt(segments) -> str:
    blocks = []
    for i, s in enumerate((s for s in segments if s.text.strip()), start=1):
        blocks.append(f"{i}\n{_clock(s.start, ',')} --> {_clock(s.end, ',')}\n{s.text.strip()}\n")
    return '\n'.join(blocks)


def to_vtt(segments) -> str:
    cues = [f"{_clock(s.start, '.')} --> {_clock(s.end, '.')}\n{s.text.strip()}\n"
            for s in segments if s.text.strip()]
    return 'WEBVTT\n\n' + '\n'.join(cues)


# Markdown with a timestamp per paragraph, for notes you skim later.
def to_markdown(segments, title: str = 'Transcript') -> str:
    lines = [f"# {title}", '']
    for s in segments:
        if s.text.strip():
            minutes, secs = divmod(int(s.start), 60)
            lines.append(f"**[{minutes:02d}:{secs:02d}]** {s.text.strip()}")
            lines.append('')
    return '\n'.join(lines)


def render(segments, fmt: str, title: str = 'Transcript') -> str:
    fmt = fmt.lower().lstrip('.')
    if fmt == 'srt':
        return to_srt(segments)
    if fmt == 'vtt':
        return to_vtt(segments)
    if fmt in ('md', 'markdown'):
        return to_markdown(segments, title)
    return to_txt(segments)


# ── Decoding ─────────────────────────────────────────────────────────────────

def is_supported_file(path) -> bool:
    return Path(path).suffix.lower() in AUDIO_EXTENSIONS + VIDEO_EXTENSIONS


# Decodes any audio or video file to 16 kHz mono float32, which both backends
# accept. Handing them a path breaks both ways. faster-whisper 1.2.1 passes
# `metadata_errors` to av.open() and PyAV 19 rejects it, a bug fixed in
# SYSTRAN/faster-whisper#1495 but not yet released. pywhispercpp converts
# non-WAV files by running a system `ffmpeg`, which most users don't have.
def decode_audio(path):
    import av
    import numpy as np
    resampler = av.AudioResampler(format='flt', layout='mono', rate=SAMPLE_RATE)
    chunks = []
    with av.open(str(path)) as container:
        if not container.streams.audio:
            raise ValueError(f"{Path(path).name} has no audio track")
        for packet in container.demux(container.streams.audio[0]):
            try:
                frames = packet.decode()
            except av.error.InvalidDataError:
                continue  # one corrupt packet shouldn't sink a whole recording
            for frame in frames:
                chunks.extend(r.to_ndarray().reshape(-1) for r in resampler.resample(frame))
        # The resampler holds back a few samples until it's flushed.
        chunks.extend(r.to_ndarray().reshape(-1) for r in resampler.resample(None))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32, copy=False)


# ── Model ────────────────────────────────────────────────────────────────────

def _backend(config: dict) -> str:
    return (config.get('whisper', {}) or {}).get('backend') or 'faster_whisper'


# Loads the user's configured model on their configured backend (the same
# pair dictation uses) for a one-off file job, in this process.
def load_model(config: dict):
    whisper = config.get('whisper', {}) or {}
    if _backend(config) == 'whisper_cpp':
        return _load_whisper_cpp_model(whisper)
    return _load_faster_whisper_model(whisper)


def _load_faster_whisper_model(whisper: dict):
    from faster_whisper import WhisperModel
    from .model_registry import ModelRegistry
    registry = ModelRegistry(whisper.get('models'))
    key = whisper.get('model', 'base')
    try:
        source = registry.get_source(key)
    except Exception:
        source = key
    return WhisperModel(source, device=whisper.get('device', 'cpu'),
                        compute_type=whisper.get('compute_type', 'int8'))


# Same model key, thread count and beam search as WhisperEngineCpp. Progress
# printing is off because run_cli and the Transcribe page report progress.
def _load_whisper_cpp_model(whisper: dict):
    import os
    from pywhispercpp.model import Model
    from .whisper_engine_cpp import sampling_params
    n_threads = max(1, (os.cpu_count() or 4) - 1)
    return Model(whisper.get('model', 'base'), n_threads=n_threads,
                 print_progress=False, print_realtime=False,
                 **sampling_params(whisper.get('beam_size', 5)))


# ── Transcription ────────────────────────────────────────────────────────────

# Transcribes `path` and returns its segments. on_progress(fraction, segment)
# is called as each segment arrives; setting `cancel` (a threading.Event)
# stops the job by raising Cancelled. `model` must come from load_model() with
# the same config, since the backend decides how it's called.
def transcribe_file(path, config: dict, model=None, on_progress=None,
                    cancel: threading.Event = None) -> list:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    whisper = config.get('whisper', {}) or {}
    audio = decode_audio(path)
    duration = len(audio) / SAMPLE_RATE
    model = model or load_model(config)
    language = whisper.get('language')
    language = None if language in (None, '', 'auto') else language
    task = whisper.get('task') if whisper.get('task') in ('transcribe', 'translate') else 'transcribe'

    def report(segment):
        if on_progress:
            on_progress(min(1.0, segment.end / duration) if duration else 0.0, segment)

    if _backend(config) == 'whisper_cpp':
        segments = _transcribe_whisper_cpp(model, audio, whisper, language, task, report, cancel)
    else:
        segments = _transcribe_faster_whisper(model, audio, whisper, language, task, report, cancel)
    if on_progress:
        on_progress(1.0, None)
    return segments


def _transcribe_faster_whisper(model, audio, whisper, language, task, report, cancel) -> list:
    hotwords = whisper.get('hotwords') or None
    segments_iter, _info = model.transcribe(
        audio,
        language=language,
        beam_size=int(whisper.get('beam_size', 5) or 5),
        vad_filter=True,                       # skips long silences in recordings
        hotwords=', '.join(hotwords) if hotwords else None,
        task=task,
    )
    segments = []
    for raw in segments_iter:                  # lazy: each step decodes the next segment
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        segment = Segment(float(raw.start), float(raw.end), raw.text)
        segments.append(segment)
        report(segment)
    return segments


# whisper.cpp times segments in centiseconds (10 ms ticks), so they're
# divided by 100. language, translate and the prompt are always sent, as in
# WhisperEngineCpp: pywhispercpp defaults to 'en' (translating any other
# language) and keeps params from the previous call.
def _transcribe_whisper_cpp(model, audio, whisper, language, task, report, cancel) -> list:
    from .whisper_engine_cpp import prompt_params

    def to_segment(raw):
        return Segment(raw.t0 / 100.0, raw.t1 / 100.0, raw.text)

    raw_segments = model.transcribe(
        audio,
        language=language or 'auto',
        translate=(task == 'translate'),
        **prompt_params(whisper.get('initial_prompt'), whisper.get('hotwords')),
        new_segment_callback=lambda raw: report(to_segment(raw)),
        abort_callback=(cancel.is_set if cancel is not None else None),
    )
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    return [to_segment(raw) for raw in raw_segments]


# `--transcribe FILE`: transcribes, writes FILE.<fmt> next to it (or to
# `output`), prints where. Returns a process exit code.
def run_cli(path: str, fmt: str = 'txt', output: str = None) -> int:
    from .config_manager import ConfigManager
    fmt = (fmt or 'txt').lower()
    if fmt not in FORMATS:
        print(f"Unknown format '{fmt}'. Use one of: {', '.join(FORMATS)}")
        return 2
    source = Path(path).expanduser()
    if not source.is_file():
        print(f"No such file: {source}")
        return 1
    config = ConfigManager(quiet=True).config
    model_key = config.get('whisper', {}).get('model', 'base')
    print(f"Transcribing {source.name} with the '{model_key}' model ({_backend(config)})…")

    def progress(fraction, _segment):
        print(f"\r   {fraction * 100:5.1f}%", end='', flush=True)
    try:
        segments = transcribe_file(source, config, on_progress=progress)
    except Exception as e:
        print(f"\nTranscription failed: {e}")
        return 1
    target = Path(output).expanduser() if output else source.with_suffix(f'.{fmt}')
    target.write_text(render(segments, fmt, title=source.stem), encoding='utf-8')
    print(f"\n✓ Wrote {target}")
    return 0
