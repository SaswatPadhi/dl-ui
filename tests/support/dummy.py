"""A fake downloader for queue tests: prints progress, can fail or hang."""

from __future__ import annotations

import sys
from typing import Any

from dlui.downloaders import Downloader, JobState, RunContext
from dlui.options import OptionSpec

_SCRIPT = """
import sys, time
steps, delay, fail = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3] == "1"
for i in range(1, steps + 1):
    print(f"PROGRESS {i} {steps}", flush=True)
    time.sleep(delay)
if fail:
    print("ERROR: boom", file=sys.stderr, flush=True)
    sys.exit(3)
print("DONE", flush=True)
"""


class Dummy(Downloader):
    id = "dummy"
    name = "dummy"
    binary = sys.executable
    options = (
        OptionSpec("steps", "Steps", "int", default=3, min=1, max=10000),
        OptionSpec("delay", "Delay", "text", default="0.01", pattern=r"\d+(\.\d+)?"),
        OptionSpec("fail", "Fail", "bool", default=False),
    )

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        return [
            sys.executable,
            "-c",
            _SCRIPT,
            str(options["steps"]),
            options["delay"],
            "1" if options["fail"] else "0",
        ]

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
