# Lazy Clipboard Self-Test for Windows Login Autostart

As a *user* I want **Whisper Local to survive the Windows login clipboard race** so autostart keeps the app running instead of silently exiting.

## Background

Issue #65: with `delivery_method: "paste"` (default) and "Start on login", the HKCU Run key launches `pythonw -m whisper_key.main`. `ClipboardManager.__init__` runs a mandatory clipboard self-test that calls `pyperclip.paste()`. At sign-in several Run-key processes open the clipboard concurrently (OneDrive, Adobe Collab Sync, Windows clipboard history, …), so `OpenClipboard()` fails transiently, the exception is re-raised and uncaught, and the windowless process exits. Manual starts minutes later always succeed.

The delivery path already degrades gracefully: `_clipboard_paste` / `copy_text` catch clipboard errors and return `False` at dictation time. The startup self-test is the only place that treats a clipboard error as fatal.

## Current vs Target

```
Current:
  __init__ → _test_clipboard_access() → raise → main() exits

Target:
  __init__ → set _clipboard_test_pending (no clipboard I/O)
  first _clipboard_paste → retry _test_clipboard_access() (5 × 1s)
      success → paste proceeds
      final failure → return False, app keeps running
  later pastes → skip the retry, paste path handles errors as before
```

```mermaid
flowchart LR
  A[init<br/>no clipboard call] --> B[first paste]
  B --> C{pending test?}
  C -- no --> D[paste as usual]
  C -- yes --> E[pyperclip.paste]
  E --> F{success?}
  F -- yes --> G[pending=false<br/>paste proceeds]
  F -- no --> H{attempts left?}
  H -- yes --> I[sleep 1s] --> E
  H -- no --> J[pending=false<br/>return False]
```

## Implementation Plan

1. Refactor `clipboard_manager.py`
- [ ] Add module constants `_CLIPBOARD_TEST_MAX_ATTEMPTS = 5` and `_CLIPBOARD_TEST_RETRY_DELAY = 1.0`
- [ ] Replace the startup self-test call in `__init__` with `self._clipboard_test_pending = self.delivery_method == "paste"`
- [ ] Change `_test_clipboard_access()` to retry with backoff and return `bool` instead of raising
- [ ] Gate the first paste in `_clipboard_paste` on the pending test

2. Add regression tests
- [ ] Add `ClipboardLazySelfTestTests` to `tests/test_smoke.py`
- [ ] `test_construction_defers_clipboard_test`
- [ ] `test_first_paste_retries_and_succeeds`
- [ ] `test_first_paste_degrades_after_final_failure`
- [ ] `test_later_pastes_skip_the_retry`

3. Document
- [ ] Add `## [Unreleased]` → `### Fixed` entry to `CHANGELOG.md` referencing #65

## Implementation Details

`main.py` needs no change: once `__init__` stops raising, the app keeps booting.

### clipboard_manager.py — `__init__` (defer the test)

**Before:**
```python
        keyboard.set_delay(macos_key_simulation_delay)
        if self.delivery_method == "paste":
            self._test_clipboard_access()
        self._print_status()
```

**After:**
```python
        keyboard.set_delay(macos_key_simulation_delay)
        self._clipboard_test_pending = self.delivery_method == "paste"
        self._print_status()
```

### clipboard_manager.py — `_test_clipboard_access` (retry, don't raise)

**Before:**
```python
    def _test_clipboard_access(self):
        try:
            pyperclip.paste()
            self.logger.info("Clipboard access test successful")
        except Exception as e:
            self.logger.error(f"Clipboard access test failed: {e}")
            raise
```

**After:**
```python
    def _test_clipboard_access(self) -> bool:
        last_error = None
        for attempt in range(1, _CLIPBOARD_TEST_MAX_ATTEMPTS + 1):
            try:
                pyperclip.paste()
                self.logger.info("Clipboard access test successful")
                return True
            except Exception as e:
                last_error = e
                self.logger.warning(
                    f"Clipboard access test failed (attempt {attempt}/{_CLIPBOARD_TEST_MAX_ATTEMPTS}): {e}"
                )
                if attempt < _CLIPBOARD_TEST_MAX_ATTEMPTS:
                    time.sleep(_CLIPBOARD_TEST_RETRY_DELAY)
        self.logger.warning(
            f"Clipboard unavailable after {_CLIPBOARD_TEST_MAX_ATTEMPTS} attempts ({last_error})"
        )
        return False
```

### clipboard_manager.py — `_clipboard_paste` (lazy gate)

**Before:**
```python
    def _clipboard_paste(self, text: str) -> bool:
        try:
            original_content = None
```

**After:**
```python
    def _clipboard_paste(self, text: str) -> bool:
        if self._clipboard_test_pending:
            self._clipboard_test_pending = False
            if not self._test_clipboard_access():
                return False
        try:
            original_content = None
```

### tests/test_smoke.py — new test class

```python
class ClipboardLazySelfTestTests(unittest.TestCase):
    def _bare_manager(self, cmod, pending=True):
        cm = cmod.ClipboardManager.__new__(cmod.ClipboardManager)
        cm.logger = __import__('logging').getLogger('test')
        cm.delivery_method = 'paste'
        cm.paste_preserve_clipboard = False
        cm.paste_pre_paste_delay = 0
        cm.paste_clipboard_restore_delay = 0
        cm.paste_keys = ['ctrl', 'v']
        cm._clipboard_test_pending = pending
        return cm

    def test_construction_defers_clipboard_test(self):
        import unittest.mock as mock
        import contextlib, io
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        fake_clip = mock.Mock()
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard') as fake_kb, \
             contextlib.redirect_stdout(io.StringIO()):
            fake_kb.validate_delivery_method.return_value = 'paste'
            cm = cmod.ClipboardManager(
                auto_paste=True, delivery_method='paste', paste_hotkey='ctrl+v',
                paste_pre_paste_delay=0, paste_preserve_clipboard=False,
                paste_clipboard_restore_delay=0, type_also_copy_to_clipboard=False,
                type_auto_enter_delay=0, type_auto_enter_delay_per_100_chars=0,
                macos_key_simulation_delay=0)
        fake_clip.paste.assert_not_called()
        self.assertTrue(cm._clipboard_test_pending)

    def test_first_paste_retries_and_succeeds(self):
        import unittest.mock as mock
        import contextlib, io
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        cm = self._bare_manager(cmod)
        fake_clip = mock.Mock()
        fake_clip.paste.side_effect = [RuntimeError('busy'), RuntimeError('busy'), 'ok']
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard'), \
             mock.patch.object(cmod.time, 'sleep') as fake_sleep, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cm._clipboard_paste('dictated words'))
        self.assertEqual(fake_clip.paste.call_count, 3)
        self.assertEqual(fake_sleep.call_count, 2)
        self.assertFalse(cm._clipboard_test_pending)

    def test_first_paste_degrades_after_final_failure(self):
        import unittest.mock as mock
        import contextlib, io
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        cm = self._bare_manager(cmod)
        fake_clip = mock.Mock()
        fake_clip.paste.side_effect = RuntimeError('busy')
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard'), \
             mock.patch.object(cmod.time, 'sleep'), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(cm._clipboard_paste('dictated words'))
        self.assertEqual(fake_clip.paste.call_count, cmod._CLIPBOARD_TEST_MAX_ATTEMPTS)
        fake_clip.copy.assert_not_called()
        self.assertFalse(cm._clipboard_test_pending)

    def test_later_pastes_skip_the_retry(self):
        import unittest.mock as mock
        import contextlib, io
        reimport_under(self, fake_platform_modules())
        import whisper_key.clipboard_manager as cmod
        cm = self._bare_manager(cmod, pending=False)
        fake_clip = mock.Mock()
        with mock.patch.object(cmod, 'pyperclip', fake_clip), \
             mock.patch.object(cmod, 'keyboard'), \
             mock.patch.object(cmod.time, 'sleep') as fake_sleep, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cm._clipboard_paste('dictated words'))
        fake_clip.paste.assert_not_called()
        fake_sleep.assert_not_called()
```

## Scope

| File | Changes |
|------|---------|
| `src/whisper_key/clipboard_manager.py` | Defer self-test, add retry constants and lazy gate |
| `tests/test_smoke.py` | Add `ClipboardLazySelfTestTests` |
| `CHANGELOG.md` | Add `[Unreleased]` → `Fixed` entry for #65 |

## Success Criteria

- [ ] `python -m pytest tests/test_smoke.py` passes
- [ ] Constructing `ClipboardManager` with `delivery_method="paste"` performs no clipboard I/O
- [ ] A transient `OpenClipboard` failure no longer raises out of `ClipboardManager`
- [ ] First paste retries up to 5 attempts (1s apart) before degrading
- [ ] After a failed self-test the app stays alive and later pastes are attempted normally
- [ ] `delivery_method="type"` is unaffected (no self-test, no lazy gate)

## References

- Issue #65: https://github.com/drajb/whisper-local/issues/65
- Related: #19 / #26 (macOS login-autostart counterpart, fixed for permission reasons)
