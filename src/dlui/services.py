"""Long-lived objects shared by the API routes."""

from __future__ import annotations

from dataclasses import dataclass

from dlui.auth import Authenticator
from dlui.config import Settings
from dlui.downloaders import Registry
from dlui.events import EventBus
from dlui.queue import JobManager
from dlui.serverlog import ServerLog
from dlui.store import Store
from dlui.trash import Trash
from dlui.upstream import Upstream


@dataclass
class Services:
    settings: Settings
    store: Store
    registry: Registry
    bus: EventBus
    manager: JobManager
    auth: Authenticator
    log: ServerLog
    trash: Trash
    upstream: Upstream
