<p align="center"><img src="src/dlui/web/icon.svg" width="96" alt=""></p>

<h1 align="center">dl-ui</h1>

<p align="center">
  <a href="https://github.com/SaswatPadhi/dl-ui/actions/workflows/ci.yml"><img src="https://github.com/SaswatPadhi/dl-ui/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/SaswatPadhi/dl-ui/actions/workflows/docker.yml"><img src="https://github.com/SaswatPadhi/dl-ui/actions/workflows/docker.yml/badge.svg" alt="Docker"></a>
  <a href="https://github.com/SaswatPadhi/dl-ui/releases/latest"><img src="https://img.shields.io/github/v/release/SaswatPadhi/dl-ui" alt="Release"></a>
</p>

A small, self-hosted web UI that queues downloads for [yt-dlp], [gallery-dl], [megatools] and [curl], and can route each download through a saved proxy profile. It runs unattended in Docker, works behind a reverse proxy (including under a subpath), and is comfortable to use from a phone.

![The add form with detected tools, next to a live download queue](docs/screenshots/overview.png)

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

Start it with `docker compose up -d`, open `http://<host>:8080`, and sign in as `admin`. On a phone, add it to the home screen: it opens as an app of its own.

dl-ui needs Linux 6.0 or later, with Landlock turned on, as most distributions' kernels have it (TrueNAS SCALE, Debian, Ubuntu, Fedora, Alpine): it jails the tools it runs ([the killswitch](#the-killswitch)), and doesn't start where it can't.

`latest` is the newest release (also on Docker Hub as `padhi/dl-ui`), rebuilt whenever yt-dlp or gallery-dl release: update with `docker compose pull && docker compose up -d`.

## Features

- **Automatic tool selection.** Files go to curl, video sites (and podcast feeds) to yt-dlp, galleries to gallery-dl, MEGA's links to megatools; override it for the links at hand. The form says which links go to which tool.
- **Paste anything.** Links are found in what you paste, a few on a line or amid other words; lines without one stay in the box. The same link twice (`youtu.be/…` and `youtube.com/watch?v=…`, say) or one already in the queue is left out, saying so.
- **Proxy profiles.** Send each download through a saved SOCKS or HTTP proxy, see where it exits, or spread links over them all.
- **No leaks between profiles.** Everything a download sends goes through its own profile, and profiles share no cookies or caches ([details](#proxy-profiles)).
- **A killswitch the kernel keeps.** Every tool runs in a jail: it can connect to its profile's proxy alone, whatever it does, and reads and writes only what its download is given ([details](#the-killswitch)).
- **Speed limit.** One slider, for each download: the tools keep it, and a running download takes a new one at once if it can resume (the page says how many do). On a phone it moves only as it's slid, not with a stray tap.
- **Downloads at once.** Set how many run together, overall and per profile.
- **Browsers.** Downloads can pass as Chrome, Edge, Firefox or Samsung Browser.
- **Choose files.** Pick the videos of a playlist, the pictures of a gallery or the files of a MEGA folder, even mid-download ([details](#choosing-files)).
- **Play what's downloaded.** Tap a downloaded file: a video or music plays in the browser's own player, a picture shows as big as fits; ←/→ or a swipe goes to the next ([details](#choosing-files)).
- **Automatic retries.** Dropped or stalled downloads retry by themselves and resume where they stopped.
- **Removed files.** Files a site no longer has are skipped, not fatal.
- **Few taps.** Sensible defaults, advanced options a tap away (**More** says how many are changed), last choices remembered: not the links' own, such as a file name or a range, nor a tool chosen for them.
- **Server log and running tasks.** Under Settings, what dl-ui logs, live and newest first (warnings and errors, such as FFmpeg's, stand out), and what it does, downloads and work in the background, by profile, job and kind: any of it stops with a tap (downloads pause), all that goes through a profile too.
- **Live queue.** Progress, speed and ETA as they happen, of all of a job's files over all of its runs, and what a download does as it starts, every job's in the same order and words (*184 / 615 files · 30% · 300 MB / 1.2 GB · 1.4 MB/s*; *13+ files* while there may be more); pause, cancel, retry (a failed or cancelled job, or a done one whose site lacked some files) or read logs in place: each run of a tool, when it started and ended, and its exit code, and where its files went. Waiting jobs say where they are in line (they start oldest first), and ⏫ starts one next. Tapping a job's title copies its link. **Cancel**, or **Remove** once a job is done, is under its status icon, away from its other buttons.
- **Durable.** Survives restarts and crashes (an interrupted run isn't a failed try), and pauses itself, downloads under way too, when the disk runs low. A banner says when dl-ui can't be reached.
- **Secure by default.** Sign-in, revocable API tokens, a list of signed-in browsers to sign out (a new password signs everyone out), CSRF protection, fully local pages, no root.
- **Nothing calls home.** No telemetry or analytics, in dl-ui or the tools; Deno's update check and Swagger UI's online validator are off.
- **Scriptable.** Everything the UI does, a JSON API does too, for scripts and shortcuts ([details](docs/API.md)).
- **Extensible.** A downloader is a single Python class.

<p align="center">
  <img src="docs/screenshots/mobile.png" alt="The queue on a phone, in dark mode" width="258">
  &nbsp;&nbsp;
  <img src="docs/screenshots/settings.png" alt="Settings: the server log and running tasks, proxy profiles with a successful test, and API tokens" width="523">
</p>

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
| `DLUI_LOG_LEVEL` | `info` | How much the server's log (`docker compose logs`) says. At `info` it says what each job is doing in the background: listing its files, finding their sizes, and fetching pictures and previews, and each request that changes something; at `debug`, every request. A job's own log (on its card) has the tools' output. |
| `DOCKER_UID` / `DOCKER_GID` | `12345` / `23456` | User and group that run dl-ui and own its files (see [padhihomelab/alpine-base]). |
| `UMASK` | `022` | Permissions of new files. |
| `TZ` | `UTC` | Time zone. |

How many downloads run at once (2 to begin with) and the speed limit are set at the top of the page. `DLUI_MAX_CONCURRENT` is no longer read.

**Volumes**

- `/downloads` is one shared tree, a folder of yours to mount. Without one, Docker makes a hidden (anonymous) volume there, which `docker volume prune` deletes once the container is gone: dl-ui shows a warning over the queue until you mount one (as for `/config`).
  - gallery-dl keeps its own layout, e.g. `twitter/<user>/…`.
  - yt-dlp saves to `<site>/<uploader>/<title> [<id>].<ext>`.
  - curl saves to `<host>/<file>`, or `<file> (1)` and so on if that's taken (a file of the same name from another link); never outside it.
  - megatools saves a MEGA folder's files to `mega/<folder>/…`, in its folders, and a file link's to `mega/<file>`. A file that's there already isn't downloaded again: it counts as downloaded.
  - yt-dlp and curl shorten names that are too long for the file system.
  - A hidden `.dl-ui` folder holds the pictures and previews of listed files, which can take room; a job's are deleted with it. Media servers that skip hidden folders (Jellyfin, Plex) don't see them.
- `/config` holds the database, logs and caches, for one dl-ui at a time: a second one using it refuses to start. You can also add:
  - `cookies/*.txt` cookie files (Netscape format), selectable per download;
  - `yt-dlp/config`, `gallery-dl/config.json`, `curl/curlrc` and `megatools/megarc` for tool options the UI doesn't expose (in megatools' config, a MEGA login, say, for its account's transfer quota).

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
    proxy_set_header Host $http_host;   # with its port: $host drops it
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

On a port of its own (`https://example.com:8443`), the Host header must keep the port, or the browser's requests look like another site's, and sign-in is refused (the answer says which host it saw). `X-Forwarded-Host`, or `X-Forwarded-Port`, does as well.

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

Add profiles under **Settings** (the gear icon, then **Add a profile**), each with a color and an icon, then choose one per download in the form's proxy picker. The default profile (★) is pre-selected, and tapping another's ☆ makes it the default; **Direct** means no proxy. Beside each profile: how many downloads may go through it at once, a test that fetches its exit IP and location from [GeoJS], and edit and delete.

A download never goes another way than its profile's:

- **Everything it sends.** Listing its files, looking up their sizes and its title, fetching their pictures, cutting its videos' previews and downloading them all go through its profile. With `socks5h`, host names are only ever resolved by the proxy.
- **Whatever else is set.** Proxy environment variables and proxies in the tools' own config files (`/config/curl/curlrc`, `/config/yt-dlp/config`, `/config/gallery-dl/config.json`, `/config/megatools/megarc`) are overridden.
- **Never Direct by mistake.** A profile in use, or the default one, can't be deleted (make another one the default first), and a download whose profile is gone fails rather than go Direct. Retried through another profile, nothing more goes the old way; when a profile's address changes, its downloads move to the new one at once, and resume.
- **Nothing that ties profiles together.** The tools keep what sites hand out, such as guest tokens and the cookies they set: each profile keeps its own, under `/config/cache/profiles`, starting over when its address changes. Your cookies files stay as they are; replace one, and every profile starts over from it. (A login set up with gallery-dl's `oauth:` commands would stay in one cache: put its token in `/config/gallery-dl/config.json` instead. A MEGA login in megatools' config is the same account through every profile, as any login is.)
- **Passwords stay with their proxy.** Editing a profile, the saved password is kept as long as the host, port and user stay the same; for another proxy, type it again.

<details>
<summary><b>Tips:</b> <code>socks5h</code>, a proxy on the Docker host, live streams</summary>

- **Use `socks5h://host:port`**, `http://` or `https://`, with optional `user:password@` credentials. The proxy looks up host names, so DNS lookups don't leak. `socks5://`, which would look them up here, is turned down (an older dl-ui's become `socks5h://` as it starts).
- **A proxy on the Docker host.** Add `extra_hosts: ["host.docker.internal:host-gateway"]` to the service and use `socks5h://host.docker.internal:1080`.
  - The proxy must listen on the Docker bridge, e.g. `ssh -N -D 172.17.0.1:1080 user@server`.
  - A proxy that listens only on `127.0.0.1` isn't reachable from the container. In that case, run the container with `network_mode: host` and use `socks5h://127.0.0.1:1080`.
- **Live streams need an `http://` profile, or Direct.** yt-dlp hands them (and RTMP streams) to FFmpeg, which can't use SOCKS or `https://` proxies and would connect directly. Through any other profile, dl-ui stops FFmpeg: the download fails rather than leak. Other HLS and DASH downloads stay on yt-dlp's own downloader, which keeps to the profile.

</details>

### The killswitch

Flags and settings ask the tools to keep to their profile; the kernel makes them. Every process dl-ui starts runs in a jail of its own, and all it starts too:
- **It connects to its proxy alone.** dl-ui makes every connection for it, to the proxy's address, and refuses any other: a tool that ignores its proxy (or a bug in one, or in dl-ui) gets nowhere, and the download fails, saying so in its log. No DNS of its own either: dl-ui looks up the proxy's address. No UDP, raw sockets or other ways out.
- **It has only its own files.** It reads and writes the downloads, and its download's own folder and caches: not dl-ui's database, other downloads' files, or other profiles' cookies.
- **It can't reach dl-ui**: neither its memory nor its environment (its password).
- **Its proxy's password is its own.** The tools get it in config files in memory, never on a command line, which any process can read: no other download's tools can.

This keeps your address from leaking past the proxy. It doesn't stop what a tool sends through the proxy, nor what the proxy itself does: use a VPN container's own killswitch (gluetun's firewall) for that. For isolation that doesn't rely on dl-ui at all, put the container on a network whose only way out is your proxies (below). Direct downloads go anywhere, as they're meant to; their files are jailed all the same.

The jail is Linux's: Landlock and seccomp, which Docker's default security profiles allow, with no extra capability. A tool's post-processing (yt-dlp's `--exec`) can only move files within `/downloads`. An `https://` proxy given by name needs an `/etc/hosts` entry (`extra_hosts`), as the tools can't look it up.

<details>
<summary><b>Isolation by the network:</b> one VPN for everything, or only through your proxies</summary>

**One VPN for everything.** dl-ui in a [gluetun] container's network: all it sends goes through the VPN, and gluetun's firewall blocks anything else, even if the tunnel drops. Direct then means "through the VPN".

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

**Only through your proxies.** dl-ui on an internal network, which has no way out but the containers on it that are on another network too: your proxies (here, gluetun's HTTP proxy, as the profile `http://vpn:8888`). Direct can't work. The page comes through a reverse proxy on both networks, as an internal network's ports can't be published. Use Docker 26.0 or later: before, Docker answered internal networks' lookups of outside names (CVE-2024-29018).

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

## Choosing files

**Choose files** (on any job of yt-dlp, gallery-dl or megatools, and on a curl download once its file is saved) lists the job's files, all chosen at first, and looks up their sizes, a running job's first. If they can't be listed, the button is grayed out and says why (hover over it, or tap it on a phone), and the job downloads everything (a completed job's are listed from disk, below). **Add paused** queues links without starting them, and their files are listed right away; **Pause** (⏸ on a job) stops a running download, keeping what it has downloaded so far. **Resume** downloads the chosen files.

<p align="center">
  <img src="docs/screenshots/files-grid.png" alt="Choosing the pictures and videos of a gallery, as a grid" width="496">
  &nbsp;&nbsp;
  <img src="docs/screenshots/files.png" alt="Choosing the videos of a channel, as a list, on a phone" width="296">
</p>

- **A list, or a grid of pictures**, one to six per row (the ▾ beside the grid's icon), in any order, either way round: as listed, or by name, size, date or length. The grid shows a picture of each file, whole and centered (on gray bars, never cut off): a preview the tools tell of, where there is one (Instagram, Reddit, boorus, YouTube and more, videos included), else the picture itself. Pictures are fetched once through the job's proxy, kept at 720 px (clips at 480 lines), and fetched again if they failed; a downloaded file's are made from the file itself (a frame of a video), with nothing fetched. Tapping the title copies the page's link; under it, a tag line says with which tool, from which site and on which profile.
- **Previews.** Resting the mouse on a video in the grid, or on a phone swiping sideways across it, plays a few short clips from across it, one after another. A dot over the picture stands for each clip cut so far, played or not (spinning while one is being cut; a ring in the place of one not cut yet): tap one, no swipe needed, to play that clip alone, over and over. dl-ui cuts them small, through the job's proxy, as they're first wanted; a downloaded video's from the file itself, with nothing fetched. A video whose server can't send part of it has none.
- **A stage at a time, each shown as it comes:** a job's files are listed (one run of its tool; gallery-dl's come into the file picker as they're found, to choose from at once), then their sizes are found (gallery-dl's meanwhile), a part of the files at a time, two parts at once, so that other jobs' go between a big job's (four jobs' listings and four parts at a time; running jobs' before paused ones', and a job whose file picker is open first; a job in line for its listing says so). Once no job's files or sizes are being found, the files shown first in every order get their pictures, then their videos' first clips, in the background. What you look at always comes first: pictures as you scroll, and above all the video you hover or swipe across last, whose clips go before any other's while pictures wait.
- **While a job runs**, the files it has downloaded are marked as it goes, and the one it is on has a ring of how far it is, where ⚡ would be. Neither can be changed. A new choice applies at once: the tool starts over with it, and an interrupted file resumes. ⚡ (or a double-click) downloads a file next, then the others in their original order.
- **yt-dlp** lists the videos of a playlist or a channel (all of its tabs) quickly, then extracts each video for its size in the chosen quality: a few seconds per video, in the background.
- **gallery-dl** lists every file under the name it will be saved as, so same-named files of different posts are told apart. Sizes come from the files' servers, a few a second, and a server that doesn't answer is let be a while before it's asked again.
- **megatools** lists a MEGA folder's files at once, in its folders, with their sizes as MEGA's apps show them (*48.8 KiB*: about, till they're downloaded); a file link's one file, without its size. Two files of the same name in one folder are both listed, and saved as megatools numbers them (`name (1).ext`). A file stopped midway carries on where it was. MEGA limits how much it sends without an account (its transfer quota): megatools waits and tries again by itself, as the card says.
- **A completed job's files** are listed from what it downloaded, at once, with nothing fetched (its profile may be gone): as big as they are on disk, and those its site didn't have. The two arrows look for new ones on its site, as for any job.
- **Downloaded files** are marked and can't be deselected. gallery-dl and megatools also recognize files that are in the downloads folder already. One deleted (or moved away) since is no longer marked as the file picker opens: choose it to download it again. Files that a tool's own post-processing moves (`--exec` in its config) stay marked.
- **Playing.** A downloaded file, tapped (or Enter on it), plays over the file picker as the browser does it: a video or music in its own player, a picture as big as fits, whatever the browser can play (Chrome plays `.mkv`, say). The others downloaded, as they're shown, come with ←/→, a swipe sideways or the arrows at its sides; ✕, Esc or back close it. A file that's none of these, or that the browser can't play, says so.
- **Unavailable files**, which the site no longer has, are grayed out with why (*404 Not Found*, *Video unavailable*, *Taken down*) and can't be chosen.
- **What's shown:** the button beside **Save** says how many files are shown (*All 120 files*, *25 of 120 shown*) and opens an eye for each kind of file, with how many there are, for every job: **Completed** and **Unavailable**, **Selected** and **Unselected**, **No Thumbnail** (no picture downloaded yet: hidden, each shows up as its picture comes) and **No Preview** (no clips to play, as pictures have none). Hide **No Preview**, and a gallery shows its videos alone.
- **Save** says how many files are chosen and how big they are (*Save 37 files · 4.2 GB*; *4.2 GB+* while some sizes aren't known). Saving none asks first.
- **Back closes it.** On a phone, the back button (or gesture) closes the player, then the file picker, as it does the log and Settings, rather than leave dl-ui. With a choice not saved, closing it any way asks first.
- **More files later.** A finished job shows its files as it is; choosing files it doesn't have, **Download 3 more** gets them at once.
- **New files on the same link.** The two arrows at the left of the file picker's header list a job's files again at once, and turn until the new ones are shown. The clock after them says when they were last listed (*Synced: 4:19 PM*) and sets how often that job's files are listed again by themselves (*Refresh:*), after everything else: never (as every job's are at first), every 6 or 12 hours, every day or every week; it's blue while they are. New files come at the end, marked *new*, and then their sizes are looked up (theirs alone: the others' aren't looked up again): chosen if all of a waiting or running job's are, and not for a finished job, whose card says how many (*3 new*) until a choice is saved. Removing a job that looks for new files (from its card, or with **Clear done**) asks first; removing others doesn't, as their files stay.
- **curl** downloads are single files: they can be paused and resumed, but have nothing to choose. Once one is saved, its file picker has it, to play; its order, filter, eyes and refresh are off. A ⚠ at the status icon's corner marks one that can't resume (its server can't send part of a file, or names it): paused, it starts over, and a file the server names keeps what it had as `<name>.partial.<time>`. yt-dlp and gallery-dl downloads get it too once a file of theirs had to start over. A link that stops working after a while, as its server decides, can't be told: pause such a download only while its link works.

## Development

You need [uv] and curl; for MEGA's links, megatools, built as the image builds it: `sh docker/megatools.sh ~/megatools`, then `~/megatools/usr/bin` in your `PATH` (its tests are skipped without it).

```sh
uv sync
DLUI_AUTH=none DLUI_CONFIG_DIR=data/config DLUI_DOWNLOAD_DIR=data/downloads uv run dlui
# then open http://localhost:8080

uv run pytest                                      # unit and integration tests, offline
uv run ruff check . && uv run ruff format --check .
uv run --with playwright python scripts/screenshots.py   # regenerate the screenshots (uses Google Chrome)
```

**Integration tests.** These run the real yt-dlp, gallery-dl, megatools and curl against a local file server (megatools: a stand-in for MEGA, encrypting files as MEGA does), through a local SOCKS5 proxy. The test host name can only be resolved by the proxy, so a download only succeeds when a tool genuinely uses it.

**Releasing.** Set the version in `pyproject.toml` (then run `uv lock`), commit, and push an annotated tag, e.g. `git tag -a v1.1 -m "What changed" && git push origin v1.1`. CI publishes the `1.1` and `latest` images, and a GitHub release with the tag's message as its notes.

**Adding a downloader.** Subclass `dlui.downloaders.Downloader` (see `src/dlui/downloaders/curl.py` for a compact example) and register it in `registry.py`. Alternatively, ship it as a separate package that exposes the class under the `dlui.downloaders` entry-point group.

The design is described in [docs/PLAN.md](docs/PLAN.md); progress and ideas are tracked in [docs/GOALS.md](docs/GOALS.md).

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
