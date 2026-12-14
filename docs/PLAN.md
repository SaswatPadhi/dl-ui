# dl-ui — Design

*v3 · 2026-12-01 · This document describes how dl-ui works. Progress and ideas are tracked in [GOALS.md](GOALS.md).*

dl-ui is a small self-hosted web app that queues downloads for **yt-dlp**, **gallery-dl** and **curl**, optionally through a saved **proxy profile**. It runs unattended in Docker, directly or behind a reverse proxy (also under a subpath), and is designed to be used from a phone as much as from a desktop browser.

---

## 1. Goals and principles

**Goals**
- Paste links, pick a tool (or let dl-ui choose) and a proxy profile, then follow a live queue.
- A durable queue: it survives restarts, interrupted jobs resume, and failed jobs are retried unless the error is permanent.
- Choose which files of any job to download (a playlist's or channel's videos, a gallery's images), also while it runs; pause any job.
- **Every tool can run through a proxy.** Proxy profiles (SOCKS5h, SOCKS5, HTTP(S), including services on the Docker host) are saved once, with a color and an icon, and chosen per job.
- Secure by default: sign-in for the UI, revocable tokens for scripts.
- One Docker image (amd64 and arm64) with every tool bundled.
- Modular: a downloader is one Python class, and the UI is generated from its option specs.

**UI principles**
- No pagination, and as little scrolling and tapping as possible.
- Essential options are visible with sensible defaults. Only exceptions take a tap: advanced options, logs, and settings.
- The form remembers the last choices, so a repeat download is one paste and one tap.

**Non-goals**
- Multiple user accounts or roles.
- A media library or player (that's Jellyfin's or Plex's job).
- External brokers (Redis, Celery) or separate worker containers.
- Passing arbitrary command-line flags from the web UI (§13).

---

## 2. Decisions

| Area | Choice |
|---|---|
| Backend | Python and FastAPI (uvicorn). The image runs Python 3.14; the code supports 3.11+ |
| Queue | SQLite (WAL) and an in-process asyncio dispatcher |
| Running tools | One subprocess per job, never in-process |
| Live updates | Server-Sent Events (FastAPI's `EventSourceResponse`) |
| Frontend | Bootstrap 5.3 and plain ES modules, no build step |
| Proxies | Named profiles, chosen per job, mapped to each tool's own proxy option |
| Authentication | Sign-in with a session cookie for the UI; Bearer API tokens for scripts |
| Reverse proxies | Root or subpath (`DLUI_BASE_PATH`); trusted `X-Forwarded-*` headers |
| Files | One shared `/downloads` tree; gallery-dl keeps its own layout |
| Image | `padhihomelab/alpine-base` (Alpine 3.24, tini, su-exec), multi-arch, on GHCR and Docker Hub |
| Workflow | Commits go to `main`, releases are tags `vX.Y`; GOALS.md tracks progress |

---

## 3. Why Python

- **The downloaders are Python.** The image needs a Python runtime regardless, so a Python backend means one runtime, one dependency manager and one set of updates.
- **Their URL matchers can be reused.** Automatic tool selection asks yt-dlp's and gallery-dl's own extractor registries whether they support a link: offline, about a millisecond per link once warm.
- **asyncio fits the workload.** The server mostly waits on subprocesses and streams their output.
- **FastAPI** provides typed validation, interactive API documentation and Server-Sent Events.
- **Go** would give a smaller binary, but the image carries Python, FFmpeg and Deno anyway. **Node** would add a second runtime for no gain.

---

## 4. Architecture

```
 Browser / phone / script
          │  HTTP(S), optionally via a reverse proxy
          ▼
┌─ dl-ui container ─────────────┐
│ FastAPI (uvicorn, 1 process)  │
│  ├ Web UI (static files)      │
│  ├ REST API    /api/...       │
│  └ SSE stream  /api/events    │
│ SQLite: jobs, proxy profiles, │
│   sessions, API tokens        │
│ Queue + dispatcher (N slots)  │
│  └ one subprocess per job:    │
│    yt-dlp | gallery-dl | curl │
│       └─► proxy profile ─►    │
└──────────────┬────────────────┘
     /config   │   /downloads
```

- **One process, one container.** The web server and the queue share one asyncio event loop; uvicorn runs a single worker process because the queue lives in-process.
- **One subprocess per job**, in its own process group:
  - A hung or crashing tool cannot take the server down.
  - Cancelling stops the whole group, including FFmpeg children.
  - Tools can be upgraded independently; their command line is the contract.
- **Two volumes.** `/config` holds the database, logs, caches, cookies and tool configuration; `/downloads` holds the files, and in a hidden folder, the pictures and clips of listed files (§9). Both are folders of the user's to mount: dl-ui warns when Docker made either as an anonymous volume, and never makes `/downloads` itself (§14).

**Job lifecycle:** `queued → running → completed | failed | cancelled`, and `paused` (§10.1)
- **Retry** re-queues a finished job, optionally with another tool or proxy profile.
- **Restart recovery:** jobs still marked `running` at startup return to `queued`, and so do those stopped by Pause All or shutting down; an interrupted run isn't counted as a try (`attempts`), so it costs no automatic retry.
  - yt-dlp continues `.part` files.
  - gallery-dl skips files it already has, and continues `.part` files.
  - curl resumes when the file name is known.
  - Where a server sends all of a file again rather than the rest, the file starts over; from then on the job can't resume (`stats.ranges` false, kept across runs and retries: the API's `resumable`), and its card says so (§12). curl knows it as the file starts coming (§5.4); yt-dlp says so as it starts one over (`[download] Unable to resume`); gallery-dl, in its debug output only, so its file shrinking says so (its `.part` file, as its run begins or as it goes).

---

## 5. Downloader plugins

Each tool is a class in `src/dlui/downloaders/`. The queue, the API and the UI only use this interface:

```python
class Downloader:
    id = "ytdlp"
    name = "yt-dlp"
    options: tuple[OptionSpec, ...]

    def score(self, url) -> int: ...
        # 0 = can't handle; the highest score wins
    def build_command(self, url, options, ctx) -> list[str]: ...
        # argv (never a shell string); ctx holds
        # paths, cookies, the proxy profile and
        # its cache (§6)
    def parse_line(self, line, stream, state, ctx): ...
        # output -> progress, title, files;
        # True keeps a line out of the log
    def poll(self, state, ctx): ...
        # twice a second: what the tool doesn't
        # print (gallery-dl's current file)
    def finish(self, returncode, state, ctx) -> Outcome: ...
        # ok, error, and whether retrying can help
    permanent_errors: re.Pattern  # e.g. "Video unavailable"

    async def find_title(self, url, options, ctx, run): ...
        # the job's title, from the first file only,
        # while it waits in the queue

    # Optional (can_list = True): choosing files
    async def list_items(self, url, options, ctx, run, found) -> list[Item]: ...
        # the files a job would download; run(argv) -> output
        # (run(argv, lines=f): each line to f as it comes);
        # found(items): the new ones, as they're found
    def details_command(self, options, ctx, items): ...
        # (argv, read): looks up what the listing lacked,
        # such as sizes; read(line) -> (item, {"size": …}),
        # or (item, None) to ask about it again;
        # details_chunk files at a time
    def done_keys(self, ctx) -> set[str]: ...
        # items downloaded so far (recorded by the tool)
    def paths(self, ctx, items) -> dict[str, str]: ...
        # where downloaded items are on disk, by key
        # (sizes(ctx, items): their sizes, from these)
    def downloaded_items(self, ctx) -> list[Item] | None: ...
        # a completed job's files, from the tool's record
        # and the disk alone, nothing fetched (§10.1)
    def aliases(self, ctx) -> dict[str, str]: ...
        # other keys a listing may know downloaded items
        # by, with theirs (a yt-dlp video's link: its id)
    def previews(self, item) -> bool: ...
        # whether it may be a video, with clips
    async def preview_source(self, item, options, ctx, run): ...
        # Media(url, headers, duration) of a video,
        # for its clips; None if it has none
    def gone_keys(self, ctx) -> dict[str, str]: ...
        # items the site no longer has, and why (noted
        # by parse_line with note_gone)
    def listing_title(self, items, ctx) -> str | None: ...
        # the job's title: the playlist's, gallery's
        # or only file's name
    one_file = False
        # its listing is the one file a job saved, once
        # saved: to see and play, nothing to choose (curl)
```

An `Item` has a key (how the tool's output and filters name it), a name, size, duration, date, the file's URL and a picture's URL where known, and the data the plugin needs to download just that item. When a job has a listing, `ctx.selection` holds the chosen items that aren't downloaded yet, and `build_command` downloads only those. `ctx.files` holds the files the job's runs saved, as recorded.

`OptionSpec` is declarative: key, label, type (`bool`, `select`, `text`, `int`), default, choices, help, `advanced`, `show_if` and `per_link`.
- The UI renders the option controls from `GET /api/tools`. Essential options are inline; advanced ones are behind **More**, which says how many of them aren't their defaults.
- `per_link` options are the links' own (curl's file name and Referer, gallery-dl's range): the form starts them over after queueing, and doesn't remember them, as it does the others.
- The server validates submitted options against the same specs (`Downloader.validate`).
- A new tool is one class registered in `registry.py`, or a separate package exposing it under the `dlui.downloaders` entry-point group.

### 5.1 Automatic tool selection
The tool is resolved when a job is queued, stored with it, shown as a badge, and can be changed on retry. The form also shows the detected tools while you paste.
1. **Direct file links** (`.zip`, `.iso`, `.pdf`, `.jpg`, `.mp4`, …) go to **curl**; not `.xml`, which is likely a podcast's or a video site's feed, for yt-dlp.
2. **Video and audio platforms** (YouTube, Vimeo, Twitch, TikTok, SoundCloud, …) go to **yt-dlp**.
3. **Sites with a gallery-dl extractor** (X, Instagram, Reddit, Pixiv, Bluesky, Flickr, boorus, …) go to **gallery-dl**.
4. **Sites with a yt-dlp extractor** go to **yt-dlp**.
5. **Anything else** goes to **yt-dlp**, whose generic extractor finds embedded media.

**Site names.** Each job keeps the site its link is on, shown as a chip with its title. The name is gallery-dl's category for the link, else its domain's name: yt-dlp's extractors are mostly named for what they get on their sites (`RumbleChannel`, `BilibiliSpaceVideo`), so a site's is its domain's first part (Rumble, Bilibili), or the extractor's where that's one of the host's parts (`espn` of `espn.go.com`). Names are spelled as the site writes them where capitalizing falls short (YouTube, TikTok, X, …); short names are acronyms (CNN, NRK). Links that no extractor knows, such as direct links, are named by their host's domain: `debian.org` for `cdimage.debian.org`, and `bbc.co.uk` with a country's common second levels; so are those whose domain's name says nothing (`t.me`, `music.163.com`: two letters or digits) or is the extractor's own (`vid.ly` for VidLy, `bbc.co.uk`). Jobs added before 2.1 are named again at start.

### 5.2 yt-dlp
- **Dependencies:** `yt-dlp[default,curl-cffi]`, plus Deno and FFmpeg in the image. The `default` extra includes `yt-dlp-ejs`, which yt-dlp needs together with Deno for YouTube.
- **Configuration:** `--ignore-config`, plus `--config-locations /config/yt-dlp/config` when that file exists.
- **Fixes carried:** fixes to yt-dlp's extractors that yt-dlp hasn't released yet, as a yt-dlp plugin of dl-ui's own (`src/dlui/ytdlp_plugins`), which every run loads (`--plugin-dirs`, beside yt-dlp's default plugin folders). Each overrides the extractor it fixes, leaves what yt-dlp's own handles as it is, and names the pull request it waits for: once yt-dlp has it, it can go. Now one: a site's profiles whose pages link the next one in a way yt-dlp's extractor no longer follows, so that a profile was listed (and downloaded) as far as its first page alone; the plugin marks each page's next link as yt-dlp looks for it, never to a page fetched already.
- **Progress:** `--newline --progress-template "download:[dlui] %(progress.{…})j %(info.{…})j"` prints one JSON line per update, rate-limited with `--progress-delta`. Before a file comes, its steps (`[youtube] …: Downloading player …`, `Solving JS challenges using deno`) are the job's stage, so the card says what it's doing.
- **Layout:** `-P /downloads -o "<site>/%(uploader,channel|Unknown).100B/%(title).150B [%(id).40B].%(ext)s"`. `<site>` is the extractor name in lower case, matching gallery-dl's folders. Fields are cut to bytes, so names fit file systems' 255 bytes with room for suffixes such as `.f137.mp4.part`.
- **Essential options:** quality (Best, 2160p, 1440p, 1080p, 720p, 480p or audio only), format, full playlist, subtitles.
- **Quality and format:** the best video stream there is (up to the size chosen) and the best audio stream, merged by FFmpeg into the format chosen; a site with only single files gets the best of those (`bv*+ba/b`, yt-dlp's own). The size comes first (`-S res,ext:mp4:m4a`; `res:1080,…` for 1080p), the format only between streams of a size: an mp4 takes a video's 2160p VP9 rather than its 1080p H.264, and mp4's own AAC audio over Opus. Best in mkv sorts as yt-dlp does, by size.
- **Advanced options:** subtitle languages, automatic subtitles (`--write-auto-subs`: a site's own, YouTube's, for languages a video has no others in; on by default), embedded metadata and thumbnail, SponsorBlock, download archive, speed limit.
- **Listing:** `--flat-playlist -J` lists a playlist's entries without visiting each (titles, durations, dates, pictures; no sizes). Entries with links alone (some sites' playlists, feeds without titles) are named by their ids, else by what follows the link's last `/` (decoded), till their titles are found: with their sizes, or from their files' names once downloaded (also, when the file picker opens, of those downloaded by 2.0, which were named by their links). Listed again, a name found since stays. Entries that are playlists themselves, such as a channel's tabs, are listed once more, all at the same time. A single video is extracted fully, with an estimated size. The picture is the smallest thumbnail at least 720 px on its longer side, as pictures are kept (§10.1), else the biggest of known size (yt-dlp makes up others, which may not be there).
- **Sizes:** each listed video is then extracted in full, ten videos a run, in a cut-down playlist like the chosen entries below, with `--print` of its size in the chosen quality (`filesize`, or `filesize_approx`), date, duration and title (for those listed without). Lines map back to items by `playlist_index`.
- **Chosen entries:** the listed playlist, cut down to the chosen entries, is passed with `--load-info-json` (and `--no-clean-info-json`, which keeps the entries). It has no `webpage_url`, so a failure can't fall back to downloading the whole playlist.
- **Done:** `--print-to-file after_move:"%(id)s\t%(webpage_url)s\t%(filepath)s"` records each file; items match by id, or by URL for entries without one.
- **Gone:** an error that names a video (`[youtube] <id>: Video unavailable. This video has been removed…`) marks it gone when it is removed, deleted, private or not found (HTTP 404, 410). Not when another proxy, cookies or a later try could get it: a country, members only, age, "try again".
- **The file it is on:** `stats.downloading` names it (id and URL), and `file_bytes` and `file_size` say how far it is, its formats added up (a video's, then its audio's). Before a video downloads, `--print "before_dl:[dlui-size] %(id)s %(filesize,filesize_approx)s"` (with `--no-quiet`, which `--print` would turn off) gives the size expected of all of its formats, so that its bar goes on from the video to its audio rather than starting over.
- **Previews:** a video's source is its smallest format of 480 lines or more, as clips are cut at (else the biggest below that, else the smallest), as one file over HTTP(S): `-f "wv*[height>=480][protocol^=http][protocol!*=dash]/…" --print "%(url)s\t%(duration)s\t%(http_headers)j"`, from extracting it (in a cut-down playlist, as for the chosen entries). No such format: no preview.
- **Title:** a playlist's or channel's (`playlist_title`, also from a listing), else its channel's or uploader's; a video's own if it's on its own. Never, in a playlist, the video it is on, even without a title (the job's stays as it is). While the job waits, `--flat-playlist -I 1 --print "%(.{playlist_index,playlist_title,playlist_channel,playlist_uploader,title})j"` looks it up. In a playlist, the video it is on is `stats.current`, for the running tasks window.

### 5.3 gallery-dl
- **Configuration:** `--config-ignore`, plus `-c /config/gallery-dl/config.json` when it exists.
- **Layout:** `-d /downloads`, then gallery-dl's own structure (e.g. `twitter/<user>/…`).
- **Output:** one path per downloaded file, and `# <path>` for skipped ones. Progress is therefore a file count, plus the downloaded files' bytes. How far it is with the file it is on comes from polling its partial file (`<file>.part`) twice a second, against its listed size, and the speed from how fast the files grow, smoothed.
- **Errors:** the exit status is a bit field (4 = HTTP error, 64 = unsupported URL, …); messages arrive on stderr as `[category][level] message`. A file's failure carries its cause from the warning before it (`'404 Not Found' for …`, `File name too long`), so permanent causes fail at once.
- **Gone:** `--Print` at the `error` event prints the failed file's key on stdout. Keys and causes pair up in order, whichever stream comes first. A file is gone if its site answered 404 or 410, or sent a placeholder instead (`Invalid response`: Imgur's "removed" picture, Kemono's "not found", …) without its extractor warning first (a server in maintenance).
- **Options:** range (essential); images only, download archive and speed limit (advanced).
- **Keys:** a file is identified by where gallery-dl saves it, relative to `/downloads` and without the extension (gallery-dl may correct the extension on download). The `_path` metadata, gallery-dl's path formatter, computes it: `directory + build_filename(…)`. Same-named files of different posts differ in their folder or file name; files saved alike are one file to gallery-dl too, and listed once.
- **Listing:** `--print` with a Python expression writes one JSON line per file (path, URL, date, size and duration when known, whether it is a picture) instead of downloading, as gallery-dl comes to it: each is `found` as it comes (§10.1), named and pictured as far as the files so far tell (the end tells how they all are). Some sites' gallery pages don't link the files, so gallery-dl fetches a page for each (FurAffinity's submissions, ExHentai's images), with its pause between requests: a second or so a file. A file's size is its own: ExHentai's `filesize`, which comes with its `filecount`, is the gallery's, and its images have their own `size`. Names are shown relative to the folder all files share. Files already in `/downloads` (with any extension) are marked as downloaded, with their sizes.
- **Sizes:** HEAD requests with curl, through the job's proxy and cookies, a hundred files a run, one at a time and at most two a second (`--rate 2/s`; four a second with the job's other part), over a connection kept alive, so that a server sees few requests and connections (one not taken within 10 s fails), with `%{urlnum}` to map lines back to files. A file whose server didn't answer (a connection refused or dropped, by a busy server or proxy; a timeout) or said it's busy (408, 429, 5xx) is asked about again (§10.1); not by curl itself, whose `--retry` can hang it in `--parallel` mode. Sixteen at a time and never asked again, then three at a time as fast as a server answered, a busy server's or proxy's refusals left many files without sizes (`curl: (7) Failed to connect`). gallery-dl's own pauses between requests (on 59 sites) don't apply to them.
- **Pictures:** the listing also prints the metadata in which gallery-dl tells of a file's previews, whatever its site. No site's sizes or URLs are built in: sites change them, and gallery-dl keeps up. In order:
  - A preview with sizes (the smallest at least 720 px on its longer side, as pictures are kept; else the biggest): Danbooru's variants, Reddit's resolutions, e621's and DeviantArt's previews, the boorus' samples.
  - A plain preview URL: `display_url` (Instagram, video covers included), `thumbnail_url`, `thumbnail`, `thumb`, `poster`.
  - Else, for a picture, the file itself; videos without a preview have none (their clips still play). gallery-dl's metadata tells of no smaller sizes for many sites (Twitter, Pixiv, Tumblr, Flickr, Imgur, 4chan, Bluesky, Kemono, as of 1.32), so their pictures are fetched whole.
  - A preview that several files share is their post's: those files get their own picture instead.
- **Previews:** a listed file with one of gallery-dl's video extensions (mp4, webm, mov, …) is a video, at its listed URL.
- **Chosen files:** an `image-filter` of `<key> in {…}`, written to a job config file (`-c`), since the keys can exceed the command-line limit. Without a listing, the filter leaves out the files that are gone.
- **Done:** `--Print-to-file` of the key at the `after` and `skip` events records downloaded and existing files.
- **Title:** the gallery's folder: `someone` of `twitter/someone`, or the folder all listed files share. Album folders named `<id> <title>` give the title alone. Files in a folder of the site alone (e.g. `directlink/`) give their file name. While the job waits, the listing's `--print` with `--range 1` looks it up; a download takes it when its first file starts.

### 5.4 curl
- **Command:** `curl -q --fail --location --proto =http,https --proto-redir =http,https --retry 3 --speed-limit 1 --speed-time 60 --create-dirs --output-dir /downloads/<host> …`, plus `-K /config/curl/curlrc` when that file exists. A transfer that stalls for a minute fails, and is retried.
- **File names:**
  - A known name (given, or taken from a file-like URL) uses `-o NAME -C -`, which resumes. Names are cut to 200 bytes, keeping the extension. A link's name is its last segment, decoded, with nothing that would make it a path (`/`, `\`, `..`, control characters), and a given one may not be one either, so files never leave `<host>`.
  - The job claims its name as it first starts: the first of `NAME`, `NAME (1)`, `NAME (2)`… (before the extension, `.tar.gz` too) that it can create (`O_EXCL`, so that two jobs can't claim one), kept in `stats.output` across its runs and retries (a retry given another name claims that one, letting the old one go if it's empty): it resumes into its own file, never another link's of the same name. One that fails for good with none of the file (empty) gives the name up, and so does a removed job whose file is empty.
  - Otherwise `-O -J --no-clobber` lets the server choose. curl cannot combine `-J` with resuming, so these downloads restart on retry.
- **Resuming:** `-D -` prints the response headers. A server that answers the file without `Accept-Ranges: bytes` (or a resumed request with the whole file: curl's error 33) can't send part of it (`stats.ranges` false, kept across runs and retries), so the download starts over, without `-C -`, rather than fail. The job says it can't resume (`resumable`, §11), as soon as the file starts coming (up front for `-J`), and the queue shows a warning under its status icon.
- **Starting over a name the server gives:** the file `-J` is writing (the server's name, else the link's, or `--no-clobber`'s numbered one) is kept as `stats.partial`: the one curl's process has open in the folder (`/proc/<pid>/fd`), as another job's of the same name may be written at the same time; where that can't be seen, the one written to just now. The next run renames it `<name>.partial.<time>` first, so that the file gets the server's name again rather than `<name>.1`.
- **Progress:** curl's progress meter on stderr (`\r`-separated); `--write-out '%{json}'` reports the final file, size and HTTP status. A resumed download's meter is of the part sent: its `Content-Range` says where that starts, so the bar and the bytes are of the whole file. While the server answers an error (a 503 that curl tries again), its page isn't taken for the file: the stage says what it answered and when curl tries again.
- **Options:** file name (essential); speed limit, Referer and User-Agent (advanced).
- **Its file:** once a run has saved it, a job's listing is its one file (`one_file`; nothing is run, keyed by the link): named as saved, found where it was (`ctx.files`), its picture and a video's clips made from it, to play (§12). Nothing to choose, nor to look for again (`refresh_hours` and listing again: 409). Not before: added paused, it isn't listed, as other tools' jobs are; retried, its listing goes, to come again once it's saved anew. Its card says nothing of it (*1 / 1 file*).

---

## 6. Proxy profiles

A profile is a **name**, a **URL** (`socks5h://`, `socks5://`, `http://` or `https://`, with optional credentials), and a **color** and **icon** from fixed sets. The built-in **Direct** profile means no proxy, and any profile can be the default. Profiles are managed in Settings.

- **Round robin:** the picker also offers *Round robin* (every profile in turn, Direct first, then by name) and *Round robin without Direct*. Each link gets the next profile, carrying on from the last spread, so links added one at a time take turns too.
- **Badges:** profiles are shown as white-on-color badges with their icon, on job cards and beside the proxy picker. Tools are black on pastel, so the route stands out more than the tool.
- **Test** fetches `DLUI_PROXY_TEST_URL` through the profile and reports its status and latency, plus the exit IP, place (city, region and country, as far as known) and network. These come from [GeoJS](https://www.geojs.io) (`get.geojs.io/v1/ip/geo.json`, the default test URL); when the test URL's reply doesn't say where the exit is (an ordinary page, or the IP alone, as `api.ipify.org` replies), GeoJS is asked separately, through the same proxy.

| Tool | With a profile | Direct |
|---|---|---|
| yt-dlp | `--proxy URL --geo-verification-proxy URL` | `--proxy "" --geo-verification-proxy ""` |
| gallery-dl | `--proxy URL` (PySocks bundled) | `-o proxy=null` |
| curl | `--proxy URL --noproxy ""` | `--noproxy '*'` |

- **The profile is authoritative.** In every child process's environment, the proxy variables (`HTTP(S)_PROXY`, `ALL_PROXY`, `FTP_PROXY`) name the profile's proxy, for whatever falls back to them, and `NO_PROXY` is gone (Direct: none of them). The command line beats the tools' configuration files: gallery-dl's top-level `proxy` beats its site-specific ones; curl's options clear a config file's no-proxy list (which would go around the proxy), and curl reads a copy of the file without its pre-proxy (which would lead elsewhere, and can't be cleared: curl turns down an empty `--preproxy`); some sites' geo checks in yt-dlp go through the same proxy.
- **Every request of a job** goes through its profile: downloads, listings, size and title lookups, and pictures. The profile is looked up again for each run.
- **Nothing that ties profiles together.** The tools keep what sites hand out (gallery-dl's guest tokens and sessions, yt-dlp's cache), and add the cookies a site sets to the cookies file they're given. Each profile has its own: `/config/cache/profiles/<id>-<hash of its URL>` holds yt-dlp's `--cache-dir`, gallery-dl's `cache.file`, and copies of cookies files, made again when the file changes (its time or size). A profile that goes elsewhere, or is deleted, loses its cache.
- **Never Direct by mistake.** The default profile can't be deleted, nor one that unfinished jobs use; a default that is gone turns new jobs down, and a job whose profile is gone fails. `direct`, `round-robin` and `round-robin-proxied` are never a profile's id.
- **Passwords stay with their proxy.** In an edited URL, the masked password stands for the saved one only for the same host, port and user; for another proxy it must be typed again.
- **gallery-dl passes the proxy on** when it hands videos to yt-dlp; dl-ui also sets that yt-dlp's geo-verification proxy and FFmpeg (`-o downloader.ytdl.raw-options.…`).
- **FFmpeg goes through `http://` proxies only**, and only over http(s); otherwise it connects directly. yt-dlp hands it live HLS whatever `--downloader` says, as well as RTMP and `--download-sections`. So the tools run `dlui-ffmpeg` (`dlui/ffmpeg.py`) as FFmpeg and ffprobe, from a folder first in their PATH and in yt-dlp's `--ffmpeg-location`: in a download through a profile (`ALL_PROXY` set), it refuses any input it would fetch around the profile, and the job fails at once, saying why. For other proxies, HLS and DASH stay on yt-dlp's own downloader (`--downloader dash,m3u8:native`). RTSP and MMS need mpv or MPlayer, which the image doesn't have.
- **socks5h** lets the proxy resolve host names (no DNS leaks, and names only the proxy knows still work); **socks5** resolves them locally.
- **Proxies on the Docker host** are reached through `host.docker.internal` (mapped with `extra_hosts: host-gateway`). They must listen on the Docker bridge rather than only on `127.0.0.1`. Alternatively, run the container with `network_mode: host`.
- **At once:** a profile can be held to fewer downloads at a time than overall (§10), e.g. a VPS with little bandwidth.
- **Credentials** are stored under `/config` (mode 0700) and are never returned by the API; logs redact them. They are passed on the command line, which is visible to `ps` inside the container; moving them to per-job configuration files is planned (GOALS.md).

---

## 7. Authentication

- **Credentials:** `DLUI_USERNAME` (default `admin`) and `DLUI_PASSWORD` or `DLUI_PASSWORD_FILE`. dl-ui refuses to start without a password unless `DLUI_AUTH=none`, which is meant for deployments behind an authenticating proxy.
- **Web UI:** the sign-in page posts to `/api/auth/login` and receives a session cookie (`HttpOnly`, `SameSite=Lax`, `Secure` over HTTPS, scoped to the base path).
  - Sessions are stored server-side (hashed) and last `DLUI_SESSION_DAYS`, renewed while in use. Each keeps its browser and when it was last used (saved at most every 5 minutes, as tokens' are).
  - Signing out deletes the session. Settings lists the sessions, this browser's marked, to sign out one or all others (`/api/auth/sessions`: an id is a part of the session's hash, never the session); tokens can't.
  - A new username or password signs everyone out as dl-ui starts: the `settings` table keeps a salted scrypt hash of both (`credentials`), never either, and sessions go when it no longer matches. The first start that keeps one (1.6) keeps the sessions there are.
- **Scripts:** API tokens (`Authorization: Bearer dlui_…`) are created and revoked in Settings, shown once, and stored as SHA-256 hashes. A token cannot create or list tokens, so a leaked token cannot mint new ones.
- **Throttling:** ten failed sign-ins from one client within fifteen minutes block further attempts from that client until the oldest of them is fifteen minutes old. Behind a trusted proxy, the client address comes from `X-Forwarded-For`.
- **Public paths:** the static UI files, `/api/health`, and the sign-in endpoints. Everything else under `/api`, and the API documentation, requires a session or a token.

---

## 8. Reverse proxies and subpaths

- **Base path.** With `DLUI_BASE_PATH=/dl-ui`, a small ASGI middleware (`dlui.app.BasePath`) accepts requests with the prefix (`/dl-ui/api/…`, when the proxy keeps it) and without it (`/api/…`, when the proxy strips it). Both are normalized to the ASGI form, in which `root_path` names the prefix.
  - uvicorn's own `root_path` setting is not used: it always prepends the prefix, which breaks proxies that keep it.
  - `/dl-ui` redirects to `/dl-ui/`.
- **Relative URLs.** The UI uses relative URLs only, and the page is served with `<base href="/dl-ui/">`, so scripts, API calls and the event stream all follow the prefix. The session cookie is scoped to it, and the API documentation points at it.
- **Forwarded headers.** uvicorn honours `X-Forwarded-For` and `X-Forwarded-Proto` from `DLUI_TRUSTED_PROXIES` (private networks by default). They feed sign-in throttling and the cookie's `Secure` flag.
- **Same origin.** A browser's request that changes something must come from a page with dl-ui's host: its `Origin` must be the `Host`, or `X-Forwarded-Host`, or either with `X-Forwarded-Port`'s port. nginx's `$host` drops the port, so on a port of its own every request (sign-in too) would be refused: the README uses `$http_host`, and a refused request says which host it saw (logged once).
- **Server-Sent Events** carry `X-Accel-Buffering: no`, so nginx doesn't buffer them, and a keep-alive comment every 15 seconds keeps idle streams open.

---

## 9. Data model (SQLite)

| Table | Contents |
|---|---|
| `jobs` | URL, site, requested and resolved tool, options (JSON), proxy profile, cookies file, browser (`agent`), status, place in the queue (`position`), title, progress, stats (JSON: bytes, speed, ETA, files, playlist item, stage; once done, how much its files take, `saved`), files (JSON), error, exit code, attempts, `retry_at`, listing (JSON: state, counts and sizes), how many hours apart its files are listed again, for new ones (`refresh_hours`; 0, as at first: never), timestamps |
| `proxies` | id, unique name, URL, color, icon, timestamps |
| `items` | a job's listed files: index, key, name, size, duration, date, file and picture URLs, tool data (JSON), chosen, done, gone (why), new (found by listing it again, not seen yet), moved (saved, then moved by its tool's post-processing) |
| `settings` | key/value: `default_proxy`, `speed_limit` (bytes/s), `max_active`, `profile_max_active` (JSON: per profile), `paused`, `credentials` (§7) |
| `sessions` | SHA-256 of the session id, created, last-seen and expiry times, user agent |
| `api_tokens` | id, name, SHA-256 of the token, display hint, created and last-used times |

- Logs are files (`/config/logs/<id>.log`), deleted with their job; orphans are removed at startup.
- Listed files' pictures and clips are kept with the downloads, in `/downloads/.dl-ui/<id>/` (`thumbs/`, `previews/`): they can take room, and `/config` is best kept small, on a local disk (§17); media servers skip hidden folders. They're deleted with their job (the folder too, after the last one), off the event loop, and orphans at startup, when those an older dl-ui kept in `/config/jobs/<id>/` move there too. The folder is never made in place of `/downloads` itself, a volume that may not be mounted (§10).
- Migrations are ordered SQL scripts tracked with `PRAGMA user_version`; there is no ORM.

---

## 10. Queue and runner

- **Concurrency:** a dispatcher starts queued jobs as slots free up: at most `max_active` at once (2 to begin with), and on each profile at most its own number, where set. Waiting jobs start oldest first, by when they came, to the microsecond (to the second, jobs added one by one within a second tied, and their cards, which go by that alone, put the newest first), wherever they are shown (their cards say where they are in line); jobs of a full profile wait while later ones go ahead. `POST /jobs/{id}/next` starts a waiting job next: it takes a time just before the oldest's (and one waiting to be retried, now). Jobs are claimed atomically (`UPDATE … RETURNING`); new and finished jobs and changed settings wake the dispatcher, and there is no polling. The overall number is set in the navbar and each profile's in Settings; changes apply at once, and running jobs carry on either way.
- **Runner:**
  - Starts the tool with `asyncio.create_subprocess_exec(..., start_new_session=True)`, in an environment whose proxy variables are its profile's, with dl-ui's FFmpeg first in its PATH (§6), and with unbuffered UTF-8 output.
  - Reads stdout and stderr concurrently, splitting on `\n` and `\r`. Each line goes to the plugin's parser and, unless it is progress noise, to the job log (with credentials redacted).
  - A tool that isn't installed fails the job at once.
- **Server log:** dl-ui's own messages go to the server's output (`docker compose logs`), formatted like uvicorn's, at `DLUI_LOG_LEVEL`. At `info`: each job's stages (its files being listed, how many and how long; its sizes; pictures and clips ahead of time), failures and warnings; a picture or clip that couldn't be had for now is a warning, naming its file. A job's log has the tools' own output. dl-ui also keeps the last 5,000 lines that it and the libraries it uses log, from when it starts, in memory (`dlui.serverlog`), for the server log window (§12) and `GET /logs`: numbered, with their time, level and source (`dlui.queue`, `uvicorn.error`, `asyncio`, …), a traceback with its line. Never uvicorn's line for each request made to dl-ui (`uvicorn.access`), however logging is set up.
- **Running tasks:** a job's download, under way or in line, and each piece of its background work is a task, shown in the running tasks window (§12) and `GET /tasks`: its download (what it's on: yt-dlp's step before files come, a playlist's video, and how far it is; or that it's in line), its listing (with how many files it has found so far: *Listing with gallery-dl · 132 found*), each part of its lookup, each picture being fetched (those the file picker asks for too), each clip being cut, and its title lookup; by kind (`download`, `files`, `sizes`, `pictures`, `clips`, `title`), by job (in the queue's order), by the profile it goes through (in Settings' order). Each says what it's on (*Files 11–20 of 640*, a file's name) and when it began, none while it waits its turn; with how many more wait to start (a lookup's parts, pictures and clips ahead of time). A job's stages after its listing (its sizes, then pictures and clips ahead of time) each run as an asyncio task of their own, so any of it stops alone (`POST /tasks/stop`): one task (a lookup's next part goes on, as does the next picture or clip), a kind (the job's later stages go on), all of a job's (its listing, lookup, pictures, clips and title lookup), or all that goes through a profile. A download stopped pauses, keeping what it has (§10.1), and quietly: nothing a pause sets off (its files listed, pictures and clips ahead of time) goes through its profile, until it's resumed or paused by hand; stopped with a profile, its downloads in line pause first, so that none starts as the others stop. What's stopped is done again when it's needed: a job whose listing stopped is unlisted, and listed when its files are asked for or it's paused again; a stopped lookup leaves files without sizes and no `looked_up` (looked up once its files are shown); pictures and clips are fetched and cut as the file picker asks for them, and ahead of time again when the job is paused again or dl-ui restarts; a title comes when the job runs.
- **Updates:** at most two per second per job over SSE, on a timer, so that what a tool reported before going quiet (gallery-dl prints nothing while it downloads a file) shows up too; progress is written to SQLite every five seconds, and the final state always.
- **Cancel:** SIGTERM to the process group, then SIGKILL after 10 s. Partial files are kept so that a retry can resume. Listings and lookups run in a process group of their own too, and are stopped whole.
- **Automatic retries:** a failed job goes back in the queue after 1, 5 and 30 minutes (`retry_at`), then fails for good.
  - Permanent errors fail at once: HTTP 400, 401, 404, 405, 410 and 451, plus each tool's own (`permanent_errors`), such as removed or private videos and unsupported URLs. HTTP 403 is retried, because sites also use it for rate limits and expired links.
  - The dispatcher sleeps until the next retry is due; a manual retry resets the count, and **Retry now** skips the wait, first in line.
  - An interrupted run (a restart, a crash, Pause All) isn't a try.
  - Database errors (e.g. a full disk) are temporary. A finished job's state is saved with retries until it succeeds, so it can't stay `running`; API requests answer 503 with the reason meanwhile. A dispatcher that hits an unexpected error waits longer each time, up to a minute.
- **One job per link and tool:** adding a link that an unfinished job has with the same tool is refused, as is retrying or re-opening a finished one meanwhile. Two runs would write the same files at once (yt-dlp's would end up broken). Links are the same if yt-dlp takes them for the same thing: the ids that its extractors' patterns find in them (every one that matches, not only the extractor that takes the link) and what the path has after them (`youtu.be/ID` is `youtube.com/watch?v=ID&si=…`, but two videos of a playlist, a channel and its Shorts, or a post and one of its pictures aren't); else if their host (without `www.`, and a default port), path and query (without tracking parameters: `utm_…`, `si`, `fbclid`, …) are. So too within a batch, whose repeats are added once.
- **A job's route:** retried through another profile (or with another tool), its listing, lookups, title lookup, pictures and clips (those waiting their turn too) stop at once, rather than go on the old way. A profile that goes elsewhere (its URL edited) restarts the runs and lookups going through it, which resume the new way.
- **Titles:** a job added to the queue without a title (curl's come from the link) has it looked up with `find_title` while it waits, one job at a time. The lookup stops when the job starts, since the tool then reports the title; if it fails, the job has none until it runs. Until a job has a title, it shows *No title yet* (in the queue, the file picker and the running tasks): links are shown in logs only (the job's log, the server log).
- **Pause All:** nothing new starts, and running jobs stop and go back in line with their partial files (not counted as a failed try), to carry on once the queue resumes. Single jobs pause on their own (§10.1).
- **Storage guard:** the queue pauses itself, with the reason shown in the UI, when `/downloads` is missing (an unmounted volume), isn't writable or has less than `DLUI_MIN_FREE_GB` free, or `/config` has less than 50 MB. Downloads under way are held too (as by Pause All), as the free space is checked every 5 s, so that they don't fill the disk. It checks again every 30 s and resumes by itself once that's solved. This pause isn't saved, since the disk may be full; storage is checked again on start.
- **Free space:** the queue's state carries the free and total bytes of `/downloads`, checked every 5 s and published when they change.
- **Shutdown:** running jobs are stopped and returned to the queue, to resume on the next start. After a crash, jobs left `running` are queued again on start. The live updates' streams end as shutting down begins (`dlui.__main__.Server`), so that open pages don't hold it up until uvicorn's timeout.
- **One dl-ui per `/config`:** an exclusive `flock` on `/config/dlui.lock`. A second instance (say, a container left running) refuses to start, instead of taking over the first one's jobs. On file systems without locks, dl-ui starts without one.

### 10.1 Paused jobs and choosing files

- **Pausing:** a queued job is held; a running one is stopped like a cancel, but becomes `paused` and keeps its partial files; a finished one re-opens, to download more of its files. **Add paused** creates jobs paused. Resuming queues the job again, with a fresh retry count.
- **Finished jobs:** their files can be listed and seen without changing them. Choosing files a finished job doesn't have re-opens it, paused; the file picker resumes it at once (**Download 3 more**).
- **Listing:** a paused job's files are listed in the background, and any other job's on request (`POST /jobs/{id}/list`; a curl download's, its one file, once saved: §5.4), without holding it: at most four listings at a time, with the job's proxy and cookies; those the file picker waits for (`listing.in_line` too) and running jobs' first, then the others'. Each is one run of the tool (yt-dlp lists a channel's tabs at the same time). They are stored in `items`, all chosen, and the job takes its title from the listing (`listing_title`). A job whose files wait their turn says so (*in line to list files…*, `listing.in_line` in the API). Listings cut short by a restart run again; a failed listing disables the job's files button, which says why (§12), and the job then downloads everything (a completed job's stays enabled: its files come from disk, below).
- **From disk:** a completed job's files are listed from what it downloaded instead, at once, with nothing run or fetched (nor its profile needed, which may be gone): its tool's record of them (gallery-dl's `done.txt`, yt-dlp's `files.tsv`) and the disk (`downloaded_items`). Those still there, downloaded and as big as they are, keyed and named as a listing has them (gallery-dl's from the folder all share; yt-dlp's from their files' names, `<title> [<id>].<ext>`), in the order they came, and those its site no longer had (gallery-dl's, by their keys, without extensions; yt-dlp's are known by their ids alone, which a listing may lack). Listed as of when it ended (`listed_at`), sizes looked up (`looked_up`): nothing more to find. A tool that can't tell (curl, the dummy), or a record with none of its files there, lists from its site as before; so do failed and cancelled jobs, which lack some of their files. ⟳ lists from the site, as for any job: yt-dlp's listing may know a downloaded video by its link where it has no id, and takes it for the file listed from disk (`aliases`), not a new one.
- **Files as they're found:** a tool that tells of each file as it comes to it (gallery-dl; yt-dlp's one JSON document comes at the end) has them stored as they come: the first at once, then every 2 s (`LISTING_SHOW_INTERVAL`), counted (`listing.found`, while `state` is `listing`), so that the file picker shows them and they can be chosen before the listing ends; those without sizes have them looked up meanwhile (below). Each is chosen if all of the files before it are: files found after a choice that leaves some out come unchosen, as new files of a job listed again do. A choice saved meanwhile says how many files it was made from (`seen`): those found after them, which the file picker hadn't yet, are chosen likewise. A run meanwhile downloads everything while all the files found so far are chosen, else those chosen (the rest come unchosen). The end stores what they all are by then (their names from the folder all share, pictures, those downloaded), keeping what's chosen. A listing cut short keeps the files it found, and their choice, for the next.
- **Looking up:** then the plugin's `details_command` finds what the listing lacked (sizes), right after its files are listed (as other jobs' are), also while the job downloads (one that starts with sizes still to find looks them up as it runs): a part of the files at a time (`details_chunk`: yt-dlp ten videos, gallery-dl a hundred files, a HEAD request at a time, two a second), two parts of a job at once, each part waiting its turn, so that other jobs' parts go between a big job's; four parts at a time in all, in the order of listings. Findings are saved and published every two seconds. Files that couldn't be asked about just now (the plugin's reader says so: their server didn't answer, or was busy) go back in line, after the rest, to be asked about again in a run of their own 30 s later at the earliest, three times in all, then left without sizes; a run whose server doesn't answer ten files in a row stops, and the rest of its files go back in line too (`LOOKUP_STREAK`, `LOOKUP_TRIES`). While a server doesn't answer most of a part, the job's whole lookup pauses, without holding a turn: 30 s, then twice as long each time, up to 5 min (`LOOKUP_PAUSE`); a part it answers ends that. The server log says so each time (*no answer about 87 of 100 files: asking again in 30 s*), and warns of files left without sizes. A run that ends with the job finished stops it: the files still without a size are looked up once its files are shown. `listing.looked_up` marks a finished lookup, and `looking_up` (in the API only) one under way. While a listing goes on (files as they're found), the files it finds have their sizes looked up meanwhile, in parts of those found within 5 s of each other (`LOOKUP_GATHER`), or `details_chunk` of them, so that a site that has a page fetched for each file doesn't get a lookup run, and a connection, for each; the rest once it's done. A lookup's counts go into the listing in one statement (SQLite's `json_patch`), so that one saved as the listing is done doesn't put it back as under way.
- **Listing again:** the files of a listed job that looks for new files are listed again (but a cancelled job's) as often as chosen for it (`refresh_hours`: never at first, for every job; the file picker's clock offers every 6 or 12 hours, every day and every week; `PATCH /jobs/{id}`), as often whether it finds anything new or not, the longest ago first, two jobs at a time, last of all: after every other listing and lookup, holding nothing up (pictures and clips ahead of time don't wait for it); or at once, first in line, with `POST /jobs/{id}/refresh` (in the file picker, the two arrows first in its header), which doesn't wait for the job's sizes being looked up or its pictures and clips fetched ahead of time: they stop, and go on after it. The listing stays as it is meanwhile (`listing.refreshing` in the API, until the new files are shown), and if listing again fails. New files (by key) come at the end of the listing, marked new (`items.new`, `listing.new` counts them): chosen if a waiting or running job has all of its files chosen (a running one gets them after its run), and not chosen for a finished job, which stays finished. The others take the new listing's names (not a name that stands in for a title, over one found since: §5.2), links and pictures (sites' links expire). Then the new files' sizes are looked up, theirs alone: the others' were looked up already (or couldn't be found, and aren't tried again each time), so listing a big job again takes one run of its tool and the new files' lookups, not all of its sizes again. If its lookup hadn't finished, the rest go on after the new ones. Saving a choice marks the job's files seen. `listing.listed_at` says when it was listed.
- **Pictures:** the plugin's preview of each file (§5.3), fetched with curl, through the job's proxy and cookies and as the job's browser (at most four at a time, 25 MB each; each once, however often it's asked for at once), shrunk by Pillow to 720 px WebP (sharp in the file picker's big pictures) and kept with the downloads (§9), under a name that changes with that size, so that those kept smaller are fetched again. Those the file picker asks for are fetched at once, four at a time, never behind those fetched ahead of time. A picture is given up on only if it's too big, or if the server says it's a picture but Pillow can't read it (HEIC); anything else (the network, the server, the disk, an error page instead of the picture) is tried again next time. A downloaded file's picture is made from the file itself instead, where `paths` finds it in the download folder (as a downloaded video's clips are cut from it): the picture, shrunk, or a frame a tenth of the way into a video (else from its start), with nothing fetched; one fetched before stays as it is, and a file that's neither has its site's. A file whose picture was given up on is listed without one (`thumb` null), and one whose picture is there already says so (`pictured`). Only re-encoded pictures reach the browser.
- **Previews:** a video's clips, five of two seconds from across it (at 10, 30, 50, 70 and 90%; one from its start if it's under 12 s or its length unknown: neither its site nor the video says), cut by FFmpeg as each is first asked for: at most 480 lines, in H.264, without sound, kept with the downloads (§9) under a name that changes with that size and those places, as pictures' does with theirs. The plugin's `preview_source` says where the video is (§5.2, §5.3), kept for an hour for its other clips. FFmpeg goes through `http://` proxies only, so it reads the video from a relay on 127.0.0.1 (`previews.Relay`), which fetches each part FFmpeg asks for with curl, through the job's proxy and cookies and with the headers the video needs. First, once for each video found, the relay asks the video's server how big it is: it asks for a byte of the video and reads the answer's headers alone, so that a server that sends all of it instead (FFmpeg couldn't seek in it) isn't downloaded. When the video's server turns down that request or a part FFmpeg seeks to, the error says what it answered (*the video's server answered 429 Too Many Requests*, in the server log), not what FFmpeg made of the relay's answer (*Server returned 5XX*). FFmpeg may only speak HTTP and read plain video files (`-protocol_whitelist http,tcp`, `-format_whitelist mov,matroska,…`): nothing that points elsewhere, such as a playlist. Those the file picker asks for are cut at once, four at a time: the clips of the file it asked for last first (the one hovered, or swiped across last: a swipe goes across many), then others' in the order asked for, each once however often it's asked for (one asked for and then left is cut on, for later). Pictures and clips ahead of time wait meanwhile, as they do for listings; a clip from past a video's end (its site said it was longer) is none, but not one FFmpeg wrote nothing of as it couldn't read the video (an error, such as a part turned down). A file its tool finds no video in is given up on, and listed without clips (`preview` null), as is one whose server sends all of it when asked for a part (`previews.Unseekable`); other failures (a length that couldn't be read too) are tried again next time, and answered 503 rather than 404, which the file picker takes for one past the last clip. A downloaded video's clips are cut from the file itself (where `paths` finds it, in the download folder): nothing is fetched, and FFmpeg may then read that file only (`-protocol_whitelist file`). Stopped like listings when the job's route changes.
- **Ahead of time:** the last stage, once a job's files are listed and their sizes found: the files the file picker shows first in any of its orders (the first 24 as listed, or by name, size, date or length, either way round, with downloaded and unavailable files or without) get their pictures, then their videos' first clips, before the picker opens. In the background and gently: a job at a time, two pictures or one clip at once, none while any job's files or sizes are being found (or wait their turn), or a clip the file picker asked for is being cut. It stops when the job starts downloading (the size lookup goes on), and with the job's listing (its route changed, say, or it's removed), and runs again (for what's missing) when the job is paused again or dl-ui restarts.
- **Stages:** a job's files, then their sizes, as 1.2 found them (each job's sizes right after its files; four listings and four parts of lookups at a time); then pictures, then clips, ahead of time, once no job's files or sizes are being found. Running jobs' files and sizes go before paused jobs': a listing or lookup that waits its turn goes in as one ends, those the file picker waits for and a running job's first, also one that started running as it waited, then the others', then those listed again in the background; else the first to wait. Each is shown as it comes. 1.4 fetched pictures and clips first, which held up the sizes (a playlist's videos are each extracted for a clip), and queued hundreds of pictures ahead of those the picker asked for; builds after it held every job's sizes back until no job's files were being listed, which with many jobs held them back for long.
- **Choosing:** the choice can change at any time. Downloaded items stay chosen and can't change, while their files are on disk: as the file picker opens (`GET /jobs/{id}/items?check=true`), a job that isn't running has those its plugin's `paths` no longer finds (deleted, moved away; not those its tool's post-processing moved) marked not downloaded, nor chosen, to be chosen again (a folder that 64 or more of them are in is listed once, rather than each file looked for: a network share answers that much faster); not while the download folder is missing or empty (a share that isn't mounted, whose files would all seem gone). The file picker asks before closing with a choice not saved, and before saving none (the job would finish with nothing).
- **Running:** the chosen items that aren't downloaded yet go to the plugin as `ctx.selection` (all files when there is no listing). If there are none, the job completes at once. The plugin's `done_keys` mark items as downloaded while the tool runs, and after it, also when the run was paused or failed, with their sizes on disk (`sizes`), not the listed ones: those whose files `paths` finds, where it says where they are (a done record's word alone, an earlier run's or a download archive's, isn't enough); but a file this run saved, as the tool said, is wherever it is now: moved by its own post-processing (`--exec` in its config), it's marked `moved`, and never looked for on disk again. Plugins report the item they are on in `stats.downloading` (yt-dlp: from its progress lines; gallery-dl: printed at its `prepare` event).
- **How far:** a listed job's progress is of all of its chosen files, over all of its runs, rather than its tool's, which knows only its run: the downloaded files' sizes and the bytes of the one it is on (unless that one is downloaded too), of the size of all chosen files, with an ETA; by their number while a size is missing. So a job shows how far it is from the moment it starts, also when re-opened for more files, and even while gallery-dl says nothing. A finished job keeps how much its files take (`stats.saved`: the downloaded files', or else those on disk).
- **A new choice while running:** if the tool would still get items no longer chosen, it is stopped (keeping partial files) and run again with the new choice; items chosen meanwhile get a run of their own once it ends. Interrupted files resume.
- **Download now** (`POST /jobs/{id}/items/{index}/now`): the tool stops, runs for that item alone, then carries on with the rest in their original order. The file gets a run of its own because gallery-dl can't reorder a gallery.
- **Gone files:** files the site no longer has (§5.2, §5.3) are kept per job (`gone.tsv` in its directory, and `items.gone`), shown grayed out with why, and left out of later runs: resumes, automatic retries, more files chosen. A run whose only failures are gone files succeeds if the job has other files (`stats.files_gone` counts them), and fails for good if it has none. A retry by hand tries them again.

### 10.2 Speed limits

- **The tools keep them:** each download gets its tool's own option (`--limit-rate`, in bytes per second): its own **Max speed**, else the speed limit set in the navbar, which applies to each download, not to them together. Only files are limited, not the pages and API requests a tool makes before them.
- **Moving together:** moved from one speed to another, the speed limit moves every download's own limit in proportion (100K at 1M becomes 200K at 2M). Through no limit and back, they stay as they are.
- **A new limit:** a tool only takes one as it starts, so a running download whose limit changed starts over at once, if it can resume (yt-dlp and gallery-dl carry on their partial files, curl where its server sends parts of files: §5.4; not once one of its files had to start over, §4). One that can't keeps its speed until it next starts. `PUT /settings` answers how many start over (`restarting`), and the page says so. The slider saves keys' changes once they stop (700 ms), so that a few presses restart downloads once; on a touch screen a tap leaves it, and only a slide moves it.

---

## 11. HTTP API

Everything is under `/api`, JSON in and out. Interactive documentation is at `/docs` (signed in): Swagger UI, from dl-ui's own copy (§12). [API.md](API.md) documents it for scripts.

| Endpoint | Purpose |
|---|---|
| `GET /health` | health check (public) |
| `GET /auth/status`, `POST /auth/login`, `POST /auth/logout` | sign-in (public) |
| `GET/POST /auth/tokens`, `DELETE /auth/tokens/{id}` | API tokens (session only) |
| `GET/DELETE /auth/sessions`, `DELETE /auth/sessions/{id}` | where dl-ui is signed in; sign one out, or all but this one (session only) |
| `GET /cookies` | the cookies files there are now (the form looks again as the page is shown) |
| `GET /state` | everything the UI needs, in one response |
| `GET /tools` | tools, versions and option specs |
| `POST /resolve` | `{urls}` → the tool that automatic selection would use |
| `POST /jobs` | `{urls or url, tool, options, proxy, cookies, agent, paused, refresh_hours}`; `proxy` may be `round-robin` or `round-robin-proxied`, and `agent` `random` |
| `GET /jobs`, `GET /jobs/{id}`, `GET /jobs/{id}/log` | jobs (`resumable`: false if a paused download starts over; `listing.found`: how many files are found so far, while they're being listed) and logs (the last `tail` lines, read from the end, `X-Log-Cut` saying there are more; `whole`: all of it, to save) |
| `PATCH /jobs/{id}` | a job's own settings: `refresh_hours` (its files listed again so many hours apart, for new ones; 0: never; a single file's: 409) |
| `POST /jobs/{id}/cancel`, `POST /jobs/{id}/retry` | retry accepts `tool`, `proxy` and `options` |
| `POST /jobs/{id}/pause`, `POST /jobs/{id}/resume` | pause (a finished job: re-open) or resume one job |
| `POST /jobs/{id}/next` | a waiting job starts next (one waiting to be retried, now) |
| `POST /jobs/{id}/list` | list a job's files without holding it (a finished job stays finished); its file picker waits: first in line |
| `POST /jobs/{id}/refresh` | list a listed job's files again, first in line, adding new ones and looking up their sizes (a single file's: 409) |
| `GET /jobs/{id}/items`, `PUT /jobs/{id}/items` | a job's listed files (`?check=true`: downloaded ones deleted from disk since aren't done, first; `thumb` and `preview`: its picture's and its clips' ids, null once there's none, a downloaded file's picture made from the file unless one was fetched before; `pictured`: its picture is there already; a video's `clips`: which of its clips are cut already); `{selected: [indexes]}` chooses which to download (a finished job re-opens if that adds files); while they're being listed, of those found so far, `seen` saying how many the choice was made from: those after them are chosen if all of those are |
| `POST /jobs/{id}/items/{index}/now` | a running job downloads this file next |
| `GET /jobs/{id}/items/{index}/thumb` | a listed file's picture (WebP); `?v=` from the item's `thumb` makes it cacheable |
| `GET /jobs/{id}/items/{index}/preview/{n}` | a listed video's clip `n` (0 to 4, MP4), cut as first asked for; 404 for none (one past its last), 503 if it couldn't be cut just now; `?v=` from the item's `preview` |
| `GET` (or `HEAD`) `/jobs/{id}/items/{index}/file` | a downloaded file, to play or view: a picture, a video or music (by its extension), as it is, with its type, in parts as asked for (seeking); 415 for other files, 404 for one not downloaded, no longer on disk or outside the download folder (§13) |
| `DELETE /jobs/{id}`, `POST /jobs/clear` | remove one job, or all completed and cancelled ones |
| `POST /jobs/sort` | order the queue: downloading, waiting, paused, failed, cancelled, then completed jobs |
| `POST /queue/pause`, `POST /queue/resume` | Pause All (running jobs go back in line, to carry on) and Resume All |
| `GET/POST /proxies`, `PUT/DELETE /proxies/{id}` | proxy profiles (passwords masked), with their `max_active`; neither the default nor one in use can be deleted |
| `POST /proxies/test` | status, latency, exit IP and location through a saved or unsaved profile |
| `PUT /settings` | `default_proxy`, `speed_limit` (each download's, e.g. `"5M"`; `""`: none), `max_active`, `profile_max_active` (`{"direct": 1}`; `null`: none); answers `restarting`, the running downloads starting over for a new limit |
| `GET /logs` | dl-ui's own log (but its line for each request): the last `limit` lines (up to 5,000) at `level` (`DEBUG`, `INFO`, `WARNING`, `ERROR`) or above, after line `after`, with `text` in them (whatever its case), or naming a job whose title has it; how many lines of each level are kept (`counts`), the last line's number, and the level dl-ui logs from (`logged`) |
| `GET /tasks`, `POST /tasks/stop` | jobs' downloads (under way or in line; stopped, they pause) and background work, by profile, job and kind: each task (when it began; null while it waits its turn), and how many more wait; stop all that goes through a `profile`, or a `job`'s, all of a `kind` or one `task` (§10) |
| `GET /events` | Server-Sent Events: a `state` snapshot first, then `job`, `job_removed`, `order` (after sorting), `queue` and `proxies`; it ends as dl-ui shuts down |

---

## 12. Frontend

- **Assets:** static files with no build step, using Bootstrap 5.3.9 and Bootstrap Icons, and Swagger UI 5.36.0 for the API docs (`docs.html`), all vendored: pages load nothing from other sites (§13).
- **Layout:** two columns on desktop (form and queue), stacked on a phone.
- **Spinners** are Bootstrap's (`spinner-border`), as big as what they stand in for: an icon in a button, a clip's dot, a file's ring; nothing made to turn by hand (turned icons and rings wobbled).
- **Icons beside text** have their middle on the middle of its capitals and digits (.35em above the baseline in the system fonts of Apple, Windows and Android), and so do dropdown arrows. They are lowered by whole pixels, as browsers place text on whole pixels: otherwise they sat a pixel off wherever a line fell between pixels.
- **Navbar:** the speed limit of each download as a slider (100 KB/s to no limit, in steps of 1, 2, 3 and 5, applied when let go; keys, once they stop; on a touch screen, only as it's slid, not tapped, and scrolling over it scrolls) and downloads at once as a dropdown (1 to 10, then 12, 16, 20, 24 and 32), right before the settings button, on a phone too (with a shorter slider).
- **Out of reach:** a banner at the top of the page says when dl-ui can't be reached (the live updates cut off for 4 s: a blip, which the stream gets over 3 s later, shows none; or the page's first request failed), until they're back; a page shown again (a phone that slept) connects again at once. A request that can't reach it says so rather than *Failed to fetch*, and so does a reverse proxy's 502–504.
- **Add form:** no labels on lines of their own; the controls say what they are.
  - A URL box in a 12 px fixed-width font, as tall as the tool picker stacked in a column beside it, that scrolls rather than grows.
  - "on", the proxy picker (with the profile's colored icon: Direct, the profiles, then the round-robin choices, with lines between them), "with" and the browser picker (*Default user agent*, nine browsers, then *Random user agent*) on one line. On a phone, the pickers take a line each, "on" and "with" beside them, so that they line up.
  - A cookies picker (*No cookies*, or a file) when cookie files exist.
  - Once links are pasted, the options of the tools they go to, each with its link count, the first few of its links, and its label inside the box (*Quality* 1080p); **More** shows advanced ones (with how many are changed, folded). Links are found on each line: one or several, or amid words (trailing punctuation off, but a bracket the link opened), repeats added once; a link whose file's name has spaces, as a listing shows it (`https://host/My Video.mp4`), keeps them (as `%20`) when the rest of its line ends with a file's extension and the link, cut at the space, has none; lines without one are pointed out and stay in the box as the links are queued. The toast says what was left out (already in the queue, given twice). More than 500 links go in parts of 500, as the API takes them.
  - The proxy, cookies, browser and options are remembered per browser, as picked (a reconnect keeps them); the links' own options and a tool chosen for them start over after queueing (§5).
  - **Queue**, and **Add paused** next to it (yellow).
- **Queue:** one list. New jobs go on top, paused ones too (several links in the order given), and jobs stay where they are, whatever happens to them, until **Sort** orders them: downloading, waiting, paused, failed, cancelled, then completed jobs, each kind in the order it was in. The server keeps the order (`position`, smallest on top), so every device shows the same.
  - The header: the title with **Sort**, **Pause All** and **Clear done** (*Pause* and *Clear* on a phone, to fit), then the counts by status (each in its status icon's color: running blue, paused yellow, done green, failed red; queued and cancelled gray), and the free space in `/downloads` with, while jobs run, their overall speed, each after an icon (a drive, ↓) rather than words, to save room (*9.6 GB (4%) free · 16.0 MB/s*): on one line, the free space on the right, wherever they fit side by side (on a phone too, when the counts are short); on two lines where they don't, as on a phone while jobs run. Back on one line only once they've fit for 2 s with no download running (at once as the queue is resized), so that nothing below jumps as one download ends and the next starts. They never wrap.
  - Each card shows its status icon (beside the title; at its corner, a warning for a download that pausing starts over, as it can't resume: a curl download whose server can't send part of its file, or names it; any once a file of it had to start over, §4. A link that stops working after a while, as the server decides, can't be told.), the title (*No title yet* until one is known, never the link; not a link itself), which copies the job's link, as the file picker's does (its icon after it), and the tool badge; below them, the job's way out under the icon (**Cancel**, or **Remove** once it's finished: on the line of the other buttons, but apart from them, beside which a tap meant for the files button stopped downloads), the site as a neutral chip, the profile badge, the download's own speed limit if it has one, and the actions; then its stats, errors, and when a failed job will be retried (that a job waits or is paused, its icon says; that its files couldn't be listed, its files button, grayed out). A completed job whose files listed again has new ones says how many beside its title (*3 new*), until a choice is saved. The stats are the same parts, in the same order and words, whatever its state (those it has): what it's doing or waiting for (its step, *next in line*, *retrying at 4:19 PM*, *in line to list files…*, *listing files…*, *finding sizes…*); its files: a listed job's chosen ones over all of its runs (§10.1), downloaded of all (*184 / 615 files*; just *615 files* once all are downloaded, or none yet of a waiting job; *132+ files* while more are being found; *no files chosen*), else as its tool counts them as it goes (*13+ files*: there may be more), a playlist's videos before the one it's on (*2 / 10 files*: never that video's title, which only the running tasks window shows), or how many a completed one has; those skipped (*2 skipped*) and unavailable (*3 unavailable*: as its listing has them, or as its last run found them, whichever is more); how far an unfinished one is (*30%*); how big, downloaded of all (*300 MB / 1.2 GB*, or just *1.2 GB* as for files; *+* while there's more than is known: sizes not found yet, files still coming, *137 MB+*); its speed and ETA, running; its attempts, failed; when it ended, finished. Beside the chips, the stats' digits sit on the chips' middle. On a phone these stats take a line of their own under the actions, if there are any. Values never break across lines ("8.8 MB/s"), and digits are all as wide, so the line doesn't wobble. Jobs held by **Pause All** show how far they got. The file picker shows the site chip under its title, in its tag line, and the log after its title.
  - A card changes in place, only where it changed: its bar slides on between updates (as a scale, which lays nothing out again: by its width, every card of a long queue was laid out each frame), or its stripes keep moving, and buttons stay put under a finger (the keyboard's focus too, on the button for the same action; not on Remove where Cancel was, whose key pressed again would remove the job: on the other buttons' first). What can wait for the next frame does, so that a burst of events (hundreds of links added at once) costs one: the cards' order, the counts and the totals, whose fitting on one line reads the layout. A tap on a card's buttons (its way out, or the others) within 600 ms of one on them, which changed them in between (or on the same button), is taken for a double tap's second and ignored, so that it doesn't land on what took the first one's place (Remove, where Cancel was), nor ask for the same twice; a first tap always counts, however recently the buttons changed (a job moving in line, say), as does a key's. A removed job's card goes alone, and the others stay as they are (an open menu too).
  - Actions are always visible: pause, resume, choose files, retry (with another tool or proxy: on a failed or cancelled job, and on a completed one only if its site lacked some files, to try them again) and the log, always last; cancel or remove under the status icon. Buttons are full size on a phone. A waiting job says where it is in line (*next in line*, *#3 in line*; one whose profile is full, among those waiting for it: *next for Home SSH*, counting those of its profile before it in line), and ⏫ starts it next (one whose profile is full: next through it, as a toast says); **Retry now** puts one waiting to be retried first. On a phone a long title takes two lines, its copy icon after its last word; one cut short has it past its ellipsis (in the text, it was cut off too: whether a title is cut short shows once it's laid out, as a `ResizeObserver` says). Hovered, the whole title.
  - Removing jobs, with a card's **Remove** or **Clear done**, asks first only if some of them look for new files (which they won't anymore): their files stay either way.
- **Choosing files:** a dialog with the job's files as a list (checkboxes, durations, sizes and dates), or a grid of pictures (tap to choose), one to six per row, as chosen in a menu (▾) close beside the grid's icon, in the same box (two on a phone and four elsewhere, at first). A tile 15rem wide or more (few per row) has bigger words, and its date and its mark's word (*downloaded*) as the list has them; names take up to two lines, in tiles and in the list. Sorted as listed or by name, size, date or length, either way round, with a button for each key some file has (pressed again, the chosen one turns the order round; a filled triangle shows which way, up for increasing; on a phone they fill a row of their own); Size's is there, disabled, while sizes are being looked up, so that nothing moves as it comes. View and order are remembered per browser. A name filter, and icon buttons to select all or none of the files shown (a ticked box and an empty one). Sizes fill in while they are looked up, and for a running job, downloaded files and the one it is on as it goes; ⚡ or a double-click downloads a file now. **Save** (*Save 37 files · 4.2 GB*: how many are chosen and how big they are, downloaded ones included; *4.2 GB+* while some sizes aren't known) applies the choice (a finished job's new files: **Download 3 more**, which resumes it at once); none chosen, it asks first. ✕ leaves it as it was, asking first if the choice changed (Esc, a tap beside it and back too: back's history entry comes back if it stays open), and a paused job resumes from its card. The title copies the job's link; it takes what's left of the header's first line, between the clock and ✕, cut short there with its icon after it (sized by its whole text, a long one took a line of its own, and ✕ another). The clock after the two arrows first in the header (*Refresh now*) opens a menu: in small type, on one line, when the files were last listed and *Refresh:* (*Synced: 4:19 PM · Refresh:*; *Syncing…* while they're listed again), then how often they're listed again by themselves (§10.1: never, at first, every 6 or 12 hours, every day or every week); it's blue while they are. Under them, a tag line in small type: with which tool, from which site and on which profile, in the queue's chips with gray words between them. Files are fetched again at most every 4 s while the job changes (sizes found, files downloaded), at once as its listing changes state, and the API compresses them. First in the header, before the clock, two arrows chasing round (not retry's one arrow), made as ✕ is (its size, weight, color and states; but its focus ring, as the clock's, for keys alone, not where it's tapped), list the files again, Bootstrap's small spinner standing in for them until the new ones are shown. The new files come at the end, marked *new*, chosen as the job has them, while what's chosen in the dialog stays. The action is on every job: a job without a listing is listed, and a finished one shows what it has, re-opening only if more files are chosen. One whose files couldn't be listed has it disabled, saying why: hovered, or tapped on a phone (a toast); not a completed one, whose files come from disk. Files out of view aren't laid out or painted (`content-visibility`), standing in at the height of one in view, so that thousands of them open, sort and change view at once. Grid pictures and clips are shown whole, scaled to fit the tile and centered, on gray bars beside or above them, never cut off. Unavailable files are grayed out, with why, and can't be chosen. Beside Save, a button says what's shown (*All 120 files*; *25 of 120 shown*, its eye shut, while a kind of file is hidden, or the name filter hides some) and opens a menu, up over the files, of an eye for each kind, in pairs, with how many files are of its kind at its right: **Completed** and **Unavailable**, **Selected** and **Unselected**, **No Thumbnail** and **No Preview**. They show or hide downloaded, unavailable, chosen and unchosen files, files with no picture yet (none known, given up on, or not fetched yet: fewer as pictures come) and files with no clips (not a video, or one found to have none: by the server, or as it's hovered), open or shut to say which, and the menu stays open as they're toggled; a file chosen or unchosen, or found to have no clips, while its kind is hidden goes at once, and one whose picture comes while No Thumbnail is hidden shows at once. They are remembered per browser, for every job. The file a running job is on has a ring of how far it is (Bootstrap's spinner while that isn't known) where ⚡ would be, and as big, so that its name stays in line with the others'.
  - **While its files are being listed,** they come in as they're found (§10.1), at the end, and Bootstrap's spinner under them says how many there are so far (*Listing files… 132 found*), as the card does (*listing files… · 132+ files*), with the refresh button's spinner in its place. They're drawn as listed meanwhile, the order's buttons disabled, and after (the order chosen applies when it's opened next, or chosen again), so that nothing drawn moves as more come; and the dialog is as tall as it gets from the start, as the windows in Settings are. They can be chosen and saved meanwhile: files found after a choice that leaves some out come unchosen, in the dialog and once saved.
  - **Pictures** load ahead of the scrolling, three at a time (browsers open six connections to a server, and the page needs some for the rest): from the first file in view on down, then those above it, while the dialog is open (the server may have them already); with No Thumbnail hidden, those of the files it hides too, from the first in view on down only (one shown above would move what's in view).
  - **Previews:** resting the mouse on a video's tile for a moment plays its clips one after another over its picture, without sound, until the mouse leaves: the first at once, and once it's in, the others, four at a time (as the server cuts them), ahead of their turns to play; the pictures the picker loads wait while they're on their way, and go on once they're in. Those there play in turn, over and over; one that couldn't be cut just now is asked for again meanwhile, one at a time, 3 s later, then twice as long each time it still can't be, up to a minute (the server cuts the clips of the file asked for last first, then others' in the order asked for), and plays in its turn once it's there. Clips are fetched by the page, to see which (then played from `blob:` URLs). On a touch screen, swiping sideways across a video's tile plays its clips, on after the finger lifts until the next touch; a swipe doesn't choose or unchoose the file, and swiping up and down scrolls as ever. Over the bottom of the picture, a dot stands for each clip cut so far, playing or not (the items' `clips`, and those the page fetches; the playing one's lit), and Bootstrap's spinner for one being cut. Each clip has a place of its own in the row (as many as the video may have clips: one if it's known to be under 12 s), in the one row whatever the order they come in (one placed after a later one's went to a second row, and the row, held to the picture's bottom, jumped up), so that no dot moves as others come and go; tapped (or clicked), a dot plays that clip alone, over and over, at once, until the next swipe (or the mouse comes back), without choosing or unchoosing the file. (The tile's label names its checkbox: the dots, buttons too, come before it.)
  - **Playing:** a downloaded file, tapped (or Enter or Space on it, as a downloaded file is focusable), plays over the picker as the browser does it: a video or music in its own player (autoplaying, the file's picture as a video's poster, a note where music has none), a picture as big as fits; the browser plays what it can (Chrome an `.mkv`). It's the page's own `<dialog>`, as questions are (`viewer.js`): over everything, black, with the file's name and where it is among them (*2 / 12*) in a bar, and ✕. It's pinned to the screen's edges (`inset: 0`, not `100dvh`, which some browsers lack), and what plays fits in the room under the bar, a video's controls on screen (sized by its width, a video held sideways ran below the screen, its controls too). The others downloaded, in the order they're shown (as filtered and sorted), come with ←/→ (not a video's seeking), a swipe sideways (one finger, not on a player's controls; pinching zooms) or the arrows at its sides (where there's a mouse). What each file is, the server says (`HEAD`): one that's none of these, one not on disk anymore, and one the browser can't play say so. ✕, Esc and back close it (back has an entry for it, as for a question): the picker is as it was, the file shown last focused. Nothing more: no player of dl-ui's own, nor downloading to the device.
  - **A single file's** (a curl download's, once saved, §5.4): its one file, to play. Its order, filter, choice (select all and none, its box), eyes, Save, refresh and clock are off, and it's shown whatever eyes are shut elsewhere.
- **Log:** each run (an attempt, a listing, a lookup) folds away under its heading: what, the tool, its profile and its speed limit; under that, when it started and ended (and how long it took), and its exit code (green if 0, red if it failed), or how long it has been running. Every run ends with its exit code and when (`=== exit code 0 · <time>`; why it failed, or *stopped by dl-ui*, after it), or, for a listing or lookup that dl-ui stopped, `=== ended · <time> · stopped by dl-ui`; logs before 1.5 lack the time, and a listing that went well, the line (*no end recorded*). A listing's or lookup's lines are written all at once as it ends, as others run alongside (two parts of a lookup, a download), and the log viewer gives each line to the latest run not ended yet, so that every run's lines stay its own. The log refreshes every 2 s while the job runs, or its files are listed or their sizes looked up, only where it changed: how long a run has been running goes on in place, and new lines wait while text in it is selected (to copy, say). All are folded but the latest, and those opened or folded by hand stay so as the log grows. It shows the last 2,000 lines, saying so when there are more, with a link to download the whole log (Copy copies those shown, and says so). First, folded, where its files went (under `/downloads`, the first 20 and how many more; a listed job's, its last run's, as it says: the file picker has them all); its footer has the job's id, which the server log names it by (with its title after it, there). Command lines show the tool, its proxy, its speed limit (`--limit-rate`), its user agent and the link in color. A download that dl-ui stopped (a pause, a new choice of files or speed limit) ends with SIGTERM's exit code -15, and a listing or lookup it stopped (a job that finishes while its sizes are looked up, its files listed again meanwhile) with *ended*: either says *Stopped by dl-ui*, not a failure's exit code in red.
- **Settings:** first, side by side, **Server log** and **Running tasks** (with how many tasks are under way or wait, in a badge on its corner, counted every 3 s while Settings is open), each a window of its own that opens over Settings, which comes back as it closes (Back too; a new token's box stays meanwhile); then proxy profiles, where dl-ui is signed in (each browser and when it was last seen, this one marked and first, then the others by when they were last seen, those beyond the first four folded under *Show 12 more*; each with a button to sign it out, and one for all others, right of the section's title and the line under it, centered on them), API tokens (copied with the same fallback as links, its example wrapped), tool versions (folded away), the theme (auto, light or dark) and signing out. Choices apply as they are made. No tips: they're in the README, folded.
  - Each profile: a star (filled for the default; tapping another's makes it the default), in a column of its own, and its badge, then the same tools in every row, so that they line up: downloads at once, test (a pulse, Bootstrap's spinner in its place while it runs), edit and delete. All on one line, centered on each other, on a phone too (its gaps a little narrower there), a badge too long for what's left cut short. Its URL (in a fixed-width font) and a test's result follow under the badge (kept as the list is redrawn).
  - Below them, a form to add or edit one, folded under **Add a profile** until it's opened (editing a profile opens it, under *Edit “Home SSH”*; folded, the edit is cancelled): its name and URL, then its color and icon, with **Cancel** (while editing), **Test** and **Save** at the end of their line.
- **Server log:** a window as wide as there's room for (the whole screen on a phone) with dl-ui's log as it comes, every 2 s while it's open: each line's time, level, source and message in columns (on a phone, the message under the rest), a traceback under its line; warnings and errors tinted, with a bar at their left. Its toolbar: the least level shown (Debug, Info, Warning, Error, as a button group: Warning and Error with how many are kept, levels under the one dl-ui logs from disabled), how many lines (100, 500, 1,000 or 5,000; both remembered per browser), and a filter (which finds a job's lines by its title too, shown after its id), whose matches are marked. Newest first: new lines come in at the top. Scrolled down, what's being read stays put: dl-ui moves the view by what came above it (the browser's own scroll anchoring is off, as not every browser has it), and the oldest lines go only once it's back at the top; a button at the right of the title bar, before ✕ (hidden, not gone, while there are none, and no taller than the bar's line, so that nothing moves), says how many new lines came (*5 new* on phones under 360 px wide, so that the bar stays one line), and goes there. **Copy** copies the lines shown, oldest first, as logs read. *Live* (Bootstrap's growing spinner) beside its title.
- **Running tasks:** a window with downloads and dl-ui's background work as a tree, every second while it's open: each profile (its badge, as a heading), its jobs (cards: the site chip, the title, its status, unless its download says it), their kinds of work (download, file list, file sizes, thumbnails, previews, title, each with its icon), then their tasks (Bootstrap's spinner and how long it has run, or an hourglass while it waits its turn), each with how many are running and waiting. Each level folds away under its chevron, and stays so (and keeps its focus) as the tree changes, its nodes kept by key. Each has a stop button in a column at the right, quiet until hovered or focused (then red), a download's a pause button, as it pauses; what's stopped fades until it's gone, and can be stopped again after 4 s (one that goes on, or starts again). On a phone, what doesn't fit beside a name goes under it. Both windows are as tall as the screen allows, so that nothing moves as lines and tasks come and go.
- **Back:** an open dialog has a history entry of its own, so the back button (Android's, or its gesture; iOS's swipe; a browser's) closes it, as its ✕ does, rather than leave dl-ui. Closed otherwise (✕, Save, Esc), it takes its entry away, so back then leaves as ever. Pressed while a dialog opens, it closes once open. A window opened over Settings has one more, so back closes it, then Settings, as it comes back. A question has one too, when it's tapped open: back answers it, no, and closes nothing else. Each entry is made as its dialog is tapped open, never as Settings comes back: Chrome's back button skips past a page that adds one after a back with no tap since, and would leave dl-ui.
- **Home screen:** a web app manifest (`manifest.json`, relative to the base path) with 192 and 512 px icons, so that a phone adds dl-ui as an app of its own.
- **Toasts** go above an open dialog's footer where they'd cover it (on a phone, always), not over its buttons.
- **Questions** (removing jobs that look for new files, a choice not saved, saving none, deleting a profile, revoking a token, signing out) are a dialog of dl-ui's own (`ask.js`: a `<dialog>` opened modally), not the browser's `confirm()`, which names the site and looks out of place on a phone: over everything, other dialogs too, its button red where the answer can't be undone (Cancel then has the focus); Esc, Cancel, a tap beside it and back answer no.
- **Phones:** iOS zooms into a field with text under 16 px when it's tapped. There, fields use 16 px text, all but the links box (12 px), and the page sets `maximum-scale=1` so that it doesn't zoom (pinching still does).
- **Sign-in screen:** shown whenever the API answers 401; the event stream reconnects after signing in. Its error's line is kept when empty, so the card doesn't move as it says why.

---

## 13. Security

1. **Authentication on by default** (§7), with throttled sign-in and hashed sessions and tokens.
2. **CSRF:** cookies are `SameSite=Lax`, and state-changing requests from a browser must carry an `Origin` that matches the `Host` (or `X-Forwarded-Host`, either with `X-Forwarded-Port`'s port). There is no CORS.
3. **With `DLUI_AUTH=none`**, the `Host` header must also be an IP address, `localhost`, a single-label name, a `.lan`/`.local`/`.home.arpa`/`.internal` name, or listed in `DLUI_ALLOWED_HOSTS` (a DNS-rebinding guard).
4. **No raw command-line flags from the web.** Options are typed and mapped to flags by dl-ui. Options such as yt-dlp's `--exec` are unreachable; advanced settings belong in `/config` files.
5. **Path safety:** file names and other free-text options cannot escape `/downloads`.
6. **curl is limited to HTTP(S)**, including redirects, and so are the pictures of listed files, whatever a site says they are.
7. **Least privilege:** the app runs as `DOCKER_UID:DOCKER_GID`, and `/config` is mode 0700 because cookies and proxy credentials are secrets.
8. **Referrer policy `same-origin`:** links to other sites (a job's page) don't tell them where dl-ui is. Not `no-referrer`, with which browsers send `Origin: null` on dl-ui's own requests.
9. **Content-Security-Policy** `default-src 'self'` (pictures also from `data:` and `blob:`, clips from `blob:`, and styles inline): pages load only what dl-ui serves, so no other site is asked for anything, whatever a script might try. Pages have no inline scripts, so the policy needs no exceptions for them.
10. **Previews can't go around a profile.** The FFmpeg that cuts them reaches only dl-ui's relay on 127.0.0.1, over HTTP, or reads a downloaded file in the download folder (its clips, or a frame for its picture), and reads only plain video files; the relay fetches with curl through the job's profile, and serves only the video it was given, under a random token, while it's cut.
11. **Downloaded files, played, stay files.** Served only if they're pictures, videos or music (by extension), from the download folder only (where its tool says the file is, resolved: not through a link out of it), with `X-Content-Type-Options: nosniff` and, opened by themselves, `Content-Security-Policy: sandbox`: a page, an SVG or a script among them never runs as dl-ui.
12. **Nothing calls home.** dl-ui and the tools send no telemetry or analytics, and update only when the image is rebuilt. Deno, which yt-dlp runs for YouTube, would look for a newer Deno: `DENO_NO_UPDATE_CHECK=1`, in the image and in every tool's environment. Swagger UI's validator would send swagger.io the address of the spec: `validatorUrl: null`. The proxy test asks GeoJS where a profile exits (§6), only when a test is run.

---

## 14. Docker

- **Base:** `padhihomelab/alpine-base` (Alpine 3.24 with tini, su-exec and a modular entrypoint).
  - The entrypoint creates the `DOCKER_UID`/`DOCKER_GID` user and runs `docker/entrypoint-scripts/` as root.
  - These scripts take ownership of `/config`, and of the top level of `/downloads` only if needed.
  - dl-ui then starts unprivileged through `su-exec`.
- **Volumes:** `/config` and `/downloads` are the image's volumes, folders of the user's to mount. Without a mount, Docker (or Podman) makes an anonymous volume there: out of the host's sight, gone with `docker volume prune` once the container is, and never given to a container made anew by `docker run`. dl-ui tells them by their source in `/proc/self/mountinfo` (`…/volumes/<64 hex digits>/_data`; a named volume's is its name), warns in the server log and shows a banner over the queue (`anonymous_volumes` in its state), dismissed per browser. Neither dl-ui nor the scripts make `/downloads` where no volume was made: a folder in the container would be lost with it; the scripts warn and the queue waits (§10).
- **Stopping:** the README's compose file gives dl-ui 30 s (`stop_grace_period`) to stop its downloads, which resume on the next start (Docker's 10 s may cut them off); open pages hold nothing up (§10).
- **Packages:** `python3`, `deno`, `ffmpeg`, `curl` and `tzdata` from Alpine.
- **Python environment:** dl-ui and its dependencies are installed with uv into `/opt/dl-ui` from musl wheels, so the image needs no compiler.
- **Downloader versions:** build arguments resolved from PyPI by CI, recorded as image labels.
- **Health check:** `wget` on `/api/health`.
- **CI:**
  - **CI** (every push and pull request): ruff and pytest, including the integration tests.
  - **Docker** (pull requests, pushes to `main`, `v*` tags, and a daily schedule):
    - Resolves the newest yt-dlp and gallery-dl.
    - Smoke-tests an amd64 build: sign-in, a subpath, a real download and file ownership.
    - Scans it for known vulnerabilities (Anchore), reported in the repository's Security tab.
    - Pushes amd64 and arm64 images to `ghcr.io/saswatpadhi/dl-ui` and, once the `DOCKER_HUB_USERNAME` and `DOCKER_HUB_PASSWORD` secrets are set, to `padhi/dl-ui` on Docker Hub, whose description follows the README.
    - Tags, as for the other padhi-homelab images: `testing` for `main` (and `sha-<commit>` on GHCR); `X.Y` and `latest` for a tag `vX.Y`, which also publishes a GitHub release with the tag's message as its notes. Pre-releases (`v1.1-rc1`) get their own tag only.
    - The daily run rebuilds the latest release, only when a downloader version changed; a manual run rebuilds it regardless.
  - **Dependabot:** base images and GitHub Actions daily; Python packages weekly, in one pull request.
- **Versions:** `pyproject.toml` holds the version, which `dlui.__version__` reads. A release is an annotated tag `vX.Y` on `main`.

---

## 15. Repository layout

```
dl-ui/
├── src/dlui/
│   ├── __main__.py      `dlui` entry point: uvicorn, ending live updates as it stops; a quieter access log
│   ├── app.py           app factory, request guard
│   ├── api.py           REST API and SSE
│   ├── auth.py          sessions, API tokens
│   ├── config.py        settings (environment)
│   ├── errors.py        errors reported to clients
│   ├── db.py            SQLite and migrations
│   ├── store.py         data access
│   ├── queue.py         queue and dispatcher
│   ├── runner.py        subprocesses
│   ├── events.py        SSE publish/subscribe
│   ├── serverlog.py     its own log, for Settings
│   ├── options.py       option specs
│   ├── proxies.py       proxy profiles
│   ├── ffmpeg.py        FFmpeg that keeps to them
│   ├── rates.py         speeds, as "5M"
│   ├── agents.py        browsers to present as
│   ├── thumbs.py        pictures of listed files
│   ├── previews.py      their videos' clips, relay
│   ├── downloaders/     base, registry, matchers,
│   │                    ytdlp, gallerydl, curl
│   ├── ytdlp_plugins/   fixes to yt-dlp's extractors
│   └── web/             index.html, docs.html, js/,
│                        css/, vendor/
├── tests/               unit, API, integration,
│                        resilience, leaks
├── scripts/             screenshots.py
├── docker/              dl-ui.sh, entrypoint-scripts/
├── docs/                PLAN.md, GOALS.md, API.md,
│                        screenshots/
├── Dockerfile
└── pyproject.toml, uv.lock
```

---

## 16. Testing

- **Unit:** option validation, proxy URL handling, geo-IP replies, each tool's command line (including proxy and Direct), output parsers fed with real captured lines, how far each tool is with its file (a video's formats together, a resumed curl download's whole file, gallery-dl's speed) and a listed job with all of its files, the sizes of downloaded files, pictures and clips that never make the download folder, a downloaded file's picture made from it (a picture's, a video's frame, from its start if it's shorter than its site said; none of anything else), gallery-dl's files as it comes to them (named and pictured as far as those so far tell), which of a gallery's files to ask about again (no answer, or a busy server's; with the real curl), each gallery file's own size (not ExHentai's gallery total), permanent-error classification, automatic tool selection. Also: curl's names never leaving the folder (`..%2F`, `\`, `..`) and never another job's file, an error page never taken for the file, curl's one file listed once saved (found where it was), a file started over (yt-dlp's word for it, gallery-dl's file shrinking) marking its job as one that can't resume, subtitles with automatic ones, speed limits in either case, gallery-dl's dates as UTC, sites named by their domains (yt-dlp's extractors' names only where they're the hosts'), a yt-dlp playlist's job never named after its videos, a profile's next pages followed by dl-ui's yt-dlp plugin (relative links too, never a page twice), videos listed by their links alone named by their links' ends, then their titles (with their sizes, or from their files) and keeping them when listed again, anonymous volumes told from named ones and folders of the user's, downloaded files found by listing their folder where many are in one, else alone (as `os.path.isfile` would find them).
- **API:** jobs, automatic retries, queue control, downloaded files played as they are (their types, in parts, sandboxed; others, ones not downloaded or no longer on disk, and one its tool says is outside the download folder turned down), a re-opened job going on from what it has, files shown and chosen as they're found (those found after a choice that leaves some out unchosen; a job resumed meanwhile getting those chosen; their sizes looked up meanwhile, in parts), a job's stages in order (sizes before pictures), pictures asked for that come first, pictures that stop with their job and clips that can't be cut (no FFmpeg), files found to have no picture or no clips listed without them, sizes a busy server didn't give, asked for again, and a server that never answers (its run stopped, its lookup paused, its files left after three tries, in the server log), the server log (levels, lines after one, a filter; never a request's line), running tasks (by profile, job and kind; stopped one by one, by kind, by job and by profile, and done again when needed; pictures stopped one at a time or all; downloads under way and in line, paused alone or with their profile, those in line first, with nothing set off through it), downloads at once (overall and per profile, changed while jobs run), files that are gone, a speed limit set mid-download, proxy profiles, request guards, pages that load only dl-ui's own files, sign-in, sessions, API tokens, throttling, and both reverse-proxy styles (also against a real uvicorn server). Also: sign-ins listed and signed out (not by tokens), a changed password signing everyone out, a proxy that drops the port told why, compressed answers, cookie files added since, side commands on one line in a job's log, a long log's last lines read from its end (saying there are more) and the whole of it to save, the server log's filter finding jobs by title, sites and videos named by an older dl-ui named again.
- **Previews:** with real FFmpeg and a real (generated) video: a gallery's video and a feed's episodes cut into clips through a SOCKS5 proxy, the first ones before they're asked for, its size asked for once; none past a video's end; a video's server that turns the relay down (as it's asked how big the video is, or as FFmpeg seeks), named in the error, and one that sends all of a video, not downloaded; and through each job's own profile in the leak test.
- **Integration:** a gallery's and a feed's files played from disk, nothing fetched, and a curl download's one file listed once saved, with its picture, played, and listed anew once retried. The real tools against a local file server, through a local SOCKS5 proxy that alone can resolve the test host, with speed limits (kept by each tool; own limits moved with the navbar's; a running download taking a new one, if it can resume). Also covers proxy credentials, cancellation, resuming after a restart, a server that can't resume (the download starts over; with yt-dlp and gallery-dl too, their jobs saying so from then on), a file the server names starting over under its name, choosing files (a feed's episodes with yt-dlp, and same-named pictures of a gallery with gallery-dl, with their sizes and pictures), files that are gone (a removed picture, a missing episode), downloaded files' pictures made from the files with nothing fetched (a gallery's picture and video, a feed's episode), and how far gallery-dl is with a file, and the job with both of its files. curl's files of the same name kept apart (and a retry keeping its own), a file deleted from disk downloaded again, a video whose server can't send a part having no clips (asked once), and the real server stopping at once with a page's live updates open, its access log without reads. Two downloads at once that their server names alike, each with its own file (one starting over leaves the other's alone); files that yt-dlp's `--exec` moves away, downloaded once and never taken for deleted. A feed without titles: its episodes never named by their links, the job never after its last episode, and those named by their links before named by their files as the file picker opens.
- **Resilience:** tools that are missing, crash, ignore SIGTERM, print binary output or are stopped midway; failing and huge listings and lookups; database errors and full disks; storage pauses across restarts; duplicate links; a second instance. With the real tools: connections that break off, servers that fail, names too long for the file system, and a crash (SIGKILL) mid-download that resumes with a Range request after a restart. Also: the same link written another way, links on one line, low disk space holding downloads under way, a waiting job started next, jobs added one by one within a second starting in the order they came, an unmounted `/downloads` never made, folders on anonymous volumes warned about, a link with spaces sent as `%20`.
- **Leaks between profiles** (`test_leaks.py`): two proxies that both reach two hosts, one host per profile, so that a request going the wrong way would succeed and show. Every request of a job goes through its own profile (listing, sizes, pictures, previews, titles, downloads, speed-limited runs); retries, edited and deleted profiles (with pictures waiting their turn) and reserved ids don't change that; nor do the tools' config files, the environment, or the cookies a site sets; FFmpeg, which yt-dlp hands live streams, goes through `http://` profiles and stops at any other; passwords only reach their own proxy. A hook loaded into the Python tools shows they never resolve the hosts themselves, and only speak to the proxies.
- **Container:** the smoke test described in §14.

---

## 17. Risks

- **Sites change constantly.**
  - The daily image rebuild tracks yt-dlp and gallery-dl.
  - Tool versions are shown in Settings.
  - Unparseable output still reaches the job log.
- **YouTube bot checks.** Use a cookies file from `/config/cookies`, or a different proxy profile.
- **Size lookups cost requests.** yt-dlp extracts every listed video for its size, which takes a while for a large channel and adds to bot checks. It runs in the background, ten videos at a time, two parts of a job at once and four in all (a running job's first), and stops when the job finishes. gallery-dl's are HEAD requests to the files' server, four a second for a job at most: a 4,000-file gallery's take a quarter of an hour or so. Listing a job again costs a listing each time: only jobs that look for new files are listed again, as often as chosen for each.
- **Previews cost requests.** yt-dlp extracts a video to find its preview's source, and each clip fetches a few parts of the video. The first files' first clips are cut ahead of time only after their sizes are found, one at a time; the rest only when a video is hovered or swiped across (then all of its clips, four at a time; a swipe across many asks for their first ones). A downloaded video's cost none: they're cut from the file.
- **Title lookups cost a request.** Each job that waits in the queue costs its site one more request: a single video is extracted twice, once for its title. They run one at a time and stop when the job starts.
- **A new choice restarts the tool.** The file it was on resumes, but yt-dlp extracts it again and gallery-dl walks the gallery again (skipping what it has).
- **Proxy gaps.** Live streams and RTMP need FFmpeg, which only goes through `http://` proxies: through other profiles, they fail rather than leak (§6). gallery-dl's yt-dlp fallback for links it doesn't support (`extractor.ytdl.enabled`, off by default) takes yt-dlp options from its config's `ytdl-<site>` sections as they are: a proxy set there wins.
- **Speed limits set mid-download.** Running downloads start over to take a new one: yt-dlp extracts again and gallery-dl walks the gallery again (skipping what it has). One that can't resume keeps its speed until it next starts. FFmpeg (live streams) isn't limited.
- **Gone or not.** A site may send a placeholder for a while (say, during maintenance) without saying why; such files are taken for removed. **Retry** tries them again.
- **Disk space.** The storage guard pauses the queue (holding downloads under way too, checked every 5 s), and resumes it once there's room.
- **Same link, another way.** Links are compared by the ids yt-dlp's extractors find in them, else by host, path and query without tracking parameters: a site whose different pages differ only in a parameter dl-ui takes for tracking (`si`) would be taken for one, and links that differ only in what yt-dlp's patterns leave out of the id (the query, but the path's end) are one.
- **Re-checked files.** A downloaded file is found again by its plugin's `paths`; one renamed by hand is taken for deleted, and comes again if it's chosen.
- **Long names with gallery-dl.** gallery-dl can't shorten file names, so a file whose name is too long for the file system fails, with that cause. A shorter `filename` format for the site in `/config/gallery-dl/config.json` avoids it.
- **SQLite on network storage.** Keep `/config` on a local disk: SQLite and the instance lock need working file locks. `/downloads` may be a network share.
