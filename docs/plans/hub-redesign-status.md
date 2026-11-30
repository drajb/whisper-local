# Hub redesign (branch `feat/hub-redesign`): status and next steps

Last updated: 2026-11-30. Target release: 0.25.0.

## What the branch contains

- **Design system** (`src/whisper_key/ui/`): light/dark tokens (`theme.py`), an
  antialiased widget kit (`kit.py`), line icons drawn in code (`icons.py`), and
  the new brand mark (`brand.py`, assets regenerated with `tools/make_icons.py`).
- **The hub window** (`ui/hub.py`, `ui/pages/`): Home, History, Notes,
  Transcribe, Dictionary, Snippets, Style, Settings, Shortcuts, Help. It runs
  in its own process (`--hub [page]`, `--settings`, `--history`, `--notes`,
  `--cheat-sheet`, and the tray). It replaces `settings_ui.py`,
  `history_window.py`, `cheat_sheet.py` and `ui_theme.py`, which are deleted.
- **New features:** file transcription (`file_transcription.py`, also
  `--transcribe FILE --format txt|srt|vtt|md`), a Notes scratchpad
  (`notes.py`), and recoverable cancels (a cancelled recording is kept for
  Retry last dictation).
- **Restyled in-app windows:** welcome, dictation captured, add word. They
  close through `kit.destroy_window()`, which frees the Tk interpreter on its
  own thread (see issue #18).
- **Recording pill:** a true capsule with an animated waveform. Other threads
  queue work for the pill's thread instead of calling Tk (a cross-thread call
  froze it when another program asked it to repaint).

## Verified

- Full suite: 415 passed, 6 skipped (Windows, full dependencies).
- CI-like env (only ruamel.yaml, numpy, pyperclip): 421 ran, OK (30 skipped).
- Every hub page and the three in-app windows open, render and close cleanly
  (checked against sample data from `tools/demo_data.py`, both themes).

## Not yet done

1. A hands-on test by the maintainer: dictate into Notes, transcribe a real
   file, change settings and use Restart now, try the tray's left click.
2. CI on macOS and Linux: the branch has no pull request yet, and the test
   workflow only runs on pushes to master and on pull requests.
3. Docs: README features and screenshots (use `tools/demo_data.py`, never real
   data), CHANGELOG `[0.25.0]`, `docs/project-index.md` rows for `ui/`,
   `notes.py` and `file_transcription.py`.
4. Merge, bump to 0.25.0, tag.

## Open issues that touch this branch

- **#59:** file transcription fails with PyAV 19 (`metadata_errors` removed;
  faster-whisper 1.2.1 still passes it). The Transcribe page and
  `--transcribe` hit this. Likely fix: decode with PyAV directly and pass a
  numpy array to `model.transcribe`, or pin `av<19`.
- **#58:** asks for exactly what the branch adds (the `--transcribe` CLI, the
  Transcribe page), plus whisper.cpp support for it.
- Issues #40 to #57 and #61 (filed 21 to 30 November) are not triaged yet.
