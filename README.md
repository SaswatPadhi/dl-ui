# dl-ui

A small self-hosted web UI that queues downloads for **yt-dlp**, **gallery-dl** and **curl**. Downloads can go through saved **proxy profiles** (SOCKS5/SOCKS5h/HTTP, including proxies on the Docker host). It runs unattended in Docker; paste a link from your phone and it downloads on the server.

- **Auto mode** picks the tool for each link: direct files go to curl, video sites to yt-dlp, galleries to gallery-dl. It uses the tools' own URL matchers, offline.
- **One page, few taps.** Essential options are visible with sensible defaults, and the form remembers your last choices. A live queue shows progress, speed and ETA, with cancel, retry (with another tool or proxy) and logs.
- **Proxy profiles** work with every tool, and **Test** shows your exit IP.
- **A durable queue** (SQLite): interrupted downloads resume after a restart.
- **Modular:** a downloader is one Python file; the UI is generated from its option specs.

Status: early, but working. Progress is tracked in [docs/GOALS.md](docs/GOALS.md) and the design in [docs/PLAN.md](docs/PLAN.md).

## Run it with Docker

```sh
mkdir dl-ui && cd dl-ui
curl -fsSLO https://raw.githubusercontent.com/SaswatPadhi/dl-ui/main/compose.yaml
# edit the volumes (where downloads go) and PUID/PGID
docker compose up -d
```

Then open `http://<server>:8080`. The image (`ghcr.io/saswatpadhi/dl-ui`, amd64 + arm64) bundles yt-dlp, gallery-dl, curl, ffmpeg and Deno, which yt-dlp needs for YouTube. It's rebuilt automatically when yt-dlp or gallery-dl publish a release; update with `docker compose pull && docker compose up -d`.

| Setting | Default | |
|---|---|---|
| `PUID` / `PGID` / `UMASK` | `1000` / `1000` / `022` | owner and mode of downloaded files |
| `DLUI_PASSWORD` | — | set to require HTTP Basic auth (any username) |
| `DLUI_ALLOWED_HOSTS` | — | host names you reach it by, beyond IPs, single-label and `.lan`/`.local`/`.home.arpa`/`.internal` names (DNS-rebinding guard) |
| `DLUI_MAX_CONCURRENT` | `2` | parallel downloads |
| `DLUI_MIN_FREE_GB` | `2` | pause the queue below this much free space |
| `DLUI_PROXY_TEST_URL` | `https://api.ipify.org` | what proxy **Test** fetches |

**Volumes**
- `/downloads` is one shared tree:
  - gallery-dl keeps its own layout (`twitter/<user>/…`).
  - yt-dlp uses `<site>/<uploader>/<title> [<id>].<ext>`.
  - curl uses `<host>/<file>`.
- `/config` holds the database, logs and caches, plus optional files you can drop in:
  - `cookies/*.txt` (Netscape format), selectable per download
  - `yt-dlp/config`, `gallery-dl/config.json` and `curl/curlrc` for options the UI doesn't expose

It's meant for a private network (LAN or VPN). Don't expose it to the internet.

## Proxy profiles

Add profiles in **Settings** (gear icon), then pick one per download under **Via**. The profile marked default is pre-selected, and **Direct** means no proxy.

- Use `socks5h://host:port` so the proxy resolves host names too (no DNS leaks). `socks5://`, `http://` and `https://` work too, with optional `user:pass@`.
- **A proxy on the Docker host:** use `socks5h://host.docker.internal:1080`. The compose file maps that name, but the proxy must listen on the Docker bridge, e.g. `ssh -N -D 172.17.0.1:1080 you@vps`. A proxy bound only to `127.0.0.1` isn't reachable from the container. In that case use `network_mode: host` and `socks5h://127.0.0.1:1080`.
- The chosen profile is passed to each tool's own proxy flag, and proxy environment variables are ignored, so the profile always decides the route. yt-dlp's ffmpeg-based modes, such as live streams, can't use SOCKS and fail instead of bypassing the proxy.

## API

Everything the UI does goes through a small JSON API (interactive docs at `/docs`). For example, to queue from a script or an iOS Shortcut:

```sh
curl -H 'Content-Type: application/json' \
  -d '{"url": "https://www.youtube.com/watch?v=…", "proxy": "home-ssh", "options": {"ytdlp": {"quality": "720"}}}' \
  http://dl-ui.lan:8080/api/jobs
```

`tool` defaults to `auto` and `proxy` to the default profile. `options` is keyed by tool (`ytdlp`, `gallerydl`, `curl`); `GET /api/tools` lists every option.

## Development

You need [uv](https://docs.astral.sh/uv/) and `curl`.

```sh
uv sync
DLUI_CONFIG_DIR=data/config DLUI_DOWNLOAD_DIR=data/downloads uv run dlui
# open http://localhost:8080

uv run pytest     # unit + integration tests; no internet needed
uv run ruff check . && uv run ruff format --check .
```

The integration tests run the real yt-dlp, gallery-dl and curl against a local file server, through a local SOCKS5 proxy that alone can resolve the test host. A download only succeeds if the tool really used the proxy.

**Adding a downloader:** subclass `dlui.downloaders.Downloader` (see `src/dlui/downloaders/curl.py`) and register it in `registry.py`. Or ship it in your own package under the `dlui.downloaders` entry-point group.

## License

MIT
