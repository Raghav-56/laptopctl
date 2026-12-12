# AGENTS.md

`laptopctl` is a Bash controller for desktop, remote-access and hardware state on a systemd Linux laptop. `laptopctl-ram` and `laptopctl-storage` are Python helpers that make their changes as root through sudo. README.md documents every command group.

## Test

```bash
./check
```

`./check` runs Bash and POSIX syntax checks, a Python syntax check of both helpers, ShellCheck when it is installed, and every `test_*.py`. CI runs `./check` on Ubuntu 22.04 and 24.04.

The tests do not touch the host, but each file isolates itself differently. Keep new tests within these limits:

- `test_status.py` runs `laptopctl` with a `PATH` holding fake commands, including a fake `sudo`, and symlinks to a fixed list of real tools (`REAL_TOOLS`, such as `awk` and `timeout`). It reads a fixture `/sys` and `/proc` tree through `LAPTOPCTL_HOST_ROOT`. That variable only redirects reads. The `backlight on/off` writes go through `sudo`, which the tests always fake. `laptopctl` runs the helpers by absolute path under `/usr/local/libexec`, so no fake can replace them. A test that would run an installed helper must skip when the helper exists, as S13 does. Keep the `swapon` fake: without a `swapon` on `PATH`, `--all` runs `/usr/sbin/swapon` or `/sbin/swapon` by absolute path, or reads the real `/proc/swaps`, and so shows the host's swap.
- `test_desktop.py` puts fake `sudo` and `systemctl` in front of the inherited `PATH`.
- `test_ram.py` and `test_storage.py` load the Python helpers and replace their subprocess, systemd and sudo calls with mocks. `test_ram.py` keeps its state files in a temporary directory, and `test_storage.py` reads quota fixtures.

## Do not

- Do not run `laptopctl` or its helpers to check a change, on this VPS or anywhere else. Use `./check`. These actions change state:
  - `gui on` and `gui off` start or stop the display manager, and `gui off` ends the desktop session.
  - `rdp on` and `rdp off` start or stop KRdp or xrdp.
  - `boot gui` and `boot headless` change the default boot target.
  - `backlight on` and `backlight off` write `/sys`.
  - `kill` terminates a login session.
  - `ram set`, `ram boost` and `ram restore` change systemd slice limits as root.
  - `storage set` and `storage remove` change disk quotas as root.
  - `laptopctl-ram _expire` is internal: a boost's timer runs it as root to restore the caps. Never run it by hand.

  The `status` forms are read-only. When the caller is not root, `laptopctl storage` and `storage status` still run the storage helper again through `sudo`, which can ask for a password.
- Do not connect to the laptop or run commands on it unless the user asks. Do not change SSH, Tailscale or sshd settings from this repo.
- The installed copies (`~/.local/bin/laptopctl`, `/usr/local/libexec/laptopctl-ram`, `/usr/local/libexec/laptopctl-storage`) are separate from the checkout. They are installed on this VPS as well as on the laptop. Reinstall only when the user asks. When a boost expires, its systemd timer runs the installed RAM helper as root. The helper and its directory must stay root-owned and not writable by other users.
- The primary checkout may hold uncommitted work. Work in a worktree, and keep edits to `laptopctl-ram` small so they merge with it.
