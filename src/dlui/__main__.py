"""``dlui`` entry point: serve the web UI and API with uvicorn."""

from __future__ import annotations

import contextlib
import ctypes
import logging
import socket
import sys

import uvicorn
from fastapi import FastAPI
from uvicorn.logging import DefaultFormatter

from dlui.app import create_app
from dlui.config import ConfigError, get_settings

STARTUP_FAILURE = 3  # (as uvicorn exits)
PR_SET_DUMPABLE = 4


class Server(uvicorn.Server):
    """Ends the live event streams as shutting down begins: they never end by themselves,
    and the server would wait for them until its timeout, then cut them off."""

    def __init__(self, config: uvicorn.Config, app: FastAPI) -> None:
        super().__init__(config)
        self.app = app

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        if services := getattr(self.app.state, "services", None):
            services.bus.close()
        await super().shutdown(sockets)


class QuietAccess(logging.Filter):
    """Leaves out of the access log the requests that only read and went well (the page
    reads all the time: state, pictures, clips), unless the log level is debug."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:  # client, method, path, version, status
            method, status = args[1], args[4]
            return not (method in ("GET", "HEAD") and isinstance(status, int) and status < 400)
        return True


class CutShort(logging.Filter):
    """Says in a line that an answer was cut short, what it was made of having ended early (a
    damaged archive's file, or one deleted as it's sent): uvicorn has it (h11's words, or its own)
    as a failure of dl-ui's, with all that led there."""

    SAID = (
        "Response content shorter than Content-Length",
        "Too little data for declared Content-Length",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and str(record.exc_info[1]) in self.SAID:
            record.levelno, record.levelname = logging.WARNING, "WARNING"
            record.msg, record.args = "An answer was cut short: its file ended early", ()
            record.exc_info = None
        return True


def harden() -> None:
    """Keep dl-ui's memory and environment from the processes it starts, which run as its
    user: a process that isn't dumpable has them to itself (and root), whatever the kernel's
    ptrace setting (Yama) allows. The tools are dumpable again once started (exec)."""
    with contextlib.suppress(OSError, AttributeError):  # (Linux's)
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)


def main() -> None:
    harden()
    settings = get_settings()
    try:
        app = create_app(settings)  # (checks the password is set)
    except ConfigError as exc:
        sys.exit(f"dl-ui: {exc}")
    # dl-ui's own messages (what each job is doing: listing, sizes, pictures, previews) in
    # the server's output, as uvicorn's are: else only warnings would show.
    handler = logging.StreamHandler()
    handler.setFormatter(DefaultFormatter("%(levelprefix)s %(message)s"))
    dlui = logging.getLogger("dlui")
    dlui.addHandler(handler)
    level = getattr(logging, settings.log_level.upper(), logging.DEBUG)  # trace: debug
    dlui.setLevel(level)
    dlui.propagate = False
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        # DLUI_BASE_PATH is applied by the app itself (dlui.app.BasePath):
        # uvicorn's root_path would break proxies that keep the prefix.
        # Honor X-Forwarded-For/-Proto from trusted reverse proxies.
        proxy_headers=True,
        forwarded_allow_ips=settings.trusted_proxies,
        # The job queue lives in this process, so there must be exactly one.
        workers=1,
        # For requests still under way when shutting down (event streams end at once).
        timeout_graceful_shutdown=5,
    )
    logging.getLogger("uvicorn.error").addFilter(CutShort())
    if level > logging.DEBUG:
        logging.getLogger("uvicorn.access").addFilter(QuietAccess())
    server = Server(config, app)
    with contextlib.suppress(KeyboardInterrupt):  # Ctrl+C: shut down as for SIGTERM
        server.run()
    if not server.started:  # e.g. another dl-ui uses the config folder
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
