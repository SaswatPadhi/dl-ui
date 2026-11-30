"""A fake downloader for queue tests: prints progress, can fail or run slowly."""

from __future__ import annotations

import sys
from typing import Any

from dlui.downloaders import Downloader, JobState, RunContext
from dlui.options import OptionSpec

_SCRIPT = """
import sys, time
steps, delay, error = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
for i in range(1, steps + 1):
    print(f"PROGRESS {i} {steps}", flush=True)
    time.sleep(delay)
if error:
    sys.exit(f"ERROR: {error}")
print("DONE", flush=True)
"""


class Dummy(Downloader):
    id = "dummy"
    name = "dummy"
    binary = sys.executable
    options = (
        OptionSpec("steps", "Steps", "text", default="3", pattern=r"[1-9]\d{0,3}"),
        OptionSpec("delay", "Delay", "text", default="0.01", pattern=r"\d+(\.\d+)?"),
        # The error to fail with, e.g. "HTTP Error 404: Not Found"; empty: succeed.
        OptionSpec("fail", "Fail", "text", default=""),
    )

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        return [sys.executable, "-c", _SCRIPT, options["steps"], options["delay"], options["fail"]]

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
