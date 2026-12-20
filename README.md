# Tidemark

[![CI](https://github.com/Kmmadu/tidemark/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Kmmadu/tidemark/actions/workflows/ci.yml)

A Linux desktop app and command-line tool that backs up network device configurations over SSH, shows exactly what changed between any two backups, and restores an earlier one with guard rails.

Everything runs on your machine. There is no server, no account and no cloud service.

![Tidemark dashboard](docs/images/dashboard.png)

![Tidemark device inventory](docs/images/devices.png)

![Tidemark history and diff](docs/images/history-diff.png)

## What it does today (v0.1)

- **Back up** devices on demand, one or all, from the GUI or the CLI.
- **Keep history.** Every change is stored as a snapshot in a local git repository. A backup that finds no change adds no new snapshot.
- **Diff** any two snapshots. Volatile lines such as timestamps are normalised away so diffs show real changes.
- **Restore** an earlier snapshot to a **Cisco IOS** device: a plan you can read first, risk warnings, a typed confirmation, a pre-restore snapshot, verification, and `write memory` only after verification passes.
- **Protect your accounts.** After two rejected logins on a credential, Tidemark stops trying it on the other devices that share it, so a wrong password cannot lock out a fleet.
- **Keep secrets out of storage if you ask.** With `store_raw` off (Settings page), secrets are replaced by a marker before anything is hashed or written (Cisco IOS and MikroTik RouterOS only; see Limits).

## Export a backup to a file

In **History**, select a snapshot and press **Export snapshot…**, or from the command line:

```
tidemark export chr-lab                  # the latest snapshot
tidemark export chr-lab --snapshot 5 -o chr-lab.rsc
```

For MikroTik the file is an `/export terse` script. Upload it to the router (Winbox: Files) and run `/import file-name=chr-lab.rsc verbose=yes` in a terminal. RouterOS leaves passwords and keys out of exports, so set those again afterwards, and ports named in the file must exist on the new board. The file is readable only by you.

## Daily backups

Turn them on in **Settings → Automatic backups**, or from the command line:

```
tidemark schedule install --time 02:30
tidemark schedule status
tidemark schedule remove
```

This installs a systemd **user** timer that runs `tidemark backup --all --unattended` every day. Tidemark does not stay running in between. If the computer was off at that time, the backup runs at the next start.

A scheduled run cannot ask for a password, so it needs credentials it can read by itself:

- **System keyring** (the default): works while you are logged in and the keyring is unlocked.
- **Encrypted file**: add `--passphrase-file PATH` to `schedule install`, where PATH is a file only you can read (`chmod 600`). The passphrase is not stored in the timer, only the file's path. If you do not want that file on disk, use the keyring.

**Alerts.** If an automatic backup fails, or cannot start (for example the keyring is locked), Tidemark shows a desktop notification naming the devices and a short reason. Turn this on or off, and send a test notification, in Settings. It needs `notify-send` (`sudo apt install libnotify-bin` on Ubuntu).

Failures also show in the run history and make the command exit with status 1. `journalctl --user -u tidemark-backup` shows the output of past runs.

## What it does not do yet

- No always-running background process. Daily backups use a systemd timer instead (see above).
- No email or Slack alerts. Failed automatic backups only produce a desktop notification.
- Restore works for **Cisco IOS only**. Other vendors can be backed up and diffed but not restored.
- Redaction covers Cisco IOS and MikroTik RouterOS only. For the other vendors, Tidemark **refuses to back up** when `store_raw` is off, rather than store secrets it cannot hide.
- The `custom` profile (a user-typed fetch command) is disabled.
- Linux only.

## Install

**Ubuntu and Debian (recommended).** Download `tidemark_<version>_all.deb` from the [latest release](https://github.com/Kmmadu/tidemark/releases/latest), then:

```
sudo apt install ./tidemark_0.2.1_all.deb
```

This puts `tidemark` and `tidemark-gui` on your PATH and adds Tidemark, with its logo, to your app menu. It needs Python 3.11 or newer (Ubuntu 24.04 or later) and an internet connection while installing, because it downloads its Python libraries into a private folder, `/opt/tidemark`. Removing it with `sudo apt remove tidemark` deletes that folder and leaves your devices, backups and credentials untouched.

**From a clone** (for development), Python 3.11 or newer:

```
git clone https://github.com/Kmmadu/tidemark.git
cd tidemark
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[gui]'
```

Leave out `[gui]` for the command line only. On some systems Qt needs `libxcb-cursor0` (Debian and Ubuntu: `sudo apt install libxcb-cursor0`).

Try the interface with no devices:

```
tidemark-gui --demo
```

Demo mode uses a throwaway folder and fake devices. It never touches your real data and never opens an SSH connection.

To get the Tidemark name and logo in your dock and app menu on Linux, run `tidemark-gui --install-desktop` once, then restart the app.

## Quick start (command line)

```
tidemark init
tidemark credentials set default            # asks for a username and password
tidemark device add lab-r1 --host 192.0.2.10 --profile cisco_ios
tidemark backup --device lab-r1
tidemark history --device lab-r1
tidemark diff lab-r1 --from 1 --to 2
```

The full command reference is in [docs/cli.md](docs/cli.md). Restore is deliberately two steps and is off until you enable it:

```
tidemark restore-plan lab-r1 --snapshot 1
ALLOW_RESTORE=true tidemark restore-apply lab-r1 --snapshot 1 \
    --plan-hash <hash> --confirm lab-r1@1
```

Always try restore on a lab device first.

## Where your data lives

| What | Where |
|---|---|
| Inventory, run history, audit trail | `~/.local/share/tidemark/tidemark.db` |
| Config snapshots (a git repository) | `~/.local/share/tidemark/configs/` |
| Credentials | your system keyring, or an encrypted file in `~/.config/tidemark/` |

Saved configurations can contain secrets unless `store_raw` is off. Treat the data folder as sensitive.

## Safety model

How restore, the login-lockout breaker and redaction work, and what they do not cover, is in [docs/safety-model.md](docs/safety-model.md). How the code is organised is in [docs/architecture.md](docs/architecture.md).

## Supported devices

| Profile | Backup and diff | Restore | Redaction |
|---|---|---|---|
| `cisco_ios` | yes | yes | yes |
| `mikrotik_routeros` | yes | no | yes |
| `cisco_nxos`, `cisco_asa`, `arista_eos`, `juniper_junos`, `fortinet`, `huawei`, `ubiquiti_edgeswitch`, `linux_generic` | profile included, not exercised on real hardware | no | no |

Vendors are small YAML files in `tidemark/profiles/`. "Tested" here means automated tests with a faked device run on every push. A MikroTik CHR integration test exists and is run by hand (`tests/test_integration_chr.py`). Restore has not been run against physical Cisco hardware.

## Development

```
pip install -e '.[dev,gui]'
ruff check tidemark tests
QT_QPA_PLATFORM=offscreen pytest
```

CI runs the suite on Python 3.11, 3.12 and 3.13, fails if the GUI tests were skipped instead of run, and builds the wheel to check that the vendor profiles are in it.

## History

Tidemark replaces AutoConfigBackup, an earlier Flask web dashboard. That code is no longer in this repository. The last commit that contains it is tagged `legacy-final` (`git checkout legacy-final`). It has known security problems, so do not run it on a real network.

## Author

Kingsley Mmadubugwu, network engineer, Lagos.

## Licence

MIT. See [LICENSE](LICENSE).
