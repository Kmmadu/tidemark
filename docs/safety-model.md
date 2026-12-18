# Safety model

Tidemark touches production network gear, so most of its code exists to refuse. This page says what it refuses, and what it does not protect against.

## Restore

Restore is limited to Cisco IOS, and every step below must pass or nothing is sent.

1. **Plan first.** `restore-plan` (or the wizard) reads the target snapshot from git, checks its hash against the database, compares it with the device's current configuration and produces the exact commands, the expected result and a list of risk flags. It sends nothing.
2. **Refusals at planning time.** No plan is made for: a profile that is not on the restore allowlist, a snapshot taken with redaction on (it holds placeholders, not secrets), a snapshot that is itself a pre-restore snapshot, or a current configuration that is redacted.
3. **Typed confirmation.** To apply, you type `<device>@<snapshot id>` (with `+rm` if the plan removes lines) and acknowledge every high-risk flag by code. The CLI also needs the plan hash, and `ALLOW_RESTORE=true` in the environment.
4. **One restore per device at a time.** A lock per device is taken before anything else.
5. **Unresolved attempts block.** If an earlier restore on this device ended `unverified` (commands were sent and the outcome is uncertain), you must inspect the device and acknowledge that attempt first.
6. **Staleness check.** The device is read live. If its configuration no longer matches the plan, the restore stops and asks for a new plan.
7. **Audit row, then a second read.** An attempt row is written. The device is read again; that read must match the first one, or the restore stops with nothing sent. That second read becomes the **pre-restore snapshot**, the way back.
8. **Apply, command by command.** After each command the output is checked for the profile's error patterns. A rejected command stops the loop; the attempt is `unverified`.
9. **Verify before saving.** The running configuration is read back and compared with the expected result. Only if it matches does Tidemark run `write memory`. If it does not, the startup configuration is untouched: reloading the device returns to the pre-restore state.
10. **Never retried automatically** after a partial restore.

What the attempt outcomes mean: `failed` means nothing was sent; `unverified` means something was sent and the result is uncertain; `success` means verified and saved.

## Login lockout

Many devices share one credential, and network gear locks accounts after a few bad logins. A backup run therefore treats the first device on each credential as a probe. Until one login succeeds, only that device tries. After two rejected logins, the other devices on that credential are skipped with a message, not attempted. A successful login lets the rest proceed in parallel.

If the probe never reports back, the others give up after a deadline and skip, rather than try anyway. Failing closed costs a retry; failing open could cost an account lockout.

Known cost: if several devices on one credential are unreachable, they are probed one at a time.

## Secrets

- **Credentials** are in the system keyring or an encrypted file, never in the database, the git repository, the logs or error messages. Error messages for a missing credential do not name it.
- **`store_raw` on (the default)** stores configurations as the device returned them, secrets included. The data folder is as sensitive as the devices.
- **`store_raw` off** replaces secrets with a fixed marker before the text is hashed or written. This is implemented for Cisco IOS and MikroTik RouterOS. For every other vendor Tidemark **refuses to back up** with `store_raw` off, before contacting the device, because it cannot hide that vendor's secrets.
- A redacted snapshot can never be restored, because restoring it would set real secrets to the marker.
- **The device-wide `custom` profile is disabled.** It ran a user-typed command with no validation.

## Environment variables

`TIDEMARK_USER` and `TIDEMARK_PASS` are accepted only with `--use-env-credentials` (CLI) or when both are set for the GUI, as an explicit opt-in. A passphrase for the encrypted credential file is never read from the environment.

## What this does not cover

- A device that lies: if it returns a configuration that passes validation but is wrong, Tidemark stores it.
- Secrets in vendors other than Cisco IOS and MikroTik RouterOS when `store_raw` is on, and secret formats the redaction rules do not know.
- Someone with access to your user account: they can read the data folder and the keyring.
- Restore on any vendor but Cisco IOS, and restore against physical hardware: the restore path is covered by automated tests with a faked device, not yet by a real router.
- Scheduled runs and alerts do not exist yet, so there is nothing watching between manual backups.

Report a vulnerability as described in [SECURITY.md](../SECURITY.md).
