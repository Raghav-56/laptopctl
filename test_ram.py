import importlib.machinery
import importlib.util
import contextlib
import io
import os
import pathlib
import shutil
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch


loader = importlib.machinery.SourceFileLoader('ram', str(Path(__file__).with_name('laptopctl-ram')))
spec = importlib.util.spec_from_loader(loader.name, loader)
ram = importlib.util.module_from_spec(spec)
loader.exec_module(ram)
G = 1024 ** 3
FIXTURES = Path(__file__).with_name('fixtures')
APPLY = ram.apply


class RamCommands(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.values = {'MemoryHigh': str(6 * G), 'MemoryMax': str(8 * G),
                       'MemorySwapMax': str(2 * G), 'MemoryCurrent': str(G)}
        self.applied = []
        self.calls = []
        self.fail_timer = False
        self.patch('STATE_DIR', Path(self.temp.name))
        self.patch('account_named', lambda _: types.SimpleNamespace(pw_uid=61111, pw_name='test-account'))
        self.patch('properties', lambda _: self.values.copy())
        self.patch('memory_info', lambda: {'MemTotal': 24 * G, 'SwapTotal': 8 * G})
        self.patch('runtime_override', lambda _: Path(self.temp.name) / 'runtime.conf')
        self.patch('PERSISTENT_CONTROL', Path(self.temp.name) / 'system.control')
        self.patch('apply', self.apply)
        self.patch('command', self.command)

    def patch(self, name, value):
        context = patch.object(ram, name, value)
        context.start()
        self.addCleanup(context.stop)

    def apply(self, uid, values, runtime):
        self.values.update({key: str(value) for key, value in values.items()})
        self.applied.append((values.copy(), runtime))
        if not runtime:  # what systemctl set-property writes for a persistent change
            folder = ram.PERSISTENT_CONTROL / f'{ram.slice_name(uid)}.d'
            folder.mkdir(parents=True, exist_ok=True)
            for key, value in values.items():
                (folder / f'50-{key}.conf').write_text(
                    '# This is a drop-in unit file extension, created via "systemctl set-property"\n'
                    f'# or an equivalent operation. Do not edit.\n[Slice]\n{key}={value}\n')

    def command(self, *args):
        self.calls.append(args)
        if args[0] == 'systemd-run' and self.fail_timer:
            raise ram.RamError('timer unavailable')
        return 'not-found' if args[:2] == ('systemctl', 'show') else ''

    def change(self, *args):
        ram.change(ram.parser().parse_args(list(args)))

    def test_boost_restores_original_limits(self):
        self.change('boost', 'test-account', '12G', '--high', '10G', '--for', '2h')
        self.assertEqual(self.values['MemoryMax'], str(12 * G))
        state = ram.read_state(61111)
        self.assertEqual(state['baseline']['MemoryMax'], str(8 * G))
        self.assertTrue(ram.runtime_override(61111).exists())
        self.assertTrue(ram.restore(61111, state['token']))
        self.assertEqual(self.values['MemoryMax'], str(8 * G))
        self.assertIsNone(ram.read_state(61111))
        self.assertFalse(ram.runtime_override(61111).exists())

    def test_renewal_retains_original_baseline_and_ignores_stale_timer(self):
        self.change('boost', 'test-account', '12G')
        old = ram.read_state(61111)
        self.change('boost', 'test-account', '14G')
        new = ram.read_state(61111)
        self.assertNotEqual(old['token'], new['token'])
        self.assertFalse(ram.restore(61111, old['token']))
        self.assertEqual(self.values['MemoryMax'], str(14 * G))
        ram.restore(61111, new['token'])
        self.assertEqual(self.values['MemoryMax'], str(8 * G))

    def test_owner_boost_restores_owner_baseline(self):
        self.values.update(MemoryHigh=str(20 * G), MemoryMax=str(22 * G), MemorySwapMax=str(7 * G))
        self.change('boost', 'test-account', '23G')
        ram.restore(61111)
        self.assertEqual(self.values['MemoryHigh'], str(20 * G))
        self.assertEqual(self.values['MemoryMax'], str(22 * G))
        self.assertEqual(self.values['MemorySwapMax'], str(7 * G))

    def test_permanent_change_ends_boost(self):
        self.change('boost', 'test-account', '12G')
        self.change('set', 'test-account', '10G', '--high', '8G', '--swap', '3G')
        self.assertIsNone(ram.read_state(61111))
        self.assertEqual(self.values['MemoryMax'], str(10 * G))
        self.assertFalse(self.applied[-1][1])

    def test_failed_renewal_keeps_old_boost_and_its_timer(self):
        """S38: if the renewal timer cannot be registered, the old boost keeps its state and timer."""
        self.change('boost', 'test-account', '12G')
        old = ram.read_state(61111)
        self.calls.clear()
        self.fail_timer = True
        with self.assertRaisesRegex(ram.RamError, 'timer unavailable'):
            self.change('boost', 'test-account', '14G')
        self.assertEqual(ram.read_state(61111), old)
        # Nothing may touch the old timer, not even a lookup before stopping it.
        self.assertFalse([c for c in self.calls if any(old['timer'] in arg for arg in c)], self.calls)
        self.assertEqual(self.values['MemoryMax'], str(12 * G))
        self.fail_timer = False
        self.assertTrue(ram.restore(61111, old['token']))
        self.assertEqual(self.values['MemoryMax'], str(8 * G))

    def test_failed_boost_cleanup_keeps_new_timer(self):
        """S39: if applying a boost and then its cleanup fail, the new timer is not stopped."""
        self.change('boost', 'test-account', '12G')
        self.calls.clear()
        def command(*args):
            self.calls.append(args)
            if args[:2] == ('systemctl', 'daemon-reload'):
                raise ram.RamError('systemctl did not finish within 120 seconds')
            return 'loaded' if args[:2] == ('systemctl', 'show') else ''
        with patch.object(ram, 'command', command):
            with self.assertRaisesRegex(ram.RamError, 'did not finish'):
                self.change('boost', 'test-account', '14G')
        new = ram.read_state(61111)
        stopped = [c[2] for c in self.calls if c[:2] == ('systemctl', 'stop')]
        self.assertNotIn(new['timer'] + '.timer', stopped)
        self.assertTrue(ram.restore(61111, new['token']))
        self.assertEqual(self.values['MemoryMax'], str(8 * G))

    def logged(self, fail=None):
        """Patch command and apply to log in one sequence; fail raises at the step it names."""
        def command(*args):
            self.calls.append(args)
            if args[:2] == fail:
                raise ram.RamError('systemctl did not finish within 120 seconds')
            return 'loaded' if args[:2] == ('systemctl', 'show') else ''
        def apply(uid, values, runtime):
            self.calls.append(('apply', values['MemoryMax'], runtime))
            if fail == ('apply', runtime):
                raise ram.RamError('systemctl did not finish within 120 seconds')
            self.apply(uid, values, runtime)
        return None, command, apply

    def test_failed_manual_restore_keeps_the_timer(self):
        """S40: if restore or set fails at any step, the boost keeps its state and its timer."""
        for action in ('restore', 'set'):
            for fail in (('systemctl', 'daemon-reload'), ('apply', True), ('apply', False)):
                if fail == {'restore': ('apply', False), 'set': ('apply', True)}[action]:
                    continue  # restore makes only runtime changes, set only persistent ones
                with self.subTest(action=action, fail=fail):
                    shutil.rmtree(ram.PERSISTENT_CONTROL, ignore_errors=True)  # nothing saved by earlier subtests
                    self.change('boost', 'test-account', '12G')
                    state = ram.read_state(61111)
                    self.calls.clear()
                    _, command, apply = self.logged(fail)
                    with patch.object(ram, 'command', command), patch.object(ram, 'apply', apply):
                        with self.assertRaisesRegex(ram.RamError, 'did not finish'):
                            if action == 'restore':
                                ram.restore(61111)
                            else:
                                self.change('set', 'test-account', '10G')
                    self.assertFalse([c for c in self.calls if c[:2] == ('systemctl', 'stop')], self.calls)
                    left = ram.read_state(61111)
                    self.assertEqual({k: v for k, v in left.items() if k != 'baseline'},
                                     {k: v for k, v in state.items() if k != 'baseline'})
                    saved = action == 'set' and fail != ('apply', False)
                    # Once set has saved its caps, the timer restores those instead of the old baseline.
                    self.assertEqual(left['baseline']['MemoryMax'], str(10 * G if saved else 8 * G))
                    self.assertTrue(ram.restore(61111, state['token']))
                    self.assertEqual(self.values['MemoryMax'], str(10 * G if saved else 8 * G))
                    if saved:
                        self.values.update(MemoryHigh=str(6 * G), MemoryMax=str(8 * G))

    def test_manual_restore_stops_the_timer_after_restoring(self):
        """S40b: restore and set stop the boost's timer only after the new caps are applied."""
        for action in ('restore', 'set'):
            with self.subTest(action=action):
                self.change('boost', 'test-account', '12G')
                state = ram.read_state(61111)
                self.calls.clear()
                _, command, apply = self.logged()
                with patch.object(ram, 'command', command), patch.object(ram, 'apply', apply):
                    if action == 'restore':
                        self.assertTrue(ram.restore(61111))
                    else:
                        self.change('set', 'test-account', '10G')
                stops = [i for i, c in enumerate(self.calls) if c[:2] == ('systemctl', 'stop')]
                self.assertEqual([self.calls[i][2] for i in stops], [state['timer'] + '.timer', state['timer'] + '.service'])
                last_apply = max(i for i, c in enumerate(self.calls) if c[0] == 'apply')
                self.assertGreater(stops[0], last_apply, self.calls)
                self.assertIsNone(ram.read_state(61111))

    def test_set_during_a_boost_never_drops_to_the_baseline(self):
        """S41: set while boosted goes straight from the boost to the new caps."""
        self.change('boost', 'test-account', '12G')
        self.values['MemoryCurrent'] = str(10 * G)
        self.applied.clear()
        self.change('set', 'test-account', '14G')
        saved = {'MemoryHigh': 14 * G * 9 // 10, 'MemoryMax': 14 * G, 'MemorySwapMax': 2 * G}
        self.assertEqual(self.applied, [(saved, False), (saved, False)])
        self.assertEqual(self.values['MemoryMax'], str(14 * G))
        self.assertIsNone(ram.read_state(61111))
        self.assertFalse(ram.runtime_override(61111).exists())

    def test_set_during_a_boost_applies_its_caps_again_after_the_reload(self):
        """S41b: the reload can bring back a site drop-in, so the saved caps are applied again after it."""
        self.change('boost', 'test-account', '12G')
        self.calls.clear()
        _, command, apply = self.logged()
        with patch.object(ram, 'command', command), patch.object(ram, 'apply', apply):
            self.change('set', 'test-account', '10G')
        reload = self.calls.index(('systemctl', 'daemon-reload'))
        self.assertEqual(self.calls[reload + 1], ('apply', 10 * G, False), self.calls)

    def test_interrupted_set_during_a_boost_puts_the_old_baseline_back(self):
        """S43b: Ctrl-C while the caps are being saved leaves the boost's original baseline for its timer."""
        self.change('boost', 'test-account', '12G')
        state = ram.read_state(61111)
        with patch.object(ram, 'apply', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.change('set', 'test-account', '14G')
        self.assertEqual(ram.read_state(61111), state)

    def test_set_interrupted_after_systemd_saved_keeps_the_new_baseline(self):
        """S43c: if the caps were saved before Ctrl-C or a timeout reached us, the timer restores the saved caps."""
        for error in (KeyboardInterrupt(), ram.RamError('systemctl did not finish within 120 seconds')):
            with self.subTest(error=error):
                self.change('boost', 'test-account', '12G')
                state = ram.read_state(61111)
                def saved_then_failed(uid, values, runtime):
                    self.apply(uid, values, runtime)
                    raise error
                with patch.object(ram, 'apply', saved_then_failed):
                    with self.assertRaises(type(error)):
                        self.change('set', 'test-account', '14G')
                left = ram.read_state(61111)
                self.assertEqual(left['token'], state['token'])
                self.assertEqual(left['baseline']['MemoryMax'], str(14 * G))
                ram.restore(61111, state['token'])
                self.values.update(MemoryHigh=str(6 * G), MemoryMax=str(8 * G))

    def test_interrupted_set_to_the_boosts_own_caps_keeps_the_old_baseline(self):
        """S43d: set to the boost's caps, interrupted before saving: the live caps already match, the saved ones do not."""
        self.change('boost', 'test-account', '12G')
        state = ram.read_state(61111)
        with patch.object(ram, 'apply', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.change('set', 'test-account', '12G')
        self.assertEqual(ram.read_state(61111), state)

    def test_set_during_a_boost_changes_nothing_if_the_state_cannot_be_written(self):
        """S43: if the new baseline cannot be recorded (ENOSPC), set fails before saving any caps."""
        self.change('boost', 'test-account', '12G')
        state = ram.read_state(61111)
        self.applied.clear()
        with patch.object(ram, 'write_state', side_effect=OSError(28, 'No space left on device')):
            with self.assertRaises(OSError):
                self.change('set', 'test-account', '10G')
        self.assertEqual(self.applied, [])
        self.assertEqual(ram.read_state(61111), state)
        self.assertEqual(self.values['MemoryMax'], str(12 * G))

    def test_timer_failure_leaves_baseline_and_no_state(self):
        self.fail_timer = True
        with self.assertRaisesRegex(ram.RamError, 'timer unavailable'):
            self.change('boost', 'test-account', '12G')
        self.assertEqual(self.values['MemoryMax'], str(8 * G))
        self.assertIsNone(ram.read_state(61111))

    def test_validation_failures_do_not_change_caps(self):
        for args in [('25G',), ('8G', '--high', '9G'), ('8G', '--swap', '9G'), ('0',)]:
            with self.subTest(args=args), self.assertRaises(ram.RamError):
                self.change('set', 'test-account', *args)
        self.assertEqual(self.applied, [])

    def test_lowering_below_usage_requires_force(self):
        self.values['MemoryCurrent'] = str(9 * G)
        with self.assertRaisesRegex(ram.RamError, 'current usage exceeds'):
            self.change('set', 'test-account', '8G')
        self.change('set', 'test-account', '8G', '--force')
        self.assertEqual(self.values['MemoryMax'], str(8 * G))

    def test_restore_without_boost_does_nothing(self):
        self.assertFalse(ram.restore(61111))
        self.assertEqual(self.applied, [])

    def test_status_includes_login_users_and_excludes_service_accounts(self):
        self.assertTrue(ram.is_login_account(types.SimpleNamespace(pw_uid=1004, pw_shell='/bin/bash')))
        self.assertFalse(ram.is_login_account(types.SimpleNamespace(pw_uid=65532, pw_shell='/usr/sbin/nologin')))
        self.assertFalse(ram.is_login_account(types.SimpleNamespace(pw_uid=0, pw_shell='/bin/bash')))

    def test_sizes_and_durations(self):
        self.assertEqual(ram.size('512MiB'), 512 * 1024 ** 2)
        self.assertEqual(ram.size('8G'), 8 * G)
        self.assertEqual(ram.duration('2h'), 7200)
        self.assertEqual(ram.duration('30m'), 1800)
        for value in ['infinity', '-1G', '8G;id']:
            with self.assertRaises(Exception):
                ram.size(value)
        for value in ['0s', '-2h', '2h;id']:
            with self.assertRaises(Exception):
                ram.duration(value)


class RamParsing(unittest.TestCase):
    def fixture(self, name):
        return (FIXTURES / name).read_text()

    def properties(self, text):
        with patch.object(ram, 'command', return_value=text):
            return ram.properties(1000)

    def test_properties_parses_digits_infinity_and_not_set(self):
        """S15a: valid systemctl show output parses into a dict."""
        values = self.properties(self.fixture('systemctl-show.txt'))
        self.assertEqual(values, {'MemoryCurrent': '1073741824', 'MemorySwapCurrent': '[not set]',
                                  'MemoryHigh': '6442450944', 'MemoryMax': 'infinity',
                                  'MemorySwapMax': 'infinity'})

    def test_properties_missing_limit(self):
        """S15b: missing MemoryMax is a RamError."""
        text = 'MemoryHigh=1\nMemorySwapMax=2\n'
        with self.assertRaisesRegex(ram.RamError, 'cannot read memory controls'):
            self.properties(text)

    def test_properties_garbage_value(self):
        """S15c: a non-numeric limit value is a RamError."""
        text = 'MemoryHigh=1\nMemoryMax=lots\nMemorySwapMax=2\n'
        with self.assertRaisesRegex(ram.RamError, 'unexpected MemoryMax'):
            self.properties(text)

    def test_properties_ignores_lines_without_equals(self):
        """S15d: lines without '=' are ignored."""
        text = 'noise line\nMemoryHigh=1\n\nMemoryMax=2\nMemorySwapMax=3\nmore noise\n'
        self.assertEqual(self.properties(text), {'MemoryHigh': '1', 'MemoryMax': '2', 'MemorySwapMax': '3'})

    def test_command_timeout(self):
        """S16a: subprocess timeout becomes a RamError saying it did not finish."""
        with patch.object(ram.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['systemd-run'], 120)):
            with self.assertRaisesRegex(ram.RamError, 'systemd-run did not finish within 120 seconds'):
                ram.command('systemd-run', 'x')

    def test_boost_timer_timeout_restores_baseline(self):
        """S16b: a systemd-run timeout during boost restores the baseline and leaves no state."""
        harness = RamCommands('test_timer_failure_leaves_baseline_and_no_state')
        harness.setUp()
        try:
            def command(*args):
                harness.calls.append(args)
                if args[0] == 'systemd-run':
                    raise ram.RamError('systemd-run did not finish within 120 seconds')
                return 'not-found' if args[:2] == ('systemctl', 'show') else ''
            with patch.object(ram, 'command', command):
                with self.assertRaisesRegex(ram.RamError, 'did not finish'):
                    harness.change('boost', 'test-account', '12G')
            self.assertEqual(harness.values['MemoryMax'], str(8 * G))
            self.assertIsNone(ram.read_state(61111))
            self.assertFalse(ram.runtime_override(61111).exists())
        finally:
            harness.doCleanups()

    def meminfo(self, text):
        real = pathlib.Path.read_text

        def read_text(path, *args, **kwargs):
            if str(path) == '/proc/meminfo':
                return text
            return real(path, *args, **kwargs)
        return patch.object(pathlib.Path, 'read_text', read_text)

    def test_memory_info_parses_units_and_ignores_junk(self):
        """S17a: kB values scale to bytes, unitless stays raw, blank and colonless lines are ignored."""
        with self.meminfo(self.fixture('meminfo.txt')):
            info = ram.memory_info()
        self.assertEqual(info['MemTotal'], 16384000 * 1024)
        self.assertEqual(info['MemAvailable'], 8192000 * 1024)
        self.assertEqual(info['SwapFree'], 3072000 * 1024)
        self.assertEqual(info['HugePages_Total'], 0)
        self.assertNotIn('this line has no colon', info)
        self.assertEqual(set(info), {'MemTotal', 'MemFree', 'MemAvailable', 'SwapTotal', 'SwapFree', 'HugePages_Total'})

    def test_memory_info_missing_field(self):
        """S17b: a meminfo without MemAvailable is a RamError naming it."""
        text = ''.join(line for line in self.fixture('meminfo.txt').splitlines(True) if 'MemAvailable' not in line)
        with self.meminfo(text), self.assertRaisesRegex(ram.RamError, 'MemAvailable'):
            ram.memory_info()

    def run_command(self, returncode, stderr):
        result = subprocess.CompletedProcess(['systemctl'], returncode, '', stderr)
        with patch.object(ram.subprocess, 'run', return_value=result):
            return ram.command('systemctl', 'show')

    def test_command_nonzero_without_stderr(self):
        """S19a: nonzero exit with empty stderr reports the status."""
        with self.assertRaisesRegex(ram.RamError, 'systemctl exited with status 3'):
            self.run_command(3, '  \n')

    def test_command_nonzero_with_stderr(self):
        """S19b: nonzero exit with stderr reports the stripped stderr."""
        with self.assertRaises(ram.RamError) as caught:
            self.run_command(1, '  Access denied\n')
        self.assertEqual(str(caught.exception), 'Access denied')

    def main(self, argv, euid=1000):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(ram.os, 'geteuid', return_value=euid), \
             patch.object(ram, 'account_named', lambda _: types.SimpleNamespace(pw_uid=61111, pw_name='x')), \
             patch.object(ram.os, 'execvp', side_effect=AssertionError('execvp must not run')), \
             redirect_stdout(out), redirect_stderr(err):
            code = ram.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_main_change_requires_installed_helper(self):
        """S18a: a non-root change from an uninstalled copy asks to install the helper."""
        code, _, err = self.main(['set', 'x', '8G'])
        self.assertEqual(code, 1)
        self.assertIn('install the RAM helper', err)

    def test_main_rejects_bad_expire_requests(self):
        """S18b: _expire with bad arguments (non-root or malformed) is invalid."""
        for argv, euid in ((['_expire', 'x', 'y'], 1000), (['_expire', 'x', 'y'], 0),
                           (['_expire', '5', 'abc'], 0), (['_expire'], 0)):
            with self.subTest(argv=argv, euid=euid):
                code, _, err = self.main(argv, euid)
                self.assertEqual(code, 1)
                self.assertIn('invalid expiration request', err)

    def test_main_status_reports_error_without_traceback(self):
        """S18c: status with unreadable memory info prints Error: and returns 1."""
        err = io.StringIO()
        with patch.object(ram, 'memory_info', side_effect=ram.RamError('cannot read MemAvailable from /proc/meminfo')), \
             redirect_stderr(err):
            code = ram.main(['status'])
        self.assertEqual(code, 1)
        self.assertTrue(err.getvalue().startswith('Error: cannot read MemAvailable'))
        self.assertNotIn('Traceback', err.getvalue())

    def test_expire_failure_schedules_retry(self):
        """S29: a failed expiration keeps its state and schedules another attempt."""
        harness = RamCommands('test_boost_restores_original_limits')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        harness.change('boost', 'test-account', '12G')
        state = ram.read_state(61111)
        token = state['token']
        calls = []
        def command(*args):
            calls.append(args)
            if args[:2] == ('systemctl', 'set-property') or args[:2] == ('systemctl', 'daemon-reload'):
                raise ram.RamError('systemctl did not finish within 120 seconds')
            return ''
        err = io.StringIO()
        with patch.object(ram.os, 'geteuid', return_value=0), \
             patch.object(ram, 'locked', contextlib.nullcontext), \
             patch.object(ram, 'apply', APPLY), \
             patch.object(ram, 'command', command), \
             redirect_stderr(err):
            code = ram.main(['_expire', '61111', token])
        self.assertEqual(code, 1)
        self.assertEqual(ram.read_state(61111), state)
        retries = [c for c in calls if c[0] == 'systemd-run']
        self.assertEqual(len(retries), 1, calls)
        retry = retries[0]
        self.assertEqual(retry[0], 'systemd-run')
        self.assertIn('--on-active=60s', retry)
        self.assertEqual(retry[-3:], ('_expire', '61111', token))
        self.assertTrue(any(arg.startswith(f'--unit=laptopctl-ram-61111-{token[:8]}-retry-') for arg in retry))

    def test_expire_failure_without_retry_says_so(self):
        """S35: when the retry cannot be scheduled either, the error says the caps stay and how to restore."""
        err = io.StringIO()
        def command(*args):
            raise ram.RamError('systemd-run did not finish within 120 seconds')
        with patch.object(ram.os, 'geteuid', return_value=0), \
             patch.object(ram, 'locked', contextlib.nullcontext), \
             patch.object(ram, 'restore', side_effect=ram.RamError('systemctl did not finish within 120 seconds')), \
             patch.object(ram, 'command', command), \
             redirect_stderr(err):
            code = ram.main(['_expire', '61111', 'b' * 32])
        self.assertEqual(code, 1)
        self.assertIn('no retry could be scheduled', err.getvalue())
        self.assertIn('laptopctl ram restore', err.getvalue())
        self.assertRegex(err.getvalue(), r'laptopctl ram restore \S+" runs')


if __name__ == '__main__':
    unittest.main()
