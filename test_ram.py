import importlib.machinery
import importlib.util
import contextlib
import io
import os
import pathlib
import re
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
        self.saves = True
        root = Path(self.temp.name)
        # Stand-ins for systemd's unit paths, searched in this order.
        self.units = {name: root / name for name in ('etc-control', 'run-control', 'etc-system', 'usr-lib')}
        self.patch('STATE_DIR', root)
        self.patch('SAVED_DIR', self.units['etc-control'])
        self.patch('RUNTIME_DIR', self.units['run-control'])
        self.patch('unit_paths', lambda: list(self.units.values()))
        self.patch('account_named', lambda _: types.SimpleNamespace(pw_uid=61111, pw_name='test-account'))
        self.patch('properties', lambda _: self.values.copy())
        self.patch('memory_info', lambda: {'MemTotal': 24 * G, 'SwapTotal': 8 * G})
        self.patch('apply', self.apply)
        self.patch('command', self.command)

    def patch(self, name, value):
        context = patch.object(ram, name, value)
        context.start()
        self.addCleanup(context.stop)

    def apply(self, uid, values, runtime):
        self.values.update({key: str(value) for key, value in values.items()})
        self.applied.append((values.copy(), runtime))
        if not runtime and self.saves:
            # Like systemd: one 50-<property>.conf per cap in the persistent control directory.
            for key in ram.LIMITS:
                path = ram.saved_file(uid, key)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f'# created via "systemctl set-property"\n[Slice]\n{key}={values[key]}\n')

    def dropin(self, name, text, unit_path='etc-system', directory='user-.slice.d'):
        path = self.units[unit_path] / directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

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

    def test_set_during_a_boost_is_refused(self):
        """S41: set while boosted changes nothing and says how to end the boost; after restore it saves."""
        self.change('boost', 'test-account', '12G')
        state = ram.read_state(61111)
        self.applied.clear()
        self.calls.clear()
        self.values['MemoryCurrent'] = str(9 * G)  # over the new cap: the boost is still the first thing named
        with self.assertRaisesRegex(ram.RamError, 'temporary increase until .*laptopctl ram restore test-account'):
            self.change('set', 'test-account', '8G')
        self.values['MemoryCurrent'] = str(G)
        with self.assertRaisesRegex(ram.RamError, 'temporary increase until .*laptopctl ram restore test-account'):
            self.change('set', 'test-account', '10G', '--high', '8G', '--swap', '3G')
        self.assertEqual((self.applied, self.calls), ([], []))
        self.assertEqual(ram.read_state(61111), state)
        self.assertEqual(self.values['MemoryMax'], str(12 * G))
        self.assertTrue(ram.restore(61111))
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

    def test_renewal_leaves_the_old_timer_to_expire_harmlessly(self):
        """S44: renewal does not wait on the old timer, and when it fires it leaves the new boost alone."""
        self.change('boost', 'test-account', '12G')
        old = ram.read_state(61111)
        self.calls.clear()
        self.change('boost', 'test-account', '14G')
        self.assertFalse([c for c in self.calls if any(old['timer'] in str(arg) for arg in c)], self.calls)
        new = ram.read_state(61111)
        self.assertFalse(ram.restore(61111, old['token']))
        self.assertEqual(ram.read_state(61111), new)
        self.assertEqual(self.values['MemoryMax'], str(14 * G))

    def test_failed_boost_cleanup_keeps_new_timer(self):
        """S39: if applying a first boost and then its cleanup fail, the new timer is not stopped."""
        def command(*args):
            self.calls.append(args)
            if args[:2] == ('systemctl', 'daemon-reload'):
                raise ram.RamError('systemctl did not finish within 120 seconds')
            return 'loaded' if args[:2] == ('systemctl', 'show') else ''
        with patch.object(ram, 'command', command):
            with self.assertRaisesRegex(ram.RamError, 'did not finish'):
                self.change('boost', 'test-account', '12G')
        new = ram.read_state(61111)
        self.assertIsNotNone(new)
        self.assertIn(f'--unit={new["timer"]}', [a for c in self.calls if c[0] == 'systemd-run' for a in c])
        self.assertFalse([c for c in self.calls if c[:2] == ('systemctl', 'stop')], self.calls)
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
        """S40: if restore fails at any step, the boost keeps its state and its timer."""
        for fail in (('systemctl', 'daemon-reload'), ('apply', True)):
            with self.subTest(fail=fail):
                self.change('boost', 'test-account', '12G')
                state = ram.read_state(61111)
                self.calls.clear()
                _, command, apply = self.logged(fail)
                with patch.object(ram, 'command', command), patch.object(ram, 'apply', apply):
                    with self.assertRaisesRegex(ram.RamError, 'did not finish'):
                        ram.restore(61111)
                self.assertFalse([c for c in self.calls if c[:2] == ('systemctl', 'stop')], self.calls)
                self.assertEqual(ram.read_state(61111), state)
                self.assertTrue(ram.restore(61111, state['token']))
                self.assertEqual(self.values['MemoryMax'], str(8 * G))

    def test_manual_restore_stops_the_timer_after_restoring(self):
        """S40b: restore stops the boost's timer only after the baseline is applied."""
        self.change('boost', 'test-account', '12G')
        state = ram.read_state(61111)
        self.calls.clear()
        _, command, apply = self.logged()
        with patch.object(ram, 'command', command), patch.object(ram, 'apply', apply):
            self.assertTrue(ram.restore(61111))
        stops = [i for i, c in enumerate(self.calls) if c[:2] == ('systemctl', 'stop')]
        self.assertEqual([self.calls[i][2] for i in stops], [state['timer'] + '.timer', state['timer'] + '.service'])
        last_apply = max(i for i, c in enumerate(self.calls) if c[0] == 'apply')
        self.assertGreater(stops[0], last_apply, self.calls)
        self.assertIsNone(ram.read_state(61111))

    def test_set_refuses_when_a_later_drop_in_would_win(self):
        """S48: a drop-in named after 50-MemoryMax.conf that sets a cap would replace the saved cap at
        the next reload or reboot, so set changes nothing. The files on disk count, whatever the
        slice last loaded; names with spaces and a UTF-8 BOM count too. Earlier or unrelated files are fine."""
        self.dropin('10-defaults.conf', '[Slice]\nMemoryMax=4G\nTasksMax=33%\n', 'usr-lib')
        self.dropin('60-tasks.conf', '[Slice]\nTasksMax=100\n# MemoryMax=1G\n[Unit]\nMemoryMax=1G\n')
        self.dropin('50-MemoryMax.conf', '[Slice]\nMemoryMax=4G\n', 'run-control', 'user-61111.slice.d')
        for name, text, directory in (
                ('60-site.conf', '[Unit]\nDescription=site\n\n[Slice]\n MemoryMax = 4G\n', 'user-.slice.d'),
                ('95-site limits.conf', '[Slice]\nMemoryHigh=3G\n', 'user-61111.slice.d'),
                ('70-bom.conf', '\ufeff[Slice]\nMemorySwapMax=0\n', 'slice.d')):
            with self.subTest(name=name):
                site = self.dropin(name, text, directory=directory)
                with self.assertRaisesRegex(ram.RamError, 'would override these caps after the next systemd reload or reboot: '
                                            f'{re.escape(str(site))} sets Memory'):
                    self.change('set', 'test-account', '10G')
                self.assertEqual(self.applied, [])
                self.assertFalse(ram.saved_file(61111, 'MemoryMax').exists())
                site.unlink()
        self.change('set', 'test-account', '10G')
        self.assertEqual(self.values['MemoryMax'], str(10 * G))

    def test_boost_refuses_drop_ins_that_would_override_it(self):
        """S48b: a boost's 90-laptopctl-ram.conf loses to drop-ins named after it, and to a file of
        the same name under an earlier unit path, such as /etc/systemd/system.control."""
        self.dropin('60-site.conf', '[Slice]\nMemoryMax=4G\n')
        for name, text, unit_path, directory, problem in (
                ('95-site.conf', '[Slice]\nMemorySwapMax=1G\nMemoryHigh=3G\n', 'etc-system', 'user-.slice.d',
                 'sets MemoryHigh, MemorySwapMax'),
                ('90-laptopctl-ram.conf', '[Slice]\n', 'etc-control', 'user-61111.slice.d', 'hides laptopctl')):
            with self.subTest(name=name):
                site = self.dropin(name, text, unit_path, directory)
                with self.assertRaisesRegex(ram.RamError, 'after the next systemd reload: '
                                            f'{re.escape(str(site))} {problem}'):
                    self.change('boost', 'test-account', '12G')
                self.assertEqual((self.applied, self.calls), ([], []))
                self.assertIsNone(ram.read_state(61111))
                site.unlink()
        self.change('boost', 'test-account', '12G')
        self.assertEqual(self.values['MemoryMax'], str(12 * G))
        # The boost's own file and saved 50-*.conf files do not block a renewal.
        self.dropin('50-MemoryMax.conf', '[Slice]\nMemoryMax=8589934592\n', 'etc-control', 'user-61111.slice.d')
        self.change('boost', 'test-account', '14G')
        self.assertEqual(self.values['MemoryMax'], str(14 * G))

    def test_drop_in_precedence_follows_systemd(self):
        """S48d: where one file name is in several directories, systemd reads the slice's own directory
        under every unit path first, then user-.slice.d, then slice.d, and under each the first unit
        path wins. The check follows the same file."""
        # A user-61111.slice.d file under a later unit path beats a slice.d file under an earlier one.
        self.dropin('60-x.conf', '[Slice]\nTasksMax=100\n', 'etc-control', 'slice.d')
        override = self.dropin('60-x.conf', '[Slice]\nMemoryMax=1G\n', 'etc-system', 'user-61111.slice.d')
        with self.assertRaisesRegex(ram.RamError, f'{re.escape(str(override))} sets MemoryMax'):
            self.change('set', 'test-account', '10G')
        # Under one directory name, the first unit path wins: its file hides the later one.
        self.dropin('60-x.conf', '[Slice]\nTasksMax=100\n', 'etc-control', 'user-61111.slice.d')
        self.change('set', 'test-account', '10G')
        self.assertEqual(self.values['MemoryMax'], str(10 * G))
        # Under each unit path, user-.slice.d comes before the slice's own directory under later paths:
        # /etc/systemd/system/user-.slice.d beats /usr/lib/systemd/system/user-61111.slice.d.
        late = self.dropin('70-y.conf', '[Slice]\nMemoryHigh=1G\n', 'etc-system', 'user-.slice.d')
        self.dropin('70-y.conf', '[Slice]\nTasksMax=100\n', 'usr-lib', 'user-61111.slice.d')
        with self.assertRaisesRegex(ram.RamError, f'{re.escape(str(late))} sets MemoryHigh'):
            self.change('set', 'test-account', '10G')
        late.unlink()
        # A directory named *.conf is not a drop-in.
        (self.units['etc-system'] / 'user-.slice.d' / '80-dir.conf').mkdir()
        # A slice.d file with the boost's name, even in /etc/systemd/system.control, does not hide it;
        # a user-.slice.d file there does.
        self.dropin('90-laptopctl-ram.conf', '[Slice]\n', 'etc-control', 'slice.d')
        self.change('boost', 'test-account', '12G')
        self.assertEqual(self.values['MemoryMax'], str(12 * G))
        ram.restore(61111, force=True)
        hide = self.dropin('90-laptopctl-ram.conf', '[Slice]\n', 'etc-control', 'user-.slice.d')
        with self.assertRaisesRegex(ram.RamError, f'{re.escape(str(hide))} hides laptopctl'):
            self.change('boost', 'test-account', '12G')

    def test_set_reports_caps_that_systemd_did_not_save(self):
        """S49: on a read-only /etc, set-property changes the live slice and exits 0 without saving;
        set must say the caps were not saved, including when an older saved file is left behind."""
        self.saves = False
        with self.assertRaisesRegex(ram.RamError, 'in effect but were not saved to .*50-MemoryHigh.conf.*read-only'):
            self.change('set', 'test-account', '10G')
        self.saves = True
        self.change('set', 'test-account', '9G')
        self.saves = False
        with self.assertRaisesRegex(ram.RamError, 'not saved to .*50-MemoryMax.conf') as caught:
            self.change('set', 'test-account', '10G')
        self.assertIn('until the next reboot', str(caught.exception))

    def test_failed_renewal_keeps_the_earlier_boost(self):
        """S50: a renewal that fails or is interrupted at any step keeps the earlier boost in force,
        with its state, so its own timer still ends it on time; the new timer is stopped."""
        apply, write_state = self.apply, ram.write_state
        def failing_apply(error):
            def run(uid, values, runtime):
                if values['MemoryMax'] == 14 * G:
                    raise error
                apply(uid, values, runtime)
            return patch.object(ram, 'apply', run)
        def no_space_for(token):
            def run(uid, state):
                if state['token'] == token:
                    raise OSError(28, 'No space left on device')
                write_state(uid, state)
            return patch.object(ram, 'write_state', run)
        timeout = ram.RamError('Failed to set unit properties: Connection timed out')
        for case in ('apply fails', 'apply fails, no space to put the old state back',
                     'no space for the new state', 'interrupted while applying'):
            with self.subTest(case=case):
                self.change('boost', 'test-account', '12G', '--high', '11G')
                old = ram.read_state(61111)
                self.calls.clear()
                failures = {
                    'apply fails': [failing_apply(timeout)],
                    'apply fails, no space to put the old state back': [failing_apply(timeout), no_space_for(old['token'])],
                    'no space for the new state': [patch.object(ram, 'write_state', side_effect=OSError(28, 'No space'))],
                    'interrupted while applying': [failing_apply(KeyboardInterrupt())],
                }[case]
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(ram, 'command', self.logged()[1]))
                    for failure in failures:
                        stack.enter_context(failure)
                    with self.assertRaises((ram.RamError, OSError, KeyboardInterrupt)):
                        self.change('boost', 'test-account', '14G')
                self.assertEqual(ram.read_state(61111), old)
                self.assertFalse([c for c in self.calls if any(old['timer'] in str(arg) for arg in c)], self.calls)
                if case != 'interrupted while applying':
                    # An interruption can leave the new caps half applied; the earlier state and
                    # timer above still bring the baseline back at the earlier deadline.
                    self.assertEqual((self.values['MemoryMax'], self.values['MemoryHigh']), (str(12 * G), str(11 * G)))
                    self.assertIn(f'MemoryMax={12 * G}', ram.runtime_override(61111).read_text())
                    new_timer = next(a[len('--unit='):] for c in self.calls if c[0] == 'systemd-run' for a in c
                                     if a.startswith('--unit='))
                    self.assertIn(('systemctl', 'stop', new_timer + '.timer'), self.calls)
                self.assertTrue(ram.restore(61111, old['token']))
                self.assertEqual(self.values['MemoryMax'], str(8 * G))

    def test_manual_restore_checks_usage(self):
        """S51: restore refuses, changing nothing, when usage is above the previous RAM cap, unless
        --force; the boost's own timer still restores at expiry."""
        self.change('boost', 'test-account', '12G')
        state = ram.read_state(61111)
        self.values['MemoryCurrent'] = str(10 * G)
        self.applied.clear()
        self.calls.clear()
        with self.assertRaisesRegex(ram.RamError, 'uses 10.0G, more than the previous RAM cap of 8.0G.*--force'):
            ram.restore(61111, force=False)
        self.assertEqual((self.applied, self.calls), ([], []))
        self.assertEqual(ram.read_state(61111), state)
        self.assertTrue(ram.runtime_override(61111).exists())
        out, err = io.StringIO(), io.StringIO()
        with patch.object(ram.os, 'geteuid', return_value=0), patch.object(ram, 'locked', contextlib.nullcontext), \
             patch.object(ram, 'show', lambda user: None), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(ram.main(['restore', 'test-account']), 1)
            self.assertIn('more than the previous RAM cap', err.getvalue())
            self.assertEqual(ram.main(['restore', 'test-account', '--force']), 0)
        self.assertIsNone(ram.read_state(61111))
        self.assertEqual(self.values['MemoryMax'], str(8 * G))
        self.change('boost', 'test-account', '12G')
        self.values['MemoryCurrent'] = str(10 * G)
        self.assertTrue(ram.restore(61111, ram.read_state(61111)['token']))
        self.values['MemoryCurrent'] = str(7 * G)
        self.change('boost', 'test-account', '12G')
        self.assertTrue(ram.restore(61111, force=False))

    def test_failed_state_write_leaves_no_temporary_file(self):
        """S52: a state write that fails part way removes its temporary file and keeps the old state."""
        self.change('boost', 'test-account', '12G')
        old = ram.read_state(61111)
        for step in ('dump', 'fsync'):
            with self.subTest(step=step):
                error = OSError(28, 'No space left on device')
                target = patch.object(ram.json, 'dump', side_effect=error) if step == 'dump' else \
                    patch.object(ram.os, 'fsync', side_effect=error)
                with target, self.assertRaisesRegex(OSError, 'No space left'):
                    ram.write_state(61111, {'token': 'new'})
                self.assertEqual(sorted(p.name for p in Path(self.temp.name).iterdir() if p.is_file()),
                                 ['61111.json'])
                self.assertEqual(ram.read_state(61111), old)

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

    def test_changes_refuse_when_systemctl_is_offline(self):
        """S53: offline, systemctl skips set-property and daemon-reload and exits 0, so set, boost and
        restore refuse before changing anything. systemd's boolean spellings and chroot rule apply."""
        changes = (['set', 'x', '8G'], ['boost', 'x', '12G'], ['restore', 'x'])
        for value, chroot, offline in (('1', False, True), ('Yes', False, True), ('on', False, True),
                                       ('', True, True), ('0', True, False), ('', False, False),
                                       ('ignore', True, False), ('in', False, True), ('in+ignore', False, True),
                                       ('not-in', True, False)):
            with self.subTest(value=value, chroot=chroot):
                ignore = {'SYSTEMD_IGNORE_CHROOT': '1' if 'ignore' in value else '',
                          'SYSTEMD_IN_CHROOT': {'in': '1', 'in+ignore': '1', 'not-in': '0'}.get(value, '')}
                value = '' if value in ('ignore', 'in', 'in+ignore', 'not-in') else value
                stat = os.stat
                def fake_stat(path, *args, **kwargs):
                    # PID 1's root is the host's /, unless this is a chroot.
                    result = stat('/' if path == '/proc/1/root' else path, *args, **kwargs)
                    if chroot and path == '/proc/1/root':
                        return os.stat_result((result.st_mode, result.st_ino + 1, *tuple(result)[2:]))
                    return result
                with patch.dict(os.environ, {'SYSTEMD_OFFLINE': value, **ignore}), patch.object(ram.os, 'stat', fake_stat):
                    self.assertEqual(ram.systemctl_offline(), offline)
                    if offline:
                        for argv in changes:
                            with patch.object(ram, 'locked', side_effect=AssertionError('must not change anything')):
                                code, _, err = self.main(argv, euid=0)
                            self.assertEqual(code, 1, argv)
                            self.assertIn('running offline', err)
                            self.assertIn('Nothing was changed', err)

    def test_missing_proc_counts_as_a_chroot(self):
        """S53b: like systemd, a missing /proc means a chroot; a /proc that only denies access does not."""
        with patch.dict(os.environ, {'SYSTEMD_OFFLINE': '', 'SYSTEMD_IGNORE_CHROOT': '', 'SYSTEMD_IN_CHROOT': ''}):
            with patch.object(ram.os, 'stat', side_effect=FileNotFoundError), \
                 patch.object(ram.Path, 'exists', return_value=False):
                self.assertTrue(ram.systemctl_offline())
            with patch.object(ram.os, 'stat', side_effect=PermissionError):
                self.assertFalse(ram.systemctl_offline())

    def test_unit_paths_query(self):
        """S48c: the unit paths come from systemd-analyze, in its order."""
        with patch.object(ram, 'command', return_value='/etc/systemd/system.control\n/usr/lib/systemd/system\n') as command:
            self.assertEqual(ram.unit_paths(), [Path('/etc/systemd/system.control'), Path('/usr/lib/systemd/system')])
        command.assert_called_once_with('systemd-analyze', 'unit-paths')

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
