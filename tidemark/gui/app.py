"""``tidemark-gui`` entry point."""

from __future__ import annotations

import signal
import sys

from PySide6.QtWidgets import QApplication

from tidemark import __version__
from tidemark.gui.main_window import MainWindow
from tidemark.gui.theme import apply_theme
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import default_paths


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
            # Signal handlers can only be installed on the main thread,
            # and not for every signal in every environment.
            pass


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)

    if "--version" in argv[1:]:
        print(f"tidemark-gui {__version__}")
        return 0

    demo = "--demo" in argv

    if demo:
        from tidemark.gui import demo as demo_mod
        db, _repo, runner = demo_mod.make_context()
        paths = default_paths()
    else:
        paths = default_paths()
        paths.ensure_dirs()
        db = Database(paths.db_path)
        migrate(db)
        ConfigRepo(paths.configs_git_dir)

        # Interim (M3.1-4 B): env-credentials wrapped in a
        # StaticCredentialProvider. Part C wires the store provider and
        # honours a --use-env-credentials flag.
        from tidemark.core.credentials import (
            StaticCredentialProvider,
            read_credentials,
        )
        from tidemark.core.engine import DirectBackupRunner
        from tidemark.core.profiles import ProfileRegistry
        from tidemark.store.repositories import DeviceRepo

        devices = DeviceRepo(db).list(enabled_only=True)
        profiles = ProfileRegistry(user_profiles_dir=paths.user_profiles_dir)
        env_credentials = read_credentials(prompt_device="tidemark-gui")
        provider = StaticCredentialProvider(env_credentials)
        runner = DirectBackupRunner(
            devices, profiles, provider, max_workers=5,
        )

    app = QApplication(argv)
    app.setApplicationName("Tidemark")
    app.setApplicationVersion(__version__)
    apply_theme(app)

    _install_signal_handlers(app)

    window = MainWindow(db, paths, runner, demo=demo)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
