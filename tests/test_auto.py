"""A link that Auto's pick finds nothing at goes to the next tool that knows its site, if that one
finds something there (``queue.hunches``)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.downloaders import Item, RunContext
from dlui.errors import UserError
from tests.conftest import wait_job, wait_listed, wait_until
from tests.support.dummy import Dummy, note_route, routes

LINK = "https://s.test/post/1"
NOTHING = "[s] 1: There is no video in this post"  # (as yt-dlp says so)


class Knows(Dummy):
    """One of the tools that Auto has in an order: it knows s.test, and finds at its links the files
    it's given (``files``), or fails to list them (``fail``)."""

    def __init__(self, tool: str) -> None:
        self.id = self.name = tool

    def knows_site(self, url: str) -> bool:
        return "s.test" in url

    def score(self, url: str) -> int:
        return 80 if self.knows_site(url) else 0

    async def list_items(  # type: ignore[no-untyped-def]
        self, url: str, options: dict[str, Any], ctx: RunContext, run, found=None
    ) -> list[Item] | None:
        note_route(ctx, f"asked {self.id}")
        if options["fail"]:
            raise UserError(f"Could not list the files: {options['fail']}")
        return await super().list_items(url, options, ctx, run, found) if options["files"] else []


@pytest.fixture
def client(settings, registry) -> Iterator[TestClient]:
    for tool in ("gallerydl", "ytdlp", "cyberdl"):
        registry.add(Knows(tool))
    with TestClient(create_app(settings, registry)) as c:
        wait_until(lambda: registry.versions.get("cyberdl"))  # (else it isn't installed)
        yield c


def add(client: TestClient, tool: str = "auto", **body: Any) -> dict[str, Any]:
    res = client.post("/api/jobs", json={"url": LINK, "tool": tool, **body})
    assert res.status_code == 201, res.text
    return res.json()[0]


def asked(client: TestClient, job: dict[str, Any]) -> list[str]:
    """The tools that were asked for a job's files, in order."""
    jobs_dir = client.app.state.services.settings.jobs_dir
    steps = [step for step, *_ in routes(jobs_dir / job["id"])]
    return [step.removeprefix("asked ") for step in steps if step.startswith("asked ")]


@pytest.mark.parametrize("paused", [True, False])
def test_the_next_tool_that_finds_something_takes_a_link_over(client, tmp_path, paused):
    """As its files are listed, waiting or running (not one of its tries), with the options given
    for it. Its first file is enough: then it lists them all, as its own."""
    last = tmp_path / "last"
    some = {"files": "a,b", "list_each": "0.01", "list_last": str(last)}
    job = add(client, paused=paused, options={"ytdlp": {"fail": NOTHING}, "cyberdl": some})
    assert job["tool"] == "gallerydl"

    def tool() -> str:
        return client.get(f"/api/jobs/{job['id']}").json()["tool"]

    wait_until(lambda: tool() != "gallerydl", 30)
    assert tool() == "cyberdl"
    last.touch()
    job = wait_listed(client, job["id"], looked_up=False) if paused else wait_job(client, job["id"])
    assert (job["tool"], job["requested_tool"], job["options"]["files"]) == (
        *("cyberdl", "auto", "a,b"),
    )
    assert job["listing"]["total"] == 2
    assert (job["status"], job["attempts"]) == (("paused", 0) if paused else ("completed", 1))
    assert asked(client, job) == ["gallerydl", "ytdlp", "cyberdl", "cyberdl"]
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert "[dl-ui] No files found: handing over to cyberdl" in log


def test_a_link_that_none_finds_anything_at_stays_with_the_first(client):
    """And its error with it, as if it alone had been asked."""
    job = add(client, paused=True, options={"ytdlp": {"fail": NOTHING}})
    job = wait_listed(client, job["id"])
    assert (job["tool"], job["listing"]["error"]) == ("gallerydl", "No files found")
    assert asked(client, job) == ["gallerydl", "ytdlp", "cyberdl"]


@pytest.mark.parametrize(
    ("fail", "others"),
    [
        ("Unable to extract the post's data", True),
        ("An unexpected error occurred: KeyError - 'media'. Please report this issue", True),
        ("HttpError: '401 Unauthorized' for 'https://s.test/'", False),  # (it's its user's to do)
        ("HttpError: '403 Forbidden' for 'https://s.test/'", False),
        ("Cloudflare challenge", False),
        ("A captcha is to be solved", False),
        ("HttpError: '404 Not Found' for 'https://s.test/'", False),  # (it's gone, for them too)
        ("HttpError: '503 Busy' for 'https://s.test/'", False),  # (later, by itself)
    ],
)
def test_the_others_are_asked_where_it_may_be_the_tool(client, fail, others):
    """Not where it's the site, or what the link leads to: they'd be told the same. Nor where it
    turned that tool down: it isn't asked by one after another."""
    some = {"ytdlp": {"files": "a"}}
    job = add(client, paused=True, options={"gallerydl": {"fail": fail}} | some)
    wait_until(lambda: asked(client, job) == ["gallerydl", *["ytdlp"] * 2 * others], 30)
    job = wait_listed(client, job["id"], looked_up=False)
    assert job["tool"] == ("ytdlp" if others else "gallerydl")


def test_none_takes_over_a_link_whose_tool_was_the_users_choice(client):
    """Picked by hand, or the one that its site always has."""
    some = {"cyberdl": {"files": "a"}}
    job = wait_listed(client, add(client, "gallerydl", paused=True)["id"])
    assert asked(client, job) == ["gallerydl"]
    client.delete(f"/api/jobs/{job['id']}")
    client.put("/api/settings", json={"auto": {"exceptions": {"s.test": "ytdlp"}}})
    job = wait_listed(client, add(client, paused=True, options=some)["id"])
    assert (job["tool"], asked(client, job)) == ("ytdlp", ["ytdlp"])
