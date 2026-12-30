"""State shared by the local API routers and desktop window."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from lllarge.backends.base import CloudBackend
from lllarge.config import AppPaths, UserSettings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.updater import GitHubUpdater


class AppContext:
    """Holds live runtime dependencies for the local FastAPI instance."""

    def __init__(
        self,
        *,
        paths: AppPaths,
        store: StateStore,
        backend: CloudBackend,
        events: EventBus,
        engine: TransferEngine,
        settings: UserSettings,
        updater: GitHubUpdater,
        session_token: str,
        on_request_exit: Callable[[], None] | None = None,
    ) -> None:
        self.paths = paths
        self.store = store
        self.backend = backend
        self.events = events
        self.engine = engine
        self.settings = settings
        self.updater = updater
        self.session_token = session_token
        self.on_request_exit = on_request_exit
        self.restart_after_install = False
        self.restart_after_update = False
        self.exiting = False
        self.pending_update: Path | None = None
        self.shutdown_complete = False

    @property
    def restarting(self) -> bool:
        return self.restart_after_install or self.restart_after_update or self.exiting
