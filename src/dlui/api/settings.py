"""The settings, changed."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StringConstraints

from dlui.alike import DEFAULT
from dlui.api.common import Route, Svc
from dlui.api.proxies import default_proxy_id, publish_proxies, resolve_proxy_id
from dlui.downloaders.auto import ANY, MAX_EXCEPTIONS, TOOLS, Preference
from dlui.downloaders.rates import parse_rate
from dlui.media import previews
from dlui.queue import runs
from dlui.services import Services

router = APIRouter(route_class=Route)

AtOnce = Annotated[int, Field(ge=1, le=32)]  # downloads at once (and lookups)


class AutoIn(BaseModel):
    """What Auto goes by (``auto.Preference``): the order of the tools that know many sites, for
    those that more than one of them has and none is best at; and the sites (domains, each with its
    subdomains) that have one tool, before all else. Either alone changes; null: its default."""

    priority: list[Literal[TOOLS]] | None = Field(default=None, max_length=len(TOOLS))
    exceptions: dict[Annotated[str, StringConstraints(max_length=300)], Literal[ANY]] | None = (
        Field(default=None, max_length=MAX_EXCEPTIONS)
    )


class PreviewsIn(BaseModel):
    """How the file picker's pictures and clips are fetched (``previews.Choice``): what's
    given changes, the rest stays. A ``clip_count`` alone spreads that many clips evenly."""

    prefetch: int | None = None  # the first files of each order, prefetched; 0: none
    pictures_at_once: int | None = None  # each download's
    full_images: bool | None = None  # images fetched in full where their site has no smaller one
    prefetch_clips: bool | None = None  # their videos' first clips too
    prefetch_quota: bool | None = None  # and of sites with a transfer quota (MEGA's)
    clips_at_once: int | None = None  # each download's
    clips_quota: bool | None = None  # of sites with a transfer quota (MEGA's) too, not downloaded
    clip_seconds: int | None = None
    clip_count: int | None = None
    clip_places: list[float] | None = None  # fractions of a video, in order
    sleep: float | None = None  # seconds before each request to a site, at random, at most
    ends_most: int | None = None  # MB of a downloading file's end, fetched beside it, at most
    ends_videos: bool | None = None  # of videos'
    ends_audio: bool | None = None
    ends_archives: bool | None = None
    ends_quota: bool | None = None  # of sites with a transfer quota (MEGA's) too


class DuplicatesIn(BaseModel):
    """When files are copies (``alike.Rules``): what's given changes, the rest stays; ``reset``,
    all as by default first."""

    reset: bool = False
    fingerprints: int | None = None  # at once, of each kind
    checksums: int | None = None  # at once
    overall: float | None = None  # alike overall, over it: copies
    weight: float | None = None  # of what they look like, overall (their names: the rest)
    named: float | None = None  # by names alone, over it, while what one looks like isn't known
    named_most: int | None = None  # but for a name that matches more files than this
    shapes: bool | None = None  # overall, times how close their shapes are
    lengths: bool | None = None  # videos', times how close their lengths are
    visual: float | None = None  # what they look like, shown as alike over it
    crop: float | None = None  # a thumbnail's shape, this far off its file's at most: compared
    picture_apart: int | None = None  # bits: pictures found by what they look like
    frame_apart: int | None = None  # bits: videos' frames of the same moment


class RetriesIn(BaseModel):
    """Settings' Retries: how many times a download that fails is tried again by itself (null: no
    end), and how many seconds apart (one of ``runs.RETRY_WAITS``). What's given changes."""

    max: Annotated[int, Field(ge=0, le=runs.RETRY_MOST)] | None = None
    every: int | None = None


class KeepIn(BaseModel):
    """How long what goes by itself is kept (``temporaries.Keep``: one of its CHOICES each): days in
    the trash (null: till it's purged), days that removed downloads' partial files are, and how
    many recordings of each file host. What's given changes."""

    trash: int | None = None
    partials: int | None = None
    recordings: int | None = None


class SettingsIn(BaseModel):
    default_proxy: str | None = None
    # Each download's, unless it has a limit of its own: "5M"; "" or null: none. Moved from
    # one speed to another, it moves the downloads' own limits in proportion.
    speed_limit: str | int | None = None
    max_active: AtOnce | None = None  # downloads at once
    # And per proxy profile, e.g. {"direct": 1}; null: as many as overall.
    profile_max_active: dict[str, AtOnce | None] | None = None
    # Per proxy profile: lookups at once (of sizes, and pictures and clips ahead of time), e.g.
    # {"direct": 8}; null: as by default (4)
    profile_lookups: dict[str, AtOnce | None] | None = None
    auto: AutoIn | None = None
    previews: PreviewsIn | None = None
    duplicates: DuplicatesIn | None = None
    retries: RetriesIn | None = None
    keep: KeepIn | None = None


def speed(value: str | int | None) -> int | None:
    """A speed limit in bytes/s, from "5M", "500K" or a number."""
    try:
        return parse_rate(value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.put("/settings")
async def update_settings(body: SettingsIn, svc: Svc) -> dict[str, Any]:
    """Change the settings given: the default profile, the speed limit of each download,
    how many downloads run at once (overall and per profile), Auto's, how previews are
    fetched, when files are copies, how a download that fails is tried again, and how long what goes
    by itself is kept. ``restarting``: how many running downloads start over (where they stopped)
    to take a new speed limit."""
    manager = svc.manager
    restarting = 0
    rules = None  # (first: none of the others changes if these are refused)
    retries: tuple[int | None, int] | None = None
    if body.retries is not None:
        most, every = manager.retries or runs.RETRIES
        given = body.retries.model_fields_set
        most = body.retries.max if "max" in given else most
        every = body.retries.every if "every" in given else every
        if "every" in given and every not in runs.RETRY_WAITS:
            waits = ", ".join(map(str, runs.RETRY_WAITS))
            raise HTTPException(422, f"Retry interval must be one of {waits} s")
        retries = (most, every)
    if body.duplicates is not None:
        changes = body.duplicates.model_dump(exclude_unset=True, exclude={"reset"})
        try:
            rules = (DEFAULT if body.duplicates.reset else manager.copies.rules).changed(changes)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None
    if body.keep is not None:
        try:
            keep = manager.keep.changed(body.keep.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        await manager.set_keep(keep)
    if body.previews is not None:
        try:
            choice = previews.chosen.changed(body.previews.model_dump(exclude_unset=True))
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None
        await manager.set_previews(choice)
    if rules is not None:
        await manager.set_duplicates(rules)
    if retries is not None:
        await manager.set_retries(*retries)
    if body.default_proxy is not None:
        proxy_id = await resolve_proxy_id(svc, body.default_proxy)
        await svc.store.set_setting("default_proxy", proxy_id)
    if "speed_limit" in body.model_fields_set:
        await manager.set_speed_limit(speed(body.speed_limit))
        restarting = manager.taking_new_limit()
    if body.max_active is not None:
        await manager.dispatcher.set_max_active(body.max_active)
    if body.profile_max_active:
        for proxy_id in body.profile_max_active:
            await resolve_proxy_id(svc, proxy_id)  # an unknown profile: 422
        await manager.dispatcher.set_profile_max_active(body.profile_max_active)
    if lookups := body.profile_lookups or {}:
        for proxy_id in lookups:
            await resolve_proxy_id(svc, proxy_id)
        await manager.lookup_turns.set(lookups)
    if body.default_proxy is not None or body.profile_max_active or lookups:
        await publish_proxies(svc)
    if body.auto is not None:
        await set_auto(svc, body.auto)
    return {
        "default_proxy": await default_proxy_id(svc),
        "speed_limit": manager.speed_limit,
        "max_active": manager.dispatcher.max_active,
        "profile_max_active": manager.dispatcher.profile_max_active,
        "profile_lookups": manager.lookup_turns.lookups,  # (where set)
        "auto": svc.registry.preference.public(),
        "previews": previews.chosen.public(),
        "duplicates": manager.copies.rules.public(),
        "retries": manager.retry_choice(),
        "keep": asdict(manager.keep),
        "restarting": restarting,  # running downloads starting over to take the new limit
    }


async def set_auto(svc: Services, body: AutoIn) -> None:
    """Auto's preference changed as ``body`` says (what it leaves out, as it was), saved, and
    told to every page."""
    now = svc.registry.preference
    given = body.model_fields_set
    try:
        preference = Preference.made(
            body.priority if "priority" in given else now.priority,
            body.exceptions if "exceptions" in given else now.exceptions,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    svc.registry.preference = preference
    for name, value in preference.kept().items():
        await svc.store.set_setting(name, value)
    svc.bus.publish("auto", preference.public())
