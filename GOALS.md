# dl-ui goals

A living checklist. Claude ticks items off as they land on `main`. Anyone can add ideas under **Ideas**, rough or half-formed. Design details are in [docs/PLAN.md](docs/PLAN.md).

## Principles

- **Simple to run.** One container, two volumes, sensible defaults.
- **Few taps.** Essentials are visible with defaults, and only exceptions take a tap. No pagination.
- **Modular.**
  - A downloader is one Python file.
  - A proxy profile works with every downloader.
- **Private.** It's reached over WireGuard and never exposed to the public internet.

## Milestones

### M0 · Scaffold
- [x] uv project, `src/dlui` package, `dlui` entry point
- [x] ruff + pytest
- [x] GitHub Actions CI

### M1 · Backend + proxy profiles
- [x] SQLite store with migrations (jobs, proxies, settings)
- [x] Downloader plugin interface, option specs and registry
- [x] Plugins: yt-dlp, gallery-dl, curl
- [x] Auto tool detection (offline URL matchers)
- [x] Proxy profiles:
  - [x] Direct plus saved SOCKS5/SOCKS5h/HTTP profiles, with a default
  - [x] Mapped to each tool's own proxy flag
  - [x] Proxy environment variables scrubbed from child processes
- [x] Profile **Test**: exit IP and latency
- [x] Runner: subprocess, live progress parsing, logs, cancel
- [x] Worker pool: pause/resume, restart recovery, disk guard
- [x] REST API + SSE
- [x] Host/Origin checks; optional password
- [x] Integration tests: every tool through a local SOCKS5 proxy (remote DNS, auth)

### M2 · Web UI
- [x] Dense single page: form and queue side by side on desktop, stacked on a phone
- [x] Live detected-tool chips; essential options inline with defaults (shown for the detected tools); advanced behind one tap
- [x] Remember last choices (tool, proxy, options)
- [x] Live queue via SSE: progress, cancel, retry (with another tool/proxy), remove, clear finished
- [x] Log viewer
- [x] Settings: proxy profiles (add/edit/delete/default/test) and tool versions
- [x] Light/dark/auto theme

### M3 · Docker
- [x] Multi-stage Dockerfile: Python 3.14, Deno, ffmpeg, curl, tini
- [x] Entrypoint with PUID/PGID/UMASK
- [x] compose.yaml with `host.docker.internal`; host-networking variant documented
- [x] GHCR publishing for amd64 + arm64
- [x] Daily refresh when yt-dlp or gallery-dl releases
- [x] Container smoke test in CI

### M4 · Hardening
- [ ] Per-tool concurrency limits
- [ ] Log retention / pruning (logs go with their job; orphans are removed at startup)
- [ ] Proxy credentials passed via per-job 0600 config files instead of argv
- [ ] Remove job + delete its files (with confirmation)

## Ideas

Brainstorm freely. Nothing here is committed to yet.

**Proxies**
- **Per-site proxy rules**, e.g. `instagram.com → Home SSH`, with an "Auto" choice in the Via picker.
- **Proxy health dot** next to each profile (periodic Test), plus a "refuse to start if the proxy is down" switch.
- **Proxy chains / failover:** try profile A, fall back to B.

**Presets and automation**
- **Presets**, e.g. "Music → audio-only m4a into /downloads/music via Direct".
- **Subscriptions:** re-check a channel, playlist or gallery on a schedule. Download archives make this cheap.

**Phone and outside access**
- **"Share to dl-ui"** (Android PWA share target); an iOS Shortcut using the API; a bookmarklet.
- **Browse and download finished files from the UI**, handy when away from home.

**More tools and settings**
- **Notifications** via ntfy, Apprise or a webhook.
- **More tools as plugins:** aria2c, spotdl, wget.
- **Cookie file upload** in Settings.
- **Per-domain tool rules** for Auto.

## Decision log

- **2026-11-30: stack.** Python + FastAPI, SQLite queue, subprocess per job, SSE, Bootstrap 5.3 with vanilla JS, Docker on GHCR.
- **2026-11-30: access.** WireGuard only, never public. The built-in password is optional and off by default.
- **2026-11-30: file layout.** One shared `/downloads` tree. gallery-dl keeps its own layout; yt-dlp mirrors it with `<site>/<uploader>/`, and curl uses `<host>/`.
- **2026-11-30: workflow.** Commit straight to `main`; this file tracks progress.
- **2026-11-30: UI and proxies.** Dense UI, with essentials visible and exceptions behind a tap. Proxy profiles (SOCKS5/5h/HTTP, host-reachable) are a core feature.
- **2026-11-30: Auto mode on phones.** The form shows option controls only for the tools detected in the pasted links, with a one-line summary of the defaults when the box is empty. This keeps the queue visible on a phone.
- **2026-11-30: Clear done.** It removes completed and cancelled jobs. Failed ones stay until they're retried or removed.
