"""Proxy profiles, each one's limits, and a browser through one."""

from __future__ import annotations

import os
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints, field_validator

from dlui.api.captchas import Hand, streamed
from dlui.api.common import Route, Svc
from dlui.filehosts.screen import QUALITY
from dlui.proxies import (
    COLORS,
    DIRECT,
    DIRECT_ID,
    ICONS,
    RENAMED,
    ProxyProfile,
    check_proxy,
    submitted_url,
)
from dlui.services import Services

router = APIRouter(route_class=Route)


class ProxyIn(BaseModel):
    # A name of spaces alone is no name; a name is short, so that it fits a queue tab on a phone.
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8)]
    url: str = Field(min_length=1, max_length=500)
    color: Literal[COLORS] | None = None  # None: the first color not in use
    icon: Literal[ICONS] = ICONS[0]
    make_default: bool = False

    @field_validator("color", mode="before")
    @classmethod
    def _renamed(cls, color: object) -> object:
        """Accept a color by its name from before 4.0 (proxies.RENAMED)."""
        return RENAMED.get(color, color) if isinstance(color, str) else color


class ProxyTestRequest(BaseModel):
    id: str | None = None  # test a saved profile (or "direct")
    url: str | None = None  # or an unsaved URL from the editor


async def default_proxy_id(svc: Services) -> str:
    return await svc.store.get_setting("default_proxy") or DIRECT_ID


async def resolve_proxy_id(svc: Services, proxy: str | None) -> str:
    """A profile that exists, or Direct; None: the default profile, which is never Direct
    in its place if it's gone (downloads would leave without a proxy)."""
    if proxy is None:
        proxy = await default_proxy_id(svc)
        if proxy != DIRECT_ID and not await svc.store.get_proxy(proxy):
            raise HTTPException(409, "The default proxy profile no longer exists: choose another")
        return proxy
    if proxy == DIRECT_ID or await svc.store.get_proxy(proxy):
        return proxy
    raise HTTPException(422, f"Unknown proxy profile {proxy!r}")


async def saved_proxy(svc: Services, proxy_id: str) -> ProxyProfile:
    if profile := await svc.store.get_proxy(proxy_id):
        return profile
    raise HTTPException(404, "Proxy profile not found")


def limits(svc: Services, profile_id: str) -> dict[str, Any]:
    """A profile's limits: downloads at once (where limited), lookups at once (of sizes, and
    pictures and clips ahead of time), and the videos a yt-dlp lookup extracts in a run."""
    manager = svc.manager
    return {
        "max_active": manager.dispatcher.profile_max_active.get(profile_id),
        "lookups": manager.lookup_turns.at_once(profile_id),
    }


async def proxies_payload(svc: Services) -> dict[str, Any]:
    profiles = [
        {**profile, **limits(svc, profile["id"])}
        for profile in [DIRECT, *(p.public() for p in await svc.store.list_proxies())]
    ]
    default = await default_proxy_id(svc)
    return {"default": default, "profiles": profiles, "colors": COLORS, "icons": ICONS}


async def publish_proxies(svc: Services) -> None:
    svc.bus.publish("proxies", await proxies_payload(svc))


async def save_proxy(svc: Services, body: ProxyIn, saved: ProxyProfile | None = None) -> dict:
    name = body.name.strip()
    if await svc.store.proxy_name_taken(name, except_id=saved and saved.id):
        raise HTTPException(409, f"A profile named {name!r} already exists")
    url = submitted_url(body.url, saved and saved.url)
    used = {p.color for p in await svc.store.list_proxies()}
    color = body.color or next((c for c in COLORS if c not in used), COLORS[0])
    profile = ProxyProfile(saved.id if saved else "", name, url, color, body.icon)
    if saved:
        await svc.store.update_proxy(profile)
        if url != saved.url:  # it goes somewhere else now
            await svc.manager.proxy_moved(saved)
    else:
        profile = await svc.store.add_proxy(profile)
    if body.make_default:
        await svc.store.set_setting("default_proxy", profile.id)
    await publish_proxies(svc)
    return {**profile.public(), **limits(svc, profile.id)}


@router.get("/proxies")
async def get_proxies(svc: Svc) -> dict[str, Any]:
    return await proxies_payload(svc)


@router.post("/proxies", status_code=201)
async def add_proxy(body: ProxyIn, svc: Svc) -> dict[str, Any]:
    return await save_proxy(svc, body)


@router.put("/proxies/{proxy_id}")
async def update_proxy(proxy_id: str, body: ProxyIn, svc: Svc) -> dict[str, Any]:
    return await save_proxy(svc, body, await saved_proxy(svc, proxy_id))


@router.delete("/proxies/{proxy_id}", status_code=204)
async def delete_proxy(proxy_id: str, svc: Svc) -> None:
    profile = await saved_proxy(svc, proxy_id)
    if await default_proxy_id(svc) == proxy_id:  # new downloads would go Direct instead
        raise HTTPException(
            409, "Cannot delete the default profile: make another profile the default first"
        )
    if in_use := await svc.store.jobs_using_proxy(proxy_id):
        jobs = "1 unfinished job uses" if in_use == 1 else f"{in_use} unfinished jobs use"
        them = "it" if in_use == 1 else "them"
        raise HTTPException(409, f"{jobs} this profile: cancel or remove {them} first")
    await svc.store.delete_proxy(proxy_id)
    await svc.manager.dispatcher.set_profile_max_active({proxy_id: None})
    await svc.manager.lookup_turns.set({proxy_id: None})
    await svc.manager.quotas.clear(proxy_id)
    await svc.manager.solving.forget_profile(proxy_id)
    await svc.manager.browsing.close(proxy_id)
    svc.manager.forget_cache(profile)
    await svc.manager.configs.forget(proxy_id)
    await publish_proxies(svc)


@router.post("/proxies/live")
async def live(svc: Svc) -> dict[str, Any]:
    """Whether each profile works now, asked again and again for a while (15 s) from now, each
    one 5 s after its last answer (``live`` events): the last answers there are, by profile."""
    svc.manager.live.want()
    return svc.manager.live.found


@router.post("/proxies/{proxy_id}/browser", status_code=204)
async def open_browser(proxy_id: str, svc: Svc) -> None:
    """A browser through a profile, the user's from a blank page (its screen and their hand on it:
    below), in place of another profile's: there's one at a time. It's closed once no window has
    shown it for 5 minutes."""
    await svc.manager.browsing.open(proxy_id)


@router.delete("/proxies/{proxy_id}/browser", status_code=204)
async def close_browser(proxy_id: str, svc: Svc) -> None:
    """A profile's browser closed, nothing of it left."""
    await svc.manager.browsing.close(proxy_id)


@router.get("/proxies/{proxy_id}/browser/screen")
async def browser_screen(
    proxy_id: str,
    svc: Svc,
    quality: Annotated[int, Query(ge=1, le=95)] = QUALITY,
    fields: bool = False,
) -> StreamingResponse:
    """A profile's browser's screen, as it changes, as a download's is (``GET
    /api/jobs/{id}/screen``): once it's open."""
    return streamed(await svc.manager.browsing.screen(proxy_id), quality, fields)


@router.post("/proxies/{proxy_id}/browser/screen", status_code=204)
async def browser_hand(proxy_id: str, body: Hand, svc: Svc) -> None:
    """The user's hand on its screen, as on a stuck download's (``POST /api/jobs/{id}/screen``)."""
    await svc.manager.browsing.hand(proxy_id, [one.done() for one in body.did])


@router.post("/proxies/{proxy_id}/mega-quota/check")
async def check_mega_quota(proxy_id: str, svc: Svc) -> dict[str, Any]:
    """Ask MEGA again, through a profile, whether its transfer quota is used up there (its
    address changed, say): until when, if so; else none, and its MEGA downloads and clips that
    waited go on now."""
    return {"until": await svc.manager.quotas.check(proxy_id)}


@router.post("/proxies/test")
async def test_proxy(body: ProxyTestRequest, svc: Svc) -> dict[str, Any]:
    """Reachability, exit IP and location through a saved or unsaved profile."""
    saved = await saved_proxy(svc, body.id) if body.id and body.id != DIRECT_ID else None
    if body.url and body.url.strip():
        url = submitted_url(body.url, saved and saved.url)
    else:
        url = saved and saved.url  # None: Direct
    return await check_proxy(url, svc.settings.proxy_test_url, dict(os.environ))
