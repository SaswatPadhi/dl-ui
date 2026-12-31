"""What dl-ui keeps besides the downloads, as Settings' Storage has it: how much each kind takes,
for how long it's kept, and all of it purged."""

from __future__ import annotations

import contextlib
from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter

from dlui.api.common import Route, Svc
from dlui.disk.temporaries import FINGERPRINTS, KINDS, PARTIALS
from dlui.errors import JobError
from dlui.proxies import DIRECT, cache_key
from dlui.services import Services

router = APIRouter(route_class=Route)

TRASH = "trash"


@router.get("/storage")
async def storage(svc: Svc) -> dict[str, Any]:
    """What dl-ui keeps besides the downloads, measured now: how many bytes each kind takes
    (``sizes``): the ``trash``, removed downloads' ``partials``, files' ``thumbnails``, preview
    ``clips``, file ``ends`` and ``fingerprints``, downloads' ``logs``, file hosts'
    ``recordings``, and the tools' ``caches``. And how long those that go by themselves are kept
    (``keep``, as in ``PUT /settings``)."""
    taken = await svc.temporaries.now()
    sizes = {kind: taken[kind] for kind in (PARTIALS, FINGERPRINTS, *KINDS)}
    trash = (await svc.trash.summary())["size"]
    return {"sizes": {TRASH: trash, **sizes}, "keep": asdict(svc.manager.keep)}


@router.delete("/storage/{kind}", status_code=204)
async def purge(kind: Literal["trash", "partials", *KINDS], svc: Svc) -> None:
    """Delete all of a kind. Thumbnails, clips and file ends are made or fetched again as a window
    asks for them, but no more ahead of time. Running downloads keep their logs, and the profiles
    that something is fetched through now their tool caches: 409 if there are any."""
    manager = svc.manager
    if kind == TRASH:
        await svc.trash.empty()
    elif kind == PARTIALS:
        await manager.partials.purge(days=0)
    elif kind == "logs":
        await svc.temporaries.purge(kind, manager.active)
    elif kind == "caches":
        used = await _in_use(svc)
        if left := await svc.temporaries.purge(kind, used):
            names = ", ".join(sorted(used[key] for key in left))
            raise JobError(
                f"Cannot purge the tool caches of {names}: downloads are using them", 409
            )
    else:
        await svc.temporaries.purge(kind)
        svc.peeks.again()
        if kind == "ends":
            for run in manager.active.values():
                run.ends.purged()


async def _in_use(svc: Services) -> dict[str, str]:
    """The profiles that something is fetched through now: their caches', and their own names."""
    used = {}
    for job_id in svc.manager.tasks.fetching_jobs():
        with contextlib.suppress(JobError):  # (removed meanwhile)
            job = await svc.manager.get_job(job_id)
            proxy = await svc.store.get_proxy(job.proxy_id)
            used[cache_key(proxy)] = proxy.name if proxy else DIRECT["name"]
    return used
