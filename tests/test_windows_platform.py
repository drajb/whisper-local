# tests/test_windows_platform.py
# Windows-specific fixes: Start menu suppression for Win-key hotkeys (#51), hotkeys
# that survive a failing or hung action (#70), the
# windowless relaunch behind console.start_hidden (#53) and NO_PROXY wildcard
# normalisation for model downloads (#46). Windows-only tests skip elsewhere and
# load platform files from disk, since the lean CI env can't import the package.
import importlib.util
import logging
import os
import sys
import tempfile
import time
import types
import unittest
import unittest.mock as mock
from pathlib import Path

from tests.test_smoke import ROOT, _stand_in_module, fake_platform_modules, reimport_under

WINDOWS_PLATFORM_DIR = ROOT / 'src' / 'whisper_key' / 'platform' / 'windows'


# Executes platform/windows/<name>.py as `<package>.<name>`, so its relative
# imports (`from . import keyboard`) resolve inside `package`.
def _load_windows_module(package: types.ModuleType, name: str):
    full_name = f'{package.__name__}.{name}'
    spec = importlib.util.spec_from_file_location(full_name, WINDOWS_PLATFORM_DIR / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    setattr(package, name, module)
    spec.loader.exec_module(module)
    return module


# A throwaway package standing in for whisper_key.platform.windows, registered
# in sys.modules for the rest of `test` only.
def _fake_windows_package(test, extra_modules: dict = None):
    package = types.ModuleType('wk_windows_under_test')
    package.__path__ = [str(WINDOWS_PLATFORM_DIR)]
    patcher = mock.patch.dict(sys.modules, {package.__name__: package, **(extra_modules or {})})
    patcher.start()
    test.addCleanup(patcher.stop)
    return package


def _require_windows(test):
    if sys.platform != 'win32':
        test.skipTest('Windows only')


# ── #51: Ctrl+Win must not open the Start menu ─────────────────────────────
class StartMenuSuppressionTests(unittest.TestCase):

    def _hotkeys_with_mocked_send_input(self):
        _require_windows(self)
        # global_hotkeys needs pywin32, which the lean env lacks; register()
        # only hands it the bindings, so a stand-in that records them will do.
        package = _fake_windows_package(self, {'global_hotkeys': _stand_in_module('global_hotkeys')})
        keyboard = _load_windows_module(package, 'keyboard')
        hotkeys = _load_windows_module(package, 'hotkeys')
        user32 = mock.MagicMock()
        patcher = mock.patch.object(keyboard, 'user32', user32)
        patcher.start()
        self.addCleanup(patcher.stop)
        return hotkeys, keyboard, user32

    # (virtual key, is key-up) for every key event handed to SendInput.
    @staticmethod
    def _sent_keys(user32, keyboard):
        events = []
        for call in user32.SendInput.call_args_list:
            count, array, _size = call.args
            for i in range(count):
                events.append((array[i].ki.wVk, bool(array[i].ki.dwFlags & keyboard.KEYEVENTF_KEYUP)))
        return events

    def _registered(self, hotkeys):
        bindings = hotkeys.register_hotkeys.call_args.args[0]
        return {binding[0]: binding for binding in bindings}

    def test_win_chord_taps_the_mask_key_before_its_callback(self):
        hotkeys, keyboard, user32 = self._hotkeys_with_mocked_send_input()
        order = []
        user32.SendInput.side_effect = lambda *a: order.append('mask')
        hotkeys.register([['ctrl+win', lambda: order.append('record'), None, False]])
        self._registered(hotkeys)['control + window'][1]()
        self.assertTrue(hotkeys.wait_for_pending_actions())
        self.assertEqual(self._sent_keys(user32, keyboard), [(0xE8, False), (0xE8, True)],
                         'one 0xE8 down + up per press')
        self.assertEqual(order, ['mask', 'record'], 'mask first: Win is guaranteed still held')

    def test_non_win_chord_sends_nothing(self):
        hotkeys, keyboard, user32 = self._hotkeys_with_mocked_send_input()
        pressed = []
        hotkeys.register([['ctrl+shift+f13', lambda: pressed.append(1), None, False]])
        self._registered(hotkeys)['control + shift + f13'][1]()
        self.assertTrue(hotkeys.wait_for_pending_actions())
        self.assertEqual(pressed, [1])
        user32.SendInput.assert_not_called()

    def test_every_win_spelling_and_chord_is_covered(self):
        # record, pause, command, transforms: any chord with the Win key, under
        # any of the names the config accepts for it.
        hotkeys, keyboard, user32 = self._hotkeys_with_mocked_send_input()
        hotkeys.register([['ctrl+alt+win', lambda: None, None, False],
                          ['shift+windows', lambda: None, None, False],
                          ['alt+super+t', lambda: None, None, False],
                          ['left_window+f9', lambda: None, None, False]])
        for binding in self._registered(hotkeys).values():
            binding[1]()
        self.assertEqual(self._sent_keys(user32, keyboard), [(0xE8, False), (0xE8, True)] * 4)

    def test_release_callbacks_are_left_alone(self):
        # Win is already up by release time: a tap there would do nothing useful
        # and would land as a stray key event in the focused app.
        hotkeys, keyboard, user32 = self._hotkeys_with_mocked_send_input()
        release = mock.Mock()
        hotkeys.register([['ctrl+win', lambda: None, release, False]])
        binding = self._registered(hotkeys)['control + window']
        binding[2]()
        self.assertTrue(hotkeys.wait_for_pending_actions())
        release.assert_called_once_with()
        user32.SendInput.assert_not_called()

    def test_a_failed_tap_still_fires_the_hotkey(self):
        # An exception escaping a callback kills global-hotkeys' checker thread.
        hotkeys, keyboard, user32 = self._hotkeys_with_mocked_send_input()
        user32.SendInput.side_effect = OSError('blocked')
        pressed = []
        hotkeys.register([['ctrl+win', lambda: pressed.append(1), None, False]])
        self._registered(hotkeys)['control + window'][1]()
        self.assertTrue(hotkeys.wait_for_pending_actions())
        self.assertEqual(pressed, [1])

    def test_mask_key_is_not_a_key_our_hotkeys_poll(self):
        # global-hotkeys only polls keys named in registered chords; 0xE8 must
        # never be one, or the tap could trigger (or stop) a hotkey.
        hotkeys, keyboard, user32 = self._hotkeys_with_mocked_send_input()
        self.assertNotIn(0xE8, keyboard.VK_MAP.values())
        self.assertNotIn('0xe8', hotkeys.KEY_MAP.values())

    def test_platform_keyboards_mirror_the_api(self):
        for os_name in ('windows', 'macos'):
            source = (ROOT / 'src' / 'whisper_key' / 'platform' / os_name / 'keyboard.py').read_text(encoding='utf-8')
            self.assertIn('def suppress_start_menu(', source, os_name)


# ── #70: the hotkeys must never go silently dead ────────────────────────────
class HotkeySupervisionTests(unittest.TestCase):
    """global-hotkeys runs callbacks on its only polling thread: one that raised
    killed it and one that blocked stopped all polling, with nothing logged."""

    def _hotkeys(self):
        _require_windows(self)
        package = _fake_windows_package(self, {'global_hotkeys': _stand_in_module('global_hotkeys')})
        _load_windows_module(package, 'keyboard')
        hotkeys = _load_windows_module(package, 'hotkeys')
        self.addCleanup(hotkeys.stop)
        return hotkeys

    def _press(self, hotkeys, name):
        bindings = hotkeys.register_hotkeys.call_args.args[0]
        return {binding[0]: binding for binding in bindings}[name]

    def test_a_failing_action_does_not_stop_the_next_one(self):
        hotkeys = self._hotkeys()
        fired = []

        def broken():
            raise RuntimeError('boom')
        hotkeys.register([['ctrl+shift+f13', broken, None, False],
                          ['ctrl+shift+f14', lambda: fired.append('next'), None, False]])
        with self.assertLogs(hotkeys.logger, level='ERROR'):
            self._press(hotkeys, 'control + shift + f13')[1]()
            self.assertTrue(hotkeys.wait_for_pending_actions())
        self._press(hotkeys, 'control + shift + f14')[1]()
        self.assertTrue(hotkeys.wait_for_pending_actions())
        self.assertEqual(fired, ['next'])

    def test_polling_never_waits_for_a_blocked_action(self):
        import threading
        hotkeys = self._hotkeys()
        unblock = threading.Event()
        order = []
        hotkeys.register([['ctrl+shift+f13', lambda: (unblock.wait(5), order.append('press')),
                           lambda: order.append('release'), False]])
        binding = self._press(hotkeys, 'control + shift + f13')
        polled_at = time.monotonic()
        binding[1]()
        binding[2]()   # the release is still seen while the press action is stuck
        self.assertLess(time.monotonic() - polled_at, 0.5)
        unblock.set()
        self.assertTrue(hotkeys.wait_for_pending_actions())
        self.assertEqual(order, ['press', 'release'], 'actions keep their order')

    def test_a_dead_polling_thread_is_restarted_and_logged(self):
        hotkeys = self._hotkeys()
        hotkeys.register([['ctrl+shift+f13', lambda: None, None, False]])
        hotkeys.start()
        # The stand-in library's loop returns at once, like a thread that died.
        hotkeys._checker_thread.join(timeout=1)
        with self.assertLogs(hotkeys.logger, level='ERROR') as logs:
            self.assertTrue(hotkeys._restart_checker_if_dead())
        self.assertIn('restarting', logs.output[0])

    def test_a_stopped_listener_is_left_stopped(self):
        hotkeys = self._hotkeys()
        hotkeys.register([['ctrl+shift+f13', lambda: None, None, False]])
        hotkeys.start()
        hotkeys.stop()
        self.assertFalse(hotkeys._restart_checker_if_dead(), 'pause/settings changes stop it on purpose')

    def test_a_hung_action_is_reported_once_with_its_stack(self):
        import threading
        hotkeys = self._hotkeys()
        running = ('control + window press', 0.0, threading.get_ident())
        with mock.patch.object(hotkeys, '_running_action', running), \
                mock.patch.object(hotkeys.time, 'monotonic', return_value=hotkeys._SLOW_ACTION_SECONDS + 1):
            with self.assertLogs(hotkeys.logger, level='WARNING') as logs:
                reported = hotkeys._report_slow_action(None)
            self.assertIn('control + window press', logs.output[0])
            self.assertIn('test_windows_platform', logs.output[0], 'the stack shows where it is stuck')
            self.assertIs(hotkeys._report_slow_action(reported), reported, 'reported once, not every pass')


# ── #53: console.start_hidden relaunches windowless ─────────────────────────
class WindowlessRelaunchTests(unittest.TestCase):

    # console.py reads the "already relaunched" marker at import, so each test
    # loads a fresh copy under the environment it wants.
    def _console(self, environ: dict = None):
        _require_windows(self)
        env_patch = mock.patch.dict(os.environ, environ or {})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        package = _fake_windows_package(self)
        console = _load_windows_module(package, 'console')
        kernel32 = mock.MagicMock()
        kernel32.GetConsoleWindow.return_value = 0x1234   # launched with a console
        kernel32_patch = mock.patch.object(console, 'kernel32', kernel32)
        kernel32_patch.start()
        self.addCleanup(kernel32_patch.stop)
        return console, kernel32

    # A fake interpreter folder; `with_pythonw` decides whether pythonw.exe exists.
    def _interpreter(self, console, with_pythonw: bool) -> Path:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        folder = Path(temp_dir.name)
        (folder / 'python.exe').write_text('stub', encoding='utf-8')
        if with_pythonw:
            (folder / 'pythonw.exe').write_text('stub', encoding='utf-8')
        exe_patch = mock.patch.object(console.sys, 'executable', str(folder / 'python.exe'))
        exe_patch.start()
        self.addCleanup(exe_patch.stop)
        return folder

    def test_relaunches_under_the_sibling_pythonw_with_the_same_args(self):
        console, _ = self._console({'PYAPP': r'C:\apps\whisper-local.exe'})
        folder = self._interpreter(console, with_pythonw=True)
        with mock.patch.object(console.subprocess, 'Popen') as popen:
            self.assertTrue(console.relaunch_windowless(['--test']))
        command = popen.call_args.args[0]
        self.assertEqual(command, [str(folder / 'pythonw.exe'), '-m', 'whisper_key.main', '--test'])
        env = popen.call_args.kwargs['env']
        self.assertEqual(env['PYAPP'], r'C:\apps\whisper-local.exe', 'PYAPP must survive the relaunch')
        self.assertEqual(env['WHISPER_LOCAL_WINDOWLESS_CHILD'], '1', 'child must be marked')
        self.assertTrue(popen.call_args.kwargs['creationflags'] & 0x00000008, 'DETACHED_PROCESS')
        for stream in ('stdin', 'stdout', 'stderr'):
            self.assertNotIn(stream, popen.call_args.kwargs,
                             'no redirection: the child relies on sys.stdin being None')

    def test_missing_pythonw_keeps_the_console_and_warns(self):
        console, _ = self._console()
        self._interpreter(console, with_pythonw=False)
        with mock.patch.object(console.subprocess, 'Popen') as popen, \
                self.assertLogs(console.logger, logging.WARNING):
            self.assertFalse(console.relaunch_windowless([]))
        popen.assert_not_called()

    def test_failed_spawn_keeps_the_console(self):
        console, _ = self._console()
        self._interpreter(console, with_pythonw=True)
        with mock.patch.object(console.subprocess, 'Popen', side_effect=OSError('denied')), \
                self.assertLogs(console.logger, logging.WARNING):
            self.assertFalse(console.relaunch_windowless([]))

    def test_no_console_means_nothing_to_hide(self):
        # A pythonw launch (autostart, the hideable build) is already windowless.
        console, kernel32 = self._console()
        kernel32.GetConsoleWindow.return_value = 0
        self._interpreter(console, with_pythonw=True)
        with mock.patch.object(console.subprocess, 'Popen') as popen:
            self.assertFalse(console.relaunch_windowless([]))
        popen.assert_not_called()

    def test_the_child_never_relaunches_or_allocates_a_console(self):
        console, kernel32 = self._console({'WHISPER_LOCAL_WINDOWLESS_CHILD': '1',
                                           'PYAPP': r'C:\apps\whisper-local.exe'})
        self.assertNotIn('WHISPER_LOCAL_WINDOWLESS_CHILD', os.environ,
                         'consumed at import, so a tray Restart starts a normal launch')
        self._interpreter(console, with_pythonw=True)
        with mock.patch.object(console.subprocess, 'Popen') as popen:
            self.assertFalse(console.relaunch_windowless([]), 'loop guard')
        popen.assert_not_called()
        console.setup()
        kernel32.AllocConsole.assert_not_called()
        self.assertFalse(console.owns_console(), 'so the tray hides "Show Console"')

    def test_macos_mirror_declines(self):
        source = (ROOT / 'src' / 'whisper_key' / 'platform' / 'macos' / 'console.py').read_text(encoding='utf-8')
        self.assertIn('def relaunch_windowless(cli_args: list) -> bool:', source)


class StartHiddenMainFlowTests(unittest.TestCase):

    # whisper_key.main re-imported against a fake platform, with start_hidden on.
    def _main(self, start_hidden=True, relaunched=True):
        fakes = fake_platform_modules()
        reimport_under(self, fakes)
        import whisper_key.main as main_module
        config = mock.Mock()
        config.get_console_config.return_value = {'start_hidden': start_hidden}
        patches = [
            mock.patch.object(main_module, 'ConfigManager', return_value=config),
            mock.patch.object(main_module, 'guard_against_multiple_instances',
                              side_effect=AssertionError('lock taken before the relaunch')),
            mock.patch.dict(os.environ, {}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        fake_console = fakes['whisper_key.platform.console']
        main_module.console = fake_console
        fake_console.relaunch_windowless.return_value = relaunched
        return main_module, fake_console

    def _run(self, main_module, argv):
        with mock.patch.object(sys, 'argv', ['whisper-local'] + argv), \
                mock.patch.object(sys, 'stdout', mock.MagicMock()):
            with self.assertRaises(SystemExit) as exit_info:
                main_module.main()
        return exit_info.exception.code

    def test_main_app_hands_over_before_the_instance_lock(self):
        main_module, console = self._main()
        self.assertEqual(self._run(main_module, ['--test']), 0)
        console.relaunch_windowless.assert_called_once_with(['--test'])
        console.setup.assert_not_called()

    def test_one_off_commands_never_relaunch(self):
        main_module, console = self._main()
        self.assertEqual(self._run(main_module, ['--version']), 0)
        console.relaunch_windowless.assert_not_called()

    def test_start_hidden_off_skips_the_relaunch(self):
        main_module, console = self._main(start_hidden=False)
        self.assertFalse(main_module._relaunched_windowless([]))
        console.relaunch_windowless.assert_not_called()


# On POSIX `no_proxy` is a separate variable a developer's shell may have set;
# drop it so only the value under test is in play. (Windows: same variable.)
def _drop_lowercase_no_proxy():
    if sys.platform != 'win32':
        os.environ.pop('no_proxy', None)


# ── #46: wildcard NO_PROXY entries ──────────────────────────────────────────
class NoProxyNormalizationTests(unittest.TestCase):

    def setUp(self):
        from whisper_key.proxy_env import normalize_no_proxy
        self.normalize = normalize_no_proxy

    def test_leading_wildcard_becomes_a_leading_dot(self):
        self.assertEqual(self.normalize('*.example.invalid'), '.example.invalid')

    def test_other_entries_are_untouched(self):
        value = 'localhost,127.0.0.1,.corp.invalid,example.invalid,192.168.0.0/16,::1'
        self.assertEqual(self.normalize(value), value)

    def test_mixed_list_rewrites_only_the_wildcards(self):
        self.assertEqual(self.normalize('localhost,*.a.invalid, *.b.invalid ,c.invalid'),
                         'localhost,.a.invalid,.b.invalid,c.invalid')

    def test_bare_star_is_kept(self):
        # httpx treats a bare '*' as "bypass the proxy for every host" before it
        # parses any host pattern, so it is valid as written.
        self.assertEqual(self.normalize('*'), '*')
        self.assertEqual(self.normalize('*,*.a.invalid'), '*,.a.invalid')

    def test_degenerate_and_unsupported_shapes_are_left_alone(self):
        for value in ('', '*.', '10.*', '*example.invalid', 'http://*.a.invalid'):
            self.assertEqual(self.normalize(value), value)

    def test_apply_rewrites_the_environment_and_reports_it(self):
        from whisper_key import proxy_env
        with mock.patch.dict(os.environ, {'NO_PROXY': '*.example.invalid,localhost'}, clear=False):
            _drop_lowercase_no_proxy()
            with self.assertLogs(proxy_env.logger, logging.INFO):
                notes = proxy_env.apply()
            self.assertEqual(os.environ['NO_PROXY'], '.example.invalid,localhost')
            self.assertTrue(notes)
            self.assertEqual(proxy_env.apply(), [], 'idempotent: nothing left to rewrite')

    def test_apply_handles_the_lowercase_spelling(self):
        if sys.platform == 'win32':
            self.skipTest('os.environ is case-insensitive on Windows')
        from whisper_key import proxy_env
        with mock.patch.dict(os.environ, {'no_proxy': '*.example.invalid'}):
            os.environ.pop('NO_PROXY', None)
            proxy_env.apply()
            self.assertEqual(os.environ['no_proxy'], '.example.invalid')

    def test_rewritten_value_bypasses_the_proxy_in_httpx(self):
        # End to end against the installed client, where there is one: the
        # rewritten entry must actually route subdomains around the proxy.
        try:
            import httpx
        except ImportError:
            self.skipTest('httpx not installed')
        from whisper_key import proxy_env
        environ = {'HTTP_PROXY': 'http://127.0.0.1:9', 'HTTPS_PROXY': 'http://127.0.0.1:9',
                   'NO_PROXY': '*.example.invalid'}
        with mock.patch.dict(os.environ, environ):
            _drop_lowercase_no_proxy()
            proxy_env.apply()
            client = httpx.Client()
            try:
                direct = client._transport_for_url(httpx.URL('https://a.example.invalid'))
                proxied = client._transport_for_url(httpx.URL('https://huggingface.co'))
            finally:
                client.close()
        self.assertIs(direct, client._transport, 'subdomain should bypass the proxy')
        self.assertIsNot(proxied, client._transport, 'other hosts still use the proxy')

    def test_main_normalizes_before_parsing_any_command(self):
        source = (ROOT / 'src' / 'whisper_key' / 'main.py').read_text(encoding='utf-8')
        body = source[source.index('def main():'):]
        self.assertLess(body.index('proxy_env.apply()'), body.index('parser.parse_args()'))


if __name__ == '__main__':
    unittest.main()
