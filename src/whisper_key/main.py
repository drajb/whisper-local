#!/usr/bin/env python3
# main.py
# Entry point invoked by the `whisper-local` and `wl` console scripts (see
# pyproject.toml [project.scripts]). Responsible for:
#   1. CLI argument parsing — every --flag dispatches to a module
#   2. Logging + crash handler setup
#   3. Single-instance enforcement (mutex / PID file)
#   4. Wiring all the components together (audio, whisper, hotkeys, tray)
#   5. Driving the platform event loop until shutdown
#
# Most --flags short-circuit and exit before the heavy app is even constructed,
# so utility commands like --version, --doctor, --settings stay fast.

from .utils import setup_nvidia_dll_path, setup_portaudio_path
# PortAudio DLLs ship inside the package on Windows; this prepends the right
# directory to PATH *before* sounddevice tries to load them.
setup_portaudio_path()
# Same idea for the CUDA libraries GPU onboarding pip-installs: ctranslate2
# can't find them on its own, and a CUDA model without them hangs (issue #15).
setup_nvidia_dll_path()

import argparse
import logging
import os
import signal
import sys
import threading

from .platform import app, permissions, console
from . import proxy_env
from .config_manager import ConfigManager, SettingsFileError
from .terminal_title import TerminalTitle
from .instance_manager import cleanup_pid_file, guard_against_multiple_instances
from .utils import get_user_app_data_path, get_version
from .file_transcription import FORMATS
# The audio, model, tray and hotkey stacks are imported inside the functions
# that build them, not here. Most --flags never need them, and the model stack
# (faster_whisper, ctranslate2) is the slowest import in the app, so --version,
# --settings and the windows the tray opens must not wait for it.

def setup_logging(config_manager: ConfigManager):
    log_config = config_manager.get_logging_config()
    
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)  # Set to lowest level, handlers will filter
    
    root_logger.handlers.clear()
    
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    
    if log_config['file']['enabled']:
        from logging.handlers import RotatingFileHandler
        whisperkey_dir = get_user_app_data_path()
        log_file_path = os.path.join(whisperkey_dir, log_config['file']['filename'])
        file_handler = RotatingFileHandler(
            log_file_path, maxBytes=5_000_000, backupCount=3, encoding='utf-8'
        )
        file_handler.setLevel(getattr(logging, log_config['level']))
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)
    
    if log_config['console']['enabled']:
        console_handler = logging.StreamHandler()
        console_level = log_config['console'].get('level', 'WARNING')
        console_handler.setLevel(getattr(logging, console_level))
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)

def setup_exception_handler():
    def exception_handler(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return

        logging.getLogger().error(
            "Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback)
        )
        _write_crash_report(exc_type, exc_value, exc_traceback)

    sys.excepthook = exception_handler


def _send_quit_to_running_instance() -> int:
    import signal
    from pathlib import Path
    pid_file = Path(get_user_app_data_path()) / "WhisperKeyLocal.pid"
    if not pid_file.exists():
        print("No running Whisper Local instance found.")
        return 0
    try:
        pid = int(pid_file.read_text().strip())
    except (ValueError, OSError):
        print("PID file is unreadable; removing.")
        try: pid_file.unlink()
        except OSError: pass
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
        print(f"Sent SIGTERM to PID {pid}")
        return 0
    except (ProcessLookupError, PermissionError, OSError):
        print(f"No running instance (stale PID {pid}); removing PID file.")
        try: pid_file.unlink()
        except OSError: pass
        return 0


def _write_crash_report(exc_type, exc_value, exc_traceback):
    import datetime
    import traceback
    try:
        crash_dir = os.path.join(get_user_app_data_path(), "crashes")
        os.makedirs(crash_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        crash_path = os.path.join(crash_dir, f"crash-{stamp}.txt")
        with open(crash_path, 'w', encoding='utf-8') as f:
            f.write(f"Whisper Local crash report\nTime: {datetime.datetime.now().isoformat()}\n")
            f.write(f"Version: {get_version()}\nPython: {sys.version}\n\n")
            f.write("Traceback:\n")
            traceback.print_exception(exc_type, exc_value, exc_traceback, file=f)
            f.write("\nLast 50 log lines:\n")
            log_path = os.path.join(get_user_app_data_path(), "app.log")
            if os.path.exists(log_path):
                with open(log_path, encoding='utf-8', errors='replace') as logf:
                    f.writelines(logf.readlines()[-50:])
        print(f"\nCrash report written to: {crash_path}\n")
    except Exception:
        pass

def setup_audio_recorder(audio_config, state_manager, vad_manager, streaming_manager):
    from .audio_recorder import AudioRecorder
    return AudioRecorder(
        channels=audio_config['channels'],
        dtype=audio_config['dtype'],
        max_duration=audio_config['max_duration'],
        on_max_duration_reached=state_manager.handle_max_recording_duration_reached,
        on_vad_event=state_manager.handle_vad_event,
        vad_manager=vad_manager,
        streaming_manager=streaming_manager,
        on_streaming_result=state_manager.handle_streaming_result,
        device=audio_config['input_device'],
        noise_suppression_config=audio_config.get('noise_suppression') or {},
        whisper_mode_config=audio_config.get('whisper_mode') or {},
    )

def setup_vad(vad_config):
    from .voice_activity_detection import VadManager
    return VadManager(
        vad_precheck_enabled=vad_config['vad_precheck_enabled'],
        vad_realtime_enabled=vad_config['vad_realtime_enabled'],
        vad_onset_threshold=vad_config['vad_onset_threshold'],
        vad_offset_threshold=vad_config['vad_offset_threshold'],
        vad_min_speech_duration=vad_config['vad_min_speech_duration'],
        vad_silence_timeout_seconds=vad_config['vad_silence_timeout_seconds']
    )

def setup_streaming(streaming_config, model_registry):
    from .streaming_manager import StreamingManager
    return StreamingManager(
        streaming_enabled=streaming_config.get('streaming_enabled', False),
        streaming_model=streaming_config.get('streaming_model', 'standard'),
        model_registry=model_registry
    )

def setup_whisper_engine(whisper_config, vad_manager, model_registry, log_transcriptions=False, config_manager=None):
    from .engine_factory import create_whisper_engine, gpu_failure_is_recoverable
    backend = whisper_config.get('backend', 'faster_whisper')

    try:
        return create_whisper_engine(whisper_config, vad_manager, model_registry, log_transcriptions)
    except RuntimeError as e:
        # The recoverable ones get the GPU prompt: re-run GPU setup, or continue
        # this session on CPU.
        if not config_manager or not gpu_failure_is_recoverable(backend, whisper_config['device']):
            raise
        if backend == 'openvino' and isinstance(e.__cause__, ImportError):
            # openvino-genai itself is missing (e.g. a rebuilt venv). Retrying
            # the openvino backend on CPU would raise the exact same error, so
            # the "continue on CPU" session falls back to the default engine.
            # The "re-run GPU setup" option still reinstalls the package.
            whisper_config['backend'] = 'faster_whisper'
        return _handle_gpu_failure(e, whisper_config, vad_manager, model_registry, log_transcriptions, config_manager)

def setup_clipboard_manager(clipboard_config):
    from .clipboard_manager import ClipboardManager
    return ClipboardManager(
        auto_paste=clipboard_config['auto_paste'],
        delivery_method=clipboard_config['delivery_method'],
        paste_hotkey=clipboard_config['paste_hotkey'],
        paste_pre_paste_delay=clipboard_config['paste_pre_paste_delay'],
        paste_preserve_clipboard=clipboard_config['paste_preserve_clipboard'],
        paste_clipboard_restore_delay=clipboard_config['paste_clipboard_restore_delay'],
        type_also_copy_to_clipboard=clipboard_config['type_also_copy_to_clipboard'],
        type_auto_enter_delay=clipboard_config['type_auto_enter_delay'],
        type_auto_enter_delay_per_100_chars=clipboard_config['type_auto_enter_delay_per_100_chars'],
        macos_key_simulation_delay=clipboard_config['macos_key_simulation_delay'],
        allow_auto_send=clipboard_config['allow_auto_send'],
    )

def setup_audio_feedback(audio_feedback_config):
    from .audio_feedback import AudioFeedback
    return AudioFeedback(
        enabled=audio_feedback_config['enabled'],
        transcription_complete_enabled=audio_feedback_config['transcription_complete_enabled'],
        ready_enabled=audio_feedback_config['ready_enabled'],
        start_sound=audio_feedback_config['start_sound'],
        stop_sound=audio_feedback_config['stop_sound'],
        cancel_sound=audio_feedback_config['cancel_sound'],
        transcription_complete_sound=audio_feedback_config['transcription_complete_sound'],
        ready_sound=audio_feedback_config['ready_sound']
    )

def setup_voice_commands(voice_commands_config, clipboard_manager, log_transcriptions=False, config_manager=None):
    from .voice_commands import VoiceCommandManager
    provider = None
    if config_manager is not None:
        provider = lambda: (config_manager.get_postprocess_config().get('ollama') or {})
    return VoiceCommandManager(
        enabled=voice_commands_config['enabled'],
        clipboard_manager=clipboard_manager,
        log_transcriptions=log_transcriptions,
        ollama_config_provider=provider,
    )

def setup_system_tray(tray_config, config_manager, state_manager, model_registry, console_config=None):
    from .system_tray import SystemTray
    return SystemTray(
        state_manager=state_manager,
        tray_config=tray_config,
        config_manager=config_manager,
        model_registry=model_registry,
        console_config=console_config
    )

def run_gpu_onboarding(config_manager, whisper_config):
    gpu_status = config_manager.config.get('onboarding', {}).get('gpu', 'pending')
    if gpu_status != 'pending':
        return whisper_config
    # Onboarding saves its answers, which can't happen while user_settings.yaml
    # is unreadable; ask again once the file is fixed (issue #54).
    if config_manager.settings_file_error:
        logging.getLogger(__name__).info("Skipping GPU onboarding: the settings file can't be read")
        return whisper_config
    # GPU onboarding is interactive (reads a keypress). Under a windowless launch
    # (pythonw / autostart, no console) there's no way to answer the prompt, so
    # defer it — leave status 'pending' and let the next normal (console) launch
    # handle it. Without this, a first-ever windowless launch on a GPU machine
    # could hang on the prompt. (sys.stdout is reassigned to devnull earlier under
    # pythonw, so sys.stdin is the reliable no-console signal here.)
    if sys.stdin is None:
        logging.getLogger(__name__).info("Skipping GPU onboarding prompt (no console); deferring to next launch")
        return whisper_config
    from .hardware_detection import detect_and_print as detect_hardware
    from .onboarding import check_gpu
    gpu_class, gpu_name, ct2_works = detect_hardware(whisper_config['device'])
    check_gpu(gpu_class, gpu_name, ct2_works, whisper_config['device'], config_manager)
    return config_manager.get_whisper_config()


def _handle_gpu_failure(error, whisper_config, vad_manager, model_registry, log_transcriptions, config_manager):
    from .onboarding import handle_gpu_failure
    handle_gpu_failure(error, config_manager)
    whisper_config['device'] = 'cpu'
    whisper_config['compute_type'] = 'int8'
    return setup_whisper_engine(whisper_config, vad_manager, model_registry, log_transcriptions)


def setup_signal_handlers(shutdown_event):
    def signal_handler(signum, frame):
        shutdown_event.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

def setup_hotkey_listener(hotkey_config, state_manager, voice_commands_enabled=True,
                          fallback_hotkeys=None):
    from .hotkey_listener import HotkeyListener
    return HotkeyListener(
        state_manager=state_manager,
        recording_hotkey=hotkey_config['recording_hotkey'],
        stop_key=hotkey_config['stop_key'],
        auto_send_key=hotkey_config.get('auto_send_key'),
        cancel_combination=hotkey_config.get('cancel_combination'),
        command_hotkey=hotkey_config.get('command_hotkey') if voice_commands_enabled else None,
        rephrase_hotkey=hotkey_config.get('rephrase_hotkey'),
        pause_hotkey=hotkey_config.get('pause_hotkey'),
        transforms_manager=getattr(state_manager, 'transforms_manager', None),
        recording_mode=hotkey_config.get('recording_mode', 'push_to_talk'),
        paste_last_hotkey=hotkey_config.get('paste_last_hotkey'),
        double_tap_to_lock=bool(hotkey_config.get('double_tap_to_lock', False)),
        double_tap_window_ms=_int_setting(hotkey_config.get('double_tap_window_ms'), 400),
        mouse_button=hotkey_config.get('mouse_button') or '',
        fallback_hotkeys=fallback_hotkeys,
    )


# Tells the user, loudly, about settings the app could not use as written: an
# unreadable user_settings.yaml (issue #54), hotkeys replaced by their defaults
# or not registered at all (issue #52). Console for a visible terminal, a tray
# notification for a windowless launch, where nobody reads the console.
def announce_settings_problems(config_manager, hotkey_listener, notify):
    logger = logging.getLogger(__name__)
    if config_manager.settings_file_error:
        logger.error(config_manager.settings_file_error)
        bar = '!' * 72
        print(f"\n{bar}\n⚠  SETTINGS FILE COULD NOT BE READ\n{bar}")
        print(config_manager.settings_file_error)
        print(f"{bar}\n", flush=True)
        if config_manager.settings_fallback == 'last_good':
            notify("Your settings file has an error, so your last working settings are in use. "
                   "Fix user_settings.yaml, then restart.")
        else:
            notify("Your settings file has an error, so safe defaults are in use (voice commands, "
                   "auto-send and auto-paste off). Fix user_settings.yaml, then restart.")

    hotkey_messages = list(config_manager.config_warnings)
    if hotkey_listener is not None and hotkey_listener.registration_problem:
        hotkey_messages.append(hotkey_listener.registration_problem)
    for message in hotkey_messages:
        print(f"⚠  {message}")
    if hotkey_messages:
        notify("Some hotkeys could not be used as set, so defaults are in place. "
               "Check the console or Settings.")

# A numeric setting from hand-edited YAML, falling back to `default` rather
# than crashing startup over a typo.
def _int_setting(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

def shutdown_app(hotkey_listener, state_manager, logger: logging.Logger):
    try:
        if hotkey_listener and hotkey_listener.is_active():
            logger.info("Stopping hotkey listener...")
            hotkey_listener.stop_listening()
    except Exception as ex:
        logger.error(f"Error stopping hotkey listener: {ex}")

    if state_manager:
        state_manager.shutdown()

# The command-line interface, separate from main() so tests can parse
# arguments without starting the app.
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument('--test', action='store_true', help='Run as separate test instance')
    parser.add_argument('--doctor', action='store_true', help='Run diagnostics and exit')
    parser.add_argument('--version', action='store_true', help='Print version and exit')
    parser.add_argument('--quit', action='store_true', help='Stop a running instance and exit')
    parser.add_argument('--export-settings', metavar='PATH', help='Export user settings + commands to a directory')
    parser.add_argument('--import-settings', metavar='PATH', help='Restore user settings + commands from an export directory')
    parser.add_argument('--stats', action='store_true', help='Show transcription stats and exit')
    parser.add_argument('--setup', action='store_true', help='Run interactive setup wizard')
    parser.add_argument('--export-transcripts', metavar='PATH', help='Export transcription history to .txt / .md / .csv')
    parser.add_argument('--import-vocab', metavar='PATH', help='Scan a folder for terms and merge into whisper.hotwords')
    parser.add_argument('--add-word', metavar='WORD', help='Add a word to your hotwords dictionary')
    parser.add_argument('--remove-word', metavar='WORD', help='Remove a word from your hotwords dictionary')
    parser.add_argument('--list-dictionary', action='store_true', help='Show all words in your hotwords dictionary')
    parser.add_argument('--hub', metavar='PAGE', nargs='?', const='home',
                        help='Open the Whisper Local window (optionally at a page: home, history, '
                             'notes, transcribe, dictionary, snippets, style, settings, shortcuts, help)')
    parser.add_argument('--settings', action='store_true', help='Open the window at Settings')
    parser.add_argument('--history', action='store_true', help='Open the window at History')
    parser.add_argument('--notes', action='store_true', help='Open the window at Notes')
    # Internal: how window_launcher opens a Tk window in its own process where Tk
    # must own the main thread (macOS). Not meant to be typed by users.
    parser.add_argument('--window', choices=('add-word', 'fallback'), help=argparse.SUPPRESS)
    parser.add_argument('--enable-autostart', action='store_true', help='Launch Whisper Local automatically at login')
    parser.add_argument('--disable-autostart', action='store_true', help='Stop launching at login')
    parser.add_argument('--selftest', action='store_true', help='Run automated self-test (mic, model, transcription, clipboard)')
    parser.add_argument('--cheat-sheet', action='store_true', help='Open the window at Shortcuts (your hotkeys)')
    parser.add_argument('--bundle-logs', metavar='PATH', nargs='?', const='', help='Create a redacted diagnostic zip for bug reports')
    parser.add_argument('--serve', action='store_true', help='Run a local OpenAI-compatible Whisper API server')
    parser.add_argument('--serve-host', default='127.0.0.1', help='Server bind host (default: 127.0.0.1)')
    parser.add_argument('--serve-port', type=int, default=7777, help='Server bind port (default: 7777)')
    parser.add_argument('--uninstall', action='store_true',
                        help='Remove settings, data, autostart entry and (optionally) downloaded models')
    parser.add_argument('--export-model', metavar='DEST', nargs='?', const='',
                        help='Copy the configured model into a portable folder for an offline '
                             'machine (defaults to your Desktop)')
    parser.add_argument('--import-model', metavar='SRC',
                        help='Install a model folder produced by --export-model and make it active')
    parser.add_argument('--keep-in-place', action='store_true',
                        help='With --import-model: reference the folder where it is (e.g. a network share) instead of copying')
    parser.add_argument('--transcribe-system', metavar='SECONDS', nargs='?', const=10, type=int,
                        help='Transcribe N seconds of system audio / loopback (default 10). '
                             'Needs the loopback extra: pip install whisper-local[loopback]. EXPERIMENTAL.')
    # Declaring --transcribe also stops argparse's prefix matching from
    # reading it as --transcribe-system, which used to start a loopback
    # capture when given a number.
    parser.add_argument('--transcribe', metavar='FILE',
                        help='Transcribe an audio or video file with your configured model and backend')
    parser.add_argument('--format', choices=FORMATS,
                        help='With --transcribe: transcript format (default: txt)')
    parser.add_argument('--output', metavar='PATH',
                        help='With --transcribe: where to write the transcript (default: next to FILE)')
    return parser


# console.start_hidden on a launch that came with a console window (issue #53):
# hand over to a windowless copy of the app and let this process exit. True when
# the copy is running. The platform layer declines when there's no console to
# lose, when this IS the copy, or when no pythonw.exe is available.
def _relaunched_windowless(cli_args: list) -> bool:
    try:
        console_config = ConfigManager(quiet=True).get_console_config()
    except Exception:
        return False  # a broken settings file is reported by the normal startup
    if not console_config.get('start_hidden', False):
        return False
    return console.relaunch_windowless(cli_args)


def main():
    # Under pythonw.exe (windowless launch — autostart shortcuts, the pyapp .exe
    # before it allocates a console, etc.) there is no console, so sys.stdout and
    # sys.stderr are None and every print() in the app would raise AttributeError.
    # Route them to a null sink; real diagnostics still go to app.log via the
    # logging handlers configured in setup_logging().
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8', errors='replace')
    else:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8', errors='replace')

    # Opt-in spawn probe (set WHISPER_DEBUG_SPAWN=1) — records pid/ppid/interpreter
    # at every main() entry so a duplicate-instance/relaunch can be diagnosed.
    if os.environ.get('WHISPER_DEBUG_SPAWN'):
        try:
            import datetime as _dt
            with open(os.path.join(get_user_app_data_path(), 'spawn-debug.log'), 'a', encoding='utf-8') as _f:
                _f.write(f"{_dt.datetime.now().isoformat()} pid={os.getpid()} "
                         f"ppid={os.getppid()} exe={sys.executable} argv={sys.argv}\n")
        except Exception:
            pass

    # Before any command can reach Hugging Face: --transcribe, --serve,
    # --selftest and the main app all download models, and every process of
    # this app (tray windows included) enters through here. Logging isn't set up
    # yet, so the main app logs the notes again once it is (issue #46).
    proxy_notes = proxy_env.apply()

    parser = build_arg_parser()
    args = parser.parse_args()

    # '' means the flag was given with no path → export_model picks the default.
    if args.uninstall:
        from .uninstall import run_uninstall
        sys.exit(run_uninstall())

    if args.export_model is not None:
        from .model_transfer import export_model
        sys.exit(export_model(args.export_model or None))

    if args.import_model:
        from .model_transfer import import_model
        sys.exit(import_model(args.import_model, keep_in_place=args.keep_in_place))

    if args.transcribe_system is not None:  # 0 is a valid (if silly) value; None = flag absent
        from .system_audio import run_cli
        sys.exit(run_cli(args.transcribe_system))

    if (args.format or args.output) and not args.transcribe:
        parser.error('--format and --output only apply with --transcribe FILE')

    if args.transcribe:
        from .file_transcription import run_cli as transcribe_file_cli
        sys.exit(transcribe_file_cli(args.transcribe, args.format or 'txt', args.output))

    if args.version:
        print(f"whisper-local {get_version()}")
        sys.exit(0)

    if args.doctor:
        from .doctor import run_doctor
        sys.exit(run_doctor())

    if args.quit:
        sys.exit(_send_quit_to_running_instance())

    if args.export_settings:
        from .settings_io import export_settings
        sys.exit(export_settings(args.export_settings))

    if args.import_settings:
        from .settings_io import import_settings
        sys.exit(import_settings(args.import_settings))

    if args.stats:
        from .stats import show_stats
        stats_config = ConfigManager(quiet=True).config.get('stats') or {}
        sys.exit(show_stats(stats_config.get('typing_wpm')))

    if args.setup:
        from .setup_wizard import run_wizard
        sys.exit(run_wizard())

    if args.export_transcripts:
        from .stats import export_transcripts
        sys.exit(export_transcripts(args.export_transcripts))

    if args.import_vocab:
        from .vocab_import import import_vocab
        sys.exit(import_vocab(args.import_vocab))

    if args.add_word:
        from .dictionary import add_word
        sys.exit(0 if add_word(args.add_word) else 1)

    if args.remove_word:
        from .dictionary import remove_word
        sys.exit(0 if remove_word(args.remove_word) else 1)

    if args.list_dictionary:
        from .dictionary import show_dictionary
        sys.exit(show_dictionary())

    if args.window:
        from .window_launcher import run_window
        sys.exit(run_window(args.window, sys.stdin))

    # Every window lives in the hub, which runs on this process's main thread
    # (Tk's requirement on macOS) and returns when it closes.
    hub_page = (args.hub or ('settings' if args.settings else 'history' if args.history
                             else 'notes' if args.notes else 'shortcuts' if args.cheat_sheet else None))
    if hub_page:
        from .ui.hub import open_hub
        sys.exit(open_hub(hub_page))


    if args.enable_autostart:
        from . import autostart
        if autostart.enable():
            print("✓ Whisper Local will now start automatically when you log in.")
            sys.exit(0)
        print("✗ Could not enable autostart on this platform. See docs/distribution.md.")
        sys.exit(1)

    if args.disable_autostart:
        from . import autostart
        autostart.disable()
        print("✓ Whisper Local will no longer start automatically at login.")
        sys.exit(0)

    if args.selftest:
        from .selftest import run_selftest
        sys.exit(run_selftest())


    if args.bundle_logs is not None:
        from .bundle_logs import bundle_logs
        sys.exit(bundle_logs(args.bundle_logs or None))

    if args.serve:
        from .local_server import run_server
        sys.exit(run_server(args.serve_host, args.serve_port))

    # Only the main app gets here; every one-off command above has exited. It
    # must also come before the single-instance lock, which the child takes.
    if _relaunched_windowless(sys.argv[1:]):
        sys.exit(0)

    console.setup()
    sys.stdout.write("\033]0;Whisper Local\007")
    sys.stdout.flush()
    app.setup()

    instance_name = "WhisperKeyLocal_test" if args.test else "WhisperKeyLocal"
    # Keep this handle referenced for the whole process lifetime. It looks unused
    # (linters flag it), but dropping it would close the mutex/flock and let a
    # second instance start alongside this one. Do NOT "clean up" this variable.
    mutex_handle = guard_against_multiple_instances(instance_name)  # noqa: F841

    mode_label = " [TEST]" if args.test else ""
    print(f"Starting Whisper Local [{get_version()}]{mode_label}...")
    
    shutdown_event = threading.Event()
    setup_signal_handlers(shutdown_event)
    
    hotkey_listener = None
    state_manager = None
    logger = None
    
    try:
        config_manager = ConfigManager()
        setup_logging(config_manager)
        for note in proxy_notes:
            logging.getLogger(__name__).info(note)

        # Self-heal an autostart entry left broken by the pre-0.16.2 pyapp bug
        # (issue #2): it pointed at a bare interpreter, so boot opened a Python
        # console instead of the app. Runs after logging is up so the repair is
        # recorded; a no-op for everyone whose entry is absent or already correct.
        try:
            from . import autostart
            if autostart.repair_if_broken():
                print("   ✓ Repaired a broken 'start on login' entry from an earlier version")
        except Exception as e:
            logging.getLogger(__name__).debug(f"Autostart repair skipped: {e}")
        logger = logging.getLogger(__name__)
        setup_exception_handler()

        whisper_config = config_manager.get_whisper_config()
        audio_config = config_manager.get_audio_config()
        hotkey_config = config_manager.get_hotkey_config()
        clipboard_config = config_manager.get_clipboard_config()
        tray_config = config_manager.get_system_tray_config()
        audio_feedback_config = config_manager.get_audio_feedback_config()
        vad_config = config_manager.get_vad_config()
        streaming_config = config_manager.get_streaming_config()
        voice_commands_config = config_manager.get_voice_commands_config()
        console_config = config_manager.get_console_config()
        log_config = config_manager.get_logging_config()
        log_transcriptions = log_config.get('log_transcriptions', False)

        whisper_config = run_gpu_onboarding(config_manager, whisper_config)

        from .model_registry import ModelRegistry
        from .state_manager import StateManager
        model_registry = ModelRegistry(
            whisper_models_config=whisper_config.get('models', {}),
            streaming_models_config=streaming_config.get('models', {})
        )
        vad_manager = setup_vad(vad_config)
        streaming_manager = setup_streaming(streaming_config, model_registry)
        whisper_engine = setup_whisper_engine(whisper_config, vad_manager, model_registry, log_transcriptions, config_manager)
        streaming_manager.initialize()
        clipboard_manager = setup_clipboard_manager(clipboard_config)
        audio_feedback = setup_audio_feedback(audio_feedback_config)
        voice_command_manager = setup_voice_commands(voice_commands_config, clipboard_manager, log_transcriptions, config_manager)

        # Terminal tab title mirrors app state for people running in a visible
        # terminal. Self-disables when stdout isn't a TTY, so it costs nothing
        # under a windowless launch.
        terminal_title = TerminalTitle(config_manager.get_terminal_title_config())
        state_manager = StateManager(
            audio_recorder=None,
            whisper_engine=whisper_engine,
            clipboard_manager=clipboard_manager,
            system_tray=None,
            config_manager=config_manager,
            audio_feedback=audio_feedback,
            vad_manager=vad_manager,
            voice_command_manager=voice_command_manager,
            terminal_title=terminal_title
        )
        audio_recorder = setup_audio_recorder(audio_config, state_manager, vad_manager, streaming_manager)
        system_tray = setup_system_tray(tray_config, config_manager, state_manager, model_registry, console_config)
        state_manager.attach_components(audio_recorder, system_tray)
        
        try:
            hotkey_listener = setup_hotkey_listener(hotkey_config, state_manager, voice_commands_config['enabled'],
                                                    config_manager.get_default_hotkey_config())
            state_manager.set_hotkey_listener(hotkey_listener)
        except Exception as hotkey_error:
            # The listener already survives a failed registration; this is for
            # anything else. Keep running so the tray can open Settings (#52).
            logger.error(f"Hotkey setup failed: {hotkey_error}", exc_info=True)
            print(f"\n❌ Could not set up hotkeys ({hotkey_error}).")
            print("   Whisper Local keeps running without them; fix the hotkeys in Settings and restart.")
            print(f"   Settings file: {config_manager.user_settings_path}")

        system_tray.start()
        terminal_title.start()
        announce_settings_problems(config_manager, hotkey_listener, system_tray.notify)

        if clipboard_config['auto_paste']:
            if not permissions.check_accessibility_permission():
                try:
                    keep_going = permissions.handle_missing_permission(config_manager)
                except SettingsFileError as e:
                    # The choice can't be saved; honour it for this session only.
                    print(f"   {e}")
                    keep_going = True
                if not keep_going:
                    app.run_event_loop(shutdown_event)
                    return
                clipboard_manager.update_auto_paste(False)

        print("🚀 Whisper Local ready!")
        # Audible counterpart to the message above: on a cold start the model
        # load is slow and the app has no window, so the chime is how a user
        # knows the hotkey is finally live without watching the console.
        audio_feedback.play_ready_sound()
        config_manager.print_startup_hotkey_instructions()
        print("   [CTRL+C] to quit", flush=True)

        try:
            from .onboarding_tutorial import needs_tutorial, show_console_welcome
            from .utils import beautify_hotkey
            if needs_tutorial():
                hk = {
                    'record': beautify_hotkey(hotkey_config.get('recording_hotkey', '')),
                    'rephrase': beautify_hotkey(hotkey_config.get('rephrase_hotkey', '')),
                    'command': beautify_hotkey(hotkey_config.get('command_hotkey', '')) if voice_commands_config['enabled'] else '',
                    'cancel': beautify_hotkey(hotkey_config.get('cancel_combination', '')),
                    'pause': beautify_hotkey(hotkey_config.get('pause_hotkey', '')),
                }
                show_console_welcome(hotkeys=hk, notify=lambda msg: system_tray.notify(msg))
        except Exception as e:
            logger.debug(f"Onboarding skipped: {e}")

        try:
            from .first_run import is_first_run, show_welcome_window
            from .utils import beautify_hotkey
            if is_first_run():
                # Blocks here on macOS, where Tk must own the main thread for
                # as long as the window is open (issue #14).
                show_welcome_window(
                    hotkey_label=beautify_hotkey(hotkey_config.get('recording_hotkey', 'ctrl+win')),
                    shutdown_event=shutdown_event,
                )
        except Exception as e:
            logger.debug(f"First-run welcome skipped: {e}")

        try:
            from .stats import maybe_show_daily_summary
            stats_config = config_manager.config.get('stats') or {}
            summary = maybe_show_daily_summary(lambda msg: system_tray.notify(msg),
                                               stats_config.get('typing_wpm'))
            if summary:
                print(f"\n📈 {summary}")
        except Exception as e:
            logger.debug(f"Daily summary skipped: {e}")

        try:
            from .update_check import maybe_check_for_update
            update_cfg = config_manager.config.get('update_check') or {}
            maybe_check_for_update(lambda msg: system_tray.notify(msg), update_cfg)
        except Exception as e:
            logger.debug(f"Update check skipped: {e}")

        system_tray.apply_console_settings()

        app.run_event_loop(shutdown_event)
            
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Application shutting down...")
        print("\nShutting down application...")

    except Exception as e:
        # Not `logger`: it is still None if ConfigManager() itself raised (a
        # typo in user_settings.yaml), and the user would see an AttributeError
        # about NoneType instead of what is wrong with their file.
        logging.getLogger(__name__).error(f"Unexpected error: {e}", exc_info=True)
        print(f"Error occurred: {e}")
        
    finally:
        shutdown_app(hotkey_listener, state_manager, logger)
        cleanup_pid_file(instance_name)

if __name__ == "__main__":
    main()
