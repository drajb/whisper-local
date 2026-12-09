# Contributing to Whisper Local

Thank you for wanting to make this better! **All contributions are welcome** — bug reports, fixes, new features, docs, tests, even just sharing how you use it.

This project is maintained by **Rohit Burani** ([@drajb](https://github.com/drajb)) on a best-effort basis. Whisper Local is **provided to anyone who wants it** as a free, open-source MIT-licensed project — see [`AUTHORS.md`](AUTHORS.md) for the full credit list.

## Ground rules

- **Read the [product vision](docs/vision.md) first.** It is how every change is judged: the most helpful dictation tool, and never at the users' expense.
- **Be kind.** This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
- **Privacy is non-negotiable.** No feature should send audio, transcripts, or user data anywhere without an explicit opt-in. If your change adds network calls, they must be opt-in and clearly disclosed in the README and `CHANGELOG.md`.
- **One thing per PR.** Small, focused PRs land faster than a sprawling one.
- **Comment generously.** Every module starts with a short header comment explaining its purpose. Non-trivial functions get a one-line comment explaining *why* (not what). Group related code into labeled sections so newcomers can follow each file top-to-bottom. See `CLAUDE.md` for the full style guide.
- **No SLA.** This is volunteer work. Be patient if reviews take a while.
- **All contributions are MIT licensed.** By submitting a PR, you agree your code is contributed under the [LICENSE](LICENSE).

## Getting started

```bash
git clone https://github.com/drajb/whisper-local.git
cd whisper-local
pip install -e .
python -m unittest discover -s tests -t .
```

All smoke tests should pass (about 300 at time of writing). CI runs the same suite on Windows, macOS and Linux on every push.

To run the app from source while developing:

```bash
python -m whisper_key.main          # or `whisper-local` after pip install -e .
python -m whisper_key.main --doctor
python -m whisper_key.main --settings
```

## Reporting bugs

Use the [Bug report template](https://github.com/drajb/whisper-local/issues/new?template=bug_report.yml). Please include:

1. What you expected to happen
2. What actually happened
3. The relevant section of `%APPDATA%\whisperkey\app.log`
4. Output from `whisper-local --doctor`
5. Your OS, Python version, and Whisper backend

## Feature requests

Use the [Feature request template](https://github.com/drajb/whisper-local/issues/new?template=feature_request.yml). The simpler and more self-contained the proposed feature, the more likely it lands. For larger changes, please **open an issue or discussion first** so we can align on direction before you spend time on code.

## Security vulnerabilities

**Do not open a public issue for security problems.** See [`SECURITY.md`](SECURITY.md) for the private disclosure process.

## Pull request process

Anyone can open a pull request from their fork. Keep each pull request to one change, so it can be reviewed and merged on its own.

1. Fork the repo and create a feature branch from `master`
2. Make your change, keeping commits small and descriptive
3. Run `python -m unittest discover -s tests -t .` and make sure all tests pass
4. Add new tests if you're adding new behaviour
5. Update `README.md` / `CHANGELOG.md` if the change is user-visible
6. Open a PR using the [template](.github/PULL_REQUEST_TEMPLATE.md)
7. Add yourself to [`AUTHORS.md`](AUTHORS.md) in the same PR

## How pull requests are reviewed

A dictation app sees everything people type, so every contribution is read
in full before it is merged: code, tests, docs, dependencies, CI workflows
and build scripts. Expect questions if your change:

- makes network calls, launches processes or PowerShell, or writes to the
  registry or autostart;
- uses dynamic code (`eval`, `exec`, `pickle`), encoded blobs or binaries;
- adds or changes a dependency (it must come from PyPI, with a reason and,
  where needed, a pin);
- touches `.github/workflows/` or `pyapp-build/`;
- types, pastes, presses Enter or runs anything without the user's own action.

None of these is forbidden outright, but each must be needed, explained and
safe by default. Changes that put users at risk are declined, however useful.

## Style notes

- **Names first, comments second.** A well-named function still gets a one-line comment above it explaining intent — but the name should carry the bulk of meaning. Bad: `def f(x)  # convert input`. Good: `def normalise_hotkey(spec)  # Trim, lowercase, split on +`.
- **Header comments on every module.** A 2–4 line block at the top describing what the file is responsible for and any non-obvious design choices.
- **Section markers in long files.** When a file has multiple concerns (e.g. `state_manager.py`), use comment dividers between them so readers can scan.
- **Explain WHY, not WHAT.** `# increment counter` is noise. `# we count attempts not failures so retries-after-disconnect still expose a stuck loop` is signal.
- **Break old formats freely.** We don't maintain backward compatibility for configs across major versions — feel free to clean up.
- **Tests live in `tests/`.** Add a test class to `tests/test_smoke.py` or a new `tests/test_<area>.py`; CI runs them all with `python -m unittest discover -s tests -t .` in a lean environment (only ruamel.yaml, numpy and pyperclip), so fake or skip heavy and platform-specific imports the way existing tests do.

Thank you again — see you in the PR queue!

— Rohit ([@drajb](https://github.com/drajb))

---

<sub>Originally forked from [PinW/whisper-key-local](https://github.com/PinW/whisper-key-local).</sub>
