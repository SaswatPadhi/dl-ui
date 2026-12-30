"""Long-lived objects shared by the API routes."""

from __future__ import annotations

from dataclasses import dataclass, field

from dlui.auth import Authenticator
from dlui.config import Settings
from dlui.disk.archives import Archives
from dlui.disk.browse import Totals
from dlui.disk.peeks import Peeks
from dlui.disk.temporaries import Temporaries
from dlui.disk.trash import Trash
from dlui.disk.watch import Watcher
from dlui.downloaders import Registry
from dlui.downloaders.upstream import Upstream
from dlui.events import EventBus
from dlui.machine import Gauges
from dlui.queue import JobManager
from dlui.serverlog import ServerLog
from dlui.store import Store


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
    archives: Archives  # the downloaded archives, opened as folders
    watcher: Watcher  # the downloads' changes, for the jobs' files to follow
    temporaries: Temporaries  # what dl-ui's own files take, for the Tasks window
    machine: Gauges = field(default_factory=Gauges)  # the machine's figures, for the Tasks window
