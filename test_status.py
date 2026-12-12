import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


SCRIPT = Path(__file__).with_name('laptopctl')
BASH = shutil.which('bash')
REAL_TOOLS = ('bash', 'awk', 'cat', 'head', 'tr', 'basename', 'paste', 'timeout',
              'sleep', 'env', 'python3', 'sh', 'dirname')

LOG = 'printf "%s\\n" "${0##*/} $*" >> "$CALL_LOG"\n'
DEFAULT_FAKES = {
    'sudo': 'exit 0\n',
    'systemctl': '''case "$*" in
  get-default) echo graphical.target ;;
  "show display-manager.service"*) echo sddm.service ;;
  "--user show-environment") echo A=b ;;
  "--user is-enabled"*) echo disabled; exit 1 ;;
  "--user is-active"*) echo inactive; exit 3 ;;
  "--user "*) exit 1 ;;
  is-active*) echo active ;;
esac
''',
    'loginctl': 'exit 1\n',
    'tailscale': 'echo "100.64.0.1 laptop user linux -"\n',
    'nmcli': 'echo eth0:ethernet:connected\n',
    'df': '''echo "Filesystem Size Used Avail Use% Mounted on"
echo "/dev/sda1 100G 40G 60G 40% /"
''',
    'free': '''echo "              total used free shared buff/cache available"
echo "Mem:          16Gi 5Gi 1Gi 100Mi 10Gi 11Gi"
echo "Swap:         2Gi 1Gi 1Gi"
''',
    'uptime': 'echo "up 3 hours"\n',
    'ps': 'echo "  PID USER COMM"\n',
    'swapon': 'echo "NAME TYPE SIZE USED PRIO"\n',
}
HANG = 'exec sleep 30\n'


class StatusBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.fakes = self.dir / 'fakes'
        self.tools = self.dir / 'tools'
        self.host = self.dir / 'host'
        for d in (self.fakes, self.tools, self.host):
            d.mkdir()
        for name in REAL_TOOLS:
            found = shutil.which(name)
            if found:
                (self.tools / name).symlink_to(found)
        self.log = self.dir / 'calls.log'
        self.log.touch()
        for name, body in DEFAULT_FAKES.items():
            self.fake(name, body)
        # Only the fakes and a minimal set of real tools are reachable.
        self.env = {'PATH': f'{self.fakes}{os.pathsep}{self.tools}',
                    'CALL_LOG': str(self.log), 'LAPTOPCTL_HOST_ROOT': str(self.host),
                    'LAPTOPCTL_PROBE_TIMEOUT': '1', 'HOME': str(self.dir)}

    def fake(self, name, body):
        path = self.fakes / name
        path.write_text('#!/bin/bash\n' + LOG + body)
        path.chmod(0o755)

    def rm(self, name):
        (self.fakes / name).unlink()

    def put(self, rel, content):
        path = self.host / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def run_cli(self, *args):
        start = time.monotonic()
        result = subprocess.run([BASH, str(SCRIPT), *args], env=self.env, text=True,
                                encoding='utf-8', capture_output=True, timeout=60)
        self.elapsed = time.monotonic() - start
        return result

    def calls(self):
        return self.log.read_text().splitlines()

    def status_line(self, prefix, *args):
        result = self.run_cli(*(args or ('status',)))
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [l for l in result.stdout.splitlines() if l.startswith(prefix)]
        self.assertEqual(len(lines), 1, result.stdout)
        return lines[0]


class TailscaleStatus(StatusBase):
    def test_tailscaled_unreachable(self):
        """S1: tailscaled not running is reported as unavailable with the reason."""
        self.fake('tailscale', 'echo "failed to connect to local tailscaled; it doesn\'t appear to be running"\nexit 1\n')
        result = self.run_cli('--all')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("unavailable (failed to connect to local tailscaled; it doesn't appear to be running)",
                      result.stdout)

    def test_tailscale_hang_is_bounded(self):
        """S2: a hung tailscale CLI times out instead of hanging status."""
        self.fake('tailscale', HANG)
        result = self.run_cli('--all')
        self.assertLess(self.elapsed, 10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('unavailable (timed out)', result.stdout)

    def test_tailscale_missing(self):
        """S3: no tailscale binary on PATH reports it is not installed."""
        self.rm('tailscale')
        result = self.run_cli('--all')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('unavailable (tailscale is not installed)', result.stdout)

    def test_tailscale_success_prints_output(self):
        """S1: healthy tailscale output is passed through."""
        result = self.run_cli('--all')
        self.assertIn('100.64.0.1 laptop user linux -', result.stdout)


class NetworkStatus(StatusBase):
    def test_nmcli_missing(self):
        """S4: missing nmcli is reported as unavailable."""
        self.rm('nmcli')
        self.assertEqual(self.status_line('Network:'), 'Network:   unavailable (nmcli is not installed)')

    def test_nmcli_failing(self):
        """S4: failing nmcli reports its first non-empty output line."""
        self.fake('nmcli', 'echo ""\necho "Error: NetworkManager is not running."\nexit 8\n')
        self.assertEqual(self.status_line('Network:'),
                         'Network:   unavailable (Error: NetworkManager is not running.)')

    def test_nmcli_failing_silently(self):
        """S4: failing nmcli with no output falls back to the exit status."""
        self.fake('nmcli', 'exit 3\n')
        self.assertEqual(self.status_line('Network:'), 'Network:   unavailable (exit 3)')

    def test_nmcli_hang_is_bounded(self):
        """S4: hung nmcli times out."""
        self.fake('nmcli', HANG)
        line = self.status_line('Network:')
        self.assertLess(self.elapsed, 10)
        self.assertEqual(line, 'Network:   unavailable (timed out)')

    def test_connected_devices_listed(self):
        """S4: only connected devices are listed, comma separated."""
        self.fake('nmcli', 'printf "wlan0:wifi:connected\\nlo:loopback:unmanaged\\neth0:ethernet:connected\\n'
                           'eth1:ethernet:unavailable\\nbad\\n"\n')
        self.assertEqual(self.status_line('Network:'), 'Network:   wlan0, eth0')

    def test_no_connected_devices(self):
        """S4: no connected devices gets an explicit message."""
        self.fake('nmcli', 'echo "eth0:ethernet:unavailable"\n')
        self.assertEqual(self.status_line('Network:'), 'Network:   no connected devices')


class SystemctlStatus(StatusBase):
    def test_get_default_hang_is_bounded(self):
        """S5: hung systemctl get-default shows Boot unknown without hanging."""
        self.fake('systemctl', '''case "$*" in
  get-default) exec sleep 30 ;;
  "--user show-environment") echo A=b ;;
  "--user is-enabled"*) echo disabled; exit 1 ;;
  "--user is-active"*) echo inactive; exit 3 ;;
  "--user "*) exit 1 ;;
  is-active*) echo active ;;
esac
''')
        line = self.status_line('Boot:')
        self.assertLess(self.elapsed, 10)
        self.assertEqual(line, 'Boot:      unknown')

    def test_boot_shows_default_target(self):
        """S5: healthy get-default is reported."""
        self.assertEqual(self.status_line('Boot:'), 'Boot:      graphical.target')


class Sessions(StatusBase):
    LISTING = '1 1000 alice seat0\n2 1000 bob\nc3 1001 carol\n4 1002 dave\n'

    def setUp(self):
        super().setUp()
        self.fake('loginctl', '''case "$1" in
  list-sessions) printf '1 1000 alice seat0\\n2 1000 bob\\nc3 1001 carol\\n4 1002 dave\\n' ;;
  show-session)
    case "$2" in
      1) printf 'Name=alice\\nService=sshd\\nType=tty\\nRemote=yes\\nState=active\\n' ;;
      2) printf 'Name=bob\\nService=xrdp-sesman\\nType=x11\\nRemote=yes\\nState=online\\n' ;;
      c3) printf 'Name=carol\\nService=sddm\\nType=wayland\\nRemote=no\\nState=active\\n' ;;
      *) echo "Failed to get session: No session '$2' known." >&2; exit 1 ;;
    esac ;;
esac
''')

    def rows(self, result):
        return [l.split() for l in result.stdout.splitlines()[1:]]

    def test_list_failure(self):
        """S8: loginctl list-sessions failure is an error."""
        self.fake('loginctl', 'echo "Failed to connect to bus" >&2\nexit 1\n')
        result = self.run_cli('sessions')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Cannot list login sessions', result.stderr)
        self.assertNotIn('No sessions', result.stdout)

    def test_list_hang_is_bounded(self):
        """S8: hung loginctl is reported as a timeout."""
        self.fake('loginctl', HANG)
        result = self.run_cli('sessions')
        self.assertLess(self.elapsed, 10)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Cannot list login sessions: unavailable (timed out)', result.stderr)

    def test_parse_and_skip_vanished_session(self):
        """S9: sessions are parsed; a session that vanishes is skipped."""
        result = self.run_cli('sessions')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0].split(),
                         ['ID', 'USER', 'SERVICE', 'TYPE', 'REMOTE', 'STATE'])
        self.assertEqual(self.rows(result), [
            ['1', 'alice', 'sshd', 'tty', 'yes', 'active'],
            ['2', 'bob', 'xrdp-sesman', 'x11', 'yes', 'online'],
            ['c3', 'carol', 'sddm', 'wayland', 'no', 'active']])

    def test_one_lookup_per_session(self):
        """S9: each session is looked up with exactly one show-session call."""
        self.run_cli('sessions')
        expected = ['loginctl list-sessions --no-legend'] + [
            f'loginctl show-session {i} -p Name -p Service -p Type -p Remote -p State'
            for i in ('1', '2', 'c3', '4')]
        self.assertEqual(self.calls(), expected)

    def test_exclude_xrdp(self):
        """S9: -x and --exclude-xrdp hide xrdp-sesman sessions."""
        for flag in ('-x', '--exclude-xrdp'):
            with self.subTest(flag=flag):
                result = self.run_cli('sessions', flag)
                self.assertEqual([r[0] for r in self.rows(result)], ['1', 'c3'])

    def test_no_sessions(self):
        """S9: an empty listing prints the empty messages."""
        self.fake('loginctl', 'exit 0\n')
        self.assertIn('No sessions.', self.run_cli('sessions').stdout)
        self.assertIn('No non-XRDP sessions.', self.run_cli('s', '-x').stdout)

    def test_only_xrdp_sessions_with_exclusion(self):
        """S9: when every session is xrdp, -x reports none."""
        self.fake('loginctl', '''case "$1" in
  list-sessions) echo "7 1000 bob seat0" ;;
  show-session) printf 'Name=bob\\nService=xrdp-sesman\\nType=x11\\nRemote=yes\\nState=active\\n' ;;
esac
''')
        result = self.run_cli('sessions', '-x')
        self.assertIn('No non-XRDP sessions.', result.stdout)
        self.assertEqual(self.rows(result), [['No', 'non-XRDP', 'sessions.']])

    def test_all_lookups_vanish(self):
        """S9: if every listed session has vanished the result is 'No sessions.'."""
        self.fake('loginctl', '''case "$1" in
  list-sessions) echo "7 1000 bob seat0" ;;
  *) echo "Failed to get session: No session '7' known." >&2; exit 1 ;;
esac
''')
        result = self.run_cli('sessions')
        self.assertEqual(result.returncode, 0)
        self.assertIn('No sessions.', result.stdout)


class SysfsStatus(StatusBase):
    def test_battery_values(self):
        """S10: battery capacity and sanitized status are shown; bad capacity is '?'."""
        self.put('sys/class/power_supply/BAT0/type', 'Battery\n')
        self.put('sys/class/power_supply/BAT0/capacity', '85\n')
        self.put('sys/class/power_supply/BAT0/status', 'Dis*charging!\n')
        self.put('sys/class/power_supply/BAT1/type', 'Battery\n')
        self.put('sys/class/power_supply/BAT1/capacity', 'abc\n')
        self.put('sys/class/power_supply/BAT1/status', 'Charging\n')
        self.put('sys/class/power_supply/BAT2/type', 'Battery\n')
        self.put('sys/class/power_supply/BAT2/capacity', '5\n')
        self.put('sys/class/power_supply/AC/type', 'Mains\n')
        self.assertEqual(self.status_line('Battery:'),
                         'Battery:   BAT0: 85% (Discharging);BAT1: ?% (Charging);BAT2: 5%')

    def test_battery_missing_capacity_file(self):
        """S10: a battery without a capacity file shows '?'."""
        self.put('sys/class/power_supply/BAT0/type', 'Battery\n')
        self.assertEqual(self.status_line('Battery:'), 'Battery:   BAT0: ?%')

    def test_no_battery(self):
        """S10: no power supplies at all is unavailable."""
        self.assertEqual(self.status_line('Battery:'), 'Battery:   unavailable')
        self.assertEqual(self.status_line('Power:'), 'Power:     unavailable')

    def test_power_source_variants(self):
        """S10: Mains/USB online and battery-only power sources."""
        cases = [
            ({'AC': ('Mains', '1'), 'BAT0': ('Battery', None)}, 'AC connected'),
            ({'AC': ('Mains', '0'), 'BAT0': ('Battery', None)}, 'Battery'),
            ({'ucsi': ('USB', '1'), 'BAT0': ('Battery', None)}, 'External power connected'),
            ({'ucsi': ('USB_C', '1')}, 'External power connected'),
            ({'AC': ('Mains', '0')}, 'unavailable'),
            ({'AC': ('Mains', 'garbage'), 'BAT0': ('Battery', None)}, 'Battery'),
            ({'AC': ('Mains', None), 'BAT0': ('Battery', None)}, 'Battery'),
        ]
        for supplies, expected in cases:
            with self.subTest(supplies=supplies):
                shutil.rmtree(self.host / 'sys', ignore_errors=True)
                for name, (kind, online) in supplies.items():
                    self.put(f'sys/class/power_supply/{name}/type', kind + '\n')
                    if online is not None:
                        self.put(f'sys/class/power_supply/{name}/online', online + '\n')
                self.assertEqual(self.status_line('Power:'), f'Power:     {expected}')

    def test_thermal_zones(self):
        """S10: non-numeric temperatures and incomplete zones are skipped."""
        self.put('sys/class/thermal/thermal_zone0/type', 'acpitz\n')
        self.put('sys/class/thermal/thermal_zone0/temp', '42000\n')
        self.put('sys/class/thermal/thermal_zone1/type', 'bogus\n')
        self.put('sys/class/thermal/thermal_zone1/temp', 'N/A\n')
        self.put('sys/class/thermal/thermal_zone2/type', 'notemp\n')
        self.put('sys/class/thermal/thermal_zone3/type', 'x86_pkg_temp\n')
        self.put('sys/class/thermal/thermal_zone3/temp', '45500\n')
        self.put('sys/class/thermal/thermal_zone4/type', 'cold\n')
        self.put('sys/class/thermal/thermal_zone4/temp', '-5000\n')
        self.assertEqual(self.status_line('Temp:'), 'Temp:      acpitz 42.0°C; x86_pkg_temp 45.5°C; cold -5.0°C')

    def test_thermal_unavailable(self):
        """S10: no usable thermal zone is unavailable."""
        self.assertEqual(self.status_line('Temp:'), 'Temp:      unavailable')
        self.put('sys/class/thermal/thermal_zone0/type', 'acpitz\n')
        self.put('sys/class/thermal/thermal_zone0/temp', '\n')
        self.assertEqual(self.status_line('Temp:'), 'Temp:      unavailable')

    def test_lid_states(self):
        """S10: lid state parsing, including malformed and missing files."""
        self.assertEqual(self.status_line('Lid:'), 'Lid:       unknown')
        self.put('proc/acpi/button/lid/LID0/state', 'state:      open\n')
        self.assertEqual(self.status_line('Lid:'), 'Lid:       open')
        self.put('proc/acpi/button/lid/LID1/state', 'state:      closed\n')
        self.assertEqual(self.status_line('Lid:'), 'Lid:       open, closed')
        shutil.rmtree(self.host / 'proc')
        self.put('proc/acpi/button/lid/LID0/state', 'garbage\n')
        self.assertEqual(self.status_line('Lid:'), 'Lid:       unknown')
        self.put('proc/acpi/button/lid/LID0/state', 'state: too many fields\n')
        self.assertEqual(self.status_line('Lid:'), 'Lid:       unknown')

    def test_backlight_states(self):
        """S10: backlight power values map to ON/OFF/UNKNOWN, missing file to UNKNOWN."""
        self.put('sys/class/backlight/a_on/bl_power', '0\n')
        self.put('sys/class/backlight/b_off/bl_power', '4\n')
        self.put('sys/class/backlight/c_bad/bl_power', 'x\n')
        (self.host / 'sys/class/backlight/d_missing').mkdir()
        result = self.run_cli('status')
        for line in ('Backlight: a_on ON', 'Backlight: b_off OFF',
                     'Backlight: c_bad UNKNOWN', 'Backlight: d_missing UNKNOWN'):
            self.assertIn(line + '\n', result.stdout)

    def test_no_backlight(self):
        """S10: no backlight device is unavailable."""
        self.assertEqual(self.status_line('Backlight:'), 'Backlight: unavailable')

    def test_all_backlight_details_with_missing_files(self):
        """S10: --all shows brightness details and '?' for missing files."""
        self.put('sys/class/backlight/intel/bl_power', '0\n')
        self.put('sys/class/backlight/intel/brightness', '50\n')
        self.put('sys/class/backlight/intel/max_brightness', '100\n')
        (self.host / 'sys/class/backlight/empty').mkdir()
        out = self.run_cli('--all').stdout
        self.assertIn('intel: ON | power=0 | brightness=50/100\n', out)
        self.assertIn('empty: UNKNOWN | power=? | brightness=?/?\n', out)

    def test_loadavg(self):
        """S10: load average is appended when parseable and omitted otherwise."""
        self.assertEqual(self.status_line('Uptime:'), 'Uptime:    up 3 hours')
        self.put('proc/loadavg', '0.10 0.20 0.30 1/200 123\n')
        self.assertEqual(self.status_line('Uptime:'), 'Uptime:    up 3 hours | load 0.10, 0.20, 0.30')
        self.put('proc/loadavg', 'garbage\n')
        self.assertEqual(self.status_line('Uptime:'), 'Uptime:    up 3 hours')

    def test_uptime_failure(self):
        """S10: failing uptime is shown as unavailable."""
        self.fake('uptime', 'exit 1\n')
        self.assertEqual(self.status_line('Uptime:'), 'Uptime:    unavailable')

    def test_uptime_hang_is_bounded(self):
        """S54: a hung uptime times out in status and --all instead of hanging them."""
        self.fake('uptime', HANG)
        self.put('proc/loadavg', '0.10 0.20 0.30 1/200 123\n')
        for args, prefix in ((('status',), 'Uptime:'), (('--all',), 'Uptime/load:')):
            with self.subTest(args=args):
                line = self.status_line(prefix, *args)
                self.assertLess(self.elapsed, 10)
                self.assertEqual(line.split(None, 1)[1], 'unavailable (timed out) | load 0.10, 0.20, 0.30')


class MemoryAndDisk(StatusBase):
    def free_output(self, text):
        self.fake('free', f"cat <<'EOF'\n{text}\nEOF\n")

    def memory_lines(self):
        result = self.run_cli('status')
        self.assertEqual(result.returncode, 0, result.stderr)
        return [l for l in result.stdout.splitlines() if l.startswith(('RAM:', 'Swap:'))]

    def test_free_ok(self):
        """S11: well-formed free output is summarized."""
        self.assertEqual(self.memory_lines(), ['RAM:       11Gi available / 16Gi total',
                                               'Swap:      1Gi used / 2Gi total'])

    def test_free_short_rows(self):
        """S11: truncated Mem/Swap rows are unavailable."""
        self.free_output('Mem: 16Gi 5Gi 1Gi\nSwap: 2Gi')
        self.assertEqual(self.memory_lines(), ['RAM:       unavailable', 'Swap:      unavailable'])

    def test_free_partial(self):
        """S11: a valid Mem row with a short Swap row shows only RAM."""
        self.free_output('Mem: 16Gi 5Gi 1Gi 100Mi 10Gi 11Gi\nSwap: 2Gi')
        self.assertEqual(self.memory_lines(), ['RAM:       11Gi available / 16Gi total',
                                               'Swap:      unavailable'])

    def test_free_failure_and_garbage(self):
        """S11: failing or garbage free output is unavailable."""
        self.fake('free', 'exit 1\n')
        self.assertEqual(self.memory_lines(), ['RAM:       unavailable', 'Swap:      unavailable'])
        self.free_output('nonsense output')
        self.assertEqual(self.memory_lines(), ['RAM:       unavailable', 'Swap:      unavailable'])

    def test_df_ok(self):
        """S12: well-formed df output is summarized."""
        self.assertEqual(self.status_line('Disk:'), 'Disk:      40G used / 100G, 60G free (40%)')

    def test_df_failure(self):
        """S12: failing df is unavailable."""
        self.fake('df', 'echo "df: cannot read table" >&2\nexit 1\n')
        self.assertEqual(self.status_line('Disk:'), 'Disk:      unavailable')

    def test_df_short_row_and_header_only(self):
        """S12: a short data row or header-only output is unavailable."""
        self.fake('df', 'echo "Filesystem Size Used Avail Use% Mounted on"\necho "/dev/sda1 100G 40G"\n')
        self.assertEqual(self.status_line('Disk:'), 'Disk:      unavailable')
        self.fake('df', 'echo "Filesystem Size Used Avail Use% Mounted on"\n')
        self.assertEqual(self.status_line('Disk:'), 'Disk:      unavailable')

    def test_df_hang_is_bounded(self):
        """S12: a hung df does not hang status."""
        self.fake('df', HANG)
        line = self.status_line('Disk:')
        self.assertLess(self.elapsed, 10)
        self.assertEqual(line, 'Disk:      unavailable')


class HelpersAndUsage(StatusBase):
    def test_missing_helpers(self):
        """S13: ram/storage commands fail clearly when the helper is absent."""
        cases = [('storage', '/usr/local/libexec/laptopctl-storage'),
                 ('disk', '/usr/local/libexec/laptopctl-storage'),
                 ('ram', '/usr/local/libexec/laptopctl-ram'),
                 ('memory', '/usr/local/libexec/laptopctl-ram')]
        for command, helper in cases:
            with self.subTest(command=command):
                if os.path.exists(helper):
                    self.skipTest(f'{helper} exists on this machine')
                result = self.run_cli(command, 'status')
                self.assertEqual(result.returncode, 1)
                self.assertIn('helper is not installed', result.stderr)
                self.assertEqual(result.stdout, '')

    def test_usage_errors_exit_2(self):
        """S14: malformed invocations exit 2 with usage text and run nothing."""
        invocations = [
            ('bogus',), ('status', '--bogus'), ('status', '--all', 'x'), ('--all', 'x'),
            ('status', '--help', 'x'),
            ('gui',), ('gui', 'bogus'), ('gui', 'on', 'x'), ('gui', 'status', 'x'),
            ('rdp',), ('rdp', 'bogus'), ('rdp', 'off', 'x'),
            ('bl',), ('bl', 'bogus'), ('bl', 'on', 'x'),
            ('boot',), ('boot', 'bogus'), ('boot', 'gui', 'x'),
            ('sessions', 'bogus'), ('s', 'nope'),
            ('kill',), ('kill', '1', '2'), ('kill', 'a;b'), ('kill', 'a b'),
        ]
        for args in invocations:
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('Error:', result.stderr)
                self.assertIn('Usage:', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_help_exits_zero(self):
        """S14: help output is a success."""
        for args in (('--help',), ('help',), ('status', '--help')):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 0)
                self.assertIn('Usage:', result.stdout)


class Bounded(StatusBase):
    """S30-S32: probes that time out are reported, never mistaken for answers."""

    def test_rdp_off_refuses_when_krdp_probe_times_out(self):
        """S30: KRdp disabled but is-active hangs: rdp off must not stop xrdp and claim success."""
        self.fake('systemctl', '''case "$*" in
  "--user show-environment") echo A=b ;;
  "--user is-enabled"*) echo disabled; exit 1 ;;
  "--user is-active"*) exec sleep 30 ;;
  *) exit 0 ;;
esac
''')
        result = self.run_cli('rdp', 'off')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('KRdp state is unknown', result.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith('sudo')], self.calls())

    def test_session_lookup_timeout_is_an_error(self):
        """S31: a show-session timeout makes sessions fail instead of listing nothing."""
        self.fake('loginctl', '''case "$1" in
  list-sessions) echo "7 1000 alice seat0 tty1" ;;
  show-session) exec sleep 30 ;;
esac
''')
        result = self.run_cli('sessions')
        self.assertEqual(result.returncode, 1)
        self.assertIn('could not be read', result.stderr)
        self.assertNotIn('No sessions.', result.stdout)

    def test_detailed_status_is_bounded(self):
        """S32: rdp status and gui status time out instead of hanging."""
        self.fake('systemctl', '''case "$*" in
  status*) exec sleep 30 ;;
  *) exit 0 ;;
esac
''')
        self.env['LAPTOPCTL_RDP_BACKEND'] = 'xrdp'
        for args in (('rdp', 'status'), ('gui', 'status')):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertLess(self.elapsed, 10)
                self.assertNotEqual(result.returncode, 0)

    def test_rdp_off_refuses_on_krdp_bus_error(self):
        """S33: a KRdp query that fails with a bus error is not a definite answer."""
        self.fake('systemctl', '''case "$*" in
  "--user show-environment") echo A=b ;;
  "--user is-enabled"*) echo disabled; exit 1 ;;
  "--user is-active"*) echo "Failed to connect to bus: No such file or directory" >&2; exit 1 ;;
  *) exit 0 ;;
esac
''')
        result = self.run_cli('rdp', 'off')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertFalse([c for c in self.calls() if c.startswith('sudo')], self.calls())

    def test_session_lookup_bus_error_is_an_error(self):
        """S34: a show-session bus error makes sessions fail; a vanished session does not."""
        self.fake('loginctl', '''case "$1" in
  list-sessions) echo "7 1000 alice seat0 tty1"; echo "8 1001 bob seat0 tty2" ;;
  show-session)
    if [ "$2" = 7 ]; then echo "Failed to get session: No session '7' known." >&2; exit 1; fi
    echo "Failed to connect to bus: Connection refused" >&2; exit 1 ;;
esac
''')
        result = self.run_cli('sessions')
        self.assertEqual(result.returncode, 1)
        self.assertIn('could not be read', result.stderr)

    def test_xrdp_fallback_with_systemd_249_missing_unit(self):
        """S36: systemd 249 reports a missing KRdp unit only in its error log; rdp off still uses xrdp,
        even when the caller's SYSTEMD_LOG_TARGET or SYSTEMD_LOG_COLOR would drop or colour that log."""
        self.fake('systemctl', '''case "$*" in
  "--user show-environment") echo A=b ;;
  "--user is-enabled"*)
    message="Failed to get unit file state for app-org.kde.krdpserver.service: No such file or directory"
    [ "${SYSTEMD_LOG_COLOR:-0}" = 1 ] && message=$(printf '\\033[0;1;31m%s\\033[0m' "$message")
    [ "$SYSTEMD_LOG_TARGET" = null ] || echo "$message" >&2
    exit 1 ;;
  "--user is-active"*) echo inactive; exit 3 ;;
  *) exit 0 ;;
esac
''')
        base = dict(self.env)
        for setting in ({}, {'SYSTEMD_LOG_TARGET': 'null'}, {'SYSTEMD_LOG_COLOR': '1'}):
            with self.subTest(setting=setting):
                # Each run gets a fresh call log and environment, so one run's xrdp stop
                # cannot satisfy the next run's check.
                self.log.write_text('')
                self.env = {**base, **setting}
                result = self.run_cli('rdp', 'off')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('sudo systemctl stop xrdp xrdp-sesman', self.calls())

    def test_xrdp_fallback_with_a_log_location_prefix(self):
        """S36b: SYSTEMD_LOG_LOCATION prefixes the systemd 249 message; it is still a missing unit."""
        self.fake('systemctl', '''case "$*" in
  "--user show-environment") echo A=b ;;
  "--user is-enabled"*) echo "src/systemctl/systemctl-is-enabled.c:114: Failed to get unit file state for app-org.kde.krdpserver.service: No such file or directory" >&2; exit 1 ;;
  "--user is-active"*) echo inactive; exit 3 ;;
  *) exit 0 ;;
esac
''')
        result = self.run_cli('rdp', 'off')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('sudo systemctl stop xrdp xrdp-sesman', self.calls())

    def test_kde_check_bus_error_is_not_kde_stopped(self):
        """S42: a bus error from the KDE check is reported as such, and KRdp is not started."""
        self.env['LAPTOPCTL_RDP_BACKEND'] = 'krdp'
        self.fake('systemctl', '''case "$*" in
  "--user is-active plasma-core.target") echo "Failed to connect to bus: No medium found" >&2; exit 1 ;;
  *) exit 0 ;;
esac
''')
        result = self.run_cli('rdp', 'on')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Cannot tell whether KDE is running', result.stderr)
        self.assertNotIn('gui on', result.stderr)
        self.assertNotIn('systemctl --user start app-org.kde.krdpserver.service', self.calls())

    def test_rdp_off_stops_active_krdp_when_is_enabled_errors(self):
        """S45: one KRdp query erroring does not hide a definite "active" from the other."""
        self.env['LAPTOPCTL_RDP_BACKEND'] = 'auto'
        self.fake('systemctl', '''case "$*" in
  "--user show-environment") echo A=b ;;
  "--user is-enabled app-org.kde.krdpserver.service") echo "Failed to get unit file state for app-org.kde.krdpserver.service: Permission denied" >&2; exit 1 ;;
  "--user is-active app-org.kde.krdpserver.service") echo active ;;
  *) exit 0 ;;
esac
''')
        result = self.run_cli('rdp', 'off')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue([c for c in self.calls() if '--user' in c and 'krdpserver' in c and 'stop' in c],
                        self.calls())

    def test_rdp_off_does_not_wait_on_a_separate_manager_check(self):
        """S46: the backend comes from the KRdp queries alone, so a hung show-environment cannot hide an active KRdp."""
        self.env['LAPTOPCTL_RDP_BACKEND'] = 'auto'
        self.fake('systemctl', '''case "$*" in
  "--user show-environment") exec sleep 30 ;;
  "--user is-enabled app-org.kde.krdpserver.service") echo disabled; exit 1 ;;
  "--user is-active app-org.kde.krdpserver.service") echo active ;;
  *) exit 0 ;;
esac
''')
        result = self.run_cli('rdp', 'off')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue([c for c in self.calls() if '--user' in c and 'krdpserver' in c and 'stop' in c],
                        self.calls())

    def test_rdp_off_finds_xrdp_with_systemd_debug_logging(self):
        """S47: SYSTEMD_LOG_LEVEL=debug in the caller's environment does not turn KRdp's "not-found" into unknown."""
        self.env['LAPTOPCTL_RDP_BACKEND'] = 'auto'
        self.env['SYSTEMD_LOG_LEVEL'] = 'debug'
        self.fake('systemctl', '''[ "$SYSTEMD_LOG_LEVEL" = debug ] && echo "Bus n/a: changing state UNSET -> OPENING" >&2
case "$*" in
  "--user is-enabled app-org.kde.krdpserver.service") echo not-found; exit 4 ;;
  "--user is-active app-org.kde.krdpserver.service") echo inactive; exit 3 ;;
  *) exit 0 ;;
esac
''')
        result = self.run_cli('rdp', 'off')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue([c for c in self.calls() if c.startswith('sudo') and 'xrdp' in c], self.calls())

    OFFLINE_SYSTEMCTL = '''case "${SYSTEMD_OFFLINE,,}" in 1|yes|true|on) offline=1 ;; esac
[ -n "$SKIP_ONLINE_ONLY" ] && offline=1
if [ -n "$offline" ]; then
  case "$*" in
    *is-enabled*) if [ -n "$SKIP_ONLINE_ONLY" ]; then echo disabled; exit 1; fi; echo enabled; exit 0 ;;
    *) [ "$SYSTEMD_LOG_LEVEL" = err ] || echo "Running in chroot, ignoring command '$2'" >&2; exit 0 ;;
  esac
fi
case "$*" in
  "--user is-enabled"*) echo disabled; exit 1 ;;
  "--user is-active"*) echo inactive; exit 3 ;;
  *) exit 0 ;;
esac
'''

    def test_systemd_offline_is_not_an_answer(self):
        """S55: with SYSTEMD_OFFLINE true, systemctl skips is-active, start and stop and exits 0.
        rdp refuses and says why, instead of reading that as a running KRdp or stopping nothing."""
        self.fake('systemctl', self.OFFLINE_SYSTEMCTL)
        for value in ('1', 'yes', 'True'):
            for backend, action in (('auto', 'off'), ('auto', 'on'), ('krdp', 'off'), ('krdp', 'on')):
                with self.subTest(value=value, backend=backend, action=action):
                    self.log.write_text('')
                    self.env.update(SYSTEMD_OFFLINE=value, LAPTOPCTL_RDP_BACKEND=backend)
                    result = self.run_cli('rdp', action)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn('SYSTEMD_OFFLINE is set', result.stderr)
                    self.assertFalse([c for c in self.calls() if c.startswith('sudo')
                                      or ('krdpserver' in c and ('start' in c or 'stop' in c))], self.calls())
        # The auto backend itself is unknown, not KRdp with an unknown state.
        self.env['LAPTOPCTL_RDP_BACKEND'] = 'auto'
        self.assertIn('RDP:       KRdp (user)=unknown, xrdp=', self.run_cli('status').stdout)
        self.log.write_text('')
        self.env.update(SYSTEMD_OFFLINE='0', LAPTOPCTL_RDP_BACKEND='auto')
        result = self.run_cli('rdp', 'off')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('sudo systemctl stop xrdp xrdp-sesman', self.calls())

    def test_skipped_query_is_not_an_answer(self):
        """S55b: systemctl offline for another reason (a chroot) exits 0 with no state word.
        KRdp detection reads that as unknown, and the KDE check does not take it for a running desktop."""
        self.fake('systemctl', self.OFFLINE_SYSTEMCTL)
        self.env['SKIP_ONLINE_ONLY'] = '1'
        result = self.run_cli('rdp', 'off')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('KRdp state is unknown', result.stderr)
        self.env['LAPTOPCTL_RDP_BACKEND'] = 'krdp'
        result = self.run_cli('rdp', 'on')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('Cannot tell whether KDE is running: systemctl skipped the query', result.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith('sudo') or ('krdpserver' in c and ('start' in c or 'stop' in c))],
                         self.calls())

    def test_boot_status_and_kde_check_are_bounded(self):
        """S37: boot status and the KDE check before rdp on time out instead of hanging."""
        self.fake('systemctl', '''case "$*" in
  get-default|"--user is-active plasma-core.target") exec sleep 30 ;;
  "--user show-environment") echo A=b ;;
  "--user is-enabled"*) echo enabled ;;
  *) exit 0 ;;
esac
''')
        for args in (('boot', 'status'), ('rdp', 'on')):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertLess(self.elapsed, 10)
                self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('systemctl --user start app-org.kde.krdpserver.service', self.calls())
        self.assertIn('did not answer in time', result.stderr)


if __name__ == '__main__':
    unittest.main()
