"""``dlui`` entry point: serve the web UI and API with uvicorn."""

from __future__ import annotations

import sys

import uvicorn

from dlui.config import ConfigError, get_settings


def main() -> None:
    settings = get_settings()
    if settings.auth_enabled:
        try:
            settings.resolve_password()
        except ConfigError as exc:
            sys.exit(f"dl-ui: {exc}")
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
