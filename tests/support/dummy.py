"""A fake downloader for queue tests: prints progress, can fail, run slowly, and
list "files" (the ``files`` option, unless they're ``unlisted``: a run of everything) that
it then downloads one per step, unless they are ``gone``, or ``broken`` (they fail, this
time), or ``slow`` (they trickle in until they're stopped; left out of a run of everything
as dl-ui asks). Their sizes can come from a lookup after listing, and their pictures from
a URL. Each listing, lookup and run notes the way it would go (its proxy, or "direct", and
its cache) in ``routes.txt`` in the job's folder."""

from __future__ import annotations

import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from dlui.downloaders import Downloader, Item, JobState, RunContext
from dlui.downloaders.base import Details
from dlui.downloaders.options import OptionSpec

_SCRIPT = """
import socket, sys, time
steps, delay, error, done, gone, broken, slow, connect, *files = sys.argv[1:]
if connect:  # as a tool that goes around its proxy would ("?...": it can do without that)
    host, port = connect.lstrip("?").rsplit(":", 1)
    try:
        socket.create_connection((host.strip("[]"), int(port)), 5).close()
    except OSError:
        if connect[0] != "?":
            raise
if error.startswith("!"):  # its site's error, before any file
    sys.exit(f"ERROR: {error[1:]}")
for i, name in enumerate(files or [None] * int(steps), 1):
    print(f"PROGRESS {i} {len(files) or steps}", flush=True)
    if name:
        print(f"FILE {name}", flush=True)
    if name and name in slow.split(","):  # a trickle: 500 bytes/s, until it's stopped
        for n in range(1, 100_000):
            print(f"BYTES {100 * n}", flush=True)
            time.sleep(0.2)
    time.sleep(float(delay))
    if name in gone.split(","):
        print(f"GONE {name}", flush=True)
    elif name in broken.split(","):
        print(f"BROKEN {name}", flush=True)
    elif name:
        open(done, "a").write(name + "\\n")
if error:
    sys.exit(f"ERROR: {error}")
if set(files) & {*gone.split(","), *broken.split(",")}:
    sys.exit(4)
print("DONE", flush=True)
"""


# A lookup: 1000 bytes per letter of each file's key, after the delay; a busy file's server is
# busy the first time (as noted in the job's folder, where lookups run), or always ("!key").
_LOOK_UP = """
import os, sys, time
delay, busy, *keys = sys.argv[1:]
for i, key in enumerate(keys):
    time.sleep(float(delay))
    if "!" + key in busy.split(",") or key in busy.split(",") and not os.path.exists("busy-" + key):
        open("busy-" + key, "w").close()
        print(i, "busy", flush=True)
    else:
        print(i, 1000 * len(key), flush=True)
"""


class Dummy(Downloader):
    id = "dummy"
    name = "dummy"
    binary = sys.executable
    can_list = True
    skips = True
    options = (
        OptionSpec("steps", "Steps", "text", default="3", pattern=r"[1-9]\d{0,3}"),
        OptionSpec("delay", "Delay", "text", default="0.01", pattern=r"\d+(\.\d+)?"),
        # The error to fail with, e.g. "HTTP Error 404: Not Found" ("!…": before any file);
        # empty: succeed; @path: as a file says as it runs
        OptionSpec("fail", "Fail", "text", default=""),
        OptionSpec("files", "Files", "text", default=""),  # comma-separated names; @path: in a file
        OptionSpec("gone", "Gone", "text", default=""),  # files the "site" no longer has
        # Files that fail this time, not for good ("503"); @path: those in a file as it runs
        OptionSpec("broken", "Broken", "text", default=""),
        OptionSpec("slow", "Slow", "text", default=""),  # files that trickle in; @path: as above
        OptionSpec("look_up", "Look up sizes", "bool", default=False),  # 1000 bytes per letter
        OptionSpec(
            "per_letter", "Bytes a letter", "text", default="1000", pattern=r"\d+"
        ),  # (as looked up)
        OptionSpec("thumb", "Picture", "text", default=""),  # each file's picture: {name} in it
        OptionSpec("whole", "Pictures whole", "bool", default=False),  # each its picture: whole
        OptionSpec("list_delay", "Listing takes", "text", default="0", pattern=r"\d+(\.\d+)?"),
        # A file a line, this long apart (as gallery-dl's that fetch a page of each): found
        # one at a time; empty: all at once, once the listing ends.
        OptionSpec("list_each", "A file each", "text", default="", pattern=r"\d+(\.\d+)?"),
        OptionSpec("list_last", "Last once", "text", default=""),  # a path: its last file, once
        # it's there (the others found)
        OptionSpec("look_delay", "Lookup takes", "text", default=""),  # a file; empty: Delay
        OptionSpec("busy", "Busy", "text", default=""),  # files the first lookup gets no size
        # of; "!name": none ever does
        # host:port, around its proxy ("?...": and does without it if it can't)
        OptionSpec("connect", "Connects to", "text", default=""),
        OptionSpec("unlisted", "Unlisted", "bool", default=False),  # its site lists nothing
    )
    lists_by = lists_alone = frozenset({"files"})  # (its files, listed again as they change)
    sized_by = frozenset({"per_letter"})  # (their sizes, looked up again)

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        note_route(ctx, "run")
        files = [name for name in _names(options) if name not in ctx.skip]
        if ctx.selection is not None:
            files = [item.key for item in ctx.selection]
        done = str(ctx.job_dir / "done.txt")
        return [
            sys.executable,
            "-c",
            _SCRIPT,
            options["steps"],
            options["delay"],
            _now(options["fail"]),
            done,
            options["gone"],
            _now(options["broken"]),
            _now(options["slow"]),
            options["connect"],
            *files,
        ]

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item] | None:
        if not options["files"] or options["unlisted"]:
            return None
        note_route(ctx, "list")

        def item(i: int, name: str) -> Item:
            return Item(
                name,
                f"{name}.bin",
                size=None if options["look_up"] else 100 * i,
                thumb=(picture := options["thumb"].replace("{name}", name) or None),
                url=picture if options["whole"] else None,  # the file itself: its picture
            )

        if options["list_each"]:
            script = "import os, sys, time\nlast, *names = sys.argv[2:]\n"
            script += "for n, name in enumerate(names, 1):\n    time.sleep(float(sys.argv[1]))\n"
            script += "    while last and n == len(names) and not os.path.exists(last):\n"
            script += "        time.sleep(0.05)\n    print(name, flush=True)"
            argv = [sys.executable, "-c", script, options["list_each"], options["list_last"]]
            argv += _names(options)
            count = 0

            async def each(line: str) -> None:
                nonlocal count
                count += 1
                await found([item(count, line)])  # type: ignore[misc]

            output = await (run(argv, lines=each) if found else run(argv))
            return [item(i, name) for i, name in enumerate(output.split(), 1)]
        script = "import json, sys, time\ntime.sleep(float(sys.argv[1]))\n"
        script += "print(json.dumps(sys.argv[2:]))"
        names = json.loads(
            await run([sys.executable, "-c", script, options["list_delay"], *_names(options)])
        )
        return [item(i, name) for i, name in enumerate(names, 1)]

    def details_command(
        self, options: dict[str, Any], ctx: RunContext, items: list[Item]
    ) -> Details:
        if not options["look_up"]:
            return None
        note_route(ctx, "look up")
        delay = options["look_delay"] or options["delay"]
        script = _LOOK_UP.replace("1000", options["per_letter"])  # (digits)
        argv = [sys.executable, "-c", script, delay, options["busy"], *(i.key for i in items)]

        def read(line: str) -> tuple[Item, dict[str, Any] | None]:
            i, size = line.split()
            return items[int(i)], None if size == "busy" else {"size": int(size)}

        return argv, read

    def done_keys(self, ctx: RunContext) -> set[str]:
        path = ctx.job_dir / "done.txt"
        return set(path.read_text().split()) if path.is_file() else set()

    def whole(self, item: Item) -> bool:
        return item.thumb is not None and item.thumb == item.url

    def destination(self, ctx: RunContext, item: Item) -> Path:
        return ctx.download_dir / "dummy" / item.name

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        parts = {item.key: ctx.download_dir / "dummy" / f"{item.name}.part" for item in items}
        return {key: [str(part)] for key, part in parts.items() if part.is_file()}

    def note_done(self, ctx: RunContext, keys: list[str]) -> None:
        with (ctx.job_dir / "done.txt").open("a") as record:
            record.write("".join(f"{key}\n" for key in keys))

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if line.startswith("FILE "):
            state.update(downloading=[line[5:]])
            return True
        if line.startswith("BYTES "):
            state.update(file_bytes=int(line[6:]))
            return True
        if line.startswith("PROGRESS "):
            i, n = map(int, line.split()[1:3])
            state.set_progress(100 * i / n)
            return True
        if line.startswith("GONE "):
            state.failed += 1
            self.note_gone(state, ctx, line[5:], "404 Not Found")
        elif line.startswith("BROKEN "):
            state.failed += 1
            self.note_failed(state, ctx, line[7:], "503 Service Unavailable")
        elif line.startswith("ERROR: "):
            state.add_error(line[7:])
            state.failed += 1
        return None


def note_route(ctx: RunContext, step: str) -> None:
    with (ctx.job_dir / "routes.txt").open("a") as routes:
        routes.write(f"{step}\t{ctx.proxy.url if ctx.proxy else 'direct'}\t{ctx.cache_dir}\n")


def routes(job_dir: Any) -> list[tuple[str, str, str]]:
    """The steps a dummy job took: (step, proxy URL or "direct", cache folder)."""
    path = job_dir / "routes.txt"
    lines = path.read_text().splitlines() if path.is_file() else []
    return [tuple(line.split("\t")) for line in lines]


def _now(option: str) -> str:
    """An option as given, or as a file named after an @ says now."""
    return Path(option[1:]).read_text().strip() if option.startswith("@") else option


def _names(options: dict[str, Any]) -> list[str]:
    """The files' names: given, or as a file named after an @ says now (the "site" may have
    more by now)."""
    files = options["files"]
    if files.startswith("@"):
        files = Path(files[1:]).read_text().strip()
    return files.split(",") if files else []
