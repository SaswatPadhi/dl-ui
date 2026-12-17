"""Long-lived objects shared by the API routes."""

from __future__ import annotations

from dataclasses import dataclass

from dlui.auth import Authenticator
from dlui.browse import Totals
from dlui.config import Settings
from dlui.downloaders import Registry
from dlui.events import EventBus
from dlui.peeks import Peeks
from dlui.queue import JobManager
from dlui.serverlog import ServerLog
from dlui.store import Store
from dlui.trash import Trash
from dlui.upstream import Upstream
from dlui.watch import Watcher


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
    totals: Totals  # each folder's size, for the Downloads window
    peeks: Peeks  # the downloaded files' pictures and clips, by path
    watcher: Watcher  # the downloads' changes, for the jobs' files to follow
