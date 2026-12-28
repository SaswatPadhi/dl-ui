"""The page's code asks for nothing that the server doesn't have."""

import re
from pathlib import Path

from fastapi import FastAPI

import dlui
from dlui.api import router

JS = Path(dlui.__file__).parent / "web" / "js"
# api("/jobs/clear", { method: "POST" … }), or a link's or a picture's `api/jobs/${id}/page`: its
# path, as far as its query, and its method, where that's said
ASKED = re.compile(
    r"""(?:\bapi\(["`]|["`]api)(/[^?"`]*)[^"`]*["`](?:,\s*\{[^}]*?\bmethod:\s*"(\w+)")?"""
)


def test_each_address_is_one_of_the_servers():
    """One mistyped, or whose route was renamed, would fail only as it's asked for."""
    server = FastAPI()
    server.include_router(router)
    routes = [
        (method.upper(), re.sub(r"\{\w+\}", "1", path))  # ({job_id}: 1, say)
        for path, methods in server.openapi()["paths"].items()
        for method in methods
    ]
    asked = [
        (file.name, method or "GET", path)
        for file in sorted(JS.glob("*.js"))
        for path, method in ASKED.findall(file.read_text())
    ]
    assert asked

    def there(method: str, path: str) -> bool:
        # (${id}: anything, but another part of the path)
        parts = map(re.escape, re.split(r"\$\{[^}]*\}?", path))
        address = re.compile("/api" + "[^/]*".join(parts))
        return any(way == method and address.fullmatch(route) for way, route in routes)

    assert not [each for each in asked if not there(*each[1:])]
