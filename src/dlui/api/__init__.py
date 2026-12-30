"""The REST API and the Server-Sent Events stream: a module for each part of it, its requests'
models above its routes."""

from fastapi import APIRouter

from dlui.api import (
    auth,
    captchas,
    dupes,
    files,
    items,
    jobs,
    plugins,
    proxies,
    recipes,
    settings,
    system,
    trash,
)

router = APIRouter(prefix="/api")
for part in (
    *(system, captchas, recipes, jobs, items, dupes, files, trash, proxies, settings, plugins),
    auth,
):
    router.include_router(part.router)
