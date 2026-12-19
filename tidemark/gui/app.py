"""``tidemark-gui`` entry point."""

from __future__ import annotations

import logging
import os
import signal
import sys

from PySide6.QtWidgets import QApplication

from tidemark import __version__
from tidemark.gui.main_window import MainWindow
from tidemark.gui.theme import apply_theme
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import default_paths

logger = logging.getLogger(__name__)


def _install_signal_handlers(app: QApplication) -> None:
    """Route SIGINT/SIGTERM through ``app.quit()`` so the window's own
    close guard runs. Without this, a logout kills the process mid-apply
    and the user's ``write memory`` may never happen."""
    def _quit(*_args: object) -> None:
        app.quit()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _quit)
        except (ValueError, OSError):
            pass


def _build_provider(paths, db):
    """Return ``(provider, store_or_none)`` for the GUI.

    Priority:

    1. If TIDEMARK_USER and TIDEMARK_PASS are both set in the environment,
       use a StaticCredentialProvider wrapping them. This is the GUI's
       equivalent of the CLI's `--use-env-credentials`, since the GUI has
       no flag. ``store_or_none`` is None (no store to unlock).
    2. Otherwise, open the store and wrap it in ``StoreCredentialProvider``.
       The store's own ``get`` returns a tuple and does not satisfy
       ``CredentialProvider``; the adapter is the only correct bridge.

       - For the **file** backend, ``store_or_none`` is the live
         ``EncryptedFileStore``. The store is opened with
         ``NullPassphraseProvider`` so no terminal prompt happens on the
         GUI thread; ``MainWindow.ensure_unlocked`` unlocks it with a masked
         dialog before the first backup or restore.
       - For the **keyring** backend, ``store_or_none`` is None: keyring is
         always accessible, no unlock step exists.

       If the store cannot be opened (no keyring backend, or the file
       store is locked with no passphrase available), print a clear
       message and return (None, None). The caller exits — better than
       silently degrading.
    """
    from tidemark.core.credentials import (
        Credentials,
        StaticCredentialProvider,
    )

    env_user = os.getenv("TIDEMARK_USER")
    env_pass = os.getenv("TIDEMARK_PASS")
    if env_user and env_pass:
        logger.info("using env credentials from TIDEMARK_USER/TIDEMARK_PASS")
        return StaticCredentialProvider(Credentials(env_user, env_pass)), None

    from tidemark.store.credentials import (
        CredentialStoreFactory,
        CredentialStoreUnavailable,
        EncryptedFileStore,
        NullPassphraseProvider,
        StoreCredentialProvider,
        passphrase_provider_from_env,
    )

    factory = CredentialStoreFactory(paths.config_dir, db)
    provider = passphrase_provider_from_env()
    if provider is None:
        # File backend: no passphrase prompt on the GUI thread. The store
        # raises CredentialStoreLocked on read until MainWindow unlocks it.
        provider = NullPassphraseProvider()
    try:
        store = factory.open(passphrase_provider=provider)
    except CredentialStoreUnavailable as exc:
        logger.error("credential store unavailable: %s", exc)
        print(f"[tidemark-gui] credential store unavailable: {exc}", file=sys.stderr)
        print(
            "[tidemark-gui] To run the GUI now, either:\n"
            "  * set TIDEMARK_USER and TIDEMARK_PASS in your shell, or\n"
            "  * run `tidemark credentials status` to see what's configured.",
            file=sys.stderr,
        )
        return None, None

    store_for_unlock = store if isinstance(store, EncryptedFileStore) else None
    return StoreCredentialProvider(store), store_for_unlock


def build_runners(paths, db, provider):
    """Construct the two BackupRunners the GUI needs.

    ``persisting`` writes snapshots via ``backup_and_persist``; it is what
    Backup now / Backup all use. Its ``device_source`` is a live callable so
    devices added, edited or enabled after this function returns are picked
    up on the next ``run_all``.

    ``tester`` does not write snapshots; it is what Test connection uses.
    Its device list is read once here. The GUI's Test connection button
    passes an explicit device to ``run_one``, so the list is not consulted
    on that path.
    """
    from tidemark.core.engine import DirectBackupRunner
    from tidemark.core.profiles import ProfileRegistry
    from tidemark.store.repositories import DeviceRepo
    from tidemark.store.runner import PersistingBackupRunner

    config_repo = ConfigRepo(paths.configs_git_dir)
    profiles = ProfileRegistry(user_profiles_dir=paths.user_profiles_dir)

    persisting = PersistingBackupRunner(
        db, config_repo, profiles, provider, paths.state_dir,
        device_source=lambda: DeviceRepo(db).list(enabled_only=True),
        max_workers=5,
    )
    tester = DirectBackupRunner(
        DeviceRepo(db).list(enabled_only=True),
        profiles, provider, max_workers=5,
    )
    return persisting, tester


def _install_desktop(argv: list[str]) -> int:
    """``tidemark-gui --install-desktop``: add the launcher and icon so the dock
    and app menu show Tidemark instead of Python."""
    from tidemark.gui.desktop import install_desktop_entry

    _app = QApplication(argv)  # icon rendering needs one
    for path in install_desktop_entry():
        print(path)
    print("Installed. Restart Tidemark; log out and in if the dock still shows Python.")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)

    if "--version" in argv[1:]:
        print(f"tidemark-gui {__version__}")
        return 0

    if "--install-desktop" in argv[1:]:
        return _install_desktop(argv)

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "WARNING"),
        format="%(levelname)s %(name)s: %(message)s",
    )

    demo = "--demo" in argv

    demo_ctx = None
    if demo:
        from tidemark.gui import demo as demo_mod
        demo_ctx = demo_mod.make_context()
        db, runner = demo_ctx.db, demo_ctx.runner
        # The demo's own temp tree, never the real XDG dirs.
        paths = demo_ctx.paths
        provider = None  # unused in demo mode
        tester = runner
        store = None
    else:
        paths = default_paths()
        paths.ensure_dirs()
        db = Database(paths.db_path)
        migrate(db)
        ConfigRepo(paths.configs_git_dir)

        provider, store = _build_provider(paths, db)
        if provider is None:
            # _build_provider already printed the reason.
            return 1

        runner, tester = build_runners(paths, db, provider)

    app = QApplication(argv)
    app.setApplicationName("Tidemark")
    # Must match the installed tidemark.desktop so the dock groups the window
    # under it (Wayland identifies apps by this id, not by the window icon).
    app.setDesktopFileName("tidemark")
    app.setApplicationVersion(__version__)
    apply_theme(app)

    _install_signal_handlers(app)

    window = MainWindow(
        db, paths, runner, tester=tester, provider=provider,
        store=store, demo=demo,
    )
    window.show()
    try:
        return app.exec()
    finally:
        if demo_ctx is not None:
            demo_ctx.close()


if __name__ == "__main__":
    sys.exit(main())
