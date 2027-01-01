# engine_factory.py
# The one place that turns a `whisper` config section into an engine instance.
# The dictation app, --selftest, --serve and --transcribe-system all load a
# model from the same config; routing them through here means a backend is
# wired up once, and a command can't keep handing an unknown backend's settings
# to the default engine.

import logging

logger = logging.getLogger(__name__)


# Backend modules are imported inside the branches on purpose: each one pulls in
# a heavy optional dependency that only the selected backend needs.
def create_whisper_engine(whisper_config, vad_manager=None, model_registry=None, log_transcriptions=False):
    backend = whisper_config.get('backend', 'faster_whisper')

    engine_kwargs = dict(
        model_key=whisper_config['model'],
        device=whisper_config['device'],
        compute_type=whisper_config['compute_type'],
        language=whisper_config.get('language', 'auto'),
        beam_size=whisper_config.get('beam_size', 5),
        initial_prompt=whisper_config.get('initial_prompt', ''),
        hotwords=whisper_config.get('hotwords', []),
        task=whisper_config.get('task', 'transcribe'),
        vad_manager=vad_manager,
        model_registry=model_registry,
        log_transcriptions=log_transcriptions,
    )

    # "Languages you speak" (dictation_languages.py) needs per-language
    # detection probabilities. OpenVINO's WhisperPipeline exposes none, so that
    # backend can't honour the list; say so once instead of silently ignoring it.
    languages = whisper_config.get('languages')

    if backend == 'openvino':
        if languages:
            logger.warning("whisper.languages is not supported by the openvino backend; "
                           "auto-detection will consider every language")
        from .whisper_engine_openvino import WhisperEngineOpenVino
        return WhisperEngineOpenVino(**engine_kwargs)

    engine_kwargs['languages'] = languages

    if backend == 'whisper_cpp':
        from .whisper_engine_cpp import WhisperEngineCpp
        return WhisperEngineCpp(**engine_kwargs)

    from .whisper_engine import WhisperEngine
    return WhisperEngine(**engine_kwargs,
                         hallucination_guard=bool(whisper_config.get('hallucination_guard', True)),
                         unload_after=whisper_config.get('unload_after_seconds') or 0,
                         unload_completely=whisper_config.get('unload_completely') is True)


# Whether a failed model load was a GPU setup problem that falling back to CPU
# can get the user past. For openvino, 'cuda' counts because the engine's device
# map tolerates it as a leftover from a backend switch — those users deserve
# recovery too. whisper.cpp has no GPU path to recover from.
def gpu_failure_is_recoverable(backend, device) -> bool:
    if backend == 'openvino':
        return device in ('gpu', 'auto', 'cuda')
    if backend == 'whisper_cpp':
        return False
    return device == 'cuda'
