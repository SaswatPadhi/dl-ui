"""Download groups: store, JobManager lifecycle, sorting, ungrouping/regrouping, and API."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from dlui import api
from dlui.auth import Authenticator
from dlui.browse import Totals
from dlui.config import Settings
from dlui.db import Database
from dlui.downloaders import default_registry
from dlui.events import EventBus
from dlui.peeks import Peeks
from dlui.queue import JobError, JobManager
from dlui.serverlog import ServerLog
from dlui.services import Services
from dlui.store import CANCELLED, COMPLETED, PAUSED, QUEUED, Store
from dlui.trash import Trash
from dlui.upstream import Upstream
from dlui.watch import Watcher
from tests.support.dummy import Dummy


async def _env(tmp_path: Path):
    """Build a real SQLite + Store + JobManager + Services stack (no subprocesses spawned)."""
    settings = Settings(
        config_dir=tmp_path / "config",
        download_dir=tmp_path / "downloads",
        min_free_gb=0,
        auth="none",
    )
    settings.ensure_dirs()
    reg = default_registry()
    reg.add(Dummy())
    db = Database(settings.db_path)
    await db.connect()
    store = Store(db)
    bus = EventBus()
    manager = JobManager(settings, store, reg, bus)
    manager.positions = {}
    manager.group_positions = {}
    auth = Authenticator(settings)
    auth.db = db
    trash = Trash(manager)
    upstream = Upstream(reg, store, settings.config_dir)
    base = settings.download_dir.resolve()
    svc = Services(
        settings=settings,
        store=store,
        registry=reg,
        bus=bus,
        manager=manager,
        auth=auth,
        log=ServerLog(),
        trash=trash,
        upstream=upstream,
        totals=Totals(base),
        peeks=Peeks(base, settings.download_dir, settings.previews_dir),
        watcher=Watcher(manager),
    )
    return db, store, bus, manager, svc


def _drain(q: asyncio.Queue) -> list[tuple[str, dict]]:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


async def _add_dummy(manager: JobManager, urls: list[str], *, paused: bool = True, **kwargs):
    tool = manager.registry.get("dummy")
    jobs = [manager.make_job(u, "dummy", tool, None, "direct", None, paused=paused) for u in urls]
    return await manager.add_jobs(jobs, **kwargs)


async def test_group_create_rename_ungroup_and_no_groups_of_one(tmp_path):
    db, store, bus, manager, _ = await _env(tmp_path)
    events = bus.subscribe()
    try:
        j1, j2, j3 = await _add_dummy(
            manager, ["https://a.test/1", "https://a.test/2", "https://a.test/3"]
        )
        _drain(events)

        # Reject fewer than two distinct jobs
        with pytest.raises(JobError) as exc:
            await manager.create_group([j1.id])
        assert exc.value.status == 422
        with pytest.raises(JobError):
            await manager.create_group([j1.id, j1.id])

        # Create a 3-job group (auto-named: name is None)
        grp = await manager.create_group([j1.id, j2.id, j3.id])
        assert grp.name is None
        assert [j.group_id for j in await manager.list_jobs()] == [grp.id, grp.id, grp.id]
        emitted = _drain(events)
        assert any(name == "group" and data["id"] == grp.id for name, data in emitted)
        grouped_ids = {
            data["id"] for name, data in emitted if name == "job" and data.get("group") == grp.id
        }
        assert grouped_ids == {j1.id, j2.id, j3.id}

        # Rename, then blank resets back to automatic (None)
        renamed = await manager.rename_group(grp.id, "  Mirrors  ")
        assert renamed.name == "Mirrors"
        assert (await manager.get_group(grp.id)).name == "Mirrors"
        reset = await manager.rename_group(grp.id, "   ")
        assert reset.name is None

        # Removing one job leaves 2: group survives
        removed = await manager.remove_from_group(grp.id, [j3.id])
        assert removed == [j3.id]
        assert (await manager.get_job(j3.id)).group_id is None
        assert await store.group_job_ids(grp.id) == [j1.id, j2.id]

        # Removing one more leaves 1: group dissolves automatically
        _drain(events)
        await manager.remove_from_group(grp.id, [j2.id])
        assert await store.get_group(grp.id) is None
        assert (await manager.get_job(j1.id)).group_id is None
        assert any(
            name == "group_removed" and data["id"] == grp.id for name, data in _drain(events)
        )

        # Ungroup dissolves an entire group while keeping all jobs
        g2 = await manager.create_group([j1.id, j2.id], name="Temp")
        ungrouped = await manager.ungroup(g2.id)
        assert set(ungrouped) == {j1.id, j2.id}
        assert await store.get_group(g2.id) is None
        assert all(j.group_id is None for j in await manager.list_jobs())

        # Deleting a job from a 2-job group dissolves the group
        g3 = await manager.create_group([j1.id, j2.id], name="Pair")
        await manager.remove(j2.id)
        assert await store.get_group(g3.id) is None
        assert (await manager.get_job(j1.id)).group_id is None
    finally:
        await manager.stop()
        await db.close()


async def test_regroup_move_merge_and_save_job_preserves_group(tmp_path):
    db, store, _, manager, _ = await _env(tmp_path)
    try:
        j1, j2, j3, j4 = await _add_dummy(
            manager,
            ["https://a.test/1", "https://a.test/2", "https://a.test/3", "https://a.test/4"],
        )
        g1 = await manager.create_group([j1.id, j2.id], name="First")
        g2 = await manager.create_group([j3.id, j4.id], name="Second")

        # save_job on a stale Job snapshot must never overwrite concurrent group assignment
        stale = await manager.get_job(j1.id)
        stale.group_id = None
        stale.title = "Updated Title"
        await store.save_job(stale)
        fresh = await manager.get_job(j1.id)
        assert fresh.title == "Updated Title"
        assert fresh.group_id == g1.id

        # Moving j2 from g1 into g2 leaves g1 with only j1 -> g1 dissolves!
        await manager.add_to_group(g2.id, [j2.id])
        assert await store.get_group(g1.id) is None
        assert (await manager.get_job(j1.id)).group_id is None
        assert set(await store.group_job_ids(g2.id)) == {j2.id, j3.id, j4.id}

        # Regroup j1 + j2 into a new group g3 (g2 keeps j3 + j4)
        g3 = await manager.create_group([j1.id, j2.id], name="Third")
        assert set(await store.group_job_ids(g3.id)) == {j1.id, j2.id}
        assert set(await store.group_job_ids(g2.id)) == {j3.id, j4.id}

        # Merge g3 into g2 (self-merge rejected)
        with pytest.raises(JobError) as exc:
            await manager.merge_group(g2.id, g2.id)
        assert exc.value.status == 422

        merged = await manager.merge_group(g3.id, g2.id)
        assert merged.id == g2.id
        assert await store.get_group(g3.id) is None
        assert set(await store.group_job_ids(g2.id)) == {j1.id, j2.id, j3.id, j4.id}
    finally:
        await manager.stop()
        await db.close()


async def test_add_jobs_into_new_or_existing_group_and_clear_prunes(tmp_path):
    db, store, _, manager, _ = await _env(tmp_path)
    try:
        # Adding a single link with group="new" is rejected (no groups of one)
        with pytest.raises(JobError) as exc:
            await _add_dummy(manager, ["https://a.test/solo"], group="new")
        assert exc.value.status == 422

        # Adding 2 links with group="new" creates the group at the top
        j1, j2 = await _add_dummy(
            manager, ["https://a.test/a", "https://a.test/b"], group="new", group_name="Pack"
        )
        assert j1.group_id is not None and j1.group_id == j2.group_id
        gid = j1.group_id
        assert (await manager.get_group(gid)).name == "Pack"

        # Adding another link into that existing group places it on top inside the group
        (j3,) = await _add_dummy(manager, ["https://a.test/c"], group=gid)
        assert j3.group_id == gid
        assert (await store.group_job_ids(gid))[0] == j3.id

        # Mark j1 completed and j2 cancelled; clear(gid) removes them and dissolves the group
        j1.status, j2.status = COMPLETED, CANCELLED
        await store.save_job(j1)
        await store.save_job(j2)
        cleared = await manager.clear(gid)
        assert set(cleared) == {j1.id, j2.id}
        assert await store.get_group(gid) is None
        assert (await manager.get_job(j3.id)).group_id is None
    finally:
        await manager.stop()
        await db.close()


async def test_group_sort_and_pause_resume(tmp_path):
    db, store, bus, manager, _ = await _env(tmp_path)
    events = bus.subscribe()
    try:
        # Two groups and one ungrouped job with different statuses
        j1, j2, j3, j4, solo = await _add_dummy(
            manager,
            [
                "https://a.test/1",
                "https://a.test/2",
                "https://a.test/3",
                "https://a.test/4",
                "https://a.test/solo",
            ],
            paused=True,
        )
        g_done = await manager.create_group([j1.id, j2.id], name="Done Group")
        g_mix = await manager.create_group([j3.id, j4.id], name="Mixed Group")

        # Set statuses: g_done = completed+completed, g_mix = completed+queued, solo = paused
        for j, st in [
            (j1, COMPLETED),
            (j2, COMPLETED),
            (j3, COMPLETED),
            (j4, QUEUED),
            (solo, PAUSED),
        ]:
            j.status = st
            await store.save_job(j)

        _drain(events)
        job_pos, grp_pos = await manager.sort("status", first=True)

        # Within g_mix, queued (j4) comes before completed (j3)
        assert job_pos[j4.id] < job_pos[j3.id]
        # Top-level order: g_mix (has queued) < solo (paused) < g_done (all completed)
        assert grp_pos[g_mix.id] < job_pos[solo.id] < grp_pos[g_done.id]

        # "order" event carries both job positions and group positions
        order_ev = next(data for name, data in _drain(events) if name == "order")
        assert order_ev["groups"] == grp_pos

        # Reverse sort (completed first): g_done and g_mix (both have completed) rank before solo
        job_pos_asc, grp_pos_asc = await manager.sort("status", first=False)
        assert job_pos_asc[j3.id] < job_pos_asc[j4.id]
        assert grp_pos_asc[g_done.id] < job_pos_asc[solo.id]
        assert grp_pos_asc[g_mix.id] < job_pos_asc[solo.id]

        # Pause & resume group
        paused = await manager.pause_group(g_mix.id)
        assert [j.id for j in paused] == [j4.id]
        assert (await manager.get_job(j4.id)).status == PAUSED
        resumed = await manager.resume_group(g_mix.id)
        assert [j.id for j in resumed] == [j4.id]
        assert (await manager.get_job(j4.id)).status == QUEUED
    finally:
        await manager.stop()
        await db.close()


async def test_group_api_handlers_and_state_payload(tmp_path):
    db, _, _, manager, svc = await _env(tmp_path)
    try:
        # POST /jobs with group="new"
        created = await api.create_jobs(
            api.JobCreate(
                urls=["https://a.test/x", "https://a.test/y"],
                tool="dummy",
                paused=True,
                group="new",
                group_name="API Group",
            ),
            svc,
        )
        assert len(created) == 2
        gid = created[0]["group"]
        assert gid is not None and created[1]["group"] == gid

        # GET /state includes groups and jobs with "group" field
        snap = await api.state_payload(svc)
        assert len(snap["groups"]) == 1
        assert snap["groups"][0]["id"] == gid
        assert snap["groups"][0]["name"] == "API Group"

        # PATCH /groups/{id}
        updated = await api.update_group(gid, api.GroupUpdate(name="Renamed"), svc)
        assert updated["name"] == "Renamed"

        # POST /jobs into existing group
        extra = await api.create_jobs(
            api.JobCreate(urls=["https://a.test/z"], tool="dummy", paused=True, group=gid),
            svc,
        )
        assert extra[0]["group"] == gid

        # DELETE /groups/{id}/jobs/{job_id}
        res = await api.remove_group_job(gid, extra[0]["id"], svc)
        assert res["removed"] == [extra[0]["id"]]
        assert (await manager.get_job(extra[0]["id"])).group_id is None

        # POST /jobs/sort returns both positions and groups
        sorted_res = await api.sort_jobs(svc, api.SortRequest(by="added", order="desc"))
        assert gid in sorted_res["groups"]

        # DELETE /groups/{id} ungroups everything
        ungrouped = await api.delete_group(gid, svc)
        assert set(ungrouped["ungrouped"]) == {created[0]["id"], created[1]["id"]}
        assert await api.list_groups(svc) == []
    finally:
        await manager.stop()
        await db.close()
