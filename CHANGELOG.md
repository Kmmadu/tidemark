# Changelog

## Unreleased

Removed
- The old AutoConfigBackup Flask app (`legacy/`). Its last commit is tagged `legacy-final`. Importing an old `devices.yaml` still works.

## 0.2.1 - 2026-12-20

Added
- A Debian package, `packaging/deb/build.sh`, that installs with `sudo apt install ./tidemark_<version>_all.deb`: commands on the PATH, an app-menu entry with the logo, and a private Python environment in `/opt/tidemark`.

Changed
- The `gui` extra now installs `PySide6-Essentials` instead of the full `PySide6` (about 300 MB instead of 740 MB). Tidemark uses only modules that Essentials includes.

## 0.2.0 - 2026-12-19

Added
- Export snapshot: a button on the History page and `tidemark export DEVICE [--snapshot ID] [-o FILE]` save any stored snapshot as a file (`.rsc` for MikroTik, `.cfg` otherwise), readable only by you. For MikroTik the message says how to load it with `/import`. Snapshots saved with secrets removed are refused unless you confirm.
- Desktop alert when an automatic backup fails or cannot start, listing the devices and a short reason with secrets removed. A warning sound plays with it. Turn the notification and the sound on or off, and send a test, in Settings. Needs `notify-send` (package `libnotify-bin`); the sound uses `canberra-gtk-play`, `paplay` or `pw-play`.
- Settings page: an Automatic backups section with an on/off switch and a time of day. The Dashboard shows the schedule and the next backup. Not available in demo mode, or while credentials are in the encrypted file.
- `tidemark schedule install --time HH:MM | remove | status`: a daily backup through a systemd user timer. A missed run happens at the next start.
- `tidemark backup --all --unattended`: never prompts; uses the system keyring, or the encrypted file only through `TIDEMARK_PASSPHRASE_FILE`. The plain `TIDEMARK_PASSPHRASE` variable is ignored in this mode.

Changed
- `tidemark backup` prints a failed-device line instead of a traceback when a credential cannot be read.

## 0.1.0 - 2026-12-19

First release. A native rewrite of AutoConfigBackup.

Added
- Desktop app (PySide6) and CLI: device inventory, backup, history, diff.
- Snapshots stored in a local git repository; unchanged backups add nothing.
- Cisco IOS restore: plan, risk flags, typed confirmation, pre-restore snapshot, verify-before-save, an audit table of every attempt.
- Login-lockout breaker: a rejected credential stops further attempts on devices that share it.
- Redaction for Cisco IOS and MikroTik RouterOS; backups for other vendors refuse to run with `store_raw` off.
- Redesigned desktop interface: teal-accent light and dark themes that follow the system, sidebar with icons, summary cards, status badges, a per-device action menu, searchable history, empty states.
- `tidemark-gui --install-desktop` adds the Tidemark name and icon to the Linux dock and app menu.
- A result line after Backup now says whether a new snapshot was saved or nothing changed.

Fixed
- RouterOS 7 export headers carry a timestamp that changes on every export; it is now ignored, so unchanged devices are reported as unchanged (found on a real CHR, RouterOS 7.21.5).
- Adding a device with a name already in use shows a plain message instead of a database error.
- Manage credentials no longer raises when there is no credential file (demo mode, environment credentials, keyring).
- Credential storage in the system keyring or an encrypted file; the GUI asks to unlock, workers never prompt.
- `--demo` mode with fake devices in a throwaway folder.

Safety decisions in this release
- Restore is limited to `cisco_ios` by an allowlist in the code, checked when planning and again when applying.
- The two live reads taken during a restore must match, or nothing is sent.
- A device with restore history cannot be deleted (enforced by the database); disable it instead.
- The `custom` profile is disabled: it ran a user-typed command with no validation.
- Device names are checked wherever they become a path; `..` and leading dots are refused.

Fixed
- The built package now includes the vendor profiles. Earlier builds installed without them.

Known limits are listed in the README.
