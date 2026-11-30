"""Long-lived objects shared by the API routes."""

from __future__ import annotations

from dataclasses import dataclass

from dlui.auth import Authenticator
from dlui.config import Settings
from dlui.db import Database
from dlui.downloaders import Registry
from dlui.events import EventBus
from dlui.queue import JobManager
from dlui.store import Store


@dataclass
class Services:
    settings: Settings
    db: Database
    store: Store
    registry: Registry
    bus: EventBus
    manager: JobManager
    auth: Authenticator
