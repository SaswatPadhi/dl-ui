"""What these tests share: the tools, what a run goes by, and what its command line says."""

from __future__ import annotations

import json
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path

from dlui.downloaders import RunContext, default_registry
from dlui.jail.sandbox import Secret
from dlui.proxies import ProxyProfile

REG = default_registry()
YT, GDL, CURL = REG.get("ytdlp"), REG.get("gallerydl"), REG.get("curl")
MEGA = REG.get("megatools")
# MEGA's links: a file's (its key: 43 characters), a folder's (22), one of a folder's files
MEGA_FILE = "https://mega.nz/file/AbCdEfGh#0123456789abcdefghijklmnopqrstuvwxyzABCDEFG"
MEGA_FOLDER = "https://mega.nz/folder/hhhhhhhz#ms1HLf-D_9R3CoIFHwPJ3g"
SOCKS = ProxyProfile("home", "Home", "socks5h://user:p%40ss@host.docker.internal:1080")
HTTP = ProxyProfile("corp", "Corp", "http://proxy.lan:3128")


def ctx(tmp_path: Path, proxy=None, url="https://example.com/x", cookies=None) -> RunContext:
    job_dir = tmp_path / "job"
    job_dir.mkdir(exist_ok=True)
    (tmp_path / "dl").mkdir(exist_ok=True)  # as the queue makes sure, before a download
    return RunContext(
        url=url,
        download_dir=tmp_path / "dl",
        config_dir=tmp_path / "cfg",
        kept_dir=tmp_path / "cache",
        job_dir=job_dir,
        proxy=proxy,
        cookies=cookies,
    )


def marked(line: str, c: RunContext) -> str:
    """A line of yt-dlp's own (``[dlui] ...``, ``[dlui-pp] ...``), as its run marks them: with
    the run's token; any other as it is."""
    return re.sub(r"^\[(dlui(?:-\w+)?)\] ", lambda m: f"[{m[1]} {c.token}] ", line)


def flag(argv: list[str], name: str) -> str | None:
    """Value following the last occurrence of ``name`` in argv."""
    idx = [i for i, a in enumerate(argv) if a == name]
    return argv[idx[-1] + 1] if idx else None


def values(argv: list[str], name: str) -> list[str]:
    """The values following each occurrence of ``name`` in argv."""
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == name]


def secret(argv: list[str], name: str) -> str:
    """What the one file that dl-ui gives a command in memory after ``name`` says (but for the
    headers it gives curl: ``sent``)."""
    found = [value for value in values(argv, name) if isinstance(value, Secret)]
    found = [value for value in found if value != "<headers.curlrc>"]
    assert len(found) == 1, argv
    return found[0].text


def sent(argv: list[str]) -> dict[str, str]:
    """The headers that dl-ui gives a curl command, in a file in memory."""
    text = next(value.text for value in values(argv, "-K") if value == "<headers.curlrc>")
    lines = [json.loads(line.removeprefix("header = ")) for line in text.splitlines()]
    return dict(line.split(": ", 1) for line in lines)


def ytdlp_proxy(argv: list[str]) -> list[str]:
    """yt-dlp's proxy settings, from its config file of the profile's."""
    return shlex.split(secret(argv, "--config-locations"))


def left(until: str) -> float:
    """How long till then, in seconds (a step's: ``JobState.step``)."""
    return (datetime.fromisoformat(until) - datetime.now(UTC)).total_seconds()


def runner(outputs: dict[str, object]):
    """A fake ``run`` for list_items(): JSON output by the URL at the end of argv."""
    calls = []

    async def run(argv: list[str]) -> str:
        calls.append(argv)
        out = outputs[argv[-1]]
        return out if isinstance(out, str) else json.dumps(out)

    return run, calls
