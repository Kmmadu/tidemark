# Architecture

Tidemark is a Python package with a headless core. The GUI and the CLI are two front ends on the same engine.

```
tidemark/
  core/      what the app does; no GUI code
  store/     where it keeps things: SQLite, git, credentials, locks
  cli/       the `tidemark` command
  gui/       the PySide6 desktop app (`tidemark-gui`)
  profiles/  one YAML file per vendor
  daemon/    reserved for the scheduler; empty in v0.1
```

## Layers and the rules between them

- `core` does not import PySide6. It holds the SSH driver, vendor profiles, the backup engine, normalisation, redaction, the restore planner and applier, and the login-lockout breaker.
- `store` does not import PySide6 or the CLI. It holds the SQLite repositories, the git config repository, both credential stores, the per-device lock and the runners that tie the engine to persistence.
- `cli` and `gui` import `core` and `store`. Neither contains logic the other needs.
- **One exception, on purpose to document:** `core/restore.py` imports the store (database, git repository, device lock, attempt audit table), because applying a restore must write its own audit trail while holding the device lock. Everything else in `core` is store-free.
- Workers never prompt. Backups run on worker threads, and a worker that needs a credential fails with "locked" instead of asking. Only the GUI's main thread (or the CLI's own prompt) may ask for a passphrase, and an AST test fails the build if `getpass` or `input()` appears under `tidemark/gui`.

## A backup, step by step

1. Ask the login-lockout breaker for a ticket for the device's credential name (`credential_ref`). It may say go, wait, or skip. This comes first so that a skipped device never touches the credential store.
2. Resolve the credential through the store. A locked store is reported, never prompted for from a worker.
3. Refuse early, without contacting the device, if the profile is disabled or redaction is required but not available for that vendor.
4. Fetch the configuration over SSH with Netmiko.
5. Validate the output against the profile's rules (minimum length, patterns that mean the device printed an error).
6. Normalise it: strip volatile lines such as timestamps so diffs show real changes.
7. Redact, only if `store_raw` is off.
8. Hash that exact text.
9. Write it and commit to the git repository only if the hash differs from the last snapshot.
10. Record the run in SQLite.

Redaction runs before hashing so that a stored hash always describes the stored text.

## Storage

SQLite (`tidemark.db`, write-ahead logging, forward-only migrations in `store/db.py`):

| Table | Holds |
|---|---|
| `devices` | inventory |
| `runs` | one row per backup attempt, with status and error |
| `snapshots` | one row per stored configuration, with its git commit |
| `restore_attempts`, `restore_attempt_acks` | the audit trail of every restore |
| `settings` | app settings, including `store_raw` |
| `credential_refs` | which credential names exist and which backend holds them (never the secrets) |

Configurations themselves live in a git repository, one directory per device. A device name becomes a directory name, so names are validated wherever they turn into a path: no `/`, no leading `.`, no `..`, no trailing newline.

A database trigger refuses to delete a device that has restore attempts, so the audit trail cannot be erased by a delete or by a race between two processes.

## Credentials

Two backends, chosen on first use and then remembered: the system keyring, or a file encrypted with Fernet using a scrypt-derived key (`credentials.enc`, mode 0600). Tidemark does not fall back silently from one to the other. A passphrase from an environment variable is refused.

## Vendor profiles

A profile is a YAML file that says how to talk to a vendor: the Netmiko device type, the fetch commands, how to recognise an error page, which lines are volatile, and whether restore is supported. Profiles in `~/.config/tidemark/profiles/` override bundled ones by id.

A profile saying `restore: cli_delta` is not enough to enable restore. The apply code is written for Cisco IOS, so restore also requires the profile id to be in `RESTORE_SUPPORTED_PROFILES` (`core/restore.py`).

## Tests

Tests use the real database, git repository and GUI code. Only the device (Netmiko and the live fetch) is faked. Where a guard matters, a test removes the guard and expects a failure. The suite runs with `QT_QPA_PLATFORM=offscreen`; CI fails if the GUI tests are skipped instead of run.
