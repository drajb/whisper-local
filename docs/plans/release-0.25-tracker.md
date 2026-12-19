# Release 0.25.0 tracker

Working notes for the 0.25.0 release: every open issue and pull request, what
was decided, and where it stands. Updated as work lands, so the next session
can pick up from here. Started 2026-12-08.

Legend: **done** (merged and tested), **in progress**, **todo**, **held** (a
decision for the maintainer, not taken autonomously).

## Pull requests

| PR | Author | What | Decision | Status |
|---|---|---|---|---|
| #66 | klajdo-f | Clipboard self-test no longer kills login autostart (#65) | Merge after review | done |
| #62 | cajcodes | Cap PyAV below 19 (#59) | Merge: belt and braces next to our own PyAV decoding | done |
| #64 | Syncriix | Pause releases the microphone | Review, merge, port its Settings/cheat-sheet bits to the hub | done (Settings/Shortcuts ported to the hub) |
| #63 | Syncriix | OpenVINO backend for Intel GPUs | Review the default-path changes closely; merge as opt-in | done |
| fork | JosephAyo | `--transcribe` decoded with PyAV, any backend (#58) | Merge the branch (keeps authorship) into the hub's Transcribe | done |
| #72 | chc108 | Sign the macOS login helper with the audio-input entitlement (#71) | Merge; added an automatic rebuild of 0.24.1 helpers on first start | done (2026-12-18) |

## Issues

| # | Area | Plan | Status |
|---|---|---|---|
| 40 | Right Alt push-to-talk | Needs a low-level keyboard hook backend; too large for this release. Reply with the plan | held (scope) |
| 41 | Auto-send veto | Global `clipboard.allow_auto_send`; shipped chat rule no longer presses Enter | done (delivery branch merged; tests/test_delivery_safety.py); Settings toggles todo |
| 42 | Paste target | Remember the foreground window at recording start; if focus moved, deliver to the capture window instead | done (delivery branch merged; tests/test_delivery_safety.py); Settings toggles todo |
| 43 | Self-test | Fail when the engine reports an error | done (diagnostics branch merged; tests/test_diagnostics.py) |
| 44 | Self-test clipboard | Skip the write test when the clipboard holds non-text formats; restore only our marker | done (diagnostics branch merged; tests/test_diagnostics.py) |
| 45 | `--serve` languages | Pass `whisper.languages` through | done (diagnostics branch merged; tests/test_diagnostics.py) |
| 46 | NO_PROXY wildcards | Normalise `*.host` entries before downloads | done (Windows branch merged; tests/test_windows_platform.py); needs a hands-on check on Windows |
| 47 | Doctor voice commands | Say "disabled" when they are | done (diagnostics branch merged; tests/test_diagnostics.py) |
| 48 | Doctor model check | Reject empty/incomplete model folders | done (diagnostics branch merged; tests/test_diagnostics.py) |
| 49 | Overlay menu tick | Refresh the tray menu after a change; overlay position in Settings | done (tray tick + pill rows in Settings) |
| 50 | Local model source dropped | Keep `whisper.models.<key>` overrides on save | done (settings-safety branch merged; tests/test_config_safety.py; Settings validates hotkeys) |
| 51 | Ctrl+Win opens Start | Send a mask key while a Win chord is held (the AutoHotkey technique) | done (Windows branch merged; tests/test_windows_platform.py); needs a hands-on check on Windows |
| 52 | Invalid hotkey | Validate in Settings; fall back to the default at start | done (settings-safety branch merged; tests/test_config_safety.py; Settings validates hotkeys) |
| 53 | Hidden console | `console.start_hidden` works in the release build (relaunch windowless) | done (Windows branch merged; tests/test_windows_platform.py); needs a hands-on check on Windows |
| 54 | Broken settings file | Fail closed: last good copy, or safe defaults with risky features off, plus a loud notice | done (settings-safety branch merged; tests/test_config_safety.py; Settings validates hotkeys) |
| 55 | Tray save loses edits | Merge into the file on disk before saving | done (settings-safety branch merged; tests/test_config_safety.py; Settings validates hotkeys) |
| 56 | Code dictation (discussion) | Language-aware filler removal, final-period order, code preset docs | done (language-aware fillers, spoken final period, FAQ entry for code / mixed languages) |
| 57 | Hallucinated paragraphs | Output-length/repetition guard with a prompt-free retry | done (tests/test_dictation_quality.py) |
| 58 | File transcription | Hub Transcribe page + JosephAyo's CLI/decoder | done |
| 59 | PyAV 19 | Own decoding (+ #62 cap) | done (own decoding + #62 cap) |
| 61 | Headset reconnect | Reopen the input stream at recording start when it died | done (stalled-stream detection + reopen; tests/test_microphone_recovery.py) |
| 65 | Login autostart | PR #66 | done (PR #66) |
| 69 | Python 3.15 install | `ctranslate2>=4.7.1,<5` (ROCm wheels keep the floor); 4.9.4 transcribes a sample identically to 4.7.1 | done (2026-12-18) |
| 70 | Hotkeys go deaf (Windows) | Not an LL hook (global-hotkeys polls): actions now run on a worker, a watchdog restarts the polling thread, hung actions are logged with a stack | done (2026-12-18; tests/test_windows_platform.py; verified against the real library) |
| 71 | macOS login helper records silence | PR #72 + startup rebuild of old helpers built for the same install | done (2026-12-18; needs a hands-on check on a Mac) |

## Release checklist

- [x] Hub redesign merged to master
- [x] All of the above merged, tests green locally and in the CI-like env (608 tests, 2026-12-18)
- [x] CI green on Windows, macOS, Linux (f807ad2)
- [x] Docs: README (new screenshots), CHANGELOG, project index, troubleshooting, FAQ, vision.md, CONTRIBUTING
- [x] Real launch check (test instance, clean log, --doctor all passed)
- [x] Tag v0.25.0, verify PyPI and release assets (2026-12-18: PyPI 0.25.0; exe, sha256, wheel, sdist)
- [x] Reply to and close every issue; thank contributors on their PRs (#40 stays open as the plan for a low-level keyboard hook)

## Session notes (2026-12-08, stopped at the usage limit)

- Four agents were fixing issue groups in separate git worktrees (under
  `.claude/worktrees/` or reported by `git worktree list`), each committing to
  its own local branch: A diagnostics (#43-#45, #47, #48, tests in
  `tests/test_diagnostics.py`), B settings safety (#50, #52, #54, #55,
  `tests/test_config_safety.py`), C delivery safety (#41, #42,
  `tests/test_delivery_safety.py`), D Windows (#46, #51, #53,
  `tests/test_windows_platform.py`). Next session: `git worktree list`,
  review each branch's commits, merge into master, run
  `python -m unittest discover -s tests -t .`.
- Still mine to do: #49 (tray overlay tick + overlay position in Settings),
  #61 (reopen a dead input stream at recording start), hub Settings hotkey
  validation using agent B's validator, tests for `hallucination_guard.py`
  and the language-aware filler rule, #40 reply (held: needs a keyboard-hook
  backend), docs, CHANGELOG 0.25.0, version bump, CI, tag, issue replies.

## Security review of contributions (2026-12-08)

All five external contributions (PRs #62, #63, #64, #66 and JosephAyo's
branch) and the four agent branches were read in full and scanned for network
calls, process launches, dynamic code, encoded blobs, binaries, CI/build
changes and dependency changes. Findings: no CI, script or binary changes; no
obfuscated or dynamic code. The only sensitive spots, all reviewed as safe:
a fixed read-only PowerShell WMI query for the Intel GPU name (#63); an
exact-pinned `openvino-genai` install that runs only after the user accepts
GPU setup (#63); OpenVINO models downloaded only from the official OpenVINO
org on Hugging Face (#63); the windowless relaunch of the app's own
`pythonw.exe` with the same arguments (#53). One privacy fix was made: the
NO_PROXY rewrite (#46) now logs a count instead of the proxy bypass values,
because app.log goes into bug-report bundles.

2026-12-18: PR #72 (chc108) read in full: it only adds an entitlements plist,
written to the temporary build folder, to the existing ad-hoc `codesign` call,
plus tests. No network, no new process beyond the existing codesign, no CI or
dependency change. Merged. Issue #70's suggestion of a hook heartbeat was
evaluated and not followed as written: the Windows hotkeys don't use a
low-level hook, so the fix targets the real single point of failure.

## Also in this release (from the maintainer's requests, 2026-12-08)

- Settings: every row has a one-line explanation; new sections Typing your
  words, Formatting and Privacy & data (log text, update check, audit log).
- Snippets page redesigned after Wispr Flow's: Add new, Import (local CSV or
  "phrase -> text"), search, examples. Stored in user_settings.yaml.
- Light/dark/system theme across all windows (Settings → Appearance); the
  recording pill stays dark by design.
