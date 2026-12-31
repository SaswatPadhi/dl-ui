"""The REST API and the Server-Sent Events stream: a module for each part of it, its requests'
models above its routes."""

from fastapi import APIRouter

from dlui.api import (
    auth,
    captchas,
    configs,
    dupes,
    files,
    items,
    jobs,
    learned,
    plugins,
    proxies,
    settings,
    storage,
    system,
    trash,
)

router = APIRouter(prefix="/api")
for part in (
    *(system, captchas, learned, jobs, items, dupes, files, trash, storage, proxies, settings),
    *(plugins, configs, auth),
):
    router.include_router(part.router)
