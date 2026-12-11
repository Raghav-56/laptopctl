# AGENTS.md

`laptopctl` is a Bash controller for desktop, remote-access and hardware state on a systemd Linux laptop. `laptopctl-ram` and `laptopctl-storage` are Python helpers that run as root through sudo. README.md documents every command.

## Test

```bash
./check
```

`./check` runs Bash and POSIX syntax checks, ShellCheck when it is installed, and every `test_*.py`. The tests use fake commands on a restricted `PATH`, a fake `sudo` and a fixture `/sys` and `/proc` tree (`LAPTOPCTL_HOST_ROOT`), so they are safe on any machine. CI runs `./check` on Ubuntu 22.04 and 24.04.

## Do not

- Do not run `laptopctl` or its helpers to check a change, on this VPS or anywhere else. Use `./check`. `gui off` stops the display manager and ends the desktop session. `boot` changes the default boot target. `kill` terminates a login session. `backlight` writes `/sys`. `ram` and `storage` change systemd slice limits and disk quotas as root.
- Do not connect to the laptop or run commands on it unless the user asks. Do not change SSH, Tailscale or sshd settings from this repo.
- The installed copies (`~/.local/bin/laptopctl`, `/usr/local/libexec/laptopctl-ram`, `/usr/local/libexec/laptopctl-storage`) are separate from the checkout. They are installed on this VPS as well as on the laptop. Reinstall only when the user asks. The RAM helper must stay root-owned because systemd timers call it to restore caps.
- The primary checkout may hold uncommitted work. Work in a worktree, and keep edits to `laptopctl-ram` small so they merge with it.
