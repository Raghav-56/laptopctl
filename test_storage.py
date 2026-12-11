import importlib.machinery
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader('storage', str(Path(__file__).with_name('laptopctl-storage')))
spec = importlib.util.spec_from_loader(loader.name, loader)
storage = importlib.util.module_from_spec(spec)
loader.exec_module(storage)

HEADER = 'User,BlockStatus,FileStatus,BlockUsed,BlockSoftLimit,BlockHardLimit,BlockGrace,FileUsed,FileSoftLimit,FileHardLimit,FileGrace\n'
ROW = '#1234,-,-,1048576,0,2097152,0,42,100,200,0\n'
FIXTURES = Path(__file__).with_name('fixtures')


class StorageCommands(unittest.TestCase):
    def invoke(self, args, outputs):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            if command[0] == 'repquota':
                return subprocess.CompletedProcess(command, 0, next(outputs), '')
            return subprocess.CompletedProcess(command, 0)

        user = types.SimpleNamespace(pw_name='alice', pw_uid=1234)
        with patch.object(sys, 'argv', ['laptopctl-storage', *args]), \
             patch.object(storage.os, 'geteuid', return_value=0), \
             patch.object(storage.pwd, 'getpwnam', return_value=user), \
             patch.object(storage.subprocess, 'run', side_effect=run), \
             redirect_stdout(io.StringIO()) as output:
            storage.main()
        return calls, output.getvalue()

    def test_set_preserves_inode_limits_and_reports_result(self):
        calls, output = self.invoke(['set', 'alice', '4G'], iter([HEADER + ROW, HEADER + ROW.replace('2097152', '4194304')]))
        self.assertIn(['setquota', '-u', '1234', '0', '4194304', '100', '200', '/'], calls)
        self.assertIn('1.00 GiB used   limit 4.00 GiB', output)

    def test_rejects_limit_below_usage(self):
        with self.assertRaisesRegex(storage.StorageError, 'refusing a lower limit'):
            self.invoke(['set', 'alice', '512M'], iter([HEADER + ROW]))

    def test_missing_record_is_unlimited_and_remove_preserves_inodes(self):
        _, output = self.invoke(['status', 'alice'], iter([HEADER]))
        self.assertIn('0.00 GiB used   limit unlimited', output)
        calls, _ = self.invoke(['remove', 'alice'], iter([HEADER + ROW, HEADER + ROW]))
        self.assertIn(['setquota', '-u', '1234', '0', '0', '100', '200', '/'], calls)

    def test_rejects_unrecognized_report(self):
        with self.assertRaisesRegex(storage.StorageError, 'cannot interpret'):
            self.invoke(['status', 'alice'], iter(['unexpected output']))


class StorageRun(unittest.TestCase):
    """Exercise storage.run(), which maps errors to exit codes and stderr messages."""

    def run_storage(self, args, run, euid=0, user=None, getpwnam=None):
        user = user or types.SimpleNamespace(pw_name='alice', pw_uid=1234)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['laptopctl-storage', *args]), \
             patch.object(storage.os, 'geteuid', return_value=euid), \
             patch.object(storage.pwd, 'getpwnam', getpwnam or (lambda _: user)), \
             patch.object(storage.pwd, 'getpwall', return_value=[user]), \
             patch.object(storage.subprocess, 'run', side_effect=run), \
             patch.object(storage.os, 'execvp', side_effect=AssertionError('execvp must not run')), \
             redirect_stdout(out), redirect_stderr(err):
            code = storage.run()
        return code, out.getvalue(), err.getvalue()

    def repquota(self, text):
        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, text, '')
        return run

    def fixture(self, name):
        return (FIXTURES / name).read_text()

    def test_report_skips_preamble_and_trailing_blanks(self):
        """S20: repquota preamble lines and trailing blank lines are tolerated."""
        with patch.object(storage.subprocess, 'run', self.repquota(self.fixture('repquota-preamble.csv'))):
            rows = storage.report()
        self.assertEqual(rows[1234], {'used': 1048576, 'hard': 2097152, 'isoft': 100, 'ihard': 200})
        self.assertEqual(rows[1235]['used'], 512)
        code, out, err = self.run_storage(['status', 'alice'], self.repquota(self.fixture('repquota-preamble.csv')))
        self.assertEqual((code, err), (0, ''))
        self.assertIn('1.00 GiB used   limit 2.00 GiB', out)

    def test_non_numeric_block_used(self):
        """S21: a non-numeric BlockUsed is an invalid quota record."""
        text = HEADER + '#1234,-,-,lots,0,2097152,0,42,100,200,0\n'
        code, _, err = self.run_storage(['status', 'alice'], self.repquota(text))
        self.assertEqual(code, 1)
        self.assertIn('laptopctl storage: invalid quota record for #1234', err)

    def test_non_numeric_record_name(self):
        """S22: a record named alice instead of a uid is unexpected."""
        text = HEADER + 'alice,-,-,1,0,2,0,3,0,0,0\n'
        code, _, err = self.run_storage(['status', 'alice'], self.repquota(text))
        self.assertEqual(code, 1)
        self.assertIn("laptopctl storage: unexpected quota record: 'alice'", err)

    def test_repquota_failure_shows_stderr(self):
        """S23: a failing repquota surfaces its stderr and returns 1."""
        message = 'repquota: Mountpoint (or device) / not found or has no quota enabled.'

        def run(command, **kwargs):
            raise subprocess.CalledProcessError(1, command, output='', stderr=message + '\n')
        code, out, err = self.run_storage(['status', 'alice'], run)
        self.assertEqual(code, 1)
        self.assertEqual(err, f'laptopctl storage: {message}\n')
        self.assertEqual(out, '')

    def test_unknown_account(self):
        """S24: an unknown user returns 1 with unknown account."""
        def getpwnam(name):
            raise KeyError(name)
        code, out, err = self.run_storage(['status', 'bob'], self.repquota(HEADER), getpwnam=getpwnam)
        self.assertEqual(code, 1)
        self.assertIn('laptopctl storage: unknown account: bob', err)
        self.assertEqual(out, '')

    def test_space_header_variant(self):
        """S25: Space* column names are accepted in place of Block* names."""
        text = self.fixture('repquota-space.csv')
        with patch.object(storage.subprocess, 'run', self.repquota(text)):
            rows = storage.report()
        self.assertEqual(rows, {1234: {'used': 1048576, 'hard': 2097152, 'isoft': 100, 'ihard': 200}})

    def test_setquota_failure_prints_no_success_line(self):
        """S26a: a failing setquota returns 1 and prints no limit line."""
        def run(command, **kwargs):
            if command[0] == 'setquota':
                raise subprocess.CalledProcessError(1, command, output='', stderr='setquota: boom')
            return subprocess.CompletedProcess(command, 0, HEADER + ROW, '')
        code, out, err = self.run_storage(['set', 'alice', '4G'], run)
        self.assertEqual(code, 1)
        self.assertNotIn('limit', out)
        self.assertIn('setquota: boom', err)

    def test_repquota_timeout(self):
        """S26b: a repquota timeout returns 1 and says it did not finish."""
        def run(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 120)
        code, out, err = self.run_storage(['status', 'alice'], run)
        self.assertEqual(code, 1)
        self.assertIn('repquota did not finish within 120 seconds', err)
        self.assertEqual(out, '')

    def test_root_is_exempt(self):
        """S27: uid 0 is rejected as exempt from quotas."""
        root = types.SimpleNamespace(pw_name='root', pw_uid=0)
        code, out, err = self.run_storage(['set', 'root', '4G'], self.repquota(HEADER), user=root)
        self.assertEqual(code, 1)
        self.assertIn('root is exempt', err)
        self.assertEqual(out, '')

    def test_non_root_escalates_with_sudo(self):
        """S28a: a non-root caller re-executes the installed helper under sudo."""
        class Stop(Exception):
            pass
        user = types.SimpleNamespace(pw_name='alice', pw_uid=1234)
        with patch.object(sys, 'argv', ['laptopctl-storage', 'status', 'alice']), \
             patch.object(storage.os, 'geteuid', return_value=1000), \
             patch.object(storage.os, 'execvp', side_effect=Stop) as execvp, \
             patch.object(storage.subprocess, 'run', side_effect=AssertionError('no subprocess')):
            with self.assertRaises(Stop):
                storage.run()
        execvp.assert_called_once_with(
            'sudo', ['sudo', '--', '/usr/local/libexec/laptopctl-storage', 'status', 'alice'])

    def test_sudo_missing_returns_error(self):
        """S28b: execvp failing with FileNotFoundError makes run() return 1."""
        err = io.StringIO()
        with patch.object(sys, 'argv', ['laptopctl-storage', 'status']), \
             patch.object(storage.os, 'geteuid', return_value=1000), \
             patch.object(storage.os, 'execvp', side_effect=FileNotFoundError(2, 'No such file or directory')), \
             redirect_stderr(err):
            code = storage.run()
        self.assertEqual(code, 1)
        self.assertIn('laptopctl storage:', err.getvalue())


if __name__ == '__main__':
    unittest.main()
