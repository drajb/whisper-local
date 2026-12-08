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

## Issues

| # | Area | Plan | Status |
|---|---|---|---|
| 40 | Right Alt push-to-talk | Needs a low-level keyboard hook backend; too large for this release. Reply with the plan | held (scope) |
| 41 | Auto-send veto | Global `clipboard.allow_auto_send`; shipped chat rule no longer presses Enter | todo |
| 42 | Paste target | Remember the foreground window at recording start; if focus moved, deliver to the capture window instead | todo |
| 43 | Self-test | Fail when the engine reports an error | todo |
| 44 | Self-test clipboard | Skip the write test when the clipboard holds non-text formats; restore only our marker | todo |
| 45 | `--serve` languages | Pass `whisper.languages` through | todo |
| 46 | NO_PROXY wildcards | Normalise `*.host` entries before downloads | todo |
| 47 | Doctor voice commands | Say "disabled" when they are | todo |
| 48 | Doctor model check | Reject empty/incomplete model folders | todo |
| 49 | Overlay menu tick | Refresh the tray menu after a change; overlay position in Settings | todo |
| 50 | Local model source dropped | Keep `whisper.models.<key>` overrides on save | todo |
| 51 | Ctrl+Win opens Start | Send a mask key while a Win chord is held (the AutoHotkey technique) | todo |
| 52 | Invalid hotkey | Validate in Settings; fall back to the default at start | todo |
| 53 | Hidden console | `console.start_hidden` works in the release build (relaunch windowless) | todo |
| 54 | Broken settings file | Fail closed: last good copy, or safe defaults with risky features off, plus a loud notice | todo |
| 55 | Tray save loses edits | Merge into the file on disk before saving | todo |
| 56 | Code dictation (discussion) | Language-aware filler removal, final-period order, code preset docs | todo |
| 57 | Hallucinated paragraphs | Output-length/repetition guard with a prompt-free retry | todo |
| 58 | File transcription | Hub Transcribe page + JosephAyo's CLI/decoder | todo |
| 59 | PyAV 19 | Own decoding (+ #62 cap) | todo |
| 61 | Headset reconnect | Reopen the input stream at recording start when it died | todo |
| 65 | Login autostart | PR #66 | todo |

## Release checklist

- [x] Hub redesign merged to master
- [ ] All of the above merged, tests green locally and in the CI-like env
- [ ] CI green on Windows, macOS, Linux
- [ ] Docs: README, CHANGELOG, project index, troubleshooting, FAQ
- [ ] Real launch check
- [ ] Tag v0.25.0, verify PyPI and release assets
- [ ] Reply to and close every issue; thank contributors on their PRs
