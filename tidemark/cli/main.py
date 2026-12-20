"""
tidemark.cli.main
─────────────────
Command line interface for Tidemark.

Commands
────────
  tidemark init
  tidemark device add NAME [flags] | list
                   edit NAME [flags]
                   remove NAME [--yes]
                   enable NAME | disable NAME
  tidemark backup [--all | --device NAME] [--use-env-credentials]
  tidemark history --device NAME
  tidemark diff DEVICE [--from ID --to ID]
  tidemark import-yaml PATH
  tidemark credentials status | set-backend {keyring|file}
            | migrate-keyring-to-file | migrate-file-to-keyring
            | change-passphrase | reindex
            | set REF | list | delete REF | check
  tidemark restore-plan DEVICE [--snapshot ID] [--allow-removals]
                         [--use-env-credentials]
  tidemark restore-apply DEVICE --plan-hash HASH --confirm TOKEN
                         [--ack CODE ...] [--allow-removals]
                         [--acknowledge-unverified ID ...]
                         [--use-env-credentials]
  tidemark restore resolve ATTEMPT_ID --note TEXT
  tidemark --version

Exit codes
──────────
  0 success, 1 runtime error, 2 usage error.

Credentials
───────────
By default `backup`, `restore-plan` and `restore-apply` resolve each
device's `credential_ref` through the configured `CredentialStore`
(keyring or encrypted file), wrapped in ``StoreCredentialProvider`` so
``resolve_credentials`` receives ``Credentials``, not a tuple.
`--use-env-credentials` opts into the
legacy `TIDEMARK_USER` / `TIDEMARK_PASS` (or getpass) path instead,
wrapped in a `StaticCredentialProvider`.

`credentials set <ref>` prompts twice for the password and confirms
before overwriting. `credentials check` is the authority on whether
each device's ref actually resolves — `list` reads only the index hint.

Password prompts use ``getpass.getpass`` when stdin is a terminal, and
fall back to plain ``input`` when stdin is piped (CI, tests, scripts).
``getpass.getpass`` on Unix opens ``/dev/tty`` and ignores piped stdin,
which would otherwise hang any scripted invocation.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from tidemark import __version__
from tidemark.core.credentials import (
    CredentialError,
    CredentialNotFound,
    CredentialProvider,
    StaticCredentialProvider,
    read_credentials,
    resolve_credentials,
)
from tidemark.core.engine import OTHER, AuthFailureTracker
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.redact import redact
from tidemark.core.restore import (
    CommandRejectedError,
    FailedLiveFetchError,
    RestoreConfirmationError,
    RestoreError,
    RestoreModeError,
    RestorePlanStaleError,
    SnapshotIntegrityError,
    UnverifiedAttemptError,
    apply_restore,
    plan_restore,
)
from tidemark.core.restore_risk_ios import Severity
from tidemark.daemon import notify, schedule
from tidemark.store import export as export_mod
from tidemark.store.credentials import (
    CredentialStore,
    CredentialStoreFactory,
    CredentialStoreUnavailable,
    EncryptedFileStore,
    FilePassphraseProvider,
    InteractivePassphraseProvider,
    KeyringStore,
    StoreCredentialProvider,
    WrongPassphrase,
    passphrase_provider_from_env,
    probe_keyring,
    reconcile,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.importer import ImportError_, import_legacy_yaml
from tidemark.store.locks import DeviceLockedError
from tidemark.store.paths import Paths, default_paths
from tidemark.store.repositories import (
    CredentialRefsRepo,
    DeviceHasRestoreHistory,
    DeviceRepo,
    InvalidDeviceFieldError,
    InvalidDeviceNameError,
    RunRepo,
    SettingsRepo,
    SnapshotRepo,
)
from tidemark.store.restore_attempts import AttemptOutcome, RestoreAttemptsRepo
from tidemark.store.service import backup_and_persist, record_failed_run

logger = logging.getLogger(__name__)


# ── Shared context ─────────────────────────────────────────────────────────

class _Context:
    def __init__(self, paths: Paths) -> None:
        self.paths = paths
        self.db = Database(paths.db_path)
        migrate(self.db)

    def close(self) -> None:
        self.db.close()

    def open_credential_store(self, *, unattended: bool = False) -> CredentialStore:
        factory = CredentialStoreFactory(self.paths.config_dir, self.db)
        if unattended:
            return _open_unattended_store(factory)
        provider = passphrase_provider_from_env() or InteractivePassphraseProvider()
        return factory.open(passphrase_provider=provider)

    def open_credential_store_factory(self) -> CredentialStoreFactory:
        return CredentialStoreFactory(self.paths.config_dir, self.db)

    def open_credential_store_or_none(self) -> CredentialStore | None:
        """Open the store, or return None with a warning if it can't.

        Used by commands that need a provider but should fall back gracefully
        (e.g. `backup` with `--use-env-credentials`).
        """
        try:
            return self.open_credential_store()
        except CredentialStoreUnavailable as exc:
            _warn(str(exc))
            return None


# ── Formatting helpers ─────────────────────────────────────────────────────

def _fmt_utc(iso: str) -> str:
    return iso.replace("T", " ")[:19]


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _warn(msg: str) -> None:
    print(f"[tidemark] {redact(msg)}", file=sys.stderr)


def _prompt_password(prompt: str) -> str:
    """Prompt for a password.

    Prefers ``getpass`` when stdin is a terminal (the usual interactive
    case, so the password does not echo). Falls back to ``input`` when
    stdin is not a tty — piped stdin, CI, or a test harness — so the CLI
    is scriptable. ``getpass.getpass`` on Unix opens ``/dev/tty`` and
    ignores piped stdin, which would hang any scripted invocation.
    """
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt)
    return input(prompt)


def _require_restore_allowed() -> bool:
    if os.getenv("ALLOW_RESTORE", "false").lower() != "true":
        _warn(
            "restore-apply is disabled. Set ALLOW_RESTORE=true to enable. "
            "(restore-plan works without this.)"
        )
        return False
    return True


def _open_unattended_store(factory: CredentialStoreFactory) -> CredentialStore:
    """Open the credential store for a run nobody is watching.

    Never prompts. The system keyring is used as is. The encrypted file is
    used only when ``TIDEMARK_PASSPHRASE_FILE`` names a mode-0600 file; the
    plain ``TIDEMARK_PASSPHRASE`` variable is ignored here because it shows
    up in process listings.
    """
    passfile = os.getenv("TIDEMARK_PASSPHRASE_FILE")
    provider = FilePassphraseProvider(Path(passfile)) if passfile else _NoPrompt()
    store = factory.open(passphrase_provider=provider)
    if store.kind == "file" and not passfile:
        raise CredentialStoreUnavailable(
            "unattended runs cannot unlock the encrypted credential file: "
            "there is nobody to type the passphrase. Use the system keyring "
            "(tidemark credentials set-backend keyring, then "
            "tidemark credentials migrate-file-to-keyring), or point "
            "TIDEMARK_PASSPHRASE_FILE at a mode-0600 file."
        )
    return store


class _NoPrompt:
    def __call__(self) -> str:
        raise CredentialStoreUnavailable("no passphrase available for an unattended run")


def _provider_from_flag(
    ctx: _Context, use_env: bool, *, unattended: bool = False,
) -> CredentialProvider:
    """Return the credential provider for this invocation.

    Default: the store wrapped in ``StoreCredentialProvider`` — the store's
    own ``get`` returns a tuple and does not satisfy ``CredentialProvider``.
    With `use_env=True`: a StaticCredentialProvider wrapping env/getpass.

    Raises CredentialStoreUnavailable if the store cannot be opened and
    `use_env` is False.
    """
    if use_env:
        return StaticCredentialProvider(read_credentials())
    store = ctx.open_credential_store(unattended=unattended)
    return StoreCredentialProvider(store)


# ── Commands: init / device / backup / history / diff / import-yaml ───────

def cmd_init(_args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        SettingsRepo(ctx.db).set("created_at", "m2b")
        ConfigRepo(paths.configs_git_dir)
        RestoreAttemptsRepo(ctx.db).sweep_stale()
    finally:
        ctx.close()
    print(f"initialised: {paths.data_dir}")
    print(f"config dir : {paths.config_dir}")
    print(f"state dir  : {paths.state_dir}")
    return 0


def cmd_device_add(args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        repo = DeviceRepo(ctx.db)
        if repo.get_by_name(args.name) is not None:
            _warn(f"device {args.name!r} already exists")
            return 1
        host = args.host or input("host: ").strip()
        profile_id = args.profile or input("profile id: ").strip()
        if not host or not profile_id:
            _warn("host and profile are required")
            return 1
        profiles = ProfileRegistry(user_profiles_dir=paths.user_profiles_dir)
        try:
            profiles.get(profile_id)
        except KeyError:
            _warn(f"unknown profile {profile_id!r}; known: {profiles.selectable_ids()}")
            return 1
        device = Device(
            name=args.name, host=host, port=int(args.port),
            profile_id=profile_id, credential_ref=args.credential_ref,
            group=args.group, enabled=not args.disabled,
        )
        try:
            repo.add(device)
        except (InvalidDeviceNameError, InvalidDeviceFieldError) as exc:
            _warn(str(exc))
            return 1
        print(f"added device {device.name} ({device.host}:{device.port}, "
              f"profile={device.profile_id})")
        return 0
    finally:
        ctx.close()


def cmd_device_list(_args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        devices = DeviceRepo(ctx.db).list()
        if not devices:
            print("(no devices)")
            return 0
        print(f"{'NAME':<24}{'HOST':<20}{'PORT':<6}{'PROFILE':<24}ENABLED")
        for d in devices:
            print(
                f"{d.name:<24}{d.host:<20}{d.port:<6}{d.profile_id:<24}"
                f"{'yes' if d.enabled else 'no'}"
            )
        return 0
    finally:
        ctx.close()

def cmd_device_edit(args: argparse.Namespace) -> int:
    """Edit a device's host, port, profile, group or credential_ref.

    Only fields whose flag is supplied are changed; the rest are copied from
    the on-disk row. This makes `tidemark device edit chr-lab --host 10.0.0.5`
    a safe, idempotent update that does not blank the other fields.
    """
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        repo = DeviceRepo(ctx.db)
        device = repo.get_by_name(args.name)
        if device is None:
            _warn(f"device {args.name!r} not found")
            return 1
        if args.host is not None:
            device.host = args.host
        if args.port is not None:
            device.port = int(args.port)
        if args.profile is not None:
            profiles = ProfileRegistry(
                user_profiles_dir=paths.user_profiles_dir)
            try:
                profiles.get(args.profile)
            except KeyError:
                _warn(
                    f"unknown profile {args.profile!r}; "
                    f"known: {profiles.selectable_ids()}"
                )
                return 1
            device.profile_id = args.profile
        if args.group is not None:
            device.group = args.group or None
        if args.credential_ref is not None:
            device.credential_ref = args.credential_ref
        try:
            repo.update(device)
        except (InvalidDeviceNameError, InvalidDeviceFieldError) as exc:
            _warn(str(exc))
            return 1
        print(
            f"updated device {device.name} ({device.host}:{device.port}, "
            f"profile={device.profile_id})"
        )
        return 0
    finally:
        ctx.close()


def cmd_device_remove(args: argparse.Namespace) -> int:
    """Remove a device. Refused if it has restore history; use disable instead."""
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        repo = DeviceRepo(ctx.db)
        device = repo.get_by_name(args.name)
        if device is None:
            _warn(f"device {args.name!r} not found")
            return 1
        if not args.yes:
            try:
                answer = input(
                    f"Remove device {device.name!r}? Run rows and snapshot rows "
                    f"will be removed; git history is kept. [y/N]: "
                ).strip().lower()
            except EOFError:
                # No terminal (cron, a pipe, CI). Never guess a yes.
                _warn("no terminal to confirm on; pass --yes to remove without asking")
                return 1
            if answer != "y":
                print("cancelled")
                return 1
        try:
            repo.delete(device.id or 0)
        except DeviceHasRestoreHistory as exc:
            _warn(str(exc))
            _warn(f"to stop using it: tidemark device disable {device.name}")
            return 1
        print(f"removed device {device.name!r}")
        return 0
    finally:
        ctx.close()


def cmd_device_enable(args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        repo = DeviceRepo(ctx.db)
        device = repo.get_by_name(args.name)
        if device is None:
            _warn(f"device {args.name!r} not found")
            return 1
        if device.enabled:
            print(f"device {device.name!r} already enabled")
            return 0
        device.enabled = True
        repo.update(device)
        print(f"enabled device {device.name!r}")
        return 0
    finally:
        ctx.close()


def cmd_device_disable(args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        repo = DeviceRepo(ctx.db)
        device = repo.get_by_name(args.name)
        if device is None:
            _warn(f"device {args.name!r} not found")
            return 1
        if not device.enabled:
            print(f"device {device.name!r} already disabled")
            return 0
        device.enabled = False
        repo.update(device)
        print(f"disabled device {device.name!r}")
        return 0
    finally:
        ctx.close()

def _alert_failures(db: Database, failures: list[tuple[str, str]]) -> None:
    """Tell the person, on the desktop, that an unattended run failed."""
    if not notify.alerts_enabled(db):
        return
    title, text = notify.summarise_failures(failures)
    if not notify.send_desktop(title, text):
        _warn("could not show a desktop notification (is notify-send installed?)")
    if notify.sound_enabled(db) and not notify.play_sound():
        _warn("could not play the alert sound (is canberra-gtk-play or paplay installed?)")


def cmd_backup(args: argparse.Namespace) -> int:
    if not args.all and not args.device:
        _warn("specify --all or --device NAME")
        return 2
    if args.all and args.device:
        _warn("--all and --device are mutually exclusive")
        return 2

    unattended = bool(getattr(args, "unattended", False))
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        device_repo = DeviceRepo(ctx.db)
        if args.all:
            devices = device_repo.list(enabled_only=True)
            if not devices:
                _warn("no enabled devices to back up")
                return 1
        else:
            device = device_repo.get_by_name(args.device)
            if device is None:
                _warn(f"device {args.device!r} not found")
                return 1
            devices = [device]

        profiles = ProfileRegistry(user_profiles_dir=paths.user_profiles_dir)
        config_repo = ConfigRepo(paths.configs_git_dir)

        try:
            provider = _provider_from_flag(
                ctx, args.use_env_credentials, unattended=unattended,
            )
        except (CredentialStoreUnavailable, CredentialError, OSError) as exc:
            _warn(str(exc))
            if unattended:
                _alert_failures(ctx.db, [("all devices", f"could not start: {exc}")])
            return 1
        if unattended:
            print(f"tidemark backup (unattended) {datetime.now(UTC):%Y-%m-%d %H:%M:%S} UTC")

        # One auth-failure tracker for the whole loop. Before each device we
        # ask it whether to proceed (``begin``); after two auth failures on
        # one ref the remaining devices of that ref are skipped here, with a
        # FAILED run row. Different refs do not trip each other. The tracker
        # is per invocation, not persisted. Each device's ticket is released
        # in a ``finally`` so no exit leaves it held.
        auth_tracker = AuthFailureTracker()

        counts = {"OK": 0, "UNCHANGED": 0, "FAILED": 0}
        failures: list[tuple[str, str]] = []
        for device in devices:
            ticket = auth_tracker.begin(device.credential_ref or "default")
            if not ticket.proceed:
                counts["FAILED"] += 1
                msg = ticket.skip_message()
                failures.append((device.name, msg))
                now = datetime.now(UTC)
                record_failed_run(
                    ctx.db, device,
                    started_at_utc=now, finished_at_utc=now, error=msg,
                )
                print(f"[SKIPPED]    {device.name:<24}{redact(msg)}")
                continue
            try:
                try:
                    credentials = resolve_credentials(device, provider)
                except (CredentialError, OSError) as exc:
                    counts["FAILED"] += 1
                    failures.append((device.name, str(exc)))
                    print(f"[FAILED]     {device.name:<24}{redact(str(exc))}")
                    continue
                try:
                    result = backup_and_persist(
                        device, profiles.get(device.profile_id),
                        credentials, ctx.db, config_repo,
                        state_dir=paths.state_dir, retries=1,
                        auth_ticket=ticket,
                    )
                except DeviceLockedError as exc:
                    counts["FAILED"] += 1
                    failures.append((device.name, str(exc)))
                    print(f"[BUSY]       {device.name:<24}{redact(str(exc))}")
                    continue
                except Exception as exc:  # noqa: BLE001
                    counts["FAILED"] += 1
                    failures.append((device.name, str(exc)))
                    print(f"[FAILED]     {device.name:<24}{redact(str(exc))}")
                    continue
                if result.status is RunStatus.SUCCESS:
                    counts["OK"] += 1
                    print(f"[OK]         {device.name:<24}new snapshot")
                elif result.status is RunStatus.UNCHANGED:
                    counts["UNCHANGED"] += 1
                    print(f"[UNCHANGED]  {device.name:<24}no config change")
                else:
                    counts["FAILED"] += 1
                    failures.append((device.name, result.error or "unknown"))
                    print(f"[FAILED]     {device.name:<24}{redact(result.error or 'unknown')}")
            finally:
                ticket.finish(OTHER)
        print(f"done: {counts['OK']} OK, {counts['UNCHANGED']} UNCHANGED, {counts['FAILED']} FAILED")
        if unattended and failures:
            _alert_failures(ctx.db, failures)
        return 0 if counts["FAILED"] == 0 else 1
    finally:
        ctx.close()


def cmd_schedule_install(args: argparse.Namespace) -> int:
    try:
        st = schedule.install(args.time, passphrase_file=args.passphrase_file)
    except schedule.ScheduleError as exc:
        _warn(str(exc))
        return 1
    print(f"scheduled: every day at {st.time} (computer time)")
    if st.next_run:
        print(f"next run: {st.next_run}")
    print("If the computer is off at that time, the backup runs at the next start.")
    return 0


def cmd_schedule_remove(_args: argparse.Namespace) -> int:
    try:
        removed = schedule.remove()
    except schedule.ScheduleError as exc:
        _warn(str(exc))
        return 1
    print("schedule removed" if removed else "no schedule was installed")
    return 0


def cmd_schedule_status(_args: argparse.Namespace) -> int:
    try:
        st = schedule.status()
    except schedule.ScheduleError as exc:
        _warn(str(exc))
        return 1
    if not st.installed:
        print("no schedule installed")
        return 0
    print(f"scheduled: every day at {st.time or 'unknown'}")
    print(f"timer enabled: {'yes' if st.enabled else 'no'}")
    if st.next_run:
        print(f"next run: {st.next_run}")
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    if not args.device:
        _warn("history requires --device NAME")
        return 2
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        device = DeviceRepo(ctx.db).get_by_name(args.device)
        if device is None:
            _warn(f"device {args.device!r} not found")
            return 1
        runs = RunRepo(ctx.db).list_for_device(device.id or 0, limit=20)
        if not runs:
            print(f"(no runs for {device.name})")
            return 0
        print(f"{'ID':<6}{'STARTED (UTC)':<22}{'STATUS':<12}{'SNAPSHOT':<10}ERROR")
        for run in runs:
            snap = str(run.snapshot_id) if run.snapshot_id is not None else "-"
            err = (run.error or "").replace("\n", " ")
            err = redact(err) or ""
            if len(err) > 80:
                err = err[:80] + "…"
            print(
                f"{run.id:<6}{_fmt_utc(run.started_at_utc.isoformat()):<22}"
                f"{run.status.value:<12}{snap:<10}{err}"
            )
        return 0
    finally:
        ctx.close()


def cmd_export(args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        device = DeviceRepo(ctx.db).get_by_name(args.device)
        if device is None:
            _warn(f"device {args.device!r} not found")
            return 1
        snaps = SnapshotRepo(ctx.db)
        if args.snapshot is not None:
            snap = snaps.get_by_id(args.snapshot)
            if snap is None or snap.device_id != device.id:
                _warn(f"snapshot {args.snapshot} not found for {device.name}")
                return 1
        else:
            snap = snaps.latest_for_device(device.id or 0)
            if snap is None:
                _warn(f"{device.name} has no snapshots yet")
                return 1
        dest = args.output or Path(
            export_mod.suggested_filename(device.name, snap, device.profile_id))
        try:
            out = export_mod.export_snapshot(
                ctx.db, ConfigRepo(paths.configs_git_dir), snap, dest,
                allow_redacted=args.allow_redacted, overwrite=args.force,
            )
        except export_mod.ExportError as exc:
            _warn(f"{exc}" + (" Use --force to replace it." if "already exists" in str(exc) else ""))
            return 1
        print(f"saved snapshot {snap.id} of {device.name} to {out} (readable only by you)")
        hint = export_mod.load_hint(device.profile_id)
        if hint:
            print(hint.replace("<name>", out.name))
        return 0
    finally:
        ctx.close()


def cmd_diff(args: argparse.Namespace) -> int:
    from tidemark.core.diffing import unified_diff

    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        device = DeviceRepo(ctx.db).get_by_name(args.device)
        if device is None:
            _warn(f"device {args.device!r} not found")
            return 1
        snap_repo = SnapshotRepo(ctx.db)
        if args.from_id is None and args.to_id is None:
            snaps = snap_repo.list_for_device(device.id or 0, limit=2)
            if len(snaps) < 2:
                _warn(f"need at least two snapshots for {device.name}")
                return 1
            to_snap, from_snap = snaps[0], snaps[1]
        else:
            if args.from_id is None or args.to_id is None:
                _warn("--from and --to must be provided together")
                return 2
            from_snap = snap_repo.get_by_id(args.from_id)
            to_snap = snap_repo.get_by_id(args.to_id)
            if from_snap is None or to_snap is None:
                _warn("--from/--to id not found")
                return 1
            if from_snap.device_id != device.id or to_snap.device_id != device.id:
                _warn("snapshot does not belong to that device")
                return 1
        try:
            config_repo = ConfigRepo(paths.configs_git_dir)
            old = (config_repo.current_content(device.name) or "").rstrip("\n")
            new = old
            if getattr(to_snap, "commit_sha", None):
                new = config_repo.read_at(to_snap.commit_sha, f"{device.name}/running.cfg").rstrip("\n")
            if getattr(from_snap, "commit_sha", None):
                old = config_repo.read_at(from_snap.commit_sha, f"{device.name}/running.cfg").rstrip("\n")
        except (OSError, Exception) as exc:
            _warn(f"cannot read snapshot: {exc}")
            return 1
        if old == new:
            print(f"no differences between snapshot {from_snap.id} and {to_snap.id}")
            return 0
        print(unified_diff(
            old, new,
            from_label=f"{device.name}#{from_snap.id}",
            to_label=f"{device.name}#{to_snap.id}",
        ))
        return 0
    finally:
        ctx.close()


def cmd_import_yaml(args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        try:
            imported = import_legacy_yaml(Path(args.path), DeviceRepo(ctx.db))
        except ImportError_ as exc:
            _warn(str(exc))
            return 1
        if not imported:
            print("no new devices imported")
        else:
            print(f"imported {len(imported)} device(s):")
            for d in imported:
                print(f"  - {d.name} ({d.host}:{d.port}, profile={d.profile_id})")
        return 0
    finally:
        ctx.close()


# ── Commands: credentials ─────────────────────────────────────────────────

def cmd_credentials_status(_args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        factory = ctx.open_credential_store_factory()
        configured = factory.get_configured_backend()
        env_override = os.getenv("TIDEMARK_CREDENTIAL_STORE", "").strip().lower()
        usable, reason = probe_keyring()
        file_path = paths.config_dir / "credentials.enc"
        print(f"backend configured  : {configured}")
        if env_override:
            print(f"env override        : {env_override}")
        print(f"keyring usable now  : {'yes' if usable else 'no'} ({reason})")
        print(f"file store exists   : {'yes' if file_path.exists() else 'no'}")
        if configured == "keyring" and not usable and not env_override:
            print("→ run from a desktop session, or migrate to the file store:")
            print("    tidemark credentials set-backend file")
            print("    tidemark credentials migrate-keyring-to-file")
        return 0
    finally:
        ctx.close()


def cmd_credentials_set_backend(args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        factory = ctx.open_credential_store_factory()
        factory.set_backend(args.backend)
        print(f"backend set to {args.backend}")
        return 0
    finally:
        ctx.close()


def cmd_credentials_migrate_k2f(_args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        factory = ctx.open_credential_store_factory()
        if factory.get_configured_backend() != "keyring":
            _warn("current backend is not keyring; run 'set-backend keyring' first")
            return 1
        usable, reason = probe_keyring()
        if not usable:
            _warn(f"keyring is not usable in this process ({reason})")
            return 1

        refs = CredentialRefsRepo(ctx.db).list() or ["default"]

        src = KeyringStore(ctx.db)
        dst = EncryptedFileStore(
            paths.config_dir / "credentials.enc",
            passphrase_provider_from_env() or InteractivePassphraseProvider(),
            ctx.db,
        )
        migrated = 0
        for ref in refs:
            try:
                u, p = src.get(ref)
            except CredentialNotFound:
                continue
            dst.set(ref, u, p)
            src.delete(ref)
            migrated += 1
            print(f"migrated ref {ref!r}")
        if migrated == 0:
            print("no credential refs found in keyring to migrate")
        factory.set_backend("file")
        print("backend set to file")
        return 0
    finally:
        ctx.close()


def cmd_credentials_migrate_f2k(_args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        factory = ctx.open_credential_store_factory()
        if factory.get_configured_backend() != "file":
            _warn("current backend is not file; run 'set-backend file' first")
            return 1
        provider = passphrase_provider_from_env() or InteractivePassphraseProvider()
        src = EncryptedFileStore(paths.config_dir / "credentials.enc", provider, ctx.db)
        dst = KeyringStore(ctx.db)

        refs = CredentialRefsRepo(ctx.db).list() or ["default"]
        payload = src._read_payload()  # internal, migration is privileged
        refs_from_file = list(payload.get("credentials", {}).keys())
        all_refs = sorted(set(refs) | set(refs_from_file))

        migrated = 0
        for ref in all_refs:
            try:
                u, p = src.get(ref)
            except CredentialNotFound:
                continue
            dst.set(ref, u, p)
            src.delete(ref)
            migrated += 1
            print(f"migrated ref {ref!r}")
        if migrated == 0:
            print("no credential refs found in file store to migrate")
        factory.set_backend("keyring")
        print("backend set to keyring")
        return 0
    finally:
        ctx.close()


def cmd_credentials_change_passphrase(_args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        file_path = paths.config_dir / "credentials.enc"
        if not file_path.exists():
            _warn(f"no file store at {file_path}")
            return 1
        old = _prompt_password("Current passphrase: ")
        new1 = _prompt_password("New passphrase: ")
        new2 = _prompt_password("Confirm new passphrase: ")
        if new1 != new2:
            _warn("passphrases do not match")
            return 1
        from tidemark.store.credentials import StaticPassphraseProvider
        store = EncryptedFileStore(
            file_path, StaticPassphraseProvider(old), ctx.db,
        )
        try:
            store.rekey(
                StaticPassphraseProvider(old),
                StaticPassphraseProvider(new1),
            )
        except WrongPassphrase:
            _warn("current passphrase is incorrect")
            return 1
        print("passphrase changed")
        return 0
    finally:
        ctx.close()


def cmd_credentials_reindex(_args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        try:
            store = ctx.open_credential_store()
        except CredentialStoreUnavailable as exc:
            _warn(str(exc))
            return 1
        indexed = reconcile(store, ctx.db)
        if not indexed:
            print("nothing to reindex")
        else:
            print(f"indexed {len(indexed)} ref(s):")
            for ref in indexed:
                print(f"  - {ref} ({store.kind})")
        return 0
    finally:
        ctx.close()


def cmd_credentials_set(args: argparse.Namespace) -> int:
    """Add or replace a credential ref."""
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        store = ctx.open_credential_store()
        ref = args.ref

        # Confirm before overwriting.
        existing = store.list_refs()
        if ref in existing:
            answer = input(
                f"ref {ref!r} already exists; overwrite? [y/N]: "
            ).strip().lower()
            if answer != "y":
                print("cancelled")
                return 1

        username = args.username or input(f"username for {ref}: ").strip()
        if not username:
            _warn("username is required")
            return 1
        password1 = _prompt_password(f"password for {ref}: ")
        password2 = _prompt_password(f"password for {ref} (again): ")
        if password1 != password2:
            _warn("passwords do not match")
            return 1
        if not password1:
            _warn("password is required")
            return 1

        store.set(ref, username, password1)
        print(f"set ref {ref!r} ({store.kind})")
        return 0
    except CredentialStoreUnavailable as exc:
        _warn(str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001
        _warn(f"failed to set ref: {exc}")
        return 1
    finally:
        ctx.close()


def cmd_credentials_list(_args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        refs = CredentialRefsRepo(ctx.db).list()
        if not refs:
            print("(no credential refs)")
            return 0
        for ref in refs:
            backend = CredentialRefsRepo(ctx.db).backend_of(ref) or "?"
            print(f"{ref}\t{backend}")
        return 0
    finally:
        ctx.close()


def cmd_credentials_delete(args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        store = ctx.open_credential_store()
        ref = args.ref

        # Refuse if a device still references this ref.
        devices = DeviceRepo(ctx.db).list()
        still_used = [d.name for d in devices if d.credential_ref == ref]
        if still_used:
            _warn(
                f"ref {ref!r} is still referenced by device(s): "
                f"{', '.join(still_used)}; reassign them first"
            )
            return 1

        store.delete(ref)
        print(f"deleted ref {ref!r}")
        return 0
    except CredentialStoreUnavailable as exc:
        _warn(str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001
        _warn(f"failed to delete ref: {exc}")
        return 1
    finally:
        ctx.close()


def cmd_credentials_check(_args: argparse.Namespace) -> int:
    """For every device, verify its ref resolves. Authority over `list`."""
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        try:
            store = ctx.open_credential_store()
        except CredentialStoreUnavailable as exc:
            _warn(str(exc))
            return 1

        devices = DeviceRepo(ctx.db).list()
        failures = 0
        for device in devices:
            ref = device.credential_ref or "default"
            try:
                store.get(ref)
                print(f"{device.name}: {ref} (ok)")
            except CredentialNotFound:
                print(f"{device.name}: {ref} (missing)")
                failures += 1
            except Exception as exc:  # noqa: BLE001
                print(f"{device.name}: {ref} (error: {exc})")
                failures += 1
        return 0 if failures == 0 else 1
    finally:
        ctx.close()


# ── Commands: restore-plan / restore-apply / restore resolve ─────────────

def _print_plan(plan) -> None:  # noqa: ANN001
    print(f"device       : {plan.device.name}")
    print(f"target       : snapshot {plan.target_snapshot.id} "
          f"(taken {plan.target_snapshot.taken_at_utc.isoformat()})")
    print(f"target sha   : {plan.target_sha256[:12]}…")
    print(f"current sha  : {plan.current_sha256[:12]}…")
    print(f"plan hash    : {plan.plan_hash}")
    print(f"status       : {plan.status}")
    print(f"token (type) : {plan.confirm_token}")
    if plan.risk_flags:
        print("risk flags:")
        for sev in (Severity.HIGH, Severity.WARN):
            bucket = [f for f in plan.risk_flags if f.severity is sev]
            for f in bucket:
                marker = "!" if sev is Severity.HIGH else "?"
                print(f"  {marker} [{f.category.value}] {f.code}: {f.message}")
    else:
        print("risk flags   : none")
    if plan.high_risk_codes:
        print("acknowledge (--ack):")
        for code in plan.high_risk_codes:
            print(f"    {code}")
    print("operations:")
    from tidemark.core.restore_blocks import OperationKind
    for op in plan.operations:
        if op.kind is OperationKind.NOOP:
            continue
        print(f"  - {op.kind.value:<20} "
              f"{op.interface or '-'} :: {op.line or '-'}")


def _refresh_current_config(
    device: Device,
    ctx: _Context,
    profiles: ProfileRegistry,
    config_repo: ConfigRepo,
    provider: CredentialProvider,
) -> str:
    """Refresh the device's running config before planning."""
    try:
        credentials = resolve_credentials(device, provider)
    except CredentialNotFound as exc:
        raise RestoreError(str(exc)) from exc

    try:
        result = backup_and_persist(
            device, profiles.get(device.profile_id),
            credentials, ctx.db, config_repo,
            state_dir=ctx.paths.state_dir, retries=1,
        )
    except DeviceLockedError as exc:
        raise RestoreError(
            f"device {device.name!r} is busy: {exc}"
        ) from exc
    if result.normalised_text is None:
        raise RestoreError(
            f"could not refresh {device.name!r}: "
            f"{result.error or 'unknown error'}"
        )
    return result.normalised_text


def cmd_restore_plan(args: argparse.Namespace) -> int:
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        RestoreAttemptsRepo(ctx.db).sweep_stale()
        device = DeviceRepo(ctx.db).get_by_name(args.device)
        if device is None:
            _warn(f"device {args.device!r} not found")
            return 1
        profiles = ProfileRegistry(user_profiles_dir=paths.user_profiles_dir)
        profile = profiles.get(device.profile_id)

        snap_repo = SnapshotRepo(ctx.db)
        snap_id = args.snapshot
        if snap_id is None:
            latest = snap_repo.latest_for_device(device.id or 0)
            if latest is None:
                _warn(f"no snapshots for {device.name}")
                return 1
            snap_id = latest.id or 0

        config_repo = ConfigRepo(paths.configs_git_dir)

        try:
            provider = _provider_from_flag(ctx, args.use_env_credentials)
        except CredentialStoreUnavailable as exc:
            _warn(str(exc))
            return 1

        print(f"refreshing {device.name}…", file=sys.stderr)
        try:
            current_text = _refresh_current_config(
                device, ctx, profiles, config_repo, provider,
            )
        except RestoreError as exc:
            _warn(str(exc))
            return 1

        try:
            plan = plan_restore(
                device, profile, snap_id, ctx.db, config_repo,
                current_text=current_text,
                allow_removals=args.allow_removals,
            )
        except FailedLiveFetchError as exc:
            _warn(
                f"could not read {device.name}'s running configuration: {exc}. "
                f"Check connectivity and the backup credentials, then retry."
            )
            return 1
        except (RestoreModeError, RestoreError, SnapshotIntegrityError,
                RestoreConfirmationError) as exc:
            _warn(str(exc))
            return 1

        ua = RestoreAttemptsRepo(ctx.db).last_unverified_for_device(device.id or 0)
        if ua is not None:
            print(f"!! previous restore on this device ended {ua.outcome.value} "
                  f"at {ua.started_at_utc.isoformat()}", file=sys.stderr)

        _print_plan(plan)
        return 0
    finally:
        ctx.close()


def cmd_restore_apply(args: argparse.Namespace) -> int:
    if not _require_restore_allowed():
        return 1
    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        RestoreAttemptsRepo(ctx.db).sweep_stale()
        device = DeviceRepo(ctx.db).get_by_name(args.device)
        if device is None:
            _warn(f"device {args.device!r} not found")
            return 1
        profiles = ProfileRegistry(user_profiles_dir=paths.user_profiles_dir)
        profile = profiles.get(device.profile_id)

        snap_repo = SnapshotRepo(ctx.db)
        snap_id = args.snapshot
        if snap_id is None:
            latest = snap_repo.latest_for_device(device.id or 0)
            if latest is None:
                _warn(f"no snapshots for {device.name}")
                return 1
            snap_id = latest.id or 0

        config_repo = ConfigRepo(paths.configs_git_dir)

        try:
            provider = _provider_from_flag(ctx, args.use_env_credentials)
        except CredentialStoreUnavailable as exc:
            _warn(str(exc))
            return 1

        print(f"refreshing {device.name}…", file=sys.stderr)
        try:
            current_text = _refresh_current_config(
                device, ctx, profiles, config_repo, provider,
            )
        except RestoreError as exc:
            _warn(str(exc))
            return 1

        try:
            plan = plan_restore(
                device, profile, snap_id, ctx.db, config_repo,
                current_text=current_text,
                allow_removals=args.allow_removals,
            )
        except FailedLiveFetchError as exc:
            _warn(
                f"could not read {device.name}'s running configuration: {exc}. "
                f"Check connectivity and the backup credentials, then retry."
            )
            return 1
        except (RestoreModeError, RestoreError, SnapshotIntegrityError,
                RestoreConfirmationError) as exc:
            _warn(str(exc))
            return 1

        if plan.plan_hash != args.plan_hash:
            _warn(
                "plan hash does not match current state; re-run restore-plan"
            )
            return 1

        try:
            credentials = resolve_credentials(device, provider)
        except CredentialNotFound as exc:
            _warn(str(exc))
            return 1

        try:
            outcome = apply_restore(
                plan, args.confirm, args.ack or [], credentials,
                ctx.db, config_repo,
                state_dir=paths.state_dir,
                acknowledge_unverified_ids=args.acknowledge_unverified,
                on_progress=lambda msg: print(f"… {msg}"),
            )
        except FailedLiveFetchError as exc:
            _warn(
                f"could not read {device.name}'s running configuration: {exc}. "
                f"Check connectivity and the backup credentials, then retry."
            )
            return 1
        except CommandRejectedError as exc:
            _warn(
                f"the device rejected a command during apply: {exc}. "
                f"The device may be in a partial state; inspect it and, if "
                f"needed, use `tidemark restore resolve <attempt_id>`."
            )
            return 1
        except UnverifiedAttemptError as exc:
            _warn(str(exc))
            return 1
        except RestoreConfirmationError as exc:
            _warn(str(exc))
            return 1
        except RestorePlanStaleError as exc:
            _warn(str(exc))
            return 1
        except DeviceLockedError as exc:
            _warn(str(exc))
            return 1
        except RestoreError as exc:
            _warn(str(exc))
            return 1
        print(f"restore finished: {outcome.value}")
        return 0 if outcome is AttemptOutcome.SUCCESS else 1
    finally:
        ctx.close()


def cmd_restore_resolve(args: argparse.Namespace) -> int:
    import getpass

    paths = default_paths()
    paths.ensure_dirs()
    ctx = _Context(paths)
    try:
        repo = RestoreAttemptsRepo(ctx.db)
        attempt = repo.get_by_id(args.attempt_id)
        if attempt is None:
            _warn(f"restore attempt {args.attempt_id} not found")
            return 1
        if attempt.outcome is not AttemptOutcome.UNVERIFIED:
            _warn(
                f"restore attempt {args.attempt_id} has outcome "
                f"{attempt.outcome.value!r}; only 'unverified' can be resolved"
            )
            return 1
        if not args.note.strip():
            _warn("--note is required and must be non-empty")
            return 1
        resolved = repo.resolve(args.attempt_id, args.note, getpass.getuser())
        print(
            f"resolved attempt {args.attempt_id} as attempt {resolved.id}; "
            f"note: {resolved.notes}"
        )
        return 0
    finally:
        ctx.close()


# ── Argparse wiring ───────────────────────────────────────────────────────

def _add_use_env_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--use-env-credentials",
        action="store_true",
        help="Use TIDEMARK_USER / TIDEMARK_PASS (or prompt) instead of the "
             "credential store for this command.",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tidemark",
        description="Tidemark — back up, compare and safely restore network "
                    "device configs over SSH.",
    )
    parser.add_argument("--version", action="version", version=f"tidemark {__version__}")

    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    sub.add_parser("init", help="Create XDG dirs, SQLite DB, configs git repo.").set_defaults(
        func=cmd_init)

    p_dev = sub.add_parser("device", help="Manage the device inventory.")
    dev_sub = p_dev.add_subparsers(dest="device_command", required=True, metavar="SUB")
    p_add = dev_sub.add_parser("add", help="Add a device.")
    p_add.add_argument("name")
    p_add.add_argument("--host")
    p_add.add_argument("--port", type=int, default=22)
    p_add.add_argument("--profile")
    p_add.add_argument("--group")
    p_add.add_argument("--credential-ref", default="default")
    p_add.add_argument("--disabled", action="store_true")
    p_add.set_defaults(func=cmd_device_add)
    dev_sub.add_parser("list", help="List devices.").set_defaults(func=cmd_device_list)

    p_edit = dev_sub.add_parser("edit", help="Edit a device.")
    p_edit.add_argument("name")
    p_edit.add_argument("--host")
    p_edit.add_argument("--port", type=int)
    p_edit.add_argument("--profile")
    p_edit.add_argument("--group")
    p_edit.add_argument("--credential-ref")
    p_edit.set_defaults(func=cmd_device_edit)

    p_rm = dev_sub.add_parser(
        "remove",
        help="Remove a device (refused if it has restore history).",
    )
    p_rm.add_argument("name")
    p_rm.add_argument("--yes", action="store_true",
                      help="Skip the confirmation prompt.")
    p_rm.set_defaults(func=cmd_device_remove)

    p_en = dev_sub.add_parser("enable", help="Enable a device.")
    p_en.add_argument("name")
    p_en.set_defaults(func=cmd_device_enable)

    p_dis = dev_sub.add_parser("disable", help="Disable a device.")
    p_dis.add_argument("name")
    p_dis.set_defaults(func=cmd_device_disable)

    p_b = sub.add_parser("backup", help="Back up one or all devices.")
    p_b.add_argument("--all", action="store_true")
    p_b.add_argument("--device")
    _add_use_env_flag(p_b)
    p_b.add_argument(
        "--unattended",
        action="store_true",
        help="For timers and cron: never prompt. Uses the system keyring, or "
             "the encrypted file only with TIDEMARK_PASSPHRASE_FILE. "
             "Exit status 1 if any device failed.",
    )
    p_b.set_defaults(func=cmd_backup)

    p_s = sub.add_parser("schedule", help="Run backups automatically every day.")
    s_sub = p_s.add_subparsers(dest="schedule_cmd", required=True)
    p_si = s_sub.add_parser("install", help="Install (or change) the daily backup timer.")
    p_si.add_argument("--time", required=True, help="Time of day, 24-hour, e.g. 02:30")
    p_si.add_argument(
        "--passphrase-file",
        type=Path,
        help="Mode-0600 file holding the credential-file passphrase. "
             "Not needed when the system keyring is used.",
    )
    p_si.set_defaults(func=cmd_schedule_install)
    s_sub.add_parser("remove", help="Remove the timer.").set_defaults(
        func=cmd_schedule_remove)
    s_sub.add_parser("status", help="Show the timer.").set_defaults(
        func=cmd_schedule_status)

    p_h = sub.add_parser("history", help="Recent runs for a device.")
    p_h.add_argument("--device", required=True)
    p_h.set_defaults(func=cmd_history)

    p_e = sub.add_parser("export", help="Save a snapshot to a file, to load onto a device.")
    p_e.add_argument("device")
    p_e.add_argument("--snapshot", type=int, help="Snapshot id (default: the latest).")
    p_e.add_argument("-o", "--output", type=Path, help="File to write.")
    p_e.add_argument("--force", action="store_true", help="Replace an existing file.")
    p_e.add_argument("--allow-redacted", action="store_true",
                     help="Export even if the snapshot was saved with secrets removed.")
    p_e.set_defaults(func=cmd_export)

    p_d = sub.add_parser("diff", help="Diff two snapshots.")
    p_d.add_argument("device")
    p_d.add_argument("--from", dest="from_id", type=int)
    p_d.add_argument("--to", dest="to_id", type=int)
    p_d.set_defaults(func=cmd_diff)

    p_i = sub.add_parser("import-yaml", help="Import a legacy devices.yaml.")
    p_i.add_argument("path")
    p_i.set_defaults(func=cmd_import_yaml)

    p_c = sub.add_parser("credentials", help="Manage the credential store.")
    c_sub = p_c.add_subparsers(dest="credentials_command", required=True, metavar="SUB")
    c_sub.add_parser("status").set_defaults(func=cmd_credentials_status)
    p_sb = c_sub.add_parser("set-backend")
    p_sb.add_argument("backend", choices=["keyring", "file"])
    p_sb.set_defaults(func=cmd_credentials_set_backend)
    c_sub.add_parser("migrate-keyring-to-file").set_defaults(
        func=cmd_credentials_migrate_k2f)
    c_sub.add_parser("migrate-file-to-keyring").set_defaults(
        func=cmd_credentials_migrate_f2k)
    c_sub.add_parser("change-passphrase").set_defaults(
        func=cmd_credentials_change_passphrase)
    c_sub.add_parser("reindex").set_defaults(func=cmd_credentials_reindex)

    p_set = c_sub.add_parser("set", help="Add or replace a credential ref.")
    p_set.add_argument("ref")
    p_set.add_argument("--username", help="Username (prompted if not given).")
    p_set.set_defaults(func=cmd_credentials_set)

    c_sub.add_parser("list", help="List ref names from the index.").set_defaults(
        func=cmd_credentials_list)

    p_del = c_sub.add_parser("delete", help="Delete a credential ref.")
    p_del.add_argument("ref")
    p_del.set_defaults(func=cmd_credentials_delete)

    c_sub.add_parser(
        "check",
        help="Verify every device's ref resolves (the authority; `list` is a hint).",
    ).set_defaults(func=cmd_credentials_check)

    p_rp = sub.add_parser("restore-plan", help="Refresh and compute a restore plan.")
    p_rp.add_argument("device")
    p_rp.add_argument("--snapshot", type=int)
    p_rp.add_argument("--allow-removals", action="store_true")
    _add_use_env_flag(p_rp)
    p_rp.set_defaults(func=cmd_restore_plan)

    p_ra = sub.add_parser("restore-apply", help="Refresh, plan, and apply (gated by ALLOW_RESTORE).")
    p_ra.add_argument("device")
    p_ra.add_argument("--snapshot", type=int)
    p_ra.add_argument("--plan-hash", required=True)
    p_ra.add_argument("--confirm", required=True)
    p_ra.add_argument("--ack", action="append", default=[])
    p_ra.add_argument("--allow-removals", action="store_true")
    p_ra.add_argument(
        "--acknowledge-unverified", action="append", type=int, default=[],
    )
    _add_use_env_flag(p_ra)
    p_ra.set_defaults(func=cmd_restore_apply)

    p_rr = sub.add_parser(
        "restore", help="Resolve or inspect a restore attempt."
    )
    rr_sub = p_rr.add_subparsers(dest="restore_command", required=True, metavar="SUB")
    p_resolve = rr_sub.add_parser(
        "resolve",
        help="Acknowledge an unverified restore after inspecting the device.",
    )
    p_resolve.add_argument("attempt_id", type=int)
    p_resolve.add_argument(
        "--note", required=True,
        help="What did you check on the device?",
    )
    p_resolve.set_defaults(func=cmd_restore_resolve)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    parser = _build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
