# dl-ui — Implementation Plan

*v2 · 2026-11-30 · This is the design reference. The live checklist and brainstorm list is [GOALS.md](../GOALS.md).*

A small self-hosted web app that queues downloads through **yt-dlp**, **gallery-dl** or plain **curl**, optionally through a saved **proxy profile**. It runs unattended in Docker on a home server that's reached over WireGuard, so downloads can be queued from a phone, a browser or a script.

---

## 1. Goals and principles

**Goals**
- Paste URLs, pick a tool (or **Auto**) and a proxy profile, then watch a live queue.
- A durable queue that survives restarts; interrupted jobs resume.
- **Every tool can run through a proxy.** Proxy profiles (SOCKS5, SOCKS5h, HTTP, including services on the Docker host) are saved once and picked per job.
- One Docker image (amd64 + arm64) with everything bundled.
- Modular: a downloader is one Python file, and the UI picks it up automatically.

**UI principles**
- No pagination, and as little scrolling and tapping as possible.
- Essential options are visible up front with sensible defaults. Only exceptions take a tap: advanced options, logs, and managing proxy profiles.
- The form remembers your last choices, so a repeat download is one paste and one tap.

**Non-goals (v1)**
- Multiple user accounts.
- A media library or player (leave that to Jellyfin/Plex).
- Redis, Celery or separate worker containers.
- Passing arbitrary CLI flags from the web UI (§13).
- Exposure to the public internet. It's reached over WireGuard.

---

## 2. Decisions

| Area | Choice |
|---|---|
| Backend | Python + FastAPI (uvicorn). The image runs Python 3.14; the code supports ≥ 3.11 |
| Queue | SQLite (WAL) + in-process asyncio worker pool |
| Running tools | One subprocess per job, never in-process |
| Live updates | Server-Sent Events (FastAPI's built-in `EventSourceResponse`) |
| Frontend | Bootstrap 5.3 + vanilla JS modules, no build step |
| Proxies | Named profiles, chosen per job, mapped to each tool's own proxy flag |
| Access | WireGuard only. A built-in password is optional and off by default |
| Files | One shared `/downloads` tree; gallery-dl keeps its own layout |
| Packaging | uv + multi-stage Dockerfile; GHCR, multi-arch, auto-refresh |
| Workflow | Commit straight to `main`; GOALS.md tracks progress |

---

## 3. Why Python for the backend

- **The downloaders are Python.** The image needs a Python runtime whatever the backend is written in, so a Python backend means one runtime, one dependency manager and one set of updates.
- **Reuse their URL matchers.** Auto mode asks yt-dlp's and gallery-dl's own extractor registries whether they support a URL. This is fast and offline: about 1 ms per URL once warmed up.
- **asyncio fits the workload.** The server mostly waits on subprocesses and streams their output.
- **FastAPI** gives typed validation, API docs at `/docs` (handy for shortcuts) and built-in SSE.
- **Go** would give a smaller binary, but that advantage disappears in an image that already carries Python, ffmpeg and Deno. **Node** would add a second runtime for no gain.

---

## 4. Architecture

```
 Phone / browser / script
          │  WireGuard
          ▼
┌─ dl-ui container ─────────────┐
│ FastAPI (uvicorn, 1 process)  │
│  ├ Static UI (Bootstrap)      │
│  ├ REST API    /api/...       │
│  └ SSE stream  /api/events    │
│ SQLite: jobs, proxy profiles  │
│ Queue + worker pool (N slots) │
│  └ one subprocess per job:    │
│    yt-dlp | gallery-dl | curl │
│       └─► proxy profile ─►    │
└──────────────┬────────────────┘
     /config   │   /downloads
```

- **One process, one container.** The web server and the workers share one asyncio event loop. uvicorn runs with one worker process, because the queue lives in-process.
- **One subprocess per job**, in its own process group:
  - A hung or crashing tool can't take the server down.
  - Cancel kills the whole group, including ffmpeg children.
  - The tools upgrade without code changes, because their CLI is the contract.
- **Two volumes.** `/config` holds the database, logs, cookies and per-tool config. `/downloads` holds the files.

**Job lifecycle:** `queued → running → completed | failed | cancelled`
- **Retry** re-queues a job, optionally with another tool or proxy profile.
- **Restart recovery:** on startup, jobs still marked `running` go back to `queued`.
  - yt-dlp continues `.part` files.
  - gallery-dl skips files it already has.
  - curl resumes when the filename is known.

---

## 5. Downloader plugins

Each tool is a class in `src/dlui/downloaders/`. The queue, API and UI only talk to this interface:

```python
class Downloader:
    id = "ytdlp"
    name = "yt-dlp"
    options: list[OptionSpec]

    def score(self, url) -> int: ...
        # 0 = can't handle; Auto picks the max
    def build_command(self, job, ctx) -> list[str]: ...
        # argv, never a shell string;
        # ctx carries paths + the proxy profile
    def parse_line(self, line, stream, state): ...
        # tool output -> progress/title/files
    def finish(self, returncode, state) -> Outcome: ...
```

`OptionSpec` is declarative: `key`, `label`, `type` (`bool | select | text | int`), `default`, `choices`, `help`, `advanced`, `show_if`.
- The UI renders option controls from `GET /api/tools`. Essentials are inline; `advanced` ones sit behind one "More" tap.
- The server validates submitted options against the same spec.
- **A new tool (aria2c, spotdl…) is one file plus one registry line, with no frontend changes.**

### 5.1 Auto mode
Resolved at enqueue time, stored on the job, shown as a badge, and changeable on retry. The add form also shows each URL's detected tool live as you paste.
1. **Direct file URLs** go to **curl**: `.zip`, `.iso`, `.pdf`, `.jpg`, `.mp4` and so on.
2. **Video/audio platforms** go to **yt-dlp**: YouTube, Vimeo, Twitch, TikTok, SoundCloud, …
3. **Sites with a gallery-dl extractor** go to **gallery-dl**: X/Twitter, Instagram, Reddit, Pixiv, Bluesky, boorus, …
4. **Sites with a yt-dlp extractor** go to **yt-dlp**.
5. **Anything else** goes to **yt-dlp**, whose generic extractor finds embedded media.

Later, per-domain rules can override this (GOALS.md → Ideas).

### 5.2 yt-dlp
- **Install:** `yt-dlp[default,curl-cffi]`, plus Deno and ffmpeg in the image. The `default` extra includes `yt-dlp-ejs`, needed for YouTube with Deno.
- **Config:** `--ignore-config`, plus `--config-locations /config/yt-dlp/config` if that file exists. So only that file applies.
- **Progress:** `--newline --progress-template "download:[dlui] %(progress.{…})j %(info.{…})j"` prints one JSON line per update. This was verified locally.
- **Final paths:** `--print-to-file after_move:filepath <job dir>/files.txt`. Verified: it doesn't quiet the normal log output.
- **Layout:** `-P /downloads -o "<site>/%(uploader,channel|Unknown)s/%(title)s [%(id)s].%(ext)s"`.
  - `<site>` is yt-dlp's extractor name, lowercased: `youtube`, `vimeo`, `tiktok`, …
  - This lines up with gallery-dl's `twitter/…` and `instagram/…` folders.
- **Essential options:**
  - Quality: Best, 2160p, 1440p, **1080p**, 720p, 480p, or Audio.
  - Format: **mp4**, mkv or webm; for audio, **m4a**, mp3 or opus.
  - Full playlist: off.
  - Subtitles: off.
- **Advanced options:** embed metadata and thumbnail (on), SponsorBlock removal (off), download archive (off).

### 5.3 gallery-dl
- **Config:** `--config-ignore`, plus `-c /config/gallery-dl/config.json` if it exists.
- **Layout:** `-d /downloads`, then gallery-dl's own structure, e.g. `/downloads/twitter/<user>/…`.
- **Output (verified):** one path per downloaded file, and `# <path>` for skipped ones. Progress is therefore a file counter.
- **Exit codes are bit flags.** For example, 4 = HTTP error and 64 = unsupported URL. Errors arrive on stderr as `[category][level] message`.
- **Essential option:** Range (e.g. `1-50`).
- **Advanced options:** images only, download archive.

### 5.4 curl
- **Command:** `curl -q --fail --location --proto =http,https --proto-redir =http,https --retry 3 --create-dirs --output-dir /downloads/<host> …`
- **Filename:**
  - If given: `-o NAME -C -`, which resumes.
  - Otherwise: `-O -J`. curl refuses `-J` with `--continue-at`, so these restart from zero on retry.
- **Progress:** curl's meter on stderr: 12 columns, `\r`-separated, sizes like `585k`. Verified.
- **Result:** `--write-out '%{json}'` reports `filename_effective`, `http_code` and `size_download`.
- **Essential option:** Filename.
- **Advanced options:** max speed, Referer, User-Agent.

---

## 6. Proxy profiles

**What a profile is**
- A **name** plus a **URL**: `socks5h://`, `socks5://`, `http://` or `https://`, with optional `user:pass@`.
- A built-in **Direct** profile (no proxy) always exists. Any one profile can be the default.
- Each job picks a profile in the add form (**Via**). The job card shows it, and Retry can switch it.
- Profiles are managed in Settings: add, edit, delete and set default.
- **Test** fetches your exit IP through the profile and reports it with the latency.

**How each tool gets it** (all verified through a local SOCKS5 server)

| Tool | With a profile | Direct |
|---|---|---|
| yt-dlp | `--proxy URL` | `--proxy ""` |
| gallery-dl | `--proxy URL` (PySocks bundled) | `-o proxy=null` |
| curl | `--proxy URL` | `--noproxy '*'` |

- **The profile is the only source of truth.** The runner strips `HTTP(S)_PROXY`, `ALL_PROXY` and `NO_PROXY` from every child process's environment. An explicit job profile also overrides any proxy set in the tools' own config files.
- **gallery-dl passes its proxy on** when it hands videos to yt-dlp.
- **ffmpeg can't use SOCKS.** yt-dlp falls back to ffmpeg for some streams: live streams and section downloads. So with a SOCKS profile, dl-ui adds `--downloader dash,m3u8:native` to keep HLS/DASH on yt-dlp's own proxy-aware downloader. The remaining ffmpeg cases fail rather than bypass the proxy.

**socks5h vs socks5**
- `socks5h://`: the proxy resolves hostnames. There's no DNS leak, and it can reach names only the proxy knows. This is the suggested default in the editor.
- `socks5://`: hostnames are resolved locally first.

**Reaching a proxy on the Docker host**
- **Bridge networking (default):** compose maps `host.docker.internal` to the host with `extra_hosts: ["host.docker.internal:host-gateway"]`. The profile URL is then e.g. `socks5h://host.docker.internal:1080`.
  - The host service must listen on an address the container can reach, such as the Docker bridge IP or `0.0.0.0` with a firewall. **A service bound only to `127.0.0.1` is not reachable this way.**
  - Example: `ssh -D 172.17.0.1:1080 you@vps`.
- **Host networking:** set `network_mode: host`. Then `socks5h://127.0.0.1:1080` works as-is. The UI listens directly on the host's port 8080, and the `ports:` section isn't used.

**Credentials**
- Stored in SQLite under `/config`, which is mode 0700.
- The API never returns passwords, and logs redact them.
- They're passed as command-line arguments, so `ps` inside the container can see them. That's acceptable on a single-user box. A later step can move them into per-job 0600 config files; all three tools support config files.

---

## 7. Data model (SQLite)

**`jobs` table**
- `id`, `url`
- `requested_tool`, `tool`
- `options` (JSON)
- `proxy_id`: a profile id, or `direct`
- `cookies`
- `status`, `title`
- `progress` (0–100, or null when indeterminate)
- `stats` (JSON): bytes, total, speed, ETA, files, playlist item, stage
- `files` (JSON, relative to `/downloads`)
- `error`, `exit_code`, `attempts`, `priority`
- `created_at`, `started_at`, `finished_at`

**Other tables**
- **`proxies`:** `id`, `name` (unique), `url`, timestamps.
- **`settings`:** key/value, e.g. `default_proxy`.

**Storage notes**
- Logs are files (`/config/logs/<id>.log`), pruned after 14 days.
- Migrations use `PRAGMA user_version` plus ordered SQL. There's no ORM.

---

## 8. Queue and runner

- **Concurrency:** `DLUI_MAX_CONCURRENT` slots, default 2.
- **Claiming:** each worker atomically claims the next queued job (`UPDATE … RETURNING`). New jobs wake workers through an event, with no polling.
- **Runner:**
  - Runs `asyncio.create_subprocess_exec(..., start_new_session=True)`.
  - Uses a scrubbed environment: no proxy variables, plus `PYTHONUNBUFFERED=1` and UTF-8 I/O.
  - Reads stdout and stderr concurrently, splitting on `\n` and `\r`. Each line goes to the job log and to `parse_line`.
- **Throttling:** at most 2 SSE updates/s per job, and at most one SQLite write every few seconds. The final state is always written.
- **Cancel:** SIGTERM to the process group, a 10 s grace period, then SIGKILL. Partial files are kept for resuming.
- **Pause/resume** applies to the whole queue.
- **Disk guard:** below `DLUI_MIN_FREE_GB` free, the queue pauses itself and shows why.

---

## 9. HTTP API

Everything is under `/api`, JSON in and out. Interactive docs are at `/docs`.

| Endpoint | Purpose |
|---|---|
| `GET /tools` | tools, versions, option specs |
| `POST /resolve` | `{urls}` → detected tool per URL (live badges) |
| `POST /jobs` | `{urls, tool, options, proxy, cookies}` |
| `GET /jobs` · `GET /jobs/{id}` | list and detail |
| `GET /jobs/{id}/log?tail=500` | log text |
| `POST /jobs/{id}/cancel` · `/retry` | retry takes optional `tool` / `proxy` |
| `DELETE /jobs/{id}` · `POST /jobs/clear` | remove one / remove all finished |
| `POST /queue/pause` · `/queue/resume` | |
| `GET/POST /proxies`, `PUT/DELETE /proxies/{id}` | manage profiles (passwords masked) |
| `POST /proxies/test` | test a saved or unsaved profile |
| `PUT /settings` | e.g. `default_proxy` |
| `GET /cookies` | cookie files in `/config/cookies` |
| `GET /events` | SSE stream |
| `GET /health` | healthcheck |

`options` is keyed by tool id, e.g. `{"ytdlp": {"quality": "720"}}`, so one form can carry options for several detected tools.

**Example** (any script, or an iOS Shortcut "Get contents of URL"):
```sh
curl -H 'Content-Type: application/json' \
  -d '{"urls":["https://…"],"proxy":"home-ssh"}' \
  http://dl-ui.lan:8080/api/jobs
```

---

## 10. Frontend

- A single page of static files: **Bootstrap 5.3.9 + Bootstrap Icons, vendored** (no CDN).
- Plain ES modules, no build step.
- Stay on 5.3.x; Bootstrap 6 is still in alpha.

**Layout:** two columns on desktop (form left, queue right); stacked on a phone.

1. **Navbar:** app name, queue state with a pause/resume toggle, a settings gear (proxy profiles, tool versions) and a theme toggle.
2. **Add form:** everything essential is visible; nothing is hidden behind a tap unless it's an exception.
   - A URL box, one URL per line, with live "detected tool" chips.
   - A tool picker: Auto · yt-dlp · gallery-dl · curl.
   - **Via** (proxy profile), plus **Cookies** if any cookie files exist.
   - One compact row of essential options per detected tool, pre-filled with defaults or your last choices. **More** reveals the advanced options.
   - A **Queue** button.
3. **Queue:** one list, no pagination and no filter tabs.
   - Order: running, then queued, then finished (newest first).
   - Compact cards: title, tool/proxy/status badges, a thin progress bar, a stats line, and the error for failed jobs.
   - Icon buttons are always visible: cancel, retry (with a "retry with…" dropdown for tool/proxy), log, remove.
   - A header shows the counts and has **Clear finished**.
4. **Log modal** and **Settings modal**: the only screens that take a tap to reach.

---

## 11. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DLUI_PORT` | `8080` | |
| `DLUI_MAX_CONCURRENT` | `2` | parallel jobs |
| `DLUI_PASSWORD` | — | set it to require HTTP Basic auth |
| `DLUI_ALLOWED_HOSTS` | — | extra host names for the Host check (§13) |
| `DLUI_MIN_FREE_GB` | `2` | disk guard |
| `DLUI_LOG_RETENTION_DAYS` | `14` | |
| `DLUI_PROXY_TEST_URL` | `https://api.ipify.org` | used by profile Test |
| `PUID` / `PGID` / `UMASK` | `1000` / `1000` / `022` | file ownership |
| `TZ` | `UTC` | |

`/config` layout:
```
/config
├── dlui.db           jobs, proxies, settings
├── logs/<id>.log
├── jobs/<id>/        per-job scratch
├── cookies/*.txt     Netscape format
├── yt-dlp/config     optional
├── gallery-dl/config.json   optional
├── curl/curlrc       optional
├── archive/          download archives
└── cache/            XDG_CACHE_HOME
```
The per-tool config files are the escape hatch for anything the UI doesn't expose.

---

## 12. Docker

- **Base:** `python:3.14-slim`, plus `ffmpeg`, `curl`, `ca-certificates` and `tini` from Debian.
- **Deno** comes from `denoland/deno:bin-2.9.x`, and **uv** from `ghcr.io/astral-sh/uv`.
- **Downloader versions** are build args resolved from PyPI by CI. That keeps builds reproducible and stops Docker's layer cache from serving a stale yt-dlp. The versions are also recorded as image labels.
- **Entrypoint:** when started as root, it maps the app user to `PUID`/`PGID`, fixes `/config` ownership (never touching `/downloads` recursively), applies `UMASK` and drops privileges with `setpriv`. tini reaps orphaned processes.

**compose.yaml**
```yaml
services:
  dl-ui:
    image: ghcr.io/saswatpadhi/dl-ui:latest
    restart: unless-stopped
    ports: ["8080:8080"]
    extra_hosts:
      - "host.docker.internal:host-gateway"
    environment:
      PUID: "1000"
      PGID: "1000"
      TZ: America/Los_Angeles
    volumes:
      - ./config:/config
      - /srv/downloads:/downloads
```
- Keep `/config` on local disk, because SQLite and network shares don't mix.
- To reach host-only proxies on `127.0.0.1`, use `network_mode: host` instead (§6).

**CI/CD (GitHub Actions)**
- **CI** (every push): ruff, then pytest, including integration tests that run the real tools against local servers.
- **Docker** (pushes to `main`, `v*` tags, daily schedule): resolve the latest yt-dlp and gallery-dl, smoke-test an amd64 build, then push the multi-arch image to `ghcr.io/saswatpadhi/dl-ui`.
  - The scheduled run only rebuilds when a downloader version changed.
  - On the server, use any auto-updater, or a nightly `docker compose pull && docker compose up -d`.

---

## 13. Security (WireGuard-only deployment)

1. **No public exposure.** Access is via WireGuard. `DLUI_PASSWORD` adds HTTP Basic auth if you ever want it.
2. **Browser-based attacks still matter on a LAN.** A malicious web page could otherwise make your browser hit dl-ui. So:
   - Changes require a JSON body and a matching `Origin`. There's no CORS.
   - The `Host` header must be an IP address, `localhost`, a single-label name, a `.lan`/`.local`/`.home.arpa`/`.internal` name, or listed in `DLUI_ALLOWED_HOSTS`. This blocks DNS rebinding.
3. **No raw CLI flags from the web.** Options are typed and mapped to flags by our code; yt-dlp's `--exec` and similar are unreachable. Advanced flags belong in `/config` files.
4. **Path safety:** filename and folder inputs can't escape `/downloads`.
5. **curl is limited to http/https,** including redirects.
6. **Least privilege:** non-root (PUID/PGID). `/config` is 0700, because cookies and proxy passwords are secrets.

---

## 14. Repository layout

```
dl-ui/
├── src/dlui/
│   ├── __main__.py      `dlui` entry point
│   ├── app.py           app factory, middleware
│   ├── config.py        settings (env)
│   ├── db.py            SQLite + migrations
│   ├── models.py        API/data models
│   ├── options.py       OptionSpec + validation
│   ├── proxies.py       profile parsing, per-tool mapping
│   ├── queue.py         worker pool
│   ├── runner.py        subprocess, logs, cancel
│   ├── events.py        SSE pub/sub
│   ├── api.py           routes
│   ├── downloaders/     base, registry, ytdlp,
│   │                    gallerydl, curl
│   └── web/             index.html, js/, css/,
│                        vendor/
├── tests/               unit + integration
├── docker/entrypoint.sh
├── Dockerfile, compose.yaml
├── .github/workflows/   ci, docker
├── docs/PLAN.md         this document
├── GOALS.md             checklist + ideas
└── pyproject.toml, uv.lock
```

---

## 15. Testing

- **Unit:**
  - Option validation and proxy URL parsing.
  - Per-tool argv: golden command lines, including proxy and Direct.
  - Output parsers fed with real captured lines.
  - Auto detection.
- **Integration:** a local file server and a local SOCKS5 proxy (`tests/support/servers.py`).
  - Each tool downloads through `socks5h`.
  - The proxy alone can resolve `media.test`, so a download only succeeds if the tool really used the proxy.
  - Also covered: proxy auth, resume and cancel.
- **API:** httpx against the app.
- **Container smoke test** in CI.

---

## 16. Milestones

Tracked with checkboxes in [GOALS.md](../GOALS.md):

| Milestone | Scope |
|---|---|
| M0 | Scaffold |
| M1 | Backend + proxy profiles |
| M2 | Web UI |
| M3 | Docker |
| M4 | Hardening |
| M5+ | Ideas |

M0–M3 is the MVP.

---

## 17. Risks

- **Sites change constantly.**
  - The daily image refresh tracks yt-dlp and gallery-dl.
  - Tool versions show in the UI.
  - Parsers are covered by fixture tests, and unparseable lines still reach the log.
- **YouTube bot checks.** Home IPs usually fare better than datacenter IPs. Otherwise, pick a cookies file per job, or route through a different proxy profile.
- **Proxy gaps.** ffmpeg-only download paths can't use SOCKS and will fail rather than leak (§6).
- **Disk filling up.** The disk guard covers it.
- **SQLite on network storage.** Keep `/config` on local disk.
