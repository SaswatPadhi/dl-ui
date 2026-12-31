"""SQLite connection and schema migrations."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from collections.abc import AsyncIterator, Iterable
from pathlib import Path

import aiosqlite

# Each entry migrates the schema one version up. Never edit a shipped entry;
# append a new one instead.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE jobs (
        id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        requested_tool TEXT NOT NULL,
        tool TEXT NOT NULL,
        options TEXT NOT NULL DEFAULT '{}',
        proxy_id TEXT NOT NULL DEFAULT 'direct',
        cookies TEXT,
        status TEXT NOT NULL,
        title TEXT,
        progress REAL,
        stats TEXT NOT NULL DEFAULT '{}',
        files TEXT NOT NULL DEFAULT '[]',
        file_count INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        exit_code INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        priority INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT
    );
    CREATE INDEX jobs_queue ON jobs (status, priority DESC, created_at);

    CREATE TABLE proxies (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        url TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        user_agent TEXT
    );

    CREATE TABLE api_tokens (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        hint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_used_at TEXT
    );
    """,
    """
    DROP INDEX jobs_queue;
    ALTER TABLE jobs DROP COLUMN priority;
    ALTER TABLE jobs ADD COLUMN retry_at TEXT;
    CREATE INDEX jobs_queue ON jobs (status, created_at);

    ALTER TABLE proxies ADD COLUMN color TEXT NOT NULL DEFAULT 'blue';
    ALTER TABLE proxies ADD COLUMN icon TEXT NOT NULL DEFAULT 'shield-lock';
    UPDATE proxies SET color = CASE (rowid - 1) % 8
        WHEN 1 THEN 'violet' WHEN 2 THEN 'fuchsia' WHEN 3 THEN 'pink' WHEN 4 THEN 'orange'
        WHEN 5 THEN 'green' WHEN 6 THEN 'teal' WHEN 7 THEN 'slate' ELSE 'blue' END;
    """,
    """
    ALTER TABLE jobs ADD COLUMN listing TEXT NOT NULL DEFAULT 'null';

    CREATE TABLE items (
        job_id TEXT NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
        idx INTEGER NOT NULL,
        key TEXT NOT NULL,
        name TEXT NOT NULL,
        size INTEGER,
        duration REAL,
        date TEXT,
        data TEXT,
        selected INTEGER NOT NULL DEFAULT 1,
        done INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (job_id, idx)
    );
    """,
    """
    ALTER TABLE items ADD COLUMN url TEXT;
    ALTER TABLE items ADD COLUMN thumb TEXT;
    """,
    """
    ALTER TABLE jobs ADD COLUMN site TEXT;
    -- gallery-dl jobs were titled by their folder's path ("twitter/someone"): its name now
    UPDATE jobs SET title = replace(title, rtrim(title, replace(title, '/', '')), '')
     WHERE tool = 'gallerydl' AND title LIKE '%/%';
    """,
    """
    ALTER TABLE jobs ADD COLUMN agent TEXT NOT NULL DEFAULT '';
    ALTER TABLE proxies ADD COLUMN speed_limit INTEGER;
    """,
    """
    ALTER TABLE proxies DROP COLUMN speed_limit;
    ALTER TABLE items ADD COLUMN gone TEXT;
    """,
    """
    -- Where a job is shown in the queue, top first: new jobs go on top, and only sorting
    -- moves them. Existing jobs keep the order they were shown in.
    ALTER TABLE jobs ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
    UPDATE jobs SET position = (
        SELECT n FROM (
            SELECT id, row_number() OVER (ORDER BY
                CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1
                            WHEN 'paused' THEN 2 ELSE 3 END,
                CASE WHEN status IN ('running', 'queued', 'paused') THEN created_at END,
                finished_at DESC, created_at DESC) AS n
            FROM jobs) AS shown
        WHERE shown.id = jobs.id);
    """,
    """
    -- Files that listing a job again found, not seen yet in its file picker.
    ALTER TABLE items ADD COLUMN new INTEGER NOT NULL DEFAULT 0;
    """,
    """
    -- When a sign-in was last used, as for tokens: Settings lists them, to sign them out.
    ALTER TABLE sessions ADD COLUMN last_seen_at TEXT;
    UPDATE sessions SET last_seen_at = created_at;
    """,
    """
    -- Files that their tool saved in a run, as it said, that weren't where it said (moved
    -- by its own post-processing, such as --exec): downloaded, never looked for on disk.
    ALTER TABLE items ADD COLUMN moved INTEGER NOT NULL DEFAULT 0;
    """,
    """
    -- Whether a job's files are listed again now and then, for new ones: only where that's
    -- turned on (every listed job's were, before), so off for those there are too.
    ALTER TABLE jobs ADD COLUMN auto_refresh INTEGER NOT NULL DEFAULT 0;
    """,
    """
    -- How many hours apart a job's files are listed again, for new ones, as chosen for it in
    -- its file picker (every 6 or 12 hours, every day or every week); 0: never.
    ALTER TABLE jobs ADD COLUMN refresh_hours REAL NOT NULL DEFAULT 0;
    UPDATE jobs SET refresh_hours = 6 WHERE auto_refresh;
    ALTER TABLE jobs DROP COLUMN auto_refresh;
    """,
    """
    -- Sites that yt-dlp's extractors were named for ("Rumblechannel"): named again at start,
    -- by their domains ("Rumble"), as jobs added before sites were kept are.
    UPDATE jobs SET site = NULL;
    """,
    """
    -- yt-dlp's videos listed by their links alone (no titles or ids) were named by them: by
    -- what follows the links' last "/" now (but a trailing one), as they're listed, till
    -- their titles are found (with their sizes, or by their downloads).
    UPDATE items SET name = substr(rtrim(key, '/'), length(rtrim(rtrim(key, '/'),
                                   replace(rtrim(key, '/'), '/', ''))) + 1)
     WHERE name = key AND key LIKE 'http%://%'
       AND job_id IN (SELECT id FROM jobs WHERE tool = 'ytdlp');
    """,
    """
    -- MEGA's links were named "MEGA": "Mega" now, named again at start.
    UPDATE jobs SET site = NULL WHERE site = 'MEGA';
    """,
    """
    -- Jobs hidden from the queue (its eye, top: shown again as asked), on every device.
    ALTER TABLE jobs ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0;
    """,
    """
    -- What's in the trash (the downloads' .trash): each file or folder deleted, kept in a
    -- folder of its own there (.trash/<id>/<its name>) until it's put back, purged, or 30
    -- days have passed (purged then); its size and files once they're counted.
    CREATE TABLE trash (
        id TEXT PRIMARY KEY,
        path TEXT NOT NULL,
        folder INTEGER NOT NULL,
        size INTEGER,
        files INTEGER,
        deleted_at TEXT NOT NULL
    );
    -- Jobs' downloaded files in the trash (each where it was): chosen again, each is put back.
    CREATE TABLE trashed_items (
        job_id TEXT NOT NULL,
        idx INTEGER NOT NULL,
        trash_id TEXT NOT NULL REFERENCES trash (id) ON DELETE CASCADE,
        path TEXT NOT NULL,
        PRIMARY KEY (job_id, idx),
        FOREIGN KEY (job_id, idx) REFERENCES items (job_id, idx) ON DELETE CASCADE
    );
    CREATE INDEX trashed_items_trash ON trashed_items (trash_id);
    """,
    """
    -- Why a listed file failed to download last, not for good: tried again (as the job's
    -- failed.tsv records it, with how often; once downloaded, no longer).
    ALTER TABLE items ADD COLUMN failed TEXT;
    """,
    """
    -- When a job was added (shown on its card; the queue sorts by it, as asked): unlike
    -- created_at, when it came in line, which a retry by hand sets anew.
    ALTER TABLE jobs ADD COLUMN added_at TEXT;
    UPDATE jobs SET added_at = created_at;
    """,
    """
    -- MEGA's links were named "Mega" (2.x to 3.0): "MEGA" now, as MEGA writes it, named again
    -- at start.
    UPDATE jobs SET site = NULL WHERE site = 'Mega';
    """,
    """
    -- A job's items are found by their keys, thousands at a time (marked failed or gone, a new
    -- listing's merged): each at once, not by going through all of them.
    CREATE INDEX items_key ON items (job_id, key);
    """,
    """
    -- The tool Auto would pick next for a job it gave a tool on a hunch (an open directory's: a
    -- link to a folder), with its options (JSON): it takes the job over if the link isn't that
    -- tool's kind after all.
    ALTER TABLE jobs ADD COLUMN fallback TEXT NOT NULL DEFAULT 'null';
    """,
    """
    -- Partial files of removed downloads, held for 30 days: hidden beside where they were
    -- (``hidden``), for a download of the same link with the same tool to carry on from. Put
    -- back for its run, a file has its size and time then (``size``, ``mtime``: else NULL).
    CREATE TABLE held (
        path TEXT PRIMARY KEY,
        hidden TEXT NOT NULL,
        tool TEXT NOT NULL,
        link TEXT NOT NULL,
        held_at TEXT NOT NULL,
        size INTEGER,
        mtime INTEGER
    );
    CREATE INDEX held_link ON held (tool, link);
    -- The file a tool that keeps no record of its own (curl) saved last for a link, with its
    -- size and time then (in nanoseconds): still so, a download of the link has it already.
    CREATE TABLE saved (
        tool TEXT NOT NULL,
        link TEXT NOT NULL,
        path TEXT NOT NULL,
        size INTEGER NOT NULL,
        mtime INTEGER NOT NULL,
        PRIMARY KEY (tool, link)
    );
    """,
    """
    -- Where a downloaded file was found (as the downloads name it: "a/b.jpg"), and whether it's
    -- been deleted since, by anything but dl-ui's trash (a file manager, a shell; or purged from
    -- the trash): not downloaded then, nor chosen, its path kept to find it again if it's put
    -- back.
    ALTER TABLE items ADD COLUMN path TEXT;
    ALTER TABLE items ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0;
    """,
    """
    -- A job whose run ended well but for its files that failed (not for good) is failed, not
    -- completed, till they're in (3.4): those that ended so before. A listed job's are its
    -- chosen files', as counted.
    UPDATE jobs SET status = 'failed'
     WHERE status = 'completed' AND error IS NULL
       AND CASE WHEN json_extract(listing, '$.state') = 'ready'
                THEN json_extract(listing, '$.failed') > 0
                ELSE json_extract(stats, '$.files_failed') > 0 END;
    """,
    """
    -- Two files said not to be copies of each other (Ignore, in a file's copies), by which they
    -- are as compared (queue.dupes: "p:<path>", downloaded; "j:<job>:<idx>"), the first the
    -- lesser (3.7).
    CREATE TABLE ignored (
        a TEXT NOT NULL,
        b TEXT NOT NULL,
        PRIMARY KEY (a, b),
        CHECK (a < b)
    );
    """,
    """
    -- The files compared (queue.dupes), kept for dl-ui to have them as it starts again: which each
    -- is ("p:<path>", downloaded; "j:<job>:<idx>"), what's known of it from its jobs, and from the
    -- download folder (JSON: dupes.compared); and the copies each has, how alike they are (both
    -- ways: a's are b's too). As the setting "compared" has them compared: else to be made anew
    -- (3.8).
    CREATE TABLE compared (
        key TEXT PRIMARY KEY,
        job TEXT,
        disk TEXT
    ) WITHOUT ROWID;
    CREATE TABLE copies (
        a TEXT NOT NULL,
        b TEXT NOT NULL,
        visual REAL,
        named REAL NOT NULL,
        overall REAL,
        exact INTEGER NOT NULL,
        PRIMARY KEY (a, b)
    ) WITHOUT ROWID;
    """,
    """
    -- The profile (as its cache is named, by its address too) that a listed file's links were
    -- given to, if it's asked for by any: it isn't, by them, through another (3.8). Of those
    -- listed before, the one their job has, by its id: named so as dl-ui starts.
    ALTER TABLE items ADD COLUMN via TEXT;
    UPDATE items SET via = (SELECT proxy_id FROM jobs WHERE id = job_id)
     WHERE job_id IN (SELECT id FROM jobs WHERE tool IN ('ytdlp', 'gallerydl'));
    """,
    """
    -- A job whose site no longer had some of its files is failed too, for those, though it isn't
    -- tried again by itself (3.8): those that ended so before. A listed job's are its chosen
    -- files.
    UPDATE jobs SET status = 'failed'
     WHERE status = 'completed' AND error IS NULL
       AND CASE WHEN json_extract(listing, '$.state') = 'ready'
                THEN EXISTS (SELECT 1 FROM items WHERE job_id = jobs.id
                                AND selected AND NOT done AND gone IS NOT NULL)
                ELSE json_extract(stats, '$.files_gone') > 0 END;
    """,
    """
    -- A job whose files that failed are to be tried again by themselves waits for that, as any
    -- other to be tried again does, rather than be failed meanwhile (3.8).
    UPDATE jobs SET status = 'queued', finished_at = NULL
     WHERE status IN ('completed', 'failed') AND retry_at IS NOT NULL;
    """,
    """
    -- Auto has the tools in an order, and sites with a tool of their own (3.9), in place of the one
    -- of yt-dlp and gallery-dl that it preferred, and of the sites where it picked the other: those
    -- added to them go with that one; those taken away, where gallery-dl knows them too, with the
    -- one preferred. (yt-dlp's of old are its own now: ``auto.BEST``.)
    INSERT INTO settings (key, value)
    SELECT 'auto_priority', '["ytdlp", "gallerydl", "cyberdl"]'
      FROM settings WHERE key = 'auto_prefer' AND value = 'ytdlp';
    WITH mine AS (
        SELECT (SELECT value FROM settings WHERE key = 'auto_prefer') IS 'ytdlp' AS ytdlp, value
          FROM settings WHERE key = 'auto_except'
           AND CASE WHEN json_valid(value) THEN json_type(value) END = 'array'
    )
    INSERT INTO settings (key, value)
    SELECT 'auto_exceptions', json_group_object(site, tool) FROM (
        SELECT added.value AS site, iif(ytdlp, 'gallerydl', 'ytdlp') AS tool
          FROM mine, json_each(mine.value) AS added
         WHERE added.value NOT IN (
            'youtube.com', 'youtu.be', 'vimeo.com', 'twitch.tv', 'tiktok.com', 'tiktokv.com',
            'dailymotion.com', 'dai.ly', 'soundcloud.com', 'bandcamp.com', 'nicovideo.jp',
            'nico.ms', 'rumble.com', 'odysee.com', 'lbry.tv', 'streamable.com', 'kick.com',
            'mixcloud.com', 'bitchute.com', 'vk.com', 'vk.ru', 'vkvideo.ru', 'ted.com')
        UNION ALL
        SELECT both.value, 'gallerydl'
          FROM mine, json_each('["tiktok.com", "tiktokv.com", "vk.com", "vk.ru"]') AS both
         WHERE NOT ytdlp AND both.value NOT IN (SELECT value FROM json_each(mine.value))
    ) HAVING count(*) > 0;
    DELETE FROM settings WHERE key IN ('auto_prefer', 'auto_except');
    """,
    """
    -- When each file compared last got a copy (3.9; queue.dupes says it of those of old).
    ALTER TABLE compared ADD COLUMN updated REAL;
    """,
    """
    -- How big a listed video's picture is, as it's to be downloaded, where its site says (4.0).
    ALTER TABLE items ADD COLUMN width INTEGER;
    ALTER TABLE items ADD COLUMN height INTEGER;
    """,
    """
    -- The job that the files of a link belong to, for each tool: the last one allowed to start
    -- downloading it (4.0; ``JobManager.taken``).
    CREATE TABLE owners (
        tool TEXT NOT NULL,
        link TEXT NOT NULL,
        job_id TEXT NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
        PRIMARY KEY (tool, link)
    ) WITHOUT ROWID;
    """,
    """
    -- Profile colors renamed to match how they are drawn (4.0; proxies.RENAMED).
    UPDATE proxies SET color = CASE color
        WHEN 'blue' THEN 'cyan' WHEN 'violet' THEN 'brown' WHEN 'green' THEN 'olive' END
     WHERE color IN ('blue', 'violet', 'green');
    """,
    """
    -- Whether a job's files get their link's ID in their names (4.0; Job.ids): not those of
    -- old, whose files are listed, and there, by the names they have.
    ALTER TABLE jobs ADD COLUMN ids INTEGER NOT NULL DEFAULT 0;
    """,
    """
    -- The extension a listed video's file is to have, where its name is its title, as yt-dlp
    -- says once it's looked up (4.0; Item.ext).
    ALTER TABLE items ADD COLUMN ext TEXT;
    """,
]


class Database:
    """dl-ui's database: one connection, its statements run one at a time (aiosqlite's thread),
    each on its own (autocommit), or several as one (``transaction``)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()  # a transaction's: no other task's statement goes into it
        self._holder: asyncio.Task | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("database is not connected")
        return self._conn

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # autocommit: every statement is its own transaction
        self._conn = await aiosqlite.connect(self.path, isolation_level=None)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        version = (await self.fetchone("PRAGMA user_version"))[0]
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            await self._conn.executescript(
                f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;"
            )
        self.path.chmod(0o600)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Run the statements in it as one: all of them or none (an error, or the task
        cancelled), committed once (each a commit of its own, a thousand rows' take seconds).
        Other tasks' statements wait till it ends: in it, they'd be undone with it. One in it
        already (the task's own): part of that one."""
        if self._holder is asyncio.current_task():
            yield
            return
        async with self._lock:
            self._holder = asyncio.current_task()
            try:
                # Each statement goes in aiosqlite's queue as it's awaited, before the task can
                # be cancelled (then it runs anyway): so does the ROLLBACK after it, ahead of
                # any other task's statement.
                try:
                    await self.conn.execute("BEGIN IMMEDIATE")
                    yield
                    await self.conn.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(sqlite3.OperationalError):  # (committed after all)
                        await self.conn.execute("ROLLBACK")
                    raise
            finally:
                self._holder = None

    @contextlib.asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        """A statement's turn: at once, unless another task's transaction is under way."""
        if self._lock.locked() and self._holder is not asyncio.current_task():
            async with self._lock:
                yield
        else:
            yield

    async def execute(self, sql: str, params: tuple | dict = ()) -> int:
        async with self._turn(), self.conn.execute(sql, params) as cursor:
            return cursor.rowcount

    async def executemany(self, sql: str, params: Iterable[tuple | dict]) -> None:
        """``sql`` for each of ``params``: in a transaction, as each would be one of its own."""
        async with self.transaction():
            await self.conn.executemany(sql, params)

    async def fetchone(self, sql: str, params: tuple | dict = ()) -> aiosqlite.Row | None:
        async with self._turn(), self.conn.execute(sql, params) as cursor:
            return await cursor.fetchone()

    async def fetchall(self, sql: str, params: tuple | dict = ()) -> list[aiosqlite.Row]:
        async with self._turn():
            return list(await self.conn.execute_fetchall(sql, params))
