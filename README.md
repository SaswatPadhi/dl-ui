<p align="center"><img src="src/dlui/web/icon.svg" width="96" alt=""></p>

<h1 align="center">dl-ui</h1>

<p align="center">
  <a href="https://github.com/SaswatPadhi/dl-ui/actions/workflows/ci.yml"><img src="https://github.com/SaswatPadhi/dl-ui/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/SaswatPadhi/dl-ui/actions/workflows/docker.yml"><img src="https://github.com/SaswatPadhi/dl-ui/actions/workflows/docker.yml/badge.svg" alt="Docker"></a>
  <a href="https://github.com/SaswatPadhi/dl-ui/releases/latest"><img src="https://img.shields.io/github/v/release/SaswatPadhi/dl-ui" alt="Release"></a>
</p>

A self-hosted web app for downloading videos, galleries, files and open directories. Paste links, and dl-ui queues them for [yt-dlp], [gallery-dl], [megatools] and [curl], each through the proxy you choose. It runs in Docker, and you use it from any browser, your phone's too.

![The add form with detected tools, next to a live download queue](docs/screenshots/overview.png)

## Highlights

- **One place for every download.** Videos and playlists, image galleries, MEGA folders, plain files (over HTTP or FTP) and whole open directories (a web server's *Index of /* pages, an S3 bucket, or an FTP server's folders): dl-ui picks the right tool for each link, and the one you prefer where two would do; a link no site claims, by asking its server whether it's a file or a page. Or choose a link's tool and options yourself, from its button beside it. A link needn't start with `https://`: `example.com/page` will do.
- **A proxy for each download.** Save your SOCKS and HTTP proxies as profiles, see where each one exits, set how much each does at once, and pick one per download, or spread links across them all.
- **Leak-proof.** Downloads reach the internet only through their proxy, enforced by the Linux kernel, not just by settings ([more](#proxy-profiles-security-and-privacy)).
- **Choose what to download.** Pick the videos of a playlist, the pictures of a gallery or the files of a MEGA folder or collection, or of an open directory (folder by folder, or searching all of it), with their sizes, thumbnails and video previews (hover over a video, or swipe across it on a phone): before it starts (**Add paused**), or even mid-download. How many previews are fetched, how fast, which parts of a video they show, and whether MEGA's are (they count against its transfer quota) are yours to set. A job can look for new files on its link now and then, and its tool's options can be changed from its card.
- **Your downloads, at hand.** Look through the downloads folder from any browser, as you choose files to download: folder by folder, as a list or as pictures (made as they come into view), each folder with its size, by name, size, date or when it came (what's still downloading left out); search all of it. Videos and music play (even mid-download), and pictures, PDFs, pages and text open right there. Choose what to delete (a long press, or a box): it waits in a trash for 30 days, then it's purged (what's still downloading stays, and goes on). Delete anything, from here, a download's file picker, or your own file manager: its download sees it go at once (and come back, if you put it back).
- **Hands-off.** Downloads retry and resume by themselves, survive restarts, and wait when the disk runs low. A file that fails or crawls doesn't hold up the rest: it's tried again by itself. Over MEGA's transfer quota, MEGA downloads wait until it lets them go on. Removed and added again, a download carries on where it stopped (its partial files are kept, hidden, for 30 days), and one that finished has its file, nothing fetched.
- **Made for phones too.** Add it to your home screen and it opens like an app, in light or dark.
- **Scriptable.** Everything the page does, a JSON [API](docs/API.md) does too.

<details>
<summary><b>Screenshots</b></summary>

<p align="center">
  <img src="docs/screenshots/mobile.png" alt="The queue on a phone, in dark mode" width="142">
  &nbsp;&nbsp;
  <img src="docs/screenshots/files.png" alt="Choosing the videos of a channel, as a list, on a phone" width="153">
  &nbsp;&nbsp;
  <img src="docs/screenshots/files-grid.png" alt="Choosing the pictures and videos of a gallery, as a grid" width="245">
</p>

<p align="center">
  <img src="docs/screenshots/explorer.png" alt="The downloads folder on a phone: a gallery's pictures and a video, as tiles, the way there its title" width="159">
  &nbsp;&nbsp;
  <img src="docs/screenshots/viewer.png" alt="One of its pictures, in the viewer" width="159">
  &nbsp;&nbsp;
  <img src="docs/screenshots/settings.png" alt="Settings: the speed limit and downloads at once, how previews are fetched, the tools with their versions and default options, proxy profiles with a successful test, this device's sign-in, and API tokens" width="189">
</p>

</details>

## Quick start

```yaml
services:
  dl-ui:
    image: ghcr.io/saswatpadhi/dl-ui:latest
    restart: unless-stopped
    stop_grace_period: 30s      # downloads stop cleanly, to resume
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

It needs Linux 6.0 or later with Landlock, which most distributions turn on (Debian, Ubuntu, Fedora, Alpine, TrueNAS SCALE); without it, dl-ui won't start. `latest` is the newest release (also `padhi/dl-ui` on Docker Hub), rebuilt whenever yt-dlp or gallery-dl release: update with `docker compose pull && docker compose up -d`.

**Behind a reverse proxy**, dl-ui can be served at the root of a host, or under a subpath such as `https://example.com/dl-ui/` with `DLUI_BASE_PATH=/dl-ui`; the reverse proxy may keep or strip the prefix. One that isn't on the same machine (in another container, say) is to be listed in `DLUI_TRUSTED_PROXIES`, for dl-ui to take its word for who's signing in and whether it's HTTPS: `172.16.0.0/12` for Docker's networks.

<details>
<summary><b>Examples:</b> Caddy, nginx, Traefik</summary>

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
    proxy_set_header Host $http_host;   # with its port: $host drops it
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

**Traefik**

```yaml
services:
  dl-ui:
    # … as above, plus:
    environment:
      DLUI_BASE_PATH: /dl-ui
      DLUI_TRUSTED_PROXIES: 172.16.0.0/12   # Traefik's, in another container
    labels:
      traefik.enable: "true"
      traefik.http.routers.dl-ui.rule: Host(`example.com`) && PathPrefix(`/dl-ui`)
      traefik.http.services.dl-ui.loadbalancer.server.port: "8080"
```

On a port of its own (`https://example.com:8443`), the `Host` header must keep the port, or sign-in is refused (it says which host it saw).

</details>

## Configuration

| Variable | Default | Description |
|---|---|---|
| `DLUI_PASSWORD` | — | Password for signing in. Required unless `DLUI_AUTH=none`. |
| `DLUI_PASSWORD_FILE` | — | Read the password from a file instead, e.g. a Docker secret. |
| `DLUI_USERNAME` | `admin` | Username for signing in. |
| `DLUI_AUTH` | `password` | `none` turns sign-in off, e.g. behind a proxy that already signs users in. |
| `DLUI_SESSION_DAYS` | `30` | How long a sign-in lasts. |
| `DLUI_BASE_PATH` | — | URL prefix when served under a subpath, e.g. `/dl-ui`. |
| `DLUI_TRUSTED_PROXIES` | `127.0.0.1,::1` | Reverse proxies whose forwarded headers are trusted (IPs or CIDRs, comma-separated). Any machine there can say it's any client. |
| `DLUI_ALLOWED_HOSTS` | — | With `DLUI_AUTH=none` only: host names to accept besides IPs and local names. |
| `DLUI_MIN_FREE_GB` | `2` | Downloads wait while `/downloads` has less free space than this. |
| `DLUI_PROXY_TEST_URL` | [GeoJS] | What a profile's **Test** fetches, to show where it exits. |
| `DLUI_LOG_LEVEL` | `info` | How much the server log says (`docker compose logs`). |
| `DOCKER_UID` / `DOCKER_GID` | `12345` / `23456` | User and group that run dl-ui and own its files (see [padhihomelab/alpine-base]). |
| `UMASK` | `022` | Permissions of new files. |
| `TZ` | `UTC` | Time zone. |

How many downloads run at once, and how fast, is set at the top of **Settings**.

**Folders.** Mount both: without a folder of yours, Docker keeps them in a hidden volume that's easily lost (dl-ui warns about it).
- `/downloads` holds your downloads in one tree: yt-dlp's by site and uploader, gallery-dl's by site, curl's by host, megatools' under `mega/`, open directories' by host and path (`<host>/<path on the server>`); and in a hidden `.dl-ui` folder, the thumbnails and previews of listed files.
- `/config` holds dl-ui's database, logs and caches. Add `cookies/*.txt` there to pick cookies per download, and `yt-dlp/config`, `gallery-dl/config.json`, `curl/curlrc` (open directories' too) or `megatools/megarc` for tool options that the page doesn't have. Plugins go in `yt-dlp/plugins` (yt-dlp's layout: `<package>/yt_dlp_plugins/extractor/*.py`, or a `.zip` of it) and `gallery-dl/plugins` (`*.py`); gallery-dl's yt-dlp, for the videos it hands it, loads yt-dlp's too. Settings lists those it finds under each tool. A plugin that works around a bug of its tool can name it, on a line of its own: `# dl-ui: until https://github.com/<owner>/<repo>/issues/<n>` (or Codeberg's). Once the tool installed has that fixed, dl-ui no longer loads the plugin, and Settings strikes it through: you can delete it then. To tell, dl-ui asks GitHub or Codeberg about those issues once a day, Direct.

## Open directories

- **Auto tries a link to a folder** (ending with `/`) that no site's tool claims as an open directory, *open-dir*: if its page isn't a folder's listing, the download goes to yt-dlp, with yt-dlp's options from Settings. Picked by hand, a page that isn't one fails. Another link that no site claims goes to curl, whose server is asked as it's added: a page at a folder's link (`/pub` sent on to `/pub/`) goes to open-dir.
- **Listings it reads:** *Index of /…* pages (Apache, nginx, lighttpd, LiteSpeed, Python's and Node's servers, rclone, Tomcat, Jetty, IIS), Caddy's and miniserve's, pages of a template of their own whose links read as the files' names, and S3 buckets (MinIO, R2, B2, Google Cloud Storage too: the bucket's link, or with `?prefix=` for a folder of it). A link's credentials (`https://user:password@host/…`) are sent to its host alone, never on a command line.
- **FTP and FTPS:** an `ftp://` or `ftps://` link to a folder (ending with `/`, or the server's top) is open-dir's: its server lists it (`MLSD`, or `LIST` as `ls -l` writes it). A link to a file by its name (`.iso`, `.zip`, `.mp4`…) is curl's; its server is asked about another as it's added: a file stays curl's, a folder goes to open-dir. `ftp://` takes TLS if the server offers it; a tool's *FTP TLS* option can require it (its certificate checked, or any: a server's own), and `ftps://` has it from the start (checked, unless any). A video's clips, and a frame of it for its picture, come from the server a part at a time (`REST`), before it's downloaded; other files' pictures come once they are. Passive mode only; through an HTTP proxy, its connections are tunneled (`CONNECT`). Not SFTP.
- **Only the folder's own files and folders** are followed, never its parent, a sort order's link or another site; a folder listed as one above it (a link back) is skipped. Listing stops at 20 folders deep, 100,000 files or 5,000 folders, which *More* raises: a listing they stopped says so (*100,000+ files*).
- **One file at a time,** each to a part of the job's link (`<name>.<tag>.part`: the same link, added again, carries on from it), renamed once it's whole, never over a file: one there already counts as downloaded, unless its listed size says it's another, which stays (the new one is numbered).

## Proxy profiles, security and privacy

Add profiles in **Settings** (the gear icon): a name, a proxy URL (`socks5h://`, `http://` or `https://`, with an optional `user:password@`), a color and an icon. Pick one for each download in the form; the starred one is the default, and **Test** shows where a profile exits. Everything a download does goes through its profile, whatever the tools' own settings say.

dl-ui is built so that a download can't give you away, even if a tool misbehaves.

- **A killswitch in the kernel.** Every download runs in a jail that Linux enforces. Through a proxy, it can connect to that proxy and nowhere else, and can't look up names on its own: neither your address nor your DNS lookups leak. Direct, it reaches the Internet alone: not dl-ui, your LAN or anything else on your network, wherever a page sends it (a link you paste to a server on your LAN still works). Anything else is blocked, and the download stops, saying why.
- **Profiles kept apart.** Each profile keeps its own cookies and site data, and a proxy's password reaches no other download. A download's tools can't read dl-ui's database or other profiles' cookies, and can't change anything outside the downloads folder and their own, nor have dl-ui do it for them by a link put where they write.
- **Locked down by default.** Sign-in is required, scripts use tokens you can revoke, dl-ui runs as your user rather than root, and its pages load nothing from other sites.
- **Nothing calls home.** No telemetry or analytics, in dl-ui or the tools. The one thing dl-ui asks of a site by itself: whether the bugs your plugins name are fixed, if they name any (above).

**Direct**, no proxy at all, is red, so that it isn't picked by mistake. For isolation that doesn't rely on dl-ui, give it a network whose only way out is your VPN or proxies ([recipes](#isolation-by-the-network)).

<details>
<summary><b>Tips:</b> <code>socks5h</code>, a proxy on the Docker host, live streams</summary>

- **Use `socks5h://`**, so that the proxy looks up host names. `socks5://`, which would look them up locally, is turned down.
- **A proxy on the Docker host:** add `extra_hosts: ["host.docker.internal:host-gateway"]` to the service, and use `socks5h://host.docker.internal:1080`. The proxy must listen on the Docker bridge (e.g. `ssh -N -D 172.17.0.1:1080 user@server`); one that listens only on `127.0.0.1` needs `network_mode: host` and `socks5h://127.0.0.1:1080`.
- **An `https://` proxy given by name** needs an `extra_hosts` entry too: downloads can't look up names themselves.
- **Live streams** need an `http://` profile, or Direct: FFmpeg, which records them, can't use other proxies, so dl-ui stops it rather than let it go around yours.

</details>

### Isolation by the network

<details>
<summary><b>Recipes:</b> one VPN for everything, or only through your proxies</summary>

**One VPN for everything.** dl-ui in a [gluetun] container's network: everything it sends goes through the VPN, and gluetun's firewall blocks the rest, even if the tunnel drops. Direct then means "through the VPN".

```yaml
services:
  gluetun:
    image: qmcgaw/gluetun
    cap_add: [NET_ADMIN]
    devices: ["/dev/net/tun:/dev/net/tun"]
    environment:
      VPN_SERVICE_PROVIDER: mullvad   # and its settings: see gluetun's wiki
      FIREWALL_INPUT_PORTS: 8080      # dl-ui's page
    ports:
      - "8080:8080"
  dl-ui:
    image: ghcr.io/saswatpadhi/dl-ui:latest
    network_mode: service:gluetun
    # (environment and volumes as above; no ports: gluetun has them)
```

**Only through your proxies.** dl-ui on an internal network, whose only way out is your proxies (here gluetun's HTTP proxy, as the profile `http://vpn:8888`); Direct can't work. The page comes through a reverse proxy on both networks. Use Docker 26.0 or later: older versions let lookups of outside names out of internal networks (CVE-2024-29018).

```yaml
services:
  dl-ui:
    image: ghcr.io/saswatpadhi/dl-ui:latest
    networks: [proxied]
    # (environment and volumes as above; no ports)
  vpn:
    image: qmcgaw/gluetun
    cap_add: [NET_ADMIN]
    devices: ["/dev/net/tun:/dev/net/tun"]
    environment:
      VPN_SERVICE_PROVIDER: mullvad
      HTTPPROXY: "on"
    networks: [proxied, default]
  caddy:
    image: caddy
    command: caddy reverse-proxy --from :8080 --to dl-ui:8080
    ports:
      - "8080:8080"
    networks: [proxied, default]
networks:
  proxied:
    internal: true
```

</details>

## Development

You need [uv] and curl; for MEGA's links, megatools, built as the image builds it, with dl-ui's changes to it: `sh scripts/megatools/build.sh ~/megatools`, then `~/megatools/usr/bin` in your `PATH` (its tests are skipped without it; a distro's megatools takes files and folders, but not collections).

```sh
uv sync
DLUI_AUTH=none DLUI_CONFIG_DIR=data/config DLUI_DOWNLOAD_DIR=data/downloads uv run dlui
# then open http://localhost:8080

uv run pytest -n auto                              # all the tests, offline, on every core
uv run --with playwright pytest tests/web          # the page's, in a browser (Playwright's Chromium, or Chrome)
uv run ruff check . && uv run ruff format --check .
uv run --with playwright python scripts/screenshots.py   # the screenshots, again (uses Google Chrome)
```

The tests run the real tools against local servers, through a local proxy that alone knows the test host's name, so a download only succeeds if it really goes through the proxy. CI runs them on amd64 and arm64, and again inside the image as it's published. The page's own (`tests/web`) run in Chromium through Playwright, which isn't one of dl-ui's dependencies: without it, they're left out; CI runs them in a job of their own.

**Releasing.** Set the version in `pyproject.toml` (then run `uv lock`), commit, and push an annotated tag, e.g. `git tag -a v1.1 -m "What changed" && git push origin v1.1`. CI publishes the `1.1` image (and `latest`, if it's the newest release) and a GitHub release with the tag's message as its notes.

**Adding a downloader.** Subclass `dlui.downloaders.Downloader` (`src/dlui/downloaders/curl.py` is a compact example) and register it in `registry.py`, or ship it as a package of its own under the `dlui.downloaders` entry-point group.

How dl-ui works is in [docs/PLAN.md](docs/PLAN.md); what it's for, the rules it keeps and the decisions behind it, in [docs/GOALS.md](docs/GOALS.md).

## License

[MIT](LICENSE)

[curl]: https://curl.se
[gallery-dl]: https://github.com/mikf/gallery-dl
[GeoJS]: https://www.geojs.io
[gluetun]: https://github.com/qdm12/gluetun
[megatools]: https://xff.cz/megatools/
[padhihomelab/alpine-base]: https://github.com/padhi-homelab/docker_alpine-base
[uv]: https://docs.astral.sh/uv/
[yt-dlp]: https://github.com/yt-dlp/yt-dlp
