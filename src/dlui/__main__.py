"""``dlui`` entry point: serve the web UI and API with uvicorn."""

from __future__ import annotations

import uvicorn

from dlui.config import get_settings


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        "dlui.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        # The job queue lives in this process, so there must be exactly one.
        workers=1,
        # Let in-flight SSE streams close quickly on shutdown.
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
