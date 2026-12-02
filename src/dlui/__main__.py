"""``dlui`` entry point: serve the web UI and API with uvicorn."""

from __future__ import annotations

import logging
import sys

import uvicorn
from uvicorn.logging import DefaultFormatter

from dlui.config import ConfigError, get_settings


def main() -> None:
    settings = get_settings()
    if settings.auth_enabled:
        try:
            settings.resolve_password()
        except ConfigError as exc:
            sys.exit(f"dl-ui: {exc}")
    # dl-ui's own messages (what each job is doing: listing, sizes, pictures, previews) in
    # the server's output, as uvicorn's are: else only warnings would show.
    handler = logging.StreamHandler()
    handler.setFormatter(DefaultFormatter("%(levelprefix)s %(message)s"))
    dlui = logging.getLogger("dlui")
    dlui.addHandler(handler)
    dlui.setLevel(getattr(logging, settings.log_level.upper(), logging.DEBUG))  # trace: debug
    dlui.propagate = False
    uvicorn.run(
        "dlui.app:create_app",
        factory=True,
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
        # Let open event streams close promptly on shutdown.
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
