"""The browser's container (browser/): its parts by themselves, and its image as it's built, driven
as dl-ui drives it (``half``), on stand-in hosts (``hosts``). The image's tests need Docker, and
its name in ``DLUI_BROWSER_IMAGE``: without it they're skipped (CI's browser workflow has it).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

BROWSER = Path(__file__).parents[2] / "browser"
IMAGE = os.environ.get("DLUI_BROWSER_IMAGE", "")

if BROWSER.exists():
    sys.path.insert(0, str(BROWSER))
else:  # (dl-ui's own image, which has its tests, but not the browser's code)
    collect_ignore_glob = ["test_*.py"]


@pytest.fixture(scope="session")
def half() -> Iterator:
    """The container, started, with dl-ui's end of it."""
    if not IMAGE:
        pytest.skip("needs the browser's image: DLUI_BROWSER_IMAGE=... pytest tests/browser")
    from tests.browser.half import Half

    options = os.environ.get("DLUI_BROWSER_OPTIONS", "").split()  # (docker run's: code mounted)
    with Half(IMAGE, *options) as started:
        yield started


@pytest.fixture
def hosts() -> Iterator:
    from tests.browser.hosts import Hosts

    with Hosts() as started:
        yield started
