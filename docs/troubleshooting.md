# Troubleshooting

Most issues are caught by `whisper-local --doctor` or `whisper-local --selftest`. Run one of those first.

If you need to file a bug, run:

```bash
whisper-local --bundle-logs
```

This creates a zip with redacted logs, `--doctor` output, and recent crashes. Attach it to your issue.

## Quick reference

| Symptom | Most likely cause | Fix |
|---|---|---|
| Dictated text opened in a "Dictation captured" window instead of being typed | You switched windows (or fields) while talking or while it transcribed, so it wasn't typed into the wrong place | Copy it from the window. To always paste wherever focus is, set `clipboard.paste_only_into_original_target: false` |
| Chat apps no longer send the message after dictating (0.25.0) | Pressing Enter is opt-in now (#41) | Use the auto-send hotkey (`Alt`) for one dictation, or add `- id: chat-apps` with `auto_send: true` to `app_rules.yaml` |
| "Your settings file couldn't be read" at start | `user_settings.yaml` has a YAML error, so the app runs on your last good copy, or safe defaults (#54) | Fix the file (the message says where), or delete it to start fresh. Settings can't be saved until it reads again |
| A hotkey was "replaced by its default" or switched off | The key name isn't one the hotkey backend knows (#52) | Use names like `ctrl+alt+space`. Settings shows why a key is refused; `--doctor` lists replacements |
| A short clip produced a long, unrelated paragraph or a repeated phrase | Whisper invented text, often from a long `initial_prompt` (#57) | 0.25.0 re-decodes such clips automatically. Keep `initial_prompt` short; prefer `hotwords` for names |
| After switching a Bluetooth headset off and on, recordings were empty (0.24.1 and older) | The input stream stopped without an error (#61) | Fixed in 0.25.0: the mic is reopened before the next recording. On older versions, restart the app |
| Ctrl+Win opened the Start menu (0.24.1 and older) | The hotkey backend can't swallow keys (#51) | Fixed in 0.25.0. Or use a hotkey without Win |
| "Windows protected your PC" (SmartScreen) when running the `.exe` | The app is open-source but not code-signed (certificates cost money) | Click **More info → Run anyway**. Verify the download with the `.sha256` file from the release if you want certainty |
| First `.exe` launch sits for minutes with no window | It is installing the app's libraries from PyPI (one-time; Python itself is built into the `.exe` since 0.22.0) | Wait it out — subsequent launches are instant. Then the Whisper model download (~141 MB) follows |
| `.exe` 0.21.0 or older: `download failed: …python-build-standalone… operation timed out` | Old builds fetched Python from github.com on first launch with their own HTTP client, which ignores the Windows proxy settings | Use 0.22.0 or later, which has Python built in. If a corporate network also blocks PyPI, use `pip install whisper-local` with your usual proxy settings instead |
| Startup fails with `OSError: [WinError 193]` on a Snapdragon / Windows-on-ARM PC (0.22.0 and older) | The voice-activity library chose its DLL from the PC's CPU (ARM64) instead of Python's (x64, emulated) and loaded the 32-bit one | Fixed in 0.22.1. On a native ARM64 Python, voice activity detection is turned off rather than crashing (`--doctor` shows it), but the speech engine has no ARM64 build yet, so install the **x64** Python from python.org; it runs under emulation |
| One antivirus engine on VirusTotal flags `whisper-local.exe` | The `.exe` is unsigned and unpacks a standard Python runtime, which some heuristics treat as suspicious (e.g. "vcruntime140 sideloading": Python ships that Microsoft runtime DLL next to `python.exe`) | Verify the file instead of trusting the score: `gh attestation verify whisper-local.exe --repo drajb/whisper-local` proves it was built by this repo's CI, or compare its SHA-256 with the release's `.sha256` file. Or install with `pip install whisper-local` |
| Recording starts but no text appears | Default Whisper task changed accidentally | Settings → Dictation → Language = `auto` (or your language); Profile = `Dictation` |
| First word is cut off | (Should be fixed by pre-roll) Mic was slow to wake | Check `audio.host` is set to `WASAPI` on Windows |
| Hotkey does nothing | Another app holds the same combination | Change `hotkey.recording_hotkey` in Settings; restart |
| No hotkey does anything and the tray icon is grey | The app is paused | Press the pause hotkey again (`Ctrl+Alt+Win`), or untick **Pause hotkeys and microphone** in the tray menu |
| Hotkeys stopped responding until a restart (0.24.1 and older, Windows) | A hotkey action failed or hung on the thread that watches the keyboard (#70) | Fixed in 0.25.0: the watcher restarts itself. If it happens again, `app.log` names the stuck action and where it is stuck; please attach it to an issue (`--bundle-logs`) |
| macOS: started at login, the mic records silence and Whisper Local isn't under Privacy → Microphone | The login helper lacked the microphone entitlement (#71) | Fixed in 0.25.0: start the app once after upgrading (it rebuilds the helper), log in again and allow the microphone and Accessibility prompts. If no prompt appears, turn **Start on login** off and on |
| `uv`/`pip` can't install on Python 3.15 ("ctranslate2==4.7.1 has no wheels") | 0.24.1 pinned an old ctranslate2 (#69) | Fixed in 0.25.0. Or use Python 3.11 to 3.14 |
| Text appears as ALL CAPS | Caps Lock was on when hotkey pressed | Push-to-talk releases reset modifiers — try toggling Caps Lock off |
| "Mic captured pure silence" in `--selftest` | OS denied mic permission to your shell/terminal | Windows: Settings → Privacy & Security → Microphone. macOS: System Settings → Privacy & Security → Microphone |
| Level overlay never appears on Windows, though dictation works (0.23.0 and older) | The click-through style was applied to the wrong window, which then drew nothing (#35) | Fixed in 0.24.0. On older versions set `overlay.click_through: false` |
| A mouse side button no longer goes Back in the browser | `hotkey.mouse_button` uses it to dictate | Pause hotkeys to get it back for a while, or pick `middle` / turn it off in Settings → Hotkeys |
| Music on a Bluetooth headset is mono and sounds like a phone call while the app runs | The app keeps the microphone open for pre-roll, and an open microphone forces a Bluetooth headset into its hands-free mode (mono, telephone quality) | Pause (`Ctrl+Alt+Win` or the tray) while you listen: pausing releases the microphone and the headset switches back to stereo. Or pick a different microphone than the headset's |
| "Mic is silent" while the mic works (0.24.0 and older) | Noise-gated mics such as NVIDIA Broadcast or Krisp send exact zeros during pauses (#38) | Fixed in 0.24.1: the warning clears when you speak and a proven mic isn't flagged again. Set `notifications.silent_microphone: false` to never get a notification |
| Tray icon missing | Windows hides tray icons by default | Click the `^` in the taskbar, drag the Whisper Local icon out |
| App seems frozen on launch | Whisper model is downloading (first run) | Wait — `tiny` is ~75 MB, `large` is ~2.9 GB. Watch `%APPDATA%\whisperkey\app.log` |
| "Could not register hotkeys" | Another instance is already running, or another app owns the combo | `whisper-local --quit` then relaunch. Or change the hotkey |
| GPU not used despite `device: cuda` | CTranslate2 CUDA runtime not installed | Run `whisper-local --setup` and accept the GPU install prompt |
| Transcription accuracy is poor | Tiny model + noisy environment | Settings → Dictation → Model = `base` or `small`. Settings → Audio → Noise suppression = on (`pip install 'whisper-local[noise]'`) |
| `Ollama unreachable` in tray | Ollama service not running locally | `ollama serve` in a terminal, or turn off Settings → AI polish → Polish with a local AI |
| Text appears twice in chat apps | `auto_send_key` pressed by accident | The Esc cancel + retry; consider switching off auto-send for that app via `app_rules.yaml` |
| Audio device unplugged mid-recording | USB mic disconnect | App should auto-recover to default input. If not, restart and tell the maintainer |
| Settings change didn't take effect | Hotkeys / device changes require restart | Quit and relaunch the app |
| `pyperclip.PyperclipException` on macOS | Missing `pbcopy`/`pbpaste` permissions | Open System Settings → Privacy → Accessibility, add Terminal |
| Stale lock prevents launch | Previous instance crashed without cleanup | `whisper-local --quit` clears the lock. As a last resort delete `%APPDATA%\whisperkey\WhisperKeyLocal.pid` |

## When all else fails

1. **Reset the app to defaults:** delete `%APPDATA%\whisperkey\user_settings.yaml` (Windows) or `~/.whisperkey/user_settings.yaml` (macOS). The defaults will be regenerated on next launch. Your hotwords/commands/transforms are kept.
2. **Reinstall:** `pip uninstall whisper-local && pip install whisper-local`
3. **Wipe everything:** delete the entire `%APPDATA%\whisperkey` directory — this resets settings, dictionary, stats, transcript history.
4. **File a bug:** run `whisper-local --bundle-logs` and attach the resulting zip to a new issue via [bug report template](https://github.com/drajb/whisper-local/issues/new?template=bug_report.yml).
