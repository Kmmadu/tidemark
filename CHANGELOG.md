# Changelog

## 0.1.0 (unreleased)

First release. A native rewrite of AutoConfigBackup.

Added
- Desktop app (PySide6) and CLI: device inventory, backup, history, diff.
- Snapshots stored in a local git repository; unchanged backups add nothing.
- Cisco IOS restore: plan, risk flags, typed confirmation, pre-restore snapshot, verify-before-save, an audit table of every attempt.
- Login-lockout breaker: a rejected credential stops further attempts on devices that share it.
- Redaction for Cisco IOS and MikroTik RouterOS; backups for other vendors refuse to run with `store_raw` off.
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
