# How dl-ui works

How dl-ui is built, and the rules its code keeps. Why it's so is in [GOALS.md](GOALS.md); the API for scripts in [API.md](API.md); how to run, test and release it in [DEVELOPMENT.md](DEVELOPMENT.md). Details live in the code's docstrings: each section names the modules to read.

## Overview

```
 browser / phone / script ── HTTP(S), maybe through a reverse proxy, under a subpath
          │
 ┌─ dl-ui: one Python process ──────────────────────────────────────────┐
 │ FastAPI (uvicorn): the page (static ES modules), /api, /api/events   │
 │ SQLite: jobs, their files, profiles, settings, sessions, tokens      │
 │ the queue (asyncio) ──▶ one subprocess per run, jailed ──▶ its proxy │
 └──────────────────────────────────────────────────────────────────────┘
   /config: database, logs, caches, cookies      /downloads: the files, and hidden:
                                                 .dl-ui (pictures, clips) and .trash
```

- **One process.** The web server and the queue share one event loop; uvicorn runs one worker, as the queue lives in it.
- **One subprocess per run** (a download, a listing, a lookup, a picture's fetch, a clip), in its own process group and its own jail. A tool that hangs or crashes can't take dl-ui down; cancelling stops its whole group; the tools' command lines are the contract, so they update on their own.
- **Live updates** go out as Server-Sent Events, at most twice a second per job; the page changes in place, only where something changed. The running tasks' count (the navbar's) goes out as it changes: what it's made of is looked at every second while a page is open, and counted again only once that changed.

Modules, in `src/dlui/`: `app.py` (the app, request guard), `config.py`, `store.py` and `db.py`, `auth.py`, `events.py`, `proxies.py`, `safefs.py`; and packages, each importing only from those after it (but one, inside a function: MEGA's quota is asked through `media/`), and from these:
- `api/`: a module for each part of the API.
- `queue/`: the jobs (`JobManager`), and all that's done for them.
- `disk/`: the download folder looked through and watched, the trash, whether there's room and what's mounted.
- `media/`: pictures and clips.
- `downloaders/`: a module for each tool, and what they share.
- `jail/`: how every other program is run.

## Jobs

A job is a link, a tool, its options, a proxy profile (and cookies, and a browser to present as) and, where its tool lists them, its files.

- **States:** `queued → running → completed | failed | cancelled`, and `paused`. A paused job keeps its partial files; a finished one re-opens, paused, to download more of its files. One that never ran, its chosen files all downloaded as it's listed (its link added again, its files there from before; unavailable ones aside), is completed at once, paused or waiting, with no run of its tool.
- **The queue:** a dispatcher (`queue/dispatcher.py`) starts waiting jobs as slots free up: at most `max_active` (overall), and each profile's own number where it has one; oldest first, but **Start next** and **Retry now**. The queue's **Pause All** pauses every download it shows, **Resume All** resumes them; the queue itself is held as the disk fills (or by the API), running jobs back in line with their partial files.
- **Retries:** a failed job goes back in line after 1, 5 and 30 minutes, unless its error is permanent (HTTP 400, 401, 404, 405, 410, 451, or the tool's own: a removed video, an unsupported link). An interrupted run (a restart, a crash, Pause All) isn't a try. A file that gallery-dl gave up on, as another run of it made the file's folder at the same moment, is tried again at once.
- **One unfinished job per link and tool**, as two runs would write the same files. Links are the same by the ids yt-dlp's extractors find in them, else by host, path and query without tracking parameters.
- **Restarts:** jobs left running are queued again, to resume. One dl-ui per `/config` (`flock`).
- **The storage guard:** the queue pauses itself while `/downloads` is missing, unwritable or under `DLUI_MIN_FREE_GB` free (or `/config` under 50 MB), and resumes once there's room.
- **Titles** are looked up while a job waits, before its files are listed, four jobs at a time (as listings are): a playlist's or gallery's name, from its first file. MEGA's comes with its listing, which asks MEGA no more than a lookup would.

### A job's files

- **Listing:** the tool tells what a job would download (yt-dlp's flat playlist, gallery-dl's `--print`, megatools through a driver, open-dir's crawler, curl's one file once saved), shown as they're found. A completed job's files are listed from its tool's record and the disk: nothing run or fetched. A run that downloads from the links its listing found (yt-dlp's, of a playlist whose videos it listed with their formats) lists them again first if they were listed an hour ago or more: sites' links expire.
- **Lookups:** then their sizes (yt-dlp extracts each video; gallery-dl and open-dir send HEAD requests, one at a time, two a second, over one connection; a web page that answers for a gallery-dl file, such as a viewer or a sign-in, gives it no size), in parts, each profile with its own limits.
- **Stages:** files, sizes, pictures, clips, a job's in that order; a running job's first, then paused jobs'.
- **Choosing** (`queue/choosing.py`): every file is chosen at first. The choice can change at any time: a running tool that would still get an unchosen file is stopped and run again with the new choice (partial files resume). **Download now** runs one file, then the rest in their order; on a paused download, that file alone, ahead of the downloads waiting, and then it's paused again; on a completed one, a file not chosen till then: chosen, it runs again for it, ahead of the downloads waiting, and is completed again.
- **Gone files** (404, 410, removed, private, a placeholder) are left out of later runs; Retry tries them again. **Failed files** fail their download (till they're in; Clear done keeps it) without holding up the rest: they're tried again by themselves once the rest are in, as is a file too slow (under 10 KB/s for a minute).
- **New files:** a job may list its link again at its own interval (never, by default; every 6 hours to every week), marking what's new rather than downloading it.
- **Progress** (`queue/progress.py`) of a listed job is of all its chosen files, over all its runs: the downloaded files' sizes, and how far the current one is.
- **Kept paths:** a job keeps where its files went (`job.files`: up to 500; its count stays exact), and each listed file where it is (`items.path`).

Modules, in `queue/`: `manager.py` (what's asked of jobs), `dispatcher.py`, `runs.py` (a job's run, from its claim to how it ended), `writing.py` (what its tool is writing, deleted under it, say), `listings.py` (jobs' files: listed, their sizes, listed again), `titles.py`, `hunches.py` (links that aren't their tool's kind after all), `commands.py` (what the tools run with, side commands, their lines in the log), `tasks.py` (the running tasks), `turns.py`, `sorting.py` (the queue's order), `files.py` (where their downloaded files are), `partials.py` (removed downloads' partial files); and `downloaders/base.py`.

## The tools

Each tool is a `Downloader` (`downloaders/`): its options (`OptionSpec`, from which the page draws its controls, essential ones first), its command line, a parser for its output, and, if it lists files, how to list them, look them up, and find what it downloaded. A new tool is one class.

**Auto** picks a link's tool as it's queued (`registry.py`, `matchers.py`), by the tools' own offline matchers:
1. A direct file link goes to curl; MEGA's links to megatools.
2. A site both yt-dlp and gallery-dl know goes to the one Settings prefers (gallery-dl), or the other on the sites Settings lists for it (video sites, at first).
3. Else gallery-dl if it knows the site, else yt-dlp if it does.
4. A link to a folder goes to open-dir, on a hunch: if its page isn't a listing, the job goes to yt-dlp.
5. Any other link goes to curl, on a hunch. As it's added (or, failing that, as it runs), its server is asked for the headers alone (HEAD; where that's turned down, a GET of the first byte, cut short). A file stays curl's, titled as the server names it; a web page goes to yt-dlp, whose generic extractor finds embedded media (a page at a folder's link, to open-dir first), as do a feed and a stream's manifest or playlist. The form shows those links under yt-dlp too, *If it's a web page*.
6. FTP links (`ftp://`, `ftps://`): a folder's (`/` at its end, or no path) is open-dir's, for sure; a file's by its name is curl's; another, curl's on a hunch: its server says whether it has a file there (`SIZE`) or a folder (`CWD`: open-dir takes it over). yt-dlp and gallery-dl turn FTP links down.

| Tool | Files go to | Notes |
|---|---|---|
| yt-dlp | `<site>/<uploader>/<title> [<id>].<ext>` | Best video and audio up to the size chosen, merged by FFmpeg; chosen files as a cut-down playlist (`--load-info-json`); records each file it saved |
| gallery-dl | its own layout | Files keyed by their paths without the extension; chosen files as a filter in a config file; records each file |
| curl | `<host>/<name>` | One file a job, its name claimed as it starts (`name (1)` if taken); resumes where the server sends parts of files, else starts over and says so (⚠) |
| megatools | `mega/<folder>/…` | Built in the image from its signed source, with dl-ui's patches (the job's browser, MEGA's quota); a driver chooses a folder's files; keys, pictures and clips through MEGA's API (`mega.py`); its transfer quota, by profile (`queue/quotas.py`) |
| open-dir | `<host>/<path>` | A folder's files as its server lists them (or an S3 bucket's, or an FTP server's: `MLSD`, else `LIST` as `ls -l` writes it, two folders at once at most), with curl and a crawler of dl-ui's own (`opendir_run.py`); 20 deep, 100,000 files, 5,000 folders at most |

- **The user's plugins** come from `/config/<tool>/plugins`, run in the tool's jail, never in dl-ui. A plugin that names the bug it works around (`# dl-ui: until <issue>`) isn't loaded once the installed tool has it fixed (`upstream.py`).
- **The user's config files** (`/config/yt-dlp/config`, `/config/gallery-dl/config.json`, `/config/curl/curlrc`, `/config/megatools/megarc`) are read too, but can't take a tool around its profile (the jail lets it reach its proxy alone). No command-line flag comes from the page.

## Proxies and the jail

A profile is a name, a proxy URL (`socks5h://`, `http://`, `https://`; never `socks5://`, which resolves names locally), a color and an icon; **Direct** is none. Each job has one (or round robin over all, or all but Direct).

- **Every request of a job goes through its profile**: downloads, listings, lookups, titles, pictures, clips. Each tool gets it its own way (a config file in memory, never on a command line, where any process could read it), and in the proxy variables for whatever it starts.
- **Nothing ties profiles together:** each has its own caches and cookies (`/config/cache/profiles/<profile>`).
- **Never Direct by mistake:** the default profile, or one in use, can't be deleted; a job whose profile is gone fails.
- **The jail** (`jail/sandbox.py`, `jail/jailer.py`): every process dl-ui starts runs under Landlock (its files: the system, the downloads, its job's folder and its profile's cache) and seccomp (its sockets). Its `connect()`s wait on dl-ui's broker, which makes them itself: to its proxy alone; Direct, to public addresses alone (and its link's own host), never to dl-ui, the LAN or a cloud's metadata. No DNS of its own. Linux 6.0 or later, which dl-ui checks as it starts.
- **FFmpeg** goes through `http://` proxies only, so through others it reads from dl-ui's relay (below), or stops rather than leak (`jail/ffmpeg.py`).
- **FTP** goes passive, its data's connections to the server's own address, whatever a config file says (active, the server would connect back, around the proxy); through an `http(s)://` proxy, tunneled (`CONNECT`). TLS as the link's tool's *FTP TLS* says: `ftp://` takes it if offered (any certificate: no worse than none), or requires it; `ftps://` has it from the start.
- **dl-ui itself connects nowhere.** What it fetches (pictures, MEGA's API, the plugins' issues) is fetched by curl in a jail.

## Files on disk

- **Paths:** dl-ui never goes through a link a tool made where it writes: what's in the downloads and in its own folders is opened beneath a folder (`openat2`, `RESOLVE_BENEATH`, and no links at all in dl-ui's own), then used by its descriptor alone (`safefs.py`). Nothing hidden (a name starting with `.`) is listed or served, nor anything out of `/downloads`.
- **Unfinished files** aren't listed or counted (`browse.partials`): the tools' own names for what they're writing (`.part`, `.part-Frag<N>`, `.ytdl`, curl's `.partial.<when>`, megatools' `.megatmp.<handle>`), and yt-dlp's work on a video (its streams before they're merged, FFmpeg's `.temp.` files and what it sets aside): by name where dl-ui named the video, else only beside more of the same work, so that a finished file named like one is still listed. A folder holding only these isn't listed either; a listing doesn't look through a folder for that where the last walk of the downloads noted a finished file in it that's still there.
- **The trash** (`disk/trash.py`; what it does on disk, `disk/trash_fs.py`): Delete moves what's chosen to `.trash/<id>/<name>` (a rename: nothing copied), for 30 days, then it's purged. The download folder's takes what's downloaded alone: what the tools are still writing (their partial files, hidden there) stays where it is, with the folders on its way, their downloads going on, nothing of them unchosen. A download's own (its file picker's 🗑, a file's or a folder's) takes all of it, what its tool is writing too (no longer chosen). Restore puts it back where it was, into the folder there or named anew beside anything there. A folder in the trash is looked through as the downloads are; what's chosen in it is put back alone, the folders on its way made again (or purged), and the folder goes from the trash once nothing's left of it. What's there has its picture, the one it had in the downloads if that was made.
- **Held files** (`queue/partials.py`): a removed job's partial files are renamed beside themselves, hidden (`.dl-ui-held-<token>`), for 30 days: a job of the same link and tool carries on from them.
- **Downloads follow the disk** (`disk/watch.py`, `queue/files.py`): the downloads are watched (inotify, and a sweep every minute for what it can't see, on a network share). A downloaded file deleted by anything (the page, a file manager, a shell, Samba) is *deleted* for its job at once: not downloaded, nor chosen. Put back, it's downloaded again; purged from the trash, *purged*. The file a running tool is writing, deleted, is no longer chosen, and the tool goes on without it. Nothing is locked.
- **Sizes and dates** of the download folder's folders come from one walk of it, cached for at least 10 s (`browse.Totals`); a file's *saved* time is its change time (when it came; a delete and a restore count).

## Previews

- **Pictures** are what the tools tell of (a site's smaller sizes, a video's cover), fetched with curl through the job's profile and browser, shrunk by Pillow in a jail and kept at 720 px as WebP, with the downloads (`.dl-ui/<job>/thumbs`), with what each looks like beside it (`.phash`: 64 bits, as imagehash's phash, said by its decoder as it's made; a picture kept before then gets it from itself, in that jail too). A downloaded picture's or video's is made from it (no other file's: an archive has none to make). Where a file's only picture is the file itself, fetching it is downloading it: only for a chosen file, kept as its download. A video without a picture gets a frame of it. A picture fetched stays its file's as its link changes, its files listed again (sites sign theirs anew).
- **Copies** (`queue/copies.py`, `alike.py`): every job's files chosen or downloaded, and the download folder's, pictures and videos, compared by what they look like (their pictures' fingerprints: 1 the same, 0 half their bits apart; a picture with pictures alone, a video with videos), their names (folded, without what copies' names get; unlike with other numbers) and their bytes. Overall (3 x looks + name) / 4, times how close their shapes (their own: not a thumbnail's, a site's picture of a file not downloaded) and videos' lengths are; a thumbnail of another shape than the picture it's compared with is cropped, and isn't compared by what it looks like (a thumbnail's fingerprint is 0 to 2 bits from its picture's, measured on 14 photos at 100 to 300 px, but a square crop's 12 to 26); a copy: exact, overall over 0.7, or, while what one looks like isn't known yet, a name over 0.85. What could be a copy is found without comparing every pair (a part of 7 of their fingerprints the same, or names 45% alike among those with their numbers, rapidfuzz), and of those, pictures more than 12 bits apart aren't compared, nor names under 0.85 while what one looks like isn't known. Gathered from what's there (the listings, the fingerprints kept), again as a job's files are written (the store tells) or a picture of one is fingerprinted; nothing kept: gathered again as dl-ui starts, and pictures kept before fingerprints fingerprinted then. A downloaded file is one, whichever jobs have it. Ignored pairs are kept (`ignored`), and carried over as a job's file is downloaded. `api/dupes.py`: a file's copies as their own windows list them (by tag, 304), and those chosen to the trash, unchosen, ignored. An open copies window's lack (the pictures of the file and its copies) is fetched first, before what the file picker asks for, while it asks again within 10 s; then those waiting their turn aren't, and those under way finish; one that couldn't be had isn't asked for again for 5 minutes. The download folder's files are found by walking it (a minute after dl-ui starts, every 5 minutes, and a moment after something's moved to the trash or out of it); a picture there whose fingerprint isn't kept (with the Downloads window's small copies, by its path, size and time) gets it from the file, without that copy (`shrink.py --measure`), in the background, one at a time, at the lowest priorities, not while what a window shows is made; an open window's lack, first (its small copy made, as it's shown). A downloaded file is one file compared, its jobs' and the folder's: the folder's fingerprint where its jobs have none. Compared a slice at a time (20 ms), the loop let go of between. Planned for 3.7: videos' frames.
- **Clips:** a video's, cut by FFmpeg at 480 lines, as Settings has them (five of 2 s, from 10 to 90% of it, at first), from the file once it's downloaded, else from its site through the **relay**: an HTTP server of dl-ui's on 127.0.0.1 that fetches each part FFmpeg asks for with curl, through the job's profile, with its link's credentials (an FTP server's parts by `REST`; one that turns that down has none) (`media/previews.py`).
- **None for now, or for good:** a clip that couldn't be cut just now is asked for again (`503`), never taken for none (`404`: no clips from it on, or none at all, to the file picker): a part its site didn't send (FFmpeg makes nothing of it, as if the video ended there), a page sent for the video, a cut stopped. A link turned down as if it had expired (a 4XX but 408, 425 and 429, or a page) is found again: one as its listing found it (gallery-dl's, and a playlist's video listed with its formats, yt-dlp's; a picture's too) by listing the job's files again, first in line, if they were listed an hour ago or more (sooner, it hadn't: the video's gone, say); a video its site has streamed in parts alone (HLS, DASH) is asked again after 10 minutes. A video's clips are given up on (`<preview>.noclips`) only where its tool finds no video in it (yt-dlp: no format of one, or its sound alone), or its server sends all of it when asked for a part; an older dl-ui's (`.none`) are asked again.
- **Turns:** each download fetches so many pictures and cuts so many clips at once (Settings), the file picker's first, with a random sleep before each request to a site. Prefetching takes the first files of each of the picker's orders, once a job's files and sizes are in, in turns of its profile's lookups (before lookups waiting, downloads first come first): one at a time while files or sizes are being found through that profile (none if it has one lookup at once), else as many as it has; none while a clip the file picker asked for is cut, or the download folder's pictures and clips are made (its window's: they're what's being looked at). Their tool's runs to find a video (for its clips, or a frame for its picture) are at the lowest priorities, as FFmpeg's.
- **MEGA's quota:** what MEGA sends counts against it. Its videos not downloaded get clips and frames only with Videos' *MEGA too* (on by default), and ahead of time only with Prefetch's *MEGA too* (off).
- **What downloads leave:** FFmpeg (frames, clips, lengths) and the pictures' decoder run at the lowest priorities there are, for the CPU (`SCHED_IDLE`) and the disk (the idle class), FFmpeg on one thread (a 4K video's frame: 141 MB rather than 203). One that took too long, so, is made the next time it's asked for, never taken for none; a downloaded file's has 600 s, one through the relay 90. A picture that's its file's download too is decoded as a download is.
- A preview fetch, once begun, finishes (for later), unless its file is deleted, its job's route changes, or it's stopped in running tasks.

Modules: `queue/pictures.py` (a job's files'), `disk/peeks.py` (the download folder's), `media/thumbs.py`, `media/previews.py`.

## The page

Static files with no build step: Bootstrap 5.3, Bootstrap Icons and plain ES modules (`web/js/`), all vendored.

- **Add form:** links, a row each (`linkbox.js`: an editable list, plain text alone; several pasted on one line, a row each; `links.js`: with their scheme or without it, a host and a path, `https://` taken, `http://` for an IP address or localhost), a link's lines close and the rows apart, light rules between them, the box as tall as its rows (3 to 12, then it scrolls); in its margin, each link's button, its cell in the color of its tool (Auto's pick; gray until that's known), for its sheet (`linksheet.js`, or Alt+Enter on its line): its own tool and options, Defaults (Auto's pick and Settings' options again), a dot where it has its own, until it's queued. Then the tools they go to (each tool's chip and how many: *yt-dlp ×2*); the profile, cookies and browser on one line; **Queue**, and **Add paused**, to choose their files and options from their cards first; each tool's options from Settings. Choices are remembered per browser, and so is the box as it's left, its links' own too (but their secrets, such as a folder's password), until they're queued or the browser signs out.
- **Queue:** one list of cards, new ones on top, staying where they are until **Sort**: by status, by when added (links added at once in the order given) or saved, by name, by size, by tool or by proxy profile (each tool's or profile's as the sort before had them, else by name), a menu of them by name, as the file picker's buttons are, the one chosen last marked with its arrow on every device (chosen again, the other way round); none chosen yet, Added, newest first, while the queue is in that order (as it is till sorted). A card: its status, title (tap: its files; once it's finished with nothing left to choose, its folder), site, profile and tool (tap: its own options, and its log), and when it was added (today's, the time alone: at midnight, its day again); under its status, its eye (hide it, or show it again); its progress and stats in the same words whatever its state; its buttons (pause or resume, retry, its files' folder; then, a little apart, cancel, or remove in red once it's finished).
- **Files** (`files.js`; `tiles.js`, the list as it's drawn; `clips.js`, a video's clips): one window four ways: a job's files (`jobfiles.js`: to choose, as a list or a grid of pictures), the download folder (`downloads.js`), the trash (`trash.js`; `folderfiles.js`, what these share), and a file's copies (`dupes.js`, planned for 3.7: opened by a file's icon, `layers.js`, a layer for each copy and the downloaded ones black; in place, and back to where it was, what was chosen there kept; the file first, then the others, by how alike they are overall, to see or by name, or by their length, size, resolution or date; what's chosen ignored, or gone: to the trash, or no longer chosen). Each time it's opened, or goes from one to another, what it shows is an object made anew: nothing of one is left for the next, and an answer that comes late draws nothing once another is shown. A folder at a time, the way there in the title (the trash's folders too), *Listing…* till it's in; listed again every second, the download folder's by its tag (304 while it's as it was, then less often, every 5 s at most), what changed drawn again alone; its footer, how many things are there and how big they are; Search through every folder below; orders as fit (as listed, name, size, date, saved, deleted, length). A video's clips play as the mouse rests on it (800 ms, moving 4 px at most: none as it moves across one, however slowly), a strip under its picture from the first, a segment for each (faint till it's cut; tapped: that one, over and over); any other tile's picture is as tall as a video's and its strip. A job's folders have its files' buttons: 🗑 (all of the folder to the trash, its partial files too, its files no longer chosen; Undo), ⚡ (those chosen and left, now), a tile's in its corners (🗑 at the top right, ⚡ at the bottom right), a row's side by side (🗑 the last); a long press chooses all of a folder, or none. A file tapped plays in the viewer (`viewer.js`: titled by its name alone; the browser's own players, PDFs, pages rebuilt with nothing that runs, text).
- **Settings:** speed limit and downloads at once; Auto's preference; Previews; proxy profiles (test: exit IP, place, latency); sign-ins and API tokens; the tools, each its chip (as the queue shows it), its version and plugins, and its options' defaults folded under its line, as Auto is (one tool's open at a time).
- **Server log and running tasks** from the navbar, on top as the page scrolls (on a wide screen, the add form too, below it); a dialog closes with Back; questions are dialogs of dl-ui's own.
- **On a phone:** stacked, 16 px fields (no zoom), installable as an app.

## Security

- **Sign-in** (`auth.py`): required unless `DLUI_AUTH=none` (behind a proxy that signs in). Sessions (cookies: `HttpOnly`, `SameSite=Lax`) and API tokens (Bearer) are stored hashed; a token can't make tokens. Failed sign-ins are throttled per client and overall. A new password signs everyone out.
- **Requests:** a browser's request that changes anything must come from dl-ui's own origin; with sign-in off, the host must be a local one or listed. Forwarded headers are trusted from `DLUI_TRUSTED_PROXIES` alone (this machine, by default).
- **Content-Security-Policy** `default-src 'self'`; referrer policy `same-origin`. Downloaded files are served as what browsers show safely: a page or an SVG as text (the viewer rebuilds it), never as a page.
- **The tools** are jailed (above); dl-ui isn't dumpable, so they can't read its memory. Credentials live in `/config` (0700), never in the API's answers or the logs.

## Docker and releases

- **Image:** `padhihomelab/alpine-base` (tini, su-exec): dl-ui runs as `DOCKER_UID`/`DOCKER_GID`, with Python, FFmpeg, Deno, curl and megatools (built from its source in a stage of its own). amd64 and arm64.
- **Volumes:** `/config` (keep it on a local disk: SQLite needs working locks) and `/downloads` (may be a share). The entrypoint takes ownership of `/config`, and of `/downloads`' top alone.
- **CI** (every push): ruff and the tests on amd64 and arm64. **Docker:** a smoke test of the image (sign-in, a subpath, real downloads through a SOCKS5 profile), the whole suite in it, a vulnerability scan, then the images.
- **Tags:** `main` publishes `testing`; a tag `vX.Y` (annotated, on the commit that sets the version in `pyproject.toml`) publishes `X.Y` and `latest`, and a GitHub release with the tag's message as its notes. The latest release is rebuilt daily as yt-dlp or gallery-dl change.

## Tests

`tests/`: unit tests (each tool's command lines and parsers, on real captured output), the API, integration with the real tools through local proxies and test servers (MEGA's stand-in included), resilience (tools that crash or hang, full disks, restarts), leaks (two profiles that reach the same hosts, so a request going the wrong way shows), links the tools could make, and the jail itself. `tests/web/`: the page itself, in Chromium and in WebKit, Safari's engine (Playwright): the links box, the sheets, options, the cards and the navbar, the file windows, a finger's touch (in Chromium). The screenshots in the README come from `scripts/screenshots.py`.

## Invariants

What every change keeps:

1. dl-ui's own process makes no outbound connection; everything on the network runs jailed, through the job's profile.
2. A job's requests all go through its profile, and nothing a site hands out is shared between profiles.
3. No flag or path from the page reaches a tool's command line unchecked; options are typed, and paths stay in `/downloads`.
4. dl-ui never follows a link the tools made, and never lists or serves anything hidden or outside `/downloads`.
5. Nothing is deleted unasked: deleting moves to the trash, removing a job holds its partial files.
6. The disk is the truth: a file is downloaded for its job only while it's on disk; nothing is locked.
7. No work is wasted: nothing is fetched twice, and a fetch begun finishes unless its file is deleted, its route changes or it's stopped.
8. A finished file is never hidden as an unfinished one.
9. Jobs stay where they are in the queue until the user sorts it.
10. The page loads nothing from anywhere but dl-ui.
