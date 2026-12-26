"""A job's commands: what its tool runs with (its proxy profile, never another, cookies and
environment), its side commands (what lists its files, finds its title, a video's source), and their
lines in its log."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import signal
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

from dlui import safefs
from dlui.agents import user_agent
from dlui.config import Settings
from dlui.downloaders import Downloader, Registry, RunContext
from dlui.errors import JobError, UserError
from dlui.jail import sandbox
from dlui.jail.ffmpeg import folder
from dlui.proxies import DIRECT_ID, ProxyProfile, cache_key, redact, scrubbed_env
from dlui.store import Job, Store, now

LINE_LIMIT = 1 << 24  # bytes in a line of a listing's output, at most
SHOWN_LINES = 20  # of a lookup's output that goes to the log (a title's), at most
LISTED_THROUGH = "listed-through"  # in a job's folder: its profile's cache's name (cache_key) then

# A side command's lines for the job's log, as job_log keeps them: what it is, when it began,
# its command, and what it said
Logged = tuple[str, str, list[str], list[str]]


def logged_command(argv: list[str]) -> str:
    """A command as a job's log shows it: one line (a script's, a template's line breaks
    written as \\n), its secrets hidden."""
    return redact(shlex.join(arg.replace("\n", "\\n") for arg in argv))


async def _read(
    proc: asyncio.subprocess.Process, lines: Callable[[str], Awaitable[None]]
) -> tuple[bytes, bytes]:
    """A process's output and errors, once it ends, each line of its output given to ``lines``
    as it comes."""
    assert proc.stdout and proc.stderr
    errors = asyncio.create_task(proc.stderr.read())
    try:
        out = bytearray()
        async for line in proc.stdout:
            out += line
            await lines(line.decode("utf-8", "replace").rstrip("\r\n"))
        err = await errors
        await proc.wait()
        return bytes(out), err
    except BaseException:
        errors.cancel()
        raise


class Commands:
    """What jobs' tools run with, and their side commands. ``lookups_of``: how many lookups run at
    once through a profile, by its id."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        registry: Registry,
        lookups_of: Callable[[str], int],
    ) -> None:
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

    def cookies(self, job: Job, cache: Path) -> Path | None:
        """The job's cookies file, as its profile's own copy: the tools add the cookies a
        site sets to it, which must not reach the site through another profile. A new
        version of the file starts the copies over."""
        if not job.cookies:
            return None
        source = self.settings.cookies_dir / job.cookies
        if not source.is_file():
            raise JobError(f"Cookies file {job.cookies!r} not found")
        copy, seen = cache / "cookies" / job.cookies, cache / "cookies" / f"{job.cookies}.from"
        version = f"{source.stat().st_mtime_ns} {source.stat().st_size}"
        # The cache is the tools' to write: never through a link they could have made there
        try:
            copied = safefs.read(seen, cache, 100)
        except OSError:  # (not the version it was copied from: as if there were none)
            copied = None
        if not (safefs.exists(copy, cache) and copied == version.encode()):
            safefs.makedirs(copy.parent, cache, own=True)
            safefs.write(copy, cache, source.read_bytes())
            safefs.write(seen, cache, version)
        return copy

    def note_listed(self, ctx: RunContext) -> None:
        """A job's files are listed through its profile, as it is now (``anothers``)."""
        if ctx.cache_dir:
            safefs.write(ctx.job_dir / LISTED_THROUGH, ctx.job_dir, ctx.cache_dir.name)

    def anothers(self, ctx: RunContext) -> bool:
        """Whether a job's files were listed through another profile than its own now (or that at
        another address): what the site gave with them (links it signed, a session's cookies)
        isn't to reach it through this one (``cache_key``). They're listed again first."""
        was = safefs.text(ctx.job_dir / LISTED_THROUGH, ctx.job_dir)
        return bool(was) and ctx.cache_dir is not None and was != ctx.cache_dir.name

    async def context(self, job: Job) -> tuple[Downloader, RunContext]:
        if job.tool not in self.registry:
            raise JobError(f"Unknown tool {job.tool!r}")
        proxy, cache, reach = await self.profile(job)
        cookies = self.cookies(job, cache)
        job_dir = self.settings.jobs_dir / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        ctx = RunContext(
            url=job.url,
            download_dir=self.settings.download_dir,
            config_dir=self.settings.config_dir,
            job_dir=job_dir,
            proxy=proxy,
            cookies=cookies,
            user_agent=user_agent(job.agent),
            cache_dir=cache,
            ffmpeg=folder(),
            files=list(job.files),
            reach=reach,
            tool=job.tool,
            lookups=self.lookups_of(job.proxy_id),
        )
        return self.registry.get(job.tool), ctx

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
            proc = await sandbox.spawn(
                argv,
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
                out, err = await (_read(proc, lines) if lines else proc.communicate())
            except BaseException:  # stopped (or ``lines`` failed)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            errors = redact(err.decode("utf-8", "replace")).strip()
            if logged is None and (proc.returncode or jail.refusals):
                logged = stack.enter_context(self.job_log(job_id, what, argv, began, held))
            if logged is not None:
                logged += [f"[killswitch] refused {text}" for text in jail.refusals]
                if shown and (said := out.decode("utf-8", "replace").strip()):
                    logged.append(redact("\n".join(said.splitlines()[:SHOWN_LINES])))
                logged += [errors] if errors else []
                logged.append(f"=== exit code {proc.returncode} · {now()}")
        if proc.returncode and out.strip() in (b"", b"null"):  # yt-dlp's -J: null, when it fails
            last = errors.splitlines()[-1] if errors else f"exit code {proc.returncode}"
            raise UserError(f"Couldn't list the files: {last.removeprefix('ERROR: ')}")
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
            why = "stopped by dl-ui" if isinstance(exc, asyncio.CancelledError) else str(exc)
            lines.append(f"=== ended · {now()} · {redact(why or type(exc).__name__)}")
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
                log.write(f"\n=== {what} · {began}\n$ {logged_command(argv)}\n")
                log.writelines(f"{line}\n" for line in lines)

    def log_line(self, job_id: str, line: str) -> None:
        """A line of dl-ui's in a job's log, where no run of its tool is (as the tools' are)."""
        with (self.settings.logs_dir / f"{job_id}.log").open("a", encoding="utf-8") as log:
            log.write(f"[dl-ui] {redact(line)}\n")

    def log_ended(self, job_id: str, why: str) -> None:
        """Why a job's try ended, where no run of its tool did (its tool isn't installed, say): in
        its log, where its card points (it says why no more)."""
        with (self.settings.logs_dir / f"{job_id}.log").open("a", encoding="utf-8") as log:
            log.write(f"=== ended · {now()} · {redact(why)}\n")
