"""A fake downloader for queue tests: prints progress, can fail, run slowly, and
list "files" (the ``files`` option) that it then downloads one per step."""

from __future__ import annotations

import json
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from dlui.downloaders import Downloader, Item, JobState, RunContext
from dlui.options import OptionSpec

_SCRIPT = """
import sys, time
steps, delay, error, done, *files = sys.argv[1:]
for i, name in enumerate(files or [None] * int(steps), 1):
    print(f"PROGRESS {i} {len(files) or steps}", flush=True)
    time.sleep(float(delay))
    if name:
        open(done, "a").write(name + "\\n")
if error:
    sys.exit(f"ERROR: {error}")
print("DONE", flush=True)
"""


class Dummy(Downloader):
    id = "dummy"
    name = "dummy"
    binary = sys.executable
    can_list = True
    options = (
        OptionSpec("steps", "Steps", "text", default="3", pattern=r"[1-9]\d{0,3}"),
        OptionSpec("delay", "Delay", "text", default="0.01", pattern=r"\d+(\.\d+)?"),
        # The error to fail with, e.g. "HTTP Error 404: Not Found"; empty: succeed.
        OptionSpec("fail", "Fail", "text", default=""),
        OptionSpec("files", "Files", "text", default=""),  # comma-separated names
    )

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        files = options["files"].split(",") if options["files"] else []
        if ctx.selection is not None:
            files = [item.key for item in ctx.selection]
        done = str(ctx.job_dir / "done.txt")
        return [
            sys.executable,
            "-c",
            _SCRIPT,
            options["steps"],
            options["delay"],
            options["fail"],
            done,
            *files,
        ]

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> list[Item] | None:
        if not options["files"]:
            return None
        names = json.loads(
            await run(
                [
                    sys.executable,
                    "-c",
                    "import json, sys; print(json.dumps(sys.argv[1:]))",
                    *options["files"].split(","),
                ]
            )
        )
        return [Item(name, f"{name}.bin", size=100 * i) for i, name in enumerate(names, 1)]

    def done_keys(self, ctx: RunContext) -> set[str]:
        path = ctx.job_dir / "done.txt"
        return set(path.read_text().split()) if path.is_file() else set()

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if line.startswith("PROGRESS "):
            i, n = map(int, line.split()[1:3])
            state.set_progress(100 * i / n)
            return True
        if line.startswith("ERROR: "):
            state.add_error(line[7:])
        return None
