"""Machine figures for the Tasks window: reading /proc and a container's cgroup, and the CPU,
memory and disk figures (with dl-ui's share) worked out from two readings."""

from __future__ import annotations

from pathlib import Path

import pytest

from dlui import machine
from dlui.machine import Gauges, Machine, Usage


def fake_proc(root: Path, *, ticks: str, cgroup: str = "0::/") -> Path:
    """A /proc with two CPUs: /proc/stat's first line takes ``ticks`` (user nice system idle
    iowait irq softirq steal guest guest_nice)."""
    proc = root / "proc"
    (proc / "self").mkdir(parents=True, exist_ok=True)
    (proc / "stat").write_text(
        f"cpu  {ticks}\ncpu0 1 0 1 1 0 0 0 0 0 0\ncpu1 1 0 1 1 0 0 0 0 0 0\nintr 5\n"
    )
    meminfo = [
        "MemTotal:        8000000 kB",
        "MemFree:          500000 kB",
        "MemAvailable:    2000000 kB",
        "Dirty:              3000 kB",
        "Writeback:          1000 kB",
    ]
    (proc / "meminfo").write_text("\n".join(meminfo) + "\n")
    (proc / "loadavg").write_text("1.42 1.31 0.98 2/345 6789\n")
    (proc / "self" / "cgroup").write_text(f"{cgroup}\n")
    (proc / "vmstat").write_text("nr_dirty 750\npgpgin 7000\npgpgout 5000\npswpin 0\n")
    waits(proc / "pressure" / "io", 1_500_000)
    return proc


def waits(path: Path, some: int) -> None:
    """What the kernel says of waits for a disk: any program's, then all of them at once."""
    path.parent.mkdir(parents=True, exist_ok=True)
    averages = "avg10=1.50 avg60=0.75 avg300=0.10"
    path.write_text(f"some {averages} total={some}\nfull {averages} total={some // 2}\n")


def test_the_whole_machine_is_read_from_proc(tmp_path):
    proc = fake_proc(tmp_path, ticks="100 20 30 800 50 0 0 0 7 0")
    found = machine.machine(proc)
    assert found is not None
    assert (found.busy, found.total, found.cores) == (
        150,
        1000,
        2,
    )  # (guest time isn't counted twice)
    assert (found.used, found.memory) == (6_000_000 * 1024, 8_000_000 * 1024)
    assert found.load == (1.42, 1.31, 0.98)
    assert (found.waited, found.moved) == (1_500_000, 12_000 * 1024)
    assert found.pending == 4000 * 1024
    assert machine.machine(tmp_path / "nowhere") is None


def test_a_kernel_that_doesnt_tell_of_its_disks_has_the_other_figures(tmp_path):
    """One built or started without these counts: no such files, or they can't be read."""
    proc = fake_proc(tmp_path, ticks="100 20 30 800 50 0 0 0 7 0")
    (proc / "vmstat").unlink()
    for said in ("", "some avg10=0.00\n", None):
        (proc / "pressure" / "io").unlink(missing_ok=True)
        if said is not None:
            (proc / "pressure" / "io").write_text(said)
        found = machine.machine(proc)
        assert found is not None and found.busy == 150
        assert (found.waited, found.moved) == (None, None)


def test_a_containers_usage_is_read_from_its_cgroup(tmp_path):
    """cgroup v2 at the path /proc/self/cgroup gives, without inactive file pages, as `docker
    stats` counts memory; else v1's files, as Docker mounts them; else nothing."""
    proc = fake_proc(tmp_path, ticks="0 0 0 0 0 0 0 0 0 0", cgroup="0::/system.slice/dlui.scope")
    group = tmp_path / "cgroup" / "system.slice" / "dlui.scope"
    group.mkdir(parents=True)
    (group / "cpu.stat").write_text("usage_usec 7500000\nuser_usec 5000000\nsystem_usec 2500000\n")
    (group / "memory.current").write_text("300000000\n")
    (group / "memory.stat").write_text("anon 200000000\nfile 100000000\ninactive_file 60000000\n")
    waits(group / "io.pressure", 90_000)
    found = machine.usage(proc, tmp_path / "cgroup")
    assert found is not None and (found.cpu, found.memory) == (7_500_000, 240_000_000)
    assert found.waited == 90_000

    v1 = tmp_path / "v1"
    (v1 / "cpuacct").mkdir(parents=True)
    (v1 / "memory").mkdir()
    (v1 / "cpuacct" / "cpuacct.usage").write_text("9000000000\n")  # (nanoseconds)
    (v1 / "memory" / "memory.usage_in_bytes").write_text("500000000\n")
    (v1 / "memory" / "memory.stat").write_text("cache 100\ntotal_inactive_file 100000000\n")
    found = machine.usage(proc, v1)
    assert found is not None and (found.cpu, found.memory) == (9_000_000, 400_000_000)
    assert found.waited is None  # (v1 doesn't tell)
    assert machine.usage(proc, tmp_path / "none") is None


class Readings:
    """Machine and container readings that a test hands out in turn, at the times it gives."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *steps: tuple[float, int, int, int]
    ) -> None:
        """Each step: when, the machine's busy ticks (of 100 a second per core, 2 cores), dl-ui's
        container's CPU microseconds, and its memory in bytes."""
        self.steps = list(steps)
        self.now = steps[0][0]
        monkeypatch.setattr(machine, "machine", self._machine)
        monkeypatch.setattr(machine, "usage", self._usage)

    def gauges(self) -> Gauges:
        return Gauges(clock=lambda: self.now, sleep=self._sleep)

    def _sleep(self, seconds: float) -> None:
        self.now += seconds

    def _step(self) -> tuple[float, int, int, int]:
        return max((s for s in self.steps if s[0] <= self.now), key=lambda s: s[0])

    def _machine(self, proc: Path) -> Machine:
        at, busy, _, _ = self._step()
        return Machine(at, busy, int(at * 200), 2, 6 << 30, 8 << 30, (1.0, 0.5, 0.25))

    def _usage(self, proc: Path, cgroup: Path) -> Usage:
        at, _, cpu, memory = self._step()
        return Usage(at, cpu, memory)


def test_cpu_is_the_share_of_ticks_busy_and_dl_uis_share_its_cpu_time(monkeypatch):
    """Between two readings 1 s apart on 2 cores: 120 of 200 ticks busy is 60%; 0.5 s of CPU time
    for dl-ui is 25% of the machine. With no recent reading, two are taken FIRST s apart."""
    steps = Readings(
        monkeypatch,
        (10.0, 0, 0, 1 << 30),
        (10.0 + machine.FIRST, 30, 125_000, 1 << 30),  # (a quarter second: 15%, 25%)
        (11.25, 150, 625_000, 2 << 30),  # (a second later: 60%, 25%)
    )
    gauges = steps.gauges()
    first = gauges.figures(None, False)
    assert first["cpu"] == {"used": 60.0, "dlui": 25.0, "cores": 2}
    steps.now = 11.25
    later = gauges.figures(None, False)
    assert later["cpu"] == {"used": 60.0, "dlui": 25.0, "cores": 2}
    assert later["memory"] == {"used": 6 << 30, "total": 8 << 30, "dlui": 2 << 30}
    assert later["load"] == [1.0, 0.5, 0.25]


def test_pages_that_ask_at_once_share_a_reading(monkeypatch):
    """Within STEP of the last reading, no new one is taken: the figures are those of the last."""
    steps = Readings(
        monkeypatch, (10.0, 0, 0, 1), (10.0 + machine.FIRST, 50, 0, 1), (10.4, 50, 0, 1)
    )
    gauges = steps.gauges()
    assert gauges.figures(None, False)["cpu"]["used"] == 100.0
    steps.now = 10.4  # (under STEP after the last reading: the same two)
    assert gauges.figures(None, False)["cpu"]["used"] == 100.0


def test_dl_uis_share_counts_its_browsers_container(monkeypatch):
    """The browser's container's CPU time and memory are added to dl-ui's own. While it should
    count but hasn't reported twice, dl-ui's share isn't known; if it doesn't count (no browser
    container, or one that can't report), dl-ui's own container is all of it."""
    steps = Readings(
        monkeypatch, (10.0, 0, 0, 1 << 30), (10.0 + machine.FIRST, 50, 125_000, 1 << 30)
    )
    gauges = steps.gauges()
    browser = (Usage(500.0, 1_000_000, 0), Usage(501.0, 1_200_000, 512 << 20))  # (0.2 s a second)
    counted = gauges.figures(browser, True)
    assert counted["cpu"]["dlui"] == 35.0  # 25% of its own, 10% of its browser's
    assert counted["memory"]["dlui"] == (1 << 30) + (512 << 20)
    unknown = gauges.figures(None, True)
    assert unknown["cpu"]["dlui"] is None and unknown["memory"]["dlui"] is None
    alone = gauges.figures(browser, False)
    assert alone["cpu"]["dlui"] == 25.0 and alone["memory"]["dlui"] == 1 << 30


def test_dl_uis_share_is_never_more_than_the_whole(monkeypatch):
    """Readings taken a moment apart can't make dl-ui's share bigger than what it's a share of."""
    steps = Readings(
        monkeypatch, (10.0, 0, 0, 7 << 30), (10.0 + machine.FIRST, 10, 250_000, 7 << 30)
    )
    figures = steps.gauges().figures(None, False)
    assert figures["cpu"] == {"used": 20.0, "dlui": 20.0, "cores": 2}
    assert figures["memory"]["dlui"] == 6 << 30


def test_a_machine_that_cant_be_read_has_no_figures(tmp_path):
    gauges = Gauges(proc=tmp_path / "nowhere", cgroup=tmp_path / "none", sleep=lambda _: None)
    figures = gauges.figures(None, False)
    assert figures == {"cpu": None, "memory": None, "disk": None, "load": None}


def test_the_disk_is_the_time_waited_for_it_and_what_it_moved(tmp_path):
    """Between two readings 2 s apart: 0.5 s waited for a disk is 25% of the time, dl-ui's own
    container's 0.2 s of it 10%; 6 MB read and written are 3 MB a second. Without its container's
    count, dl-ui's share isn't known; without the kernel's, neither is."""
    proc = fake_proc(tmp_path, ticks="0 0 0 0 0 0 0 0 0 0")
    group = tmp_path / "cgroup"
    group.mkdir()
    (group / "cpu.stat").write_text("usage_usec 0\n")
    (group / "memory.current").write_text("0\n")
    (group / "memory.stat").write_text("inactive_file 0\n")
    waits(group / "io.pressure", 0)
    now = [100.0]
    gauges = Gauges(proc, group, clock=lambda: now[0], sleep=lambda _: None)

    def later(waited: int, own: int, moved: int) -> dict:
        """The disk's figures 2 s after the last ones, by the kernel's counts then."""
        waits(proc / "pressure" / "io", waited)
        waits(group / "io.pressure", own)
        (proc / "vmstat").write_text(f"pgpgin {moved // 1024}\npgpgout 0\n")
        now[0] += 2
        return gauges.figures(None, False)["disk"]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(machine.time, "monotonic", lambda: now[0])
        later(1_000_000, 100_000, 0)
        found = later(1_500_000, 300_000, 6 << 20)
        assert found == {"used": 25.0, "dlui": 10.0, "speed": 3 << 20, "pending": 4000 * 1024}
        assert later(1_600_000, 600_000, 6 << 20)["dlui"] == 5.0  # (no more than the whole)
        assert later(3_700_000, 600_000, 6 << 20)["used"] == 100.0  # (nor more than all the time)
        (group / "io.pressure").unlink()
        now[0] += 2
        without = gauges.figures(None, False)["disk"]
        assert (without["used"], without["dlui"]) == (0.0, None)
        (proc / "pressure" / "io").unlink()
        now[0] += 2
        without = gauges.figures(None, False)["disk"]
        assert (without["used"], without["dlui"], without["speed"]) == (None, None, 0)
