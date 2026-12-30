"""A job's commands: what its tool runs with (its proxy profile, never another, cookies and
environment), its side commands (what lists its files, finds its title, a video's source), and their
lines in its log."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import secrets
import shlex
import signal
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from dlui import safefs
from dlui.config import Settings
from dlui.downloaders import Downloader, Registry, RunContext
from dlui.downloaders.matchers import host
from dlui.errors import JobError, UserError
from dlui.jail import sandbox
from dlui.jail.ffmpeg import folder
from dlui.proxies import DIRECT_ID, ProxyProfile, cache_key, redact, scrubbed_env
from dlui.store import Job, Store, now

if TYPE_CHECKING:
    from dlui.queue.passes import Pass, Passes

LINE_LIMIT = 1 << 24  # bytes in a line of a listing's output, at most
SHOWN_LINES = 20  # of a lookup's output that goes to the log (a title's), at most
LENT = ".lent-"  # in the name of a cookies file that's one command's alone (Commands.lent)

# A side command's lines for the job's log, as job_log keeps them: what it is, when it began,
# its command, and what it said
Logged = tuple[str, str, list[str], list[str]]


def logged_command(argv: list[str]) -> str:
    """A command as a job's log shows it: one line (a script's, a template's line breaks
    written as \\n), its secrets hidden."""
    return redact(shlex.join(arg.replace("\n", "\\n") for arg in argv))


async def _read(
    proc: asyncio.subprocess.Process,
    lines: Callable[[str], Awaitable[None]] | None,
    enough: Callable[[str], bool] | None,
) -> tuple[bytes, bytes, bool]:
    """A process's output and errors, once it ends, each line of its output given to ``lines``
    as it comes; and whether it was stopped, at an error that's ``enough``."""
    assert proc.stdout and proc.stderr
    stopped = False

    async def each(
        stream: asyncio.StreamReader, to: Callable[[str], Awaitable[None]] | None
    ) -> bytes:
        if to is None:  # (a line of it may be longer than any that's read by itself)
            return await stream.read()
        said = bytearray()
        async for line in stream:
            said += line
            await to(line.decode("utf-8", "replace").rstrip("\r\n"))
        return bytes(said)

    async def error(line: str) -> None:
        nonlocal stopped
        if enough and enough(line) and not stopped:
            stopped = True
            _kill(proc)

    errors = asyncio.create_task(each(proc.stderr, error if enough else None))
    try:
        out = await each(proc.stdout, lines)
        err = await errors
        await proc.wait()
        return out, err, stopped
    except BaseException:
        errors.cancel()
        raise


def _kill(proc: asyncio.subprocess.Process) -> None:
    """Stop a side command, and what it started (its group)."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)


class Commands:
    """What jobs' tools run with, and their side commands. ``lookups_of``: how many lookups run at
    once through a profile, by its id."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        registry: Registry,
        lookups_of: Callable[[str], int],
        passes: Passes,
    ) -> None:
        self.passes = passes  # what sites let tools in with
        self.settings = settings
        self.store = store
        self.registry = registry
        self.lookups_of = lookups_of

    async def profile(
        self, job: Job
    ) -> tuple[ProxyProfile | None, Path, frozenset[tuple[str, int]] | sandbox.Direct]:
        """The job's proxy profile (None: Direct), never another, at its proxy's address; the
        tools' cache for it; and where its tools may connect (``sandbox.pinned``: Direct, its
        link's host too, if it's a local one)."""
        proxy = None
        if job.proxy_id != DIRECT_ID and not (proxy := await self.store.get_proxy(job.proxy_id)):
            raise JobError(f"Proxy profile {job.proxy_id!r} no longer exists")
        cache = self.settings.config_dir / "cache" / "profiles" / cache_key(proxy)
        cache.mkdir(parents=True, exist_ok=True)
        proxy, reach = await sandbox.pinned(proxy, job.url)
        return proxy, cache, reach

    def let_in(self, job: Job, ctx: RunContext) -> Pass | None:
        """As whom its site lets a job's tool in, as it is now (``Passes``; None: as itself): with
        which cookies, the user's too, and whether it asks as Firefox."""
        assert ctx.cache_dir
        its = self.passes.of(job, ctx.via)
        ctx.cookies = self.cookies(job, ctx.cache_dir, its)
        ctx.firefox = its.firefox if its else None
        return its

    def cookies(self, job: Job, cache: Path, its: Pass | None = None) -> Path | None:
        """The job's cookies file, as its profile's own copy: the tools add the cookies a
        site sets to it, which must not reach the site through another profile. A new
        version of the file starts the copies over. With those ``its`` site let dl-ui's browser in
        with, they're a copy of its tool's own."""
        name, version, given = job.cookies or "", "", b"# Netscape HTTP Cookie File\n"
        if name:
            source = self.settings.cookies_dir / name
            if not source.is_file():
                raise JobError(f"Cookies file {name!r} not found")
            version = f"{source.stat().st_mtime_ns} {source.stat().st_size}"
        if jar := its.jar().encode() if its else b"":
            site = job.site or host(job.url)
            of = hashlib.sha256(f"{job.tool} {site}".encode()).hexdigest()[:12]
            name, version = f"{name}@{of}", f"{version} {hashlib.sha256(jar).hexdigest()[:32]}"
        elif not name:
            return None
        copy, seen = cache / "cookies" / name, cache / "cookies" / f"{name}.from"
        # The cache is the tools' to write: never through a link they could have made there
        try:
            copied = safefs.read(seen, cache, 100)
        except OSError:  # (not the version it was copied from: as if there were none)
            copied = None
        if not (safefs.exists(copy, cache) and copied == version.encode()):
            safefs.makedirs(copy.parent, cache, own=True)
            if job.cookies:
                given = source.read_bytes()
            safefs.write(copy, cache, given.rstrip(b"\n") + b"\n" + jar if jar else given)
            safefs.write(seen, cache, version)
        return copy

    @contextlib.contextmanager
    def lent(
        self, ctx: RunContext, argv: list[str]
    ) -> Iterator[tuple[list[str], Callable[[int], None]]]:
        """``argv`` with a cookies file that's this command's alone while it runs: a copy of its
        profile's (``ctx.cookies``). Tools empty theirs and write it again as they end: another
        that read it just then would find nothing in it, and so would every one after it, were
        the first stopped just then. Told how the command ended (its exit code), the function
        has the profile's be as that left its own: if it ended by itself, and there's no new
        version of the user's file since."""
        kept, cache = ctx.cookies, ctx.cache_dir
        lends = kept and cache and str(kept) in argv
        if (before := safefs.read(kept, cache) if lends else None) is None:
            yield argv, lambda code: None
            return
        seen = kept.with_name(f"{kept.name}.from")
        version = safefs.read(seen, cache, 100)
        own = kept.with_name(f"{kept.name}{LENT}{secrets.token_hex(4)}")
        safefs.write(own, cache, before)

        def ended(code: int) -> None:
            if code < 0:  # killed: as it wrote it, maybe
                return
            with contextlib.suppress(OSError):  # (no room, say: what it was given stays)
                left = safefs.read(own, cache)
                if left and left != before and safefs.read(seen, cache, 100) == version:
                    safefs.write(kept, cache, left)

        try:
            yield [str(own) if arg == str(kept) else arg for arg in argv], ended
        finally:
            self._take_back(cache, own.name)

    def _take_back(self, cache: Path, name: str) -> None:
        """Take away the cookies files in a profile's cache with ``name`` in theirs (what a tool
        was writing beside its own, too)."""
        with contextlib.suppress(OSError):
            for lent in safefs.names(cache / "cookies", cache):
                if name in lent:
                    safefs.unlink(cache / "cookies" / lent, cache)

    def tidy(self) -> None:
        """Take away the cookies files lent to commands that dl-ui didn't see end (it was
        killed), as it starts."""
        for cache in (self.settings.config_dir / "cache" / "profiles").glob("*"):
            self._take_back(cache, LENT)

    async def context(self, job: Job) -> tuple[Downloader, RunContext]:
        if job.tool not in self.registry:
            raise JobError(f"Unknown tool {job.tool!r}")
        proxy, cache, reach = await self.profile(job)
        job_dir = self.settings.jobs_dir / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        tool = self.registry.get(job.tool)
        ctx = RunContext(
            url=job.url,
            download_dir=self.settings.download_dir,
            config_dir=self.settings.config_dir,
            job_dir=job_dir,
            proxy=proxy,
            cache_dir=cache,
            ffmpeg=folder(),
            files=list(job.files),
            reach=reach,
            tool=job.tool,
            installed=tool.installed_in(),
            lookups=self.lookups_of(job.proxy_id),
        )
        self.let_in(job, ctx)
        return tool, ctx

    def on_disk(self, job: Job) -> RunContext:
        """A context to find a job's downloaded files with, on disk: nothing is fetched (no
        proxy, which may be gone)."""
        return RunContext(
            url=job.url,
            download_dir=self.settings.download_dir,
            config_dir=self.settings.config_dir,
            job_dir=self.settings.jobs_dir / job.id,
            proxy=None,
            files=list(job.files),
        )

    def env(self, ctx: RunContext) -> dict[str, str]:
        """The tools' environment: their proxy in every proxy variable, for whatever falls
        back to them (none for Direct), dl-ui's FFmpeg first, and what the tool's own runs
        get (``Downloader.environment``)."""
        proxied = ctx.proxy and ctx.proxy.id != DIRECT_ID
        env = scrubbed_env(dict(os.environ), ctx.proxy.url if proxied else None)
        if ctx.ffmpeg:
            env["PATH"] = f"{ctx.ffmpeg}{os.pathsep}{env.get('PATH', '')}"
        (tmp := ctx.job_dir / "tmp").mkdir(exist_ok=True)
        env["TMPDIR"] = str(tmp)  # its own: the only one its jail writes to
        # Deno's (yt-dlp's, for YouTube) and XDG caches, the profile's: what one job leaves
        # there never reaches a job of another profile
        cache = ctx.cache_dir or ctx.job_dir
        env["XDG_CACHE_HOME"] = str(cache)
        env["DENO_DIR"] = str(cache / "deno")
        if ctx.tool in self.registry:
            env.update(self.registry.get(ctx.tool).environment(ctx))
        if ctx.firefox:
            env.update(ctx.firefox.environment(ctx.url))
        return env

    async def capture(
        self,
        job_id: str,
        argv: list[str],
        ctx: RunContext,
        what: str = "listing files",
        quiet: bool = False,
        lines: Callable[[str], Awaitable[None]] | None = None,
        shown: bool = False,
        held: list[Logged] | None = None,
        idle: bool = False,
    ) -> str:
        """Run a listing command; return its output (errors go to the job log), giving each
        line of it to ``lines`` as it comes, if given. ``quiet``: it goes to the log only if it
        fails (finding previews, often). ``shown``: its output goes to the log too (a title's
        lookup: the whole title, as a card cuts it short), its first few lines. ``idle``: at the
        lowest priorities there are (finding a video ahead of time)."""
        began = now()
        with contextlib.ExitStack() as stack:
            logged = (
                None if quiet else stack.enter_context(self.job_log(job_id, what, argv, held=held))
            )
            jail = sandbox.tools_jail(ctx, f"job {job_id}, {what}", idle=idle)
            own, ended = stack.enter_context(self.lent(ctx, argv))
            proc = await sandbox.spawn(
                own,
                jail,
                cwd=ctx.job_dir,
                env=self.env(ctx),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,  # a group of its own, to stop with what it started
                limit=LINE_LIMIT,
            )
            try:
                out, err, stopped = await _read(proc, lines, ctx.enough)
            except BaseException:  # stopped (or ``lines`` failed)
                _kill(proc)
                raise
            ended(proc.returncode)
            errors = redact(err.decode("utf-8", "replace")).strip()
            if logged is None and (proc.returncode or jail.refusals):
                logged = stack.enter_context(self.job_log(job_id, what, argv, began, held))
            if logged is not None:
                logged += [f"[killswitch] blocked {text}" for text in jail.refusals]
                if shown and (said := out.decode("utf-8", "replace").strip()):
                    logged.append(redact("\n".join(said.splitlines()[:SHOWN_LINES])))
                logged += [errors] if errors else []
                how = "Stopped" if stopped else f"Exit code {proc.returncode}"
                logged.append(f"=== {how} · {now()}")
        if proc.returncode and out.strip() in (b"", b"null"):  # yt-dlp's -J: null, when it fails
            last = errors.splitlines()[-1] if errors else f"exit code {proc.returncode}"
            raise UserError(f"Could not list the files: {last.removeprefix('ERROR: ')}")
        return out.decode("utf-8", "replace")

    @contextlib.contextmanager
    def job_log(
        self,
        job_id: str,
        what: str,
        argv: list[str],
        began: str | None = None,
        held: list[Logged] | None = None,
    ) -> Iterator[list[str]]:
        """Lines of what a side command (listing, lookup) says, for the job's log: added as it
        ends, all at once (others may run meanwhile, a download too), under what it is and when
        it began (``began``, else now); last, its exit code and when it ended (the caller's to
        add), or why it ended otherwise (dl-ui stopped it, say). ``held``: kept there instead,
        for the caller to write once it knows what the command found (write_log)."""
        lines: list[str] = []
        began = began or now()
        try:
            yield lines
        except BaseException as exc:
            why = "Stopped by dl-ui" if isinstance(exc, asyncio.CancelledError) else str(exc)
            lines.append(f"=== Ended · {now()} · {redact(why or type(exc).__name__)}")
            raise
        finally:
            if held is None:
                self.write_log(job_id, [(what, began, argv, lines)])
            else:
                held.append((what, began, argv, lines))

    def write_log(self, job_id: str, logged: list[Logged], said: str | None = None) -> None:
        """Write side commands' lines to the job's log (job_log), and what they found
        (``said``, a line of dl-ui's: "615 files listed"), at the end of the last, before the
        line that ends it."""
        if said and logged:
            lines = logged[-1][3]
            end = len(lines) - 1 if lines and lines[-1].startswith("=== ") else len(lines)
            lines.insert(end, f"[dl-ui] {said}")
        with (self.settings.logs_dir / f"{job_id}.log").open("a", encoding="utf-8") as log:
            for what, began, argv, lines in logged:
                log.write(
                    f"\n=== {what[:1].upper()}{what[1:]} · {began}\n$ {logged_command(argv)}\n"
                )
                log.writelines(f"{line}\n" for line in lines)

    def log_line(self, job_id: str, line: str) -> None:
        """A line of dl-ui's in a job's log, where no run of its tool is (as the tools' are)."""
        with (self.settings.logs_dir / f"{job_id}.log").open("a", encoding="utf-8") as log:
            log.write(f"[dl-ui] {redact(line)}\n")

    def log_ended(self, job_id: str, why: str) -> None:
        """Why a job's try ended, where no run of its tool did (its tool isn't installed, say): in
        its log, where its card points (it says why no more)."""
        with (self.settings.logs_dir / f"{job_id}.log").open("a", encoding="utf-8") as log:
            log.write(f"=== Ended · {now()} · {redact(why)}\n")
