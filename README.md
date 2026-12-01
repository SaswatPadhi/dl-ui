<p align="center"><img src="src/dlui/web/icon.svg" width="96" alt=""></p>

<h1 align="center">dl-ui</h1>

<p align="center">
  <a href="https://github.com/SaswatPadhi/dl-ui/actions/workflows/ci.yml"><img src="https://github.com/SaswatPadhi/dl-ui/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/SaswatPadhi/dl-ui/actions/workflows/docker.yml"><img src="https://github.com/SaswatPadhi/dl-ui/actions/workflows/docker.yml/badge.svg" alt="Docker"></a>
  <a href="https://github.com/SaswatPadhi/dl-ui/releases/latest"><img src="https://img.shields.io/github/v/release/SaswatPadhi/dl-ui" alt="Release"></a>
</p>

A small, self-hosted web UI that queues downloads for [yt-dlp], [gallery-dl] and [curl], and can route each download through a saved proxy profile. It runs unattended in Docker, works behind a reverse proxy (including under a subpath), and is comfortable to use from a phone.

![The add form with detected tools, next to a live download queue](docs/screenshots/overview.png)

## Features

- **Automatic tool selection.** Direct file links go to curl, video and audio sites to yt-dlp, and galleries to gallery-dl. The choice is made offline by each tool's own URL matchers, and you can always override it.
- **Proxy profiles.** Save SOCKS5h, SOCKS5 or HTTP(S) proxies, including ones running on the Docker host, and choose one per download.
  - Each profile has a color and an icon, so you can see at a glance which route a download takes.
  - **Test** shows the exit IP and its location.
  - **Round robin** spreads the pasted links over every profile in turn, with or without Direct.
  - A profile can run fewer downloads at once than the rest.
  - **No leaks between profiles.** Everything a download sends goes through its own profile: listing its files, looking up their sizes and title, fetching their pictures. Neither proxy environment variables nor the tools' config files can route around it, and each profile keeps the tools' caches and cookies to itself, so sites can't link downloads made through different profiles ([details](#proxy-profiles)).
- **Speed limit.** A slider at the top limits all downloads together, right away. A download can have a limit of its own (**Max speed**, under **More**), which moves with the slider in proportion.
- **Downloads at once**: how many run together is set beside the slider, and a proxy profile can be held to fewer in Settings.
- **Browsers.** Downloads can present themselves as Chrome, Edge, Firefox or Samsung Browser on Windows, Linux or Android, or as one of them at random, instead of each tool's own user agent.
- **Choose files.** Pick which files of a download to get, from a list or a grid of pictures, also while it runs: the videos of a playlist or channel, or the images of a gallery. Add downloads paused, pause them at any time, get one file next, and choose more files of finished downloads ([details](#choosing-files)).
- **Automatic retries.** A failed download, including one whose connection broke off or stalled, is queued again after 1, 5 and 30 minutes and resumes where it stopped; **Retry now** skips the wait. Permanent errors, such as HTTP 404, a removed or private video, or an unsupported link, fail at once.
- **Removed files.** Files that a gallery or playlist no longer has (HTTP 404 or 410, a site's "removed" placeholder, a deleted or private video) don't fail the rest. They are shown as unavailable and not tried again, unless you retry by hand.
- **Few taps.** Essential options appear inline with sensible defaults; advanced ones are one tap away. The form remembers your last choices.
- **Live queue.** Each download shows its title, looked up while it waits in line, and its site (*YouTube*, *Flickr*, *debian.org*). Progress, speed and ETA stream over Server-Sent Events, with the free space and overall speed above the queue. **Pause All** holds every download, to carry on where it left off. You can cancel, retry with another tool or proxy, and read logs without leaving the page.
- **Durable.** Jobs are stored in SQLite, and downloads interrupted by a restart or a crash resume where they stopped. When disk space runs low or a volume is missing, the queue pauses, and resumes by itself once that's fixed. A link is queued once per tool at a time, so two jobs never write the same files.
- **Secure by default.**
  - Sign-in for the web UI and revocable API tokens for scripts.
  - Protection against cross-site requests.
  - The web UI and the API docs load nothing from other sites.
  - Runs unprivileged.
- **Extensible.** A downloader is a single Python class, and its option specs drive both validation and the UI.

<p align="center">
  <img src="docs/screenshots/mobile.png" alt="The queue on a phone, in dark mode" width="280">
  &nbsp;&nbsp;
  <img src="docs/screenshots/settings.png" alt="Settings: proxy profiles with a successful test, and API tokens" width="480">
</p>

## Quick start

```yaml
services:
  dl-ui:
    image: ghcr.io/saswatpadhi/dl-ui:latest
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      DOCKER_UID: 1000          # owner of downloaded files (`id -u`)
      DOCKER_GID: 1000          # (`id -g`)
      DLUI_PASSWORD: change-me
    volumes:
      - ./config:/config
      - /path/to/downloads:/downloads
```

Start it with `docker compose up -d`, open `http://<host>:8080`, and sign in as `admin`.

The image is also on Docker Hub, as `padhi/dl-ui`. It is built on [padhihomelab/alpine-base] for `linux/amd64` and `linux/arm64`, and bundles yt-dlp, gallery-dl, curl, FFmpeg and Deno, which yt-dlp uses for YouTube.

- `latest` is the newest release, and `1.0` (and so on) a particular one. Both are rebuilt when yt-dlp or gallery-dl release; update with `docker compose pull && docker compose up -d`.
- `testing` follows the `main` branch.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `DLUI_PASSWORD` | — | Password for signing in. Required unless `DLUI_AUTH=none`. |
| `DLUI_PASSWORD_FILE` | — | Read the password from a file instead, e.g. a Docker secret. |
| `DLUI_USERNAME` | `admin` | Username for signing in. |
| `DLUI_AUTH` | `password` | Set to `none` to turn authentication off, e.g. behind a proxy that already authenticates users. |
| `DLUI_SESSION_DAYS` | `30` | How long a sign-in lasts. |
| `DLUI_BASE_PATH` | — | URL prefix when served under a subpath, e.g. `/dl-ui`. |
| `DLUI_TRUSTED_PROXIES` | private networks | Reverse proxies whose `X-Forwarded-For` and `X-Forwarded-Proto` headers are trusted (comma-separated IPs or CIDRs). |
| `DLUI_ALLOWED_HOSTS` | — | With `DLUI_AUTH=none` only: host names to accept besides IPs and local names (comma-separated, `*.example.com` allowed). |
| `DLUI_MIN_FREE_GB` | `2` | Pause the queue when free space in `/downloads` drops below this (or below 50 MB in `/config`). It resumes by itself once there's room. |
| `DLUI_PROXY_TEST_URL` | [GeoJS] | Fetched through a profile by **Test**. Any URL works; the exit IP and location are then looked up with GeoJS. |
| `DOCKER_UID` / `DOCKER_GID` | `12345` / `23456` | User and group that run dl-ui and own its files (see [padhihomelab/alpine-base]). |
| `UMASK` | `022` | Permissions of new files. |
| `TZ` | `UTC` | Time zone. |

How many downloads run at once (2 to begin with) and the speed limit are set at the top of the page. `DLUI_MAX_CONCURRENT` is no longer read.

**Volumes**

- `/downloads` is one shared tree:
  - gallery-dl keeps its own layout, e.g. `twitter/<user>/…`.
  - yt-dlp saves to `<site>/<uploader>/<title> [<id>].<ext>`.
  - curl saves to `<host>/<file>`.
  - yt-dlp and curl shorten names that are too long for the file system.
- `/config` holds the database, logs and caches, for one dl-ui at a time: a second one using it refuses to start. You can also add:
  - `cookies/*.txt` cookie files (Netscape format), selectable per download;
  - `yt-dlp/config`, `gallery-dl/config.json` and `curl/curlrc` for tool options the UI doesn't expose.

## Behind a reverse proxy

dl-ui can be served at the root of a host, or under a subpath such as `https://example.com/dl-ui/`. For a subpath, set `DLUI_BASE_PATH=/dl-ui`. The reverse proxy may either keep or strip the prefix.

**Caddy**

```caddyfile
example.com {
	@dlui path /dl-ui /dl-ui/*
	handle @dlui {
		reverse_proxy dl-ui:8080
	}
}
```

**nginx**

```nginx
location /dl-ui/ {
    proxy_pass http://dl-ui:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

**Traefik**

```yaml
services:
  dl-ui:
    # … as in the quick start, plus:
    environment:
      DLUI_BASE_PATH: /dl-ui
    labels:
      traefik.enable: "true"
      traefik.http.routers.dl-ui.rule: Host(`example.com`) && PathPrefix(`/dl-ui`)
      traefik.http.services.dl-ui.loadbalancer.server.port: "8080"
```

No `StripPrefix` middleware is needed, though dl-ui works with one too.

**Live updates.** These use Server-Sent Events. dl-ui sends `X-Accel-Buffering: no`, so nginx streams them without extra configuration.

**Forwarded headers.** Client addresses and protocols are trusted from private networks by default, which covers reverse proxies running in Docker. They are used for sign-in throttling and secure cookies.

## Proxy profiles

Add profiles under **Settings** (the gear icon), each with a color and an icon, then choose one per download in the form's proxy picker. The default profile (★) is pre-selected, and tapping another's ☆ makes it the default; **Direct** means no proxy. Beside each profile: how many downloads may go through it at once, a test that fetches its exit IP and location from [GeoJS], and edit and delete.

A download never goes another way than its profile's:

- **Everything it sends.** Listing its files, looking up their sizes and its title, fetching their pictures and downloading them all go through its profile, also under a speed limit. With `socks5h`, host names are only ever resolved by the proxy.
- **Whatever else is set.** Proxy environment variables and proxies in the tools' own config files (`/config/curl/curlrc`, `/config/yt-dlp/config`, `/config/gallery-dl/config.json`) are overridden.
- **Never Direct by mistake.** A profile in use, or the default one, can't be deleted (make another one the default first), and a download whose profile is gone fails rather than go Direct. Retried through another profile, nothing more goes the old way; when a profile's address changes, its downloads move to the new one at once, and resume.
- **Nothing that ties profiles together.** The tools keep what sites hand out, such as guest tokens and the cookies they set: each profile keeps its own, under `/config/cache/profiles`, starting over when its address changes. Your cookies files stay as they are; replace one, and every profile starts over from it. (A login set up with gallery-dl's `oauth:` commands would stay in one cache: put its token in `/config/gallery-dl/config.json` instead.)
- **Passwords stay with their proxy.** Editing a profile, the saved password is kept as long as the host, port and user stay the same; for another proxy, type it again.

- **Use `socks5h://host:port`** so that the proxy also resolves host names, and DNS lookups don't leak. `socks5://`, `http://` and `https://` proxies work too, with optional `user:password@` credentials.
- **A proxy on the Docker host.** Add `extra_hosts: ["host.docker.internal:host-gateway"]` to the service and use `socks5h://host.docker.internal:1080`.
  - The proxy must listen on the Docker bridge, e.g. `ssh -N -D 172.17.0.1:1080 user@server`.
  - A proxy that listens only on `127.0.0.1` isn't reachable from the container. In that case, run the container with `network_mode: host` and use `socks5h://127.0.0.1:1080`.
- **Live streams need an `http://` profile, or Direct.** yt-dlp hands them (and RTMP streams) to FFmpeg, which can't use SOCKS or `https://` proxies and would connect directly. Through any other profile, or any profile under a speed limit, dl-ui stops FFmpeg: the download fails rather than leak. Other HLS and DASH downloads stay on yt-dlp's own downloader, which keeps to the profile.

## Choosing files

**Choose files** (on any job of yt-dlp or gallery-dl) lists the job's files, all chosen at first, and looks up their sizes while the job waits. **Add paused** queues links without starting them, and their files are listed right away; **Pause** (⏸ on a job) stops a running download, keeping what it has downloaded so far. **Resume** downloads the chosen files.

<p align="center">
  <img src="docs/screenshots/files-grid.png" alt="Choosing the pictures of a gallery, as a grid" width="440">
  &nbsp;
  <img src="docs/screenshots/files.png" alt="Choosing the videos of a channel, as a list" width="440">
</p>

- **A list or a grid**, in any order: as listed, or by name, size, date or length. The grid shows a picture of each file, whole and centered: the small one the site offers where there is one (Twitter, Instagram, Pixiv, Flickr, Bluesky, Tumblr, Reddit, boorus and more, videos included), else the picture itself. Pictures are fetched once through the job's proxy, kept small, and fetched again if they failed. The title links to the page.
- **While a job runs**, the files it has downloaded are marked as it goes, and the one it is on shows how far it is. Neither can be changed. A new choice applies at once: the tool starts over with it, and an interrupted file resumes. ⚡ (or a double-click) downloads a file next, then the others in their original order.
- **yt-dlp** lists the videos of a playlist or a channel (all of its tabs) quickly, then extracts each video for its size in the chosen quality: a few seconds per video, in the background.
- **gallery-dl** lists every file under the name it will be saved as, so same-named files of different posts are told apart. Sizes come from the files' servers.
- **Downloaded files** are marked and can't be deselected. gallery-dl also recognizes files that are in the downloads folder already.
- **Unavailable files**, which the site no longer has, are grayed out with why (*404 Not Found*, *Video unavailable*) and can't be chosen.
- **More files later.** A finished job shows its files as it is; choosing files it doesn't have re-opens it, paused, and **Save and download** gets them.
- **curl** downloads are single files: they can be paused and resumed, but have nothing to choose.

## API

Everything the UI does goes through a JSON API. Interactive documentation is served at `/docs` once you are signed in. Scripts authenticate with an API token, created under **Settings → API tokens**:

```sh
curl -H "Authorization: Bearer $DLUI_TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"url": "https://www.youtube.com/watch?v=…", "proxy": "home-ssh"}' \
     https://example.com/dl-ui/api/jobs
```

`tool` defaults to `auto`, and `proxy` to the default profile; `round-robin` (or `round-robin-proxied`, without Direct) spreads the links over the profiles. `agent` presents downloads as a browser (`GET /api/state` lists them), or as one `random`ly. `PUT /api/settings` takes `speed_limit` (`"5M"` for all downloads together; moving it moves the downloads' own limits in proportion), `max_active` (downloads at once) and `profile_max_active` (`{"direct": 1}`). `options` are keyed by tool (`ytdlp`, `gallerydl`, `curl`), and `GET /api/tools` lists every option. Add `"paused": true` to add jobs paused; `POST /api/jobs/{id}/pause` and `/resume` pause (or re-open) and resume them. `POST /api/jobs/{id}/list` lists a job's files, `GET` or `PUT /api/jobs/{id}/items` reads or sets which ones to download (a finished job re-opens if that adds files), and `POST /api/jobs/{id}/items/{index}/now` has a running job get one next.

## Development

You need [uv] and curl.

```sh
uv sync
DLUI_AUTH=none DLUI_CONFIG_DIR=data/config DLUI_DOWNLOAD_DIR=data/downloads uv run dlui
# then open http://localhost:8080

uv run pytest                                      # unit and integration tests, offline
uv run ruff check . && uv run ruff format --check .
uv run --with playwright python scripts/screenshots.py   # regenerate the screenshots (uses Google Chrome)
```

**Integration tests.** These run the real yt-dlp, gallery-dl and curl against a local file server, through a local SOCKS5 proxy. The test host name can only be resolved by the proxy, so a download only succeeds when a tool genuinely uses it.

**Releasing.** Set the version in `pyproject.toml` (then run `uv lock`), commit, and push an annotated tag, e.g. `git tag -a v1.1 -m "What changed" && git push origin v1.1`. CI publishes the `1.1` and `latest` images, and a GitHub release with the tag's message as its notes.

**Adding a downloader.** Subclass `dlui.downloaders.Downloader` (see `src/dlui/downloaders/curl.py` for a compact example) and register it in `registry.py`. Alternatively, ship it as a separate package that exposes the class under the `dlui.downloaders` entry-point group.

The design is described in [docs/PLAN.md](docs/PLAN.md); progress and ideas are tracked in [docs/GOALS.md](docs/GOALS.md).

## License

[MIT](LICENSE)

[curl]: https://curl.se
[gallery-dl]: https://github.com/mikf/gallery-dl
[GeoJS]: https://www.geojs.io
[padhihomelab/alpine-base]: https://github.com/padhi-homelab/docker_alpine-base
[uv]: https://docs.astral.sh/uv/
[yt-dlp]: https://github.com/yt-dlp/yt-dlp
