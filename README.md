<p align="center"><img src="src/dlui/web/icon.svg" width="96" alt=""></p>

<h1 align="center">dl-ui</h1>

<p align="center">
  <a href="https://github.com/SaswatPadhi/dl-ui/actions/workflows/ci.yml"><img src="https://github.com/SaswatPadhi/dl-ui/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/SaswatPadhi/dl-ui/actions/workflows/docker.yml"><img src="https://github.com/SaswatPadhi/dl-ui/actions/workflows/docker.yml/badge.svg" alt="Docker"></a>
  <a href="https://github.com/SaswatPadhi/dl-ui/releases/latest"><img src="https://img.shields.io/github/v/release/SaswatPadhi/dl-ui" alt="Release"></a>
</p>

A self-hosted web app that queues links for [yt-dlp], [gallery-dl], [cyberdrop-dl], [megatools] and [curl]: videos, galleries, shared folders, files and open directories, each through the proxy picked for it. It runs in Docker and works in any browser, phones included.

![The add form with detected tools, next to a live download queue](docs/screenshots/overview.webp)

[More screenshots](docs/SCREENSHOTS.md)

## Features

- **1,500+ sites, and any direct link:** yt-dlp for videos and playlists, gallery-dl for galleries, cyberdrop-dl for files shared on Dropbox, Google Drive, OneDrive and the like ([more](#shared-files)), megatools for MEGA, curl for files (HTTP or FTP), and open-dir for open directories (*Index of /* pages, S3 buckets, FTP folders). A link's tool and options can also be set by hand. `example.com/page` works without `https://`.
- **File hosts** (optional): their free downloads, through a real browser in a second container. You solve the captcha in dl-ui, on a phone too ([more](#file-hosts)).
- **Proxy profiles:** SOCKS and HTTP proxies, each with its exit location and its own limits, picked per download or spread across links. The kernel enforces them: a download can connect only to its proxy ([more](#proxy-profiles-security-and-privacy)).
- **File browser:** pick a playlist's, gallery's or folder's files by size, thumbnail and video preview, before or during the download, and check for new ones later. Browse, search and sort what's downloaded the same way, and open it right there: videos, music, pictures, PDFs, pages and text, and what's in zip, 7z and RAR archives, without extracting them. Deleted files stay in a trash for 30 days, or for as long as you choose.
- **Duplicates:** pictures and videos found twice, by how they look, their names or their bytes, before they're downloaded too. Go through them in sets, and clear the extra ones.
- **Retries and resumes:** downloads survive restarts, and wait while the disk is low or MEGA's transfer quota is used up. A failed or slow file is retried on its own without holding up the rest.
- **Phones:** installs to the home screen; light and dark themes. Swipe a download's card left to cancel or remove it, right to pause, resume or retry it.
- **API:** everything the page does, through a JSON [API](docs/API.md).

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
      - ./cache:/cache
      - /path/to/downloads:/downloads
```

Start it with `docker compose up -d`, open `http://<host>:8080`, and sign in as `admin`.

**Or save it as a file,** [`compose.yaml`](compose.yaml), with [`example.env`](example.env) as its `.env`. The password, the downloads folder and any other [setting](#configuration) go in that, and `compose.yaml` stays as it is:

```sh
curl -O https://raw.githubusercontent.com/SaswatPadhi/dl-ui/main/compose.yaml
curl -o .env https://raw.githubusercontent.com/SaswatPadhi/dl-ui/main/example.env
```

It needs Linux 6.0 or later with Landlock (on in Debian, Ubuntu, Fedora, Alpine and TrueNAS SCALE); without it, dl-ui won't start. `latest` is the newest release (also `padhi/dl-ui` on Docker Hub), rebuilt when yt-dlp, gallery-dl, cyberdrop-dl or Firefox release. Update with `docker compose pull && docker compose up -d`.

**One container is all dl-ui needs.** A second one, its browser, is optional: only [file hosts](#file-hosts)' downloads go through it.

**Behind a reverse proxy:** serve it at a host's root, or under a subpath with `DLUI_BASE_PATH=/dl-ui` (the proxy may keep or strip the prefix). A reverse proxy on another machine or container must be in `DLUI_TRUSTED_PROXIES` (`172.16.0.0/12` for Docker's networks) for its forwarded headers to count.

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

On a port other than 443 (`https://example.com:8443`), the `Host` header must keep the port, or sign-in is refused.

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
| `DLUI_PROXY_TEST_URL` | [GeoJS] | What a profile's **Test** fetches, to show where it exits. A [file host](#file-hosts)'s browser gets its time zone from there. |
| `DLUI_LOG_LEVEL` | `info` | How much the server log says (`docker compose logs`). |
| `DOCKER_UID` / `DOCKER_GID` | `12345` / `23456` | User and group that run dl-ui and own its files (see [padhihomelab/alpine-base]). |
| `UMASK` | `022` | Permissions of new files. |
| `TZ` | `UTC` | Time zone. |

**Folders.** Mount all three; otherwise Docker keeps them in hidden volumes that are easily lost (dl-ui warns about it).

- `/downloads`: yt-dlp's files by site and uploader, gallery-dl's by site, curl's by host, megatools' under `mega/`, shared folders' as `<host>/<folder> [<ID>]/<path>`, open directories' as `<host>/<path>`.
- `/cache`: thumbnails and previews, which dl-ui can make again. The hidden `.dl-ui` folder that 3.9 kept in `/downloads` is moved here once something is mounted.
- `/config`: the database, logs and caches. These can be added by hand:
  - **Cookies**, picked per download: `cookies/*.txt`
  - **The tools' [config files](#config-files):** `yt-dlp/config`, `gallery-dl/config.json`, `cyberdrop-dl/config.yaml`, `megatools/megarc`, `curl/curlrc` (cyberdrop-dl's and open-dir's downloads too), `file-host/config` and `open-dir/config`
  - **Plugins:** `yt-dlp/plugins`, `gallery-dl/plugins` and `cyberdrop-dl/plugins` ([more](docs/DEVELOPMENT.md#plugins)), and `file-host/plugins` ([file hosts](#file-hosts))

## Config files

A download goes by its tool's config file (*GLOBAL*), then by its proxy profile's own, then by its own options, each over the last. Settings edits both files (*Config*, on each tool):

- **A file is saved once its tool takes it:** the tool is run on it, without a network, and says what's wrong and where. One that's edited on disk, or that an update of the tool no longer takes, is marked on Settings' button: downloads that go by it wait, and go on once it's right.
- **A profile's** is for its downloads alone, and can do without *GLOBAL*. On disk, it's `profiles/<its ID>/yt-dlp/config`, say; it's deleted with the profile.
- **Lines are marked** that may tell a site who you are (a login, cookies, a Referer), by their options' names, and those that do nothing: where dl-ui sets that itself (the proxy, where files go), and where gallery-dl or megatools doesn't seem to have such a setting, as those two don't say so.
- **dl-ui writes each tool's *GLOBAL*** where there's none, again once it's deleted: with its own defaults (1080p, MP4, say), or a setting to uncomment.

## Shared files

cyberdrop-dl lists what's behind a link to a shared file or folder, subfolders included, and curl downloads what's chosen of it: it resumes, keeps to speed limits and goes through its proxy as any other download does.

- **Auto** gives it the sites it's best at (Dropbox, Google Drive and Photos, OneDrive, pCloud and MediaFire among them), and [those][cyberdrop-dl-sites] that no other tool knows. A link it has nothing for goes to the next tool.
- **Left out:** streams, and files that come encrypted, which a link alone doesn't get. The log says how many.
- **A password** is one of its link's options, or goes in the link (`?password=...`), as cyberdrop-dl takes it.

## Open directories

- **Auto:** a link to a folder (ending with `/`) that no site's tool claims goes to open-dir; if the page isn't a listing, yt-dlp takes it. Other unclaimed links go to curl, which asks the server first: a folder goes to open-dir.
- **Listings:** *Index of /* pages (Apache, nginx, lighttpd, LiteSpeed, Python, Node, rclone, Tomcat, Jetty, IIS), Caddy and miniserve, similar pages of their own, and S3 buckets (MinIO, R2, B2, Google Cloud Storage; `?prefix=` for a folder), subfolders included. A link's credentials (`user:password@`) go to its host alone, never on a command line.
- **FTP and FTPS:** folders (ending with `/`) go to open-dir (`MLSD`, or `LIST`), files by name to curl; other links are checked when added. `ftp://` uses TLS when the server offers it, and the *FTP TLS* option can require it; `ftps://` uses it from the start. Video previews come in parts (`REST`), before the download. Passive mode only; HTTP proxies are tunneled (`CONNECT`). No SFTP.
- **Files:** one at a time, as `<name>.<tag>.part` until complete (cancelled or removed, then added again, the same link resumes it). A file already there counts as downloaded, unless its size differs: then the new one is numbered.

## File hosts

**Optional.** These downloads need a second container, dl-ui's [browser](docs/BROWSER.md); everything else works without it.

A host's free download takes a countdown, a captcha, then a link that works once. The browser goes through those pages, and you solve the captcha where dl-ui is open, on a phone too; then the file downloads by itself. No account and no solving service.

- **Each host is a plugin** of your own; dl-ui comes with none. It's a small JSON file, `/config/file-host/plugins/<host>.json`, that says which links are the host's and what to press on its pages ([how to write one](docs/BROWSER.md#plugins)). That folder can be one of yours, mounted there, read-only too. Settings lists those loaded, and edits them all (*Config*, on the *file-host* tool); one that's changed is taken as it is at once.
- **Solve** (its puzzle piece) is on a download's card once it's its turn: most hosts let an address have one free download at a time (a plugin can say more: `parallel`), and want a wait between two. Each proxy profile has its own turns and waits. Close its window, and the browser stays open for 3 minutes, for you to come back to. Where a host mostly asks for nothing, its plugin can say so (`alone`): its downloads start by themselves, and have Solve only if a captcha comes all the same.
- **Inspect**, a chip beside the download's tool while its browser is open, shows the page in that browser, live: to see what it's at, sharper or taking less data, as you choose. It says what the plugin is doing, and outlines that on the page. Once a captcha comes, or the plugin gets stuck, the window is yours to click and type in; after a captcha, the plugin goes on.
- **Take over** (✋): where a host's page isn't as its plugin says, its browser waits for you, 5 minutes at first (`wait-if-stuck`, in *file-host*'s config), and for as long as you have it open. What you did can be added to the plugin after (*Review plugin*). Its window is Inspect's, and your clicks, scrolling and typing go to the browser; on a phone, a tap clicks, a drag scrolls (a flick keeps it scrolling), a pinch zooms, and a tap on a text field brings up the keyboard. Once it has the file's link, the file downloads as ever.
- **A host with no plugin** says *No plugin*: take over (✋), and download its file by hand, once. dl-ui learns the steps from what you did, without the ads. It outlines the page's countdown, and asks about what may be a download limit or a removed file. **Review plugin**, on the download's card, shows them, and merging makes them that host's plugin. If it took a click for something else than it was, say so there: it's tried at once on what was recorded, without asking the host ([more](docs/BROWSER.md#by-hand)). Any link that no tool can download gets this, as dl-ui can't tell a file host from another page.
- **Improve plugin,** on the card of a download that a plugin did by itself, shows what could be better in it, as that download showed: to be merged, edited or ignored.
- **When a host changes its pages,** a download that nobody takes over fails, and the card has the page to download: what its plugin is mended by.

### Adding the browser

Save [`compose.browser.yaml`](compose.browser.yaml) beside `compose.yaml` as `compose.override.yaml`, which Docker Compose adds to it by itself; or copy what's in it into a compose file of your own. It's for Intel and AMD processors alone. The image is on Docker Hub too, `padhi/dl-ui-browser`; a release's tag says its dl-ui and its Firefox (`3.8_162.0.2`).

```sh
curl -o compose.override.yaml https://raw.githubusercontent.com/SaswatPadhi/dl-ui/main/compose.browser.yaml
```

```yaml
services:
  dl-ui:
    # as in compose.yaml, plus:
    volumes:
      - browser:/run/dl-ui-browser

  # optional: for file hosts alone
  browser:
    image: ghcr.io/saswatpadhi/dl-ui-browser
    restart: unless-stopped
    network_mode: none
    # leave these two lines out if the host has no IPv6
    sysctls:
      net.ipv6.conf.all.disable_ipv6: 1
    read_only: true
    tmpfs:
      - /tmp:noexec,nosuid,nodev,mode=1777,size=16m
      - /runs:noexec,nosuid,nodev,mode=1777,size=2g
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    pids_limit: 2048
    # about 750 MB for each browser open at once
    mem_limit: 2500m
    volumes:
      - browser:/run/dl-ui-browser:ro

volumes:
  browser:
```

After `docker compose up -d`, Settings has *file-host*'s version, with its browser's and its Firefox's. Update both images together: Settings says so if one is too old for the other. At rest, the browser's container is one small Python process. Where Docker goes by SELinux (Fedora's can be told to), the two only talk if both services have the same label: `security_opt: ["label=level:s0:c100,c200"]`. That hasn't been tried.

## Proxy profiles, security and privacy

Add profiles in **Settings** (the sliders icon): a name, a proxy URL (`socks5h://`, `http://` or `https://`, with an optional `user:password@`), a color and an icon. The starred one is the default. While Settings or the link box's menu shows them, each profile is checked every 5 seconds: a green or red dot, and in Settings where it exits. Its window button opens a browser through it, to see how sites answer there and what a page can tell of it. A download goes through its profile whatever the tools' own settings say.

- **Kernel-enforced:** each download runs in a jail enforced by Linux. Through a proxy, it can connect to that proxy alone and can't look up names itself, so neither the IP address nor DNS lookups leak. Direct, it reaches the Internet alone: not dl-ui, the LAN or other local services (a pasted link to a LAN server still works). Anything else is blocked, and the download stops, saying why.
- **Profiles kept apart:** each has its own cookies and site data, and a proxy's password goes to no other download. The tools can't read dl-ui's database or other profiles' cookies, and can write only to the downloads folder and their own, nor get dl-ui to write elsewhere through a symlink.
- **Defaults:** sign-in required, revocable API tokens, a non-root user, and pages that load nothing from other sites.
- **No telemetry**, in dl-ui or the tools. The only request dl-ui makes on its own is to ask whether a bug that a plugin names is fixed ([more](docs/DEVELOPMENT.md#plugins)).

**Direct** (no proxy) is red. For isolation that doesn't depend on dl-ui, give it a network whose only way out is a VPN or proxy ([recipes](#isolation-by-the-network)).

<details>
<summary><b>Tips:</b> <code>socks5h</code>, a proxy on the Docker host, live streams</summary>

- **Use `socks5h://`**, so the proxy looks up host names; `socks5://` is refused.
- **A proxy on the Docker host:** add `extra_hosts: ["host.docker.internal:host-gateway"]` to the service, and use `socks5h://host.docker.internal:1080`. The proxy must listen on the Docker bridge (e.g. `ssh -N -D 172.17.0.1:1080 user@server`); one that listens only on `127.0.0.1` needs `network_mode: host` and `socks5h://127.0.0.1:1080`.
- **An `https://` proxy given by name** needs an `extra_hosts` entry too: downloads can't look up names themselves.
- **Live streams** need an `http://` profile, or Direct: FFmpeg, which records them, can't use other proxies, and dl-ui stops it rather than let it bypass them.

</details>

### Isolation by the network

<details>
<summary><b>Recipes:</b> one VPN for everything, or only through proxies</summary>

**One VPN for everything:** dl-ui in a [gluetun] container's network. Everything goes through the VPN, and gluetun's firewall blocks the rest, even if the tunnel drops. Direct then means "through the VPN".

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

**Only through proxies:** dl-ui on an internal network whose only way out is a proxy (here gluetun's, as the profile `http://vpn:8888`); Direct can't work. The page is served through a reverse proxy on both networks. Docker 26.0 or later is needed: older versions let DNS lookups out of internal networks (CVE-2024-29018).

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

---

dl-ui is released under the [MIT license](LICENSE); to build, test or extend it, see [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

[curl]: https://curl.se
[cyberdrop-dl]: https://github.com/Cyberdrop-DL/cyberdrop-dl
[cyberdrop-dl-sites]: https://script-ware.gitbook.io/cyberdrop-dl/reference/supported-websites
[gallery-dl]: https://github.com/mikf/gallery-dl
[GeoJS]: https://www.geojs.io
[gluetun]: https://github.com/qdm12/gluetun
[megatools]: https://xff.cz/megatools/
[padhihomelab/alpine-base]: https://github.com/padhi-homelab/docker_alpine-base
[yt-dlp]: https://github.com/yt-dlp/yt-dlp
