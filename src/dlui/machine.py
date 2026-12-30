"""Machine figures for the Tasks window: CPU, memory and load for the whole machine, read from
/proc, and the CPU time and memory used by one container, read from its cgroup.

Inside a container, /proc/stat, /proc/meminfo and /proc/loadavg describe the whole machine, while
/sys/fs/cgroup describes the container. dl-ui reads its own container here; dl-ui's browser runs
in a second container, reads its own the same way, and reports it over the control socket.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROC, CGROUP = Path("/proc"), Path("/sys/fs/cgroup")
STEP = 0.5  # seconds: minimum time between two readings (callers within it share the last result)
FIRST = 0.25  # seconds: gap between the two readings taken when there is no recent one
STALE = 10.0  # seconds: a previous reading older than this is too old to compare against


@dataclass(frozen=True)
class Machine:
    """The whole machine at one moment."""

    at: float  # time.monotonic()
    busy: int  # CPU time spent on work, in clock ticks, summed over all CPUs
    total: int  # all CPU time, idle included, in clock ticks
    cores: int
    used: int  # bytes of memory in use: total minus available
    memory: int  # bytes of memory in total
    load: tuple[float, float, float]  # load averages over 1, 5 and 15 minutes


@dataclass(frozen=True)
class Usage:
    """One container's processes at one moment."""

    at: float  # time.monotonic(), on the clock of whoever read it
    cpu: int  # microseconds of CPU time used since the container started
    memory: int  # bytes of memory in use, counted as `docker stats` does (without inactive files)


def machine(proc: Path = PROC) -> Machine | None:
    """The whole machine now, or None if /proc can't be read (outside Linux, for example)."""
    at = time.monotonic()
    try:
        lines = (proc / "stat").read_text().splitlines()
        # user, nice, system, idle, iowait, irq, softirq, steal (guest time is in user and nice)
        ticks = [int(n) for n in lines[0].split()[1:9]]
        cores = sum(1 for line in lines if line.startswith("cpu") and line[3:4].isdigit())
        memory = _fields(proc / "meminfo")
        total, available = memory["MemTotal"] * 1024, memory["MemAvailable"] * 1024
        one, five, fifteen = (float(n) for n in (proc / "loadavg").read_text().split()[:3])
    except (OSError, ValueError, IndexError, KeyError):
        return None
    idle = ticks[3] + ticks[4]
    used = max(total - available, 0)
    return Machine(
        at, sum(ticks) - idle, sum(ticks), max(cores, 1), used, total, (one, five, fifteen)
    )


def usage(proc: Path = PROC, cgroup: Path = CGROUP) -> Usage | None:
    """This process's container now, from cgroup v2 or else v1; None if neither can be read."""
    at = time.monotonic()
    group = cgroup / _path(proc)
    with contextlib.suppress(OSError, ValueError, KeyError):
        cpu = _fields(group / "cpu.stat")["usage_usec"]
        memory = int((group / "memory.current").read_text())
        inactive = _fields(group / "memory.stat").get("inactive_file", 0)
        return Usage(at, cpu, max(memory - inactive, 0))
    with contextlib.suppress(OSError, ValueError, KeyError):  # v1, as Docker mounts it
        cpu = int((cgroup / "cpuacct" / "cpuacct.usage").read_text()) // 1000  # (nanoseconds)
        memory = int((cgroup / "memory" / "memory.usage_in_bytes").read_text())
        inactive = _fields(cgroup / "memory" / "memory.stat").get("total_inactive_file", 0)
        return Usage(at, cpu, max(memory - inactive, 0))
    return None


def _path(proc: Path) -> str:
    """This process's cgroup v2 path, relative to the cgroup mount ("" for its root)."""
    with contextlib.suppress(OSError):
        for line in (proc / "self" / "cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return line[3:].strip().lstrip("/")
    return ""


def _fields(path: Path) -> dict[str, int]:
    """A file of "name value" lines (cpu.stat, memory.stat) or "Name: value kB" lines (meminfo)."""
    found = {}
    for line in path.read_text().splitlines():
        name, _, rest = line.partition(" ")
        with contextlib.suppress(ValueError, IndexError):
            found[name.rstrip(":")] = int(rest.split()[0])
    return found


def share(before: Usage, now: Usage, cores: int) -> float | None:
    """The CPU a container used between two of its readings, as a percentage of the whole
    machine's (all of its cores); None if the readings can't be compared."""
    seconds = now.at - before.at
    if seconds <= 0 or now.cpu < before.cpu:  # (the container restarted in between)
        return None
    return 100 * (now.cpu - before.cpu) / (seconds * 1e6 * cores)


class Gauges:
    """The figures that the Tasks window shows, worked out from the latest reading and the one
    before it. Readings are taken at most every STEP seconds, however many pages ask."""

    def __init__(
        self,
        proc: Path = PROC,
        cgroup: Path = CGROUP,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.proc, self.cgroup, self._clock, self._sleep = proc, cgroup, clock, sleep
        self._before: tuple[Machine, Usage | None] | None = None
        self._now: tuple[Machine, Usage | None] | None = None
        self._lock = threading.Lock()

    def _read(self) -> tuple[Machine, Usage | None] | None:
        found = machine(self.proc)
        return None if found is None else (found, usage(self.proc, self.cgroup))

    def _readings(self) -> tuple[tuple[Machine, Usage | None], tuple[Machine, Usage | None]] | None:
        """The two readings to compare: the latest, and the one before it. Blocks for FIRST
        seconds when there is no recent reading."""
        with self._lock:
            now = self._clock()
            if self._now is None or self._before is None or now - self._now[0].at > STALE:
                self._before = self._read()
                self._sleep(FIRST)
                self._now = self._read()
            elif now - self._now[0].at >= STEP:
                self._before, self._now = self._now, self._read()
            if self._before is None or self._now is None:
                self._before = self._now = None
                return None
            return self._before, self._now

    def figures(self, browser: tuple[Usage, Usage] | None, browser_counts: bool) -> dict[str, Any]:
        """CPU, memory and load, each with dl-ui's share where it's known. ``browser``: the last
        two readings that dl-ui's browser reported of its container, or None; ``browser_counts``:
        whether its container's share should be in dl-ui's (False if there's no such container, or
        it can't report one, in which case dl-ui's own container is all of it)."""
        readings = self._readings()
        if readings is None:
            return {"cpu": None, "memory": None, "load": None}
        (machine_before, own_before), (machine_now, own_now) = readings
        cores = machine_now.cores
        ticks = machine_now.total - machine_before.total
        cpu = 100 * (machine_now.busy - machine_before.busy) / ticks if ticks > 0 else 0.0
        cpu_share = share(own_before, own_now, cores) if own_before and own_now else None
        memory_share = own_now.memory if own_now else None
        if browser_counts:
            theirs = share(*browser, cores) if browser else None
            cpu_share = None if cpu_share is None or theirs is None else cpu_share + theirs
            if memory_share is not None:
                memory_share = None if browser is None else memory_share + browser[1].memory
        return {
            "cpu": {
                "used": round(cpu, 1),
                "dlui": None if cpu_share is None else round(min(cpu_share, cpu), 1),
                "cores": cores,
            },
            "memory": {
                "used": machine_now.used,
                "total": machine_now.memory,
                "dlui": None if memory_share is None else min(memory_share, machine_now.used),
            },
            "load": list(machine_now.load),
        }
