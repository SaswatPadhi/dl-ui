# dl-ui goals

What dl-ui is for, the rules it keeps, and the decisions behind it, a line each. How it works is in [PLAN.md](PLAN.md), the API in [API.md](API.md); the story behind each decision is in git's history.

## What it's for

Downloading from the web to a home server, from a phone as easily as from a desktop, without leaking who's asking.

- Paste links: dl-ui picks the tool (yt-dlp, gallery-dl, cyberdrop-dl, megatools, curl, open-dir; its own browser, for file hosts) and a proxy profile, and a live queue follows.
- Choose a playlist's, gallery's or folder's files, before or while they download; pause anything; get a channel's new files as they come.
- Look through the downloads, play them, delete and restore them, in the same window as a download's files.
- Nothing leaks: every connection a download makes goes through its profile, as the kernel keeps it.

## Rules

- **Simple to run.** One container, two volumes, sensible defaults. (A browser, for file hosts and sites' checks for bots, is a container more, for who wants it.)
- **Few taps.** Essentials visible with their defaults, exceptions a tap away, no pagination.
- **Precise and concise.** Each control says what it does, in as few words as it takes.
- **Secure by default.** Sign-in required, unprivileged, every tool jailed.
- **Modular.** A tool is one Python class; every profile works with every tool.
- **dl-ui itself connects nowhere.** What goes on the network goes through a jailed process (a tool, curl, the relay FFmpeg reads from), through the job's profile.
- **No wasted work.** Nothing fetched twice, or unasked (but pictures and first clips, ahead of time: *Prefetch*). A picture or clip begun is finished, unless its file is deleted, its job's route changes or it's stopped.
- **The disk is the truth.** Nothing is locked: a file deleted anywhere is deleted for its download.
- **Nothing deleted unasked.** Deleting moves to the trash (30 days); an unfinished download's partial files are held as it's removed (7 days).
- **Groups, when they come:** no drag-and-drop, never "ungroup", no group of one.
- **Plugins stay outside.** The tools' plugins live in `/config`, not the repo, unless one is big.
- **One branch.** Commits go to `main`, split by what they do; the owner tags releases.

## Releases

| | |
|---|---|
| 1.0 | The queue, proxy profiles, the page, Docker, sign-in, retries, choosing files |
| 1.1 | Pause All holds downloads; free space; a form and cards sized for a phone |
| 1.2 | Pictures from sites' previews; finished jobs' files; browsers to present as; round robin; speed limits |
| 1.3 | Steadier downloads: ones that can't resume say so; limits kept by the tools |
| 1.4 | Progress over every run; pictures ahead of time; videos' clips |
| 1.5 | A stage at a time; the file picker on a phone; new files on the same link |
| 1.6 | The server log and running tasks; gentler lookups; files shown as they're found |
| 1.7 | New files by choice, each job its own interval |
| 2.0 | Playing what's downloaded |
| 2.1 | Rough edges |
| 2.2 | MEGA |
| 2.5 | The killswitch: the tools' jail |
| 2.6 | The download folder; the viewer shows PDFs, pages and text |
| 2.7 | The tools your way: Auto's preference, the user's plugins |
| 2.8 | The queue your way: hidden jobs; a title opens its files |
| 2.9 | The trash |
| 3.0 | Files that fail on their own; MEGA's previews; Settings' Previews |
| 3.1 | Big galleries |
| 3.2 | A security review and a functional one, fixed |
| 3.3 | Open directories; downloads added again; plugins that bow out |
| 3.4 | The download folder and the file picker, one window; downloads follow the disk |
| 3.5 | Each link's own tool and options; the tools' defaults in Settings |
| 3.6 | FTP and FTPS links; a security review and a functional one, fixed; the code in packages |
| 3.7 | Duplicate review, of the download folder's files too: by their pictures, names, videos' clips and bytes; hashing among the running tasks |
| 3.8 | File hosts, through a browser of dl-ui's own; what dl-ui asks for itself looks like Firefox; a status bar on each card, and nothing left out unsaid; windows that hold thousands of files |
| 3.9 | Files shared on cloud storage and file hosts, with cyberdrop-dl; each site to the tool that's best there; a tab for each profile in the queue; archives open as folders, nothing extracted, before they're downloaded too; files open as they download; a file tapped opens, in a window of its own |

## Next

- **4.0,** in this order:
  1. A file host's browser, live from its card, taken over where its recipe gets stuck.
  2. Recipes learned from what's done by hand: a stuck one mended by how it was got going again, and any new file host's written as it's done once; each change shown as a diff of its recipe, to merge, edit or ignore.
  3. Offline copies of modern pages full of scripts: a page, and those of its site that it links to as many links deep as asked, saved as a folder with all that they loaded, the scripts still running and the links pointing within it, opened apart from dl-ui and never reaching the live web.
  4. Sites that take a tool for a bot, asked again as Firefox, then through dl-ui's browser.
- **Ideas** (nothing promised): per-site proxy rules; a profile's health, and a queue held while it's down; fallback profiles; presets (*Music: m4a, Direct*); subscriptions; a share target, an iOS Shortcut, a bookmarklet; notifications (ntfy, Apprise, a webhook); more tools as plugins (aria2c, spotdl, gdown, wget); cookie files uploaded in Settings.

## Decisions

**Running it**
- **Stack.** Python and FastAPI, a SQLite queue, one subprocess per run, Server-Sent Events, Bootstrap 5.3 and plain ES modules with no build step.
- **Image.** `padhihomelab/alpine-base` (tini, su-exec, `DOCKER_UID`/`DOCKER_GID`), amd64 and arm64, on GHCR and Docker Hub.
- **Releases.** `main` publishes `testing`; a tag `vX.Y` publishes `X.Y` and `latest`, and a GitHub release with the tag's message; rebuilt daily as yt-dlp, gallery-dl, cyberdrop-dl or Firefox change.
- **Volumes are the user's.** `/downloads` is mounted, never made: dl-ui warns about a volume Docker made instead.
- **Fully local pages.** Everything the page loads is vendored (Swagger UI too), under `default-src 'self'`; nothing calls home.
- **One dl-ui per `/config`.** A lock; a second refuses to start.

**The queue**
- **Retries.** As often, and as far apart, as Settings says (3 times, 5 minutes apart, at first; or with no end), unless the error is permanent; 403 is temporary (rate limits); an interrupted run isn't a try.
- **A tab for each profile** with downloads: its speed, its counts, and the buttons for all of them. No tab for everything: the queue's head sums it up.
- **Pause all, Resume all**: every download the tab shows, running ones too; they carry on where they were.
- **Queue order.** Jobs stay where they are, new ones on top; only Sort moves them, a profile's among themselves (by status, when added or saved, name, size or tool, either way), as the file picker's files stay put as they change until an order is chosen. Sort marks the one chosen last, kept by the server, so every device shows the same.
- **Downloads at once.** A setting, overall and per profile, changed while dl-ui runs.
- **One job per link and tool.** Links are the same by the ids yt-dlp's extractors find in them, else by host, path and query without trackers.
- **A new choice restarts the tool**, partial files resuming, rather than a run per file.
- **Stages.** A job's files, then their sizes, then pictures, then clips; a running job's first.
- **Lookups as gentle as a browser.** Sizes asked one at a time, two a second, over one connection; each profile has its own limits.
- **Files as they're found.** A listing's files are shown as it goes.
- **New files by choice.** Each job lists its link again at its own interval (never, by default), set in its card's options.
- **Gone files** (404, 410, removed) fail their download, so that nothing's missing unsaid, but aren't tried again; Retry tries them.
- **Failed files** don't hold up the rest: they're tried again by themselves after it, their download waiting for them; it's failed once they are for good, as it is for files its site no longer has, and for what of its link its tool couldn't get at (a folder, a post). One too slow (under 10 KB/s for a minute) waits its turn.
- **Speed limits kept by the tools**, each download's; moving the overall one moves theirs in proportion.
- **A finished job's files come from disk**, its tool's record of them: nothing fetched.
- **Titles, not links.** A job is named for its playlist, gallery, folder or file; its site for its domain.
- **The links' own options** (a file name, a password, a Referer) are only ever their download's, set as its link is added (its sheet in the form) or from its card; never new downloads' (Settings).
- **Clear done** removes completed and cancelled jobs; failed ones stay.

**The tools**
- **Auto gives each site to the tool that's best there**, however many know it: yt-dlp for videos and sound, cyberdrop-dl where files are shared, else the first in Settings' order (gallery-dl's, for pictures and the videos among them). Which is best is dl-ui's to know, not the user's to list: Settings has exceptions, none at first. Where the pick finds nothing at a link, the next that knows the site does, if it can.
- **Links no site's tool knows.** Direct file links go to curl, MEGA's to megatools, those of file hosts with a plugin to the browser; a folder's link to open-dir on a hunch, yt-dlp if it isn't a listing; any other link to curl on a hunch, yt-dlp if its server says it's a web page (open-dir, a folder's), so that a download link without a file's name is saved as a file, not handed to yt-dlp's generic extractor.
- **Best is the biggest.** yt-dlp merges the best video and audio up to the size chosen, whatever their codecs.
- **gallery-dl's files are their paths**, without the extension, in listings, filters and records alike.
- **curl: one file a job**, its name claimed as it starts (`name (1)` if taken), resumed where the server allows; a link's file saved before completes at once.
- **Shared files with cyberdrop-dl, which only lists**: curl downloads them, so that they resume, keep to limits and go through profiles as all else does, and it can't download what wasn't chosen. Where gallery-dl does as well, that goes first.
- **MEGA with megatools**, built from its signed source with dl-ui's patches (MEGA's quota, its collections); keys, pictures and clips through MEGA's API, in Python.
- **Open directories** with curl and a crawler of dl-ui's own, not wget2: 20 folders deep, 100,000 files, 5,000 folders.
- **File hosts in a real browser**: Mozilla's Firefox as it ships, in a container of its own without a network, new for each download and gone after. The user solves the captchas; no solving service, no premium, nothing faked. Never two downloads of a host at once through a profile, and nothing asked of a host till the user's there, but of one that mostly asks for nothing back (its plugin says so).
- **curl downloads what the browser found**: Firefox stops at the file's request, and curl_cffi makes it, as the same browser would, through the same profile, once.
- **A host is a plugin**, a JSON recipe in `/config`, none of them in the repo, nor any host's name: one that changes needs neither a new dl-ui nor a new image.
- **A site that takes a tool for a bot is asked again as dl-ui's browser asks**: by the same tool, as the same Firefox, so that the site sees two clients at most; then with the cookies that the browser itself was let in with, at the job's own link. For a title and a list of files, and only where the site itself says that it checks who comes. A plain 403 has its tool ask once more as that Firefox, never the browser; what else a site answers, the card says, and the user sees to it. A download goes on so, and isn't tried so for a file on another server. What a site took is that tool's alone, through that profile, till it's turned down (a cookie may say a year, and its site take it for half an hour). A box to tick is ticked by the browser, once; the rest is the user's.
- **Plugins from `/config`**, run in their tools' jails, never in dl-ui; one whose upstream bug is fixed isn't loaded.

**Proxies and security**
- **Sign-in by default.** Session cookies for the page, hashed Bearer tokens for scripts; `DLUI_AUTH=none` only behind a proxy that signs in; a new password signs everyone out.
- **No leaks between profiles.** Each profile has its own caches and cookies; never Direct by mistake (the default, or one in use, can't be deleted).
- **Nothing stands out.** The tools go as their authors ship them, each one more of its users, but at a site that has just turned one down as that; what dl-ui asks for itself is as Firefox asks, its connection too, not a name alone; APIs are asked by plain curl.
- **A killswitch the kernel keeps.** Every process dl-ui starts is jailed (Landlock, seccomp), its connections made by dl-ui to its proxy alone, and none made to it; Linux 6.0 or later.
- **Direct reaches the Internet alone**: not dl-ui, the LAN or a cloud's metadata, but a link's own local host.
- **socks5h, never socks5**, so no name is looked up around the proxy.
- **Never through the tools' links.** dl-ui opens what the tools could swap beneath a folder (`openat2`), never through a link.
- **Pages rebuilt.** A downloaded page or SVG is never served as one; the viewer rebuilds it with nothing that fetches or runs.
- **Forwarded headers** are trusted from this machine alone by default; sign-ins are throttled per client and overall.
- **Colors.** Profiles white on vivid colors (Direct red), tools black on pastel: the route matters more.

**Files**
- **One `/downloads` tree.** gallery-dl's layout; yt-dlp's `<site>/<uploader>/<title> [<id>]`; curl's, cyberdrop-dl's and open-dir's under the host; MEGA's under `mega/`.
- **Pictures and clips with the downloads** (`.dl-ui/<job>`), not in `/config`; gone with their download, or with their file (within 5 minutes, or as it's purged).
- **A picture that's the file is its download**: fetched only if Settings has full images fetched (off at first), and a chosen file's is kept as it.
- **The trash.** Delete moves to `.trash` for 30 days; Restore puts it back; Purge is for good. The download folder's Delete takes what's downloaded alone, downloads going on; a download's own, all of it.
- **Partial files held.** An unfinished download's, as it's removed, for 7 days, hidden beside themselves: the same link carries on from them.
- **Downloads follow the disk.** Watched (inotify, and a sweep for shares): a file deleted anywhere is deleted for its download; put back, it's downloaded again. Nothing is locked.
- **Archives open where they are.** Looked through as folders, nothing extracted. 7-Zip reads them in a jail, its author's own build (a distribution's may leave RAR out), rather than a library in dl-ui's own process: an archive comes from anywhere. Nothing in one can be deleted.
- **Unfinished files hidden.** What the tools are still writing isn't listed or counted, told by name and by what's beside it, so a finished file is never taken for one.
- **Saved** is when a file came (its change time); deleting and restoring it count.

**Previews**
- **Through a relay.** FFmpeg reads a video from a relay of dl-ui's on 127.0.0.1, which fetches parts through the job's profile.
- **Pictures from what the tools tell of**: no site's URLs built in. Kept at 720 px, clips at 480 lines.
- **One limit for each download**: pictures and clips at once, and a random sleep before each request, prefetched or browsed.
- **MEGA's quota.** Clips and frames of MEGA's files not downloaded only with Video clips' *Include MEGA* (on); ahead of time only with Prefetch's *MEGA clips* (off); files' ends only with File ends' *Include MEGA* (off).
- **Files open as they download.** A file still downloading has its end fetched beside it, as much as its format needs (a video's index, an archive's list of files), kept apart from it till it's whole.
- **Pictures before they're asked for.** A downloaded file's picture and clips are made from it at once. The others' pictures come while their proxy profile is idle, a few of each download's in turn; what's made here never holds up what's fetched, nor one profile another.
- **Viewing takes what downloading leaves**: previews' FFmpeg and decoders at the lowest CPU and disk priorities, on one thread; the downloads' files sent as they are, never compressed.
- **A frame for a video without a picture**, grabbed through the relay.

**The page**
- **Essentials visible.** Labels inside controls; options where they belong: new downloads' in Settings, each download's on its card.
- **One window for files.** A download's files, the download folder and the trash: a folder at a time, listed again every second.
- **Playing, the browser's own**: its players and PDF viewer; what it can't show says so.
- **Questions of the page's own** (a `<dialog>`), never `confirm()`.
- **Cancel apart**: at a card's left, its other buttons at its right; Remove (red) in its place once it's finished; Retry only where it can help.
- **Back closes a dialog**, rather than leave dl-ui.
- **Bootstrap's spinners**, nothing turned by hand.
- **Arrows for which way a sort goes**, before its name; a caret only opens a menu.
- **A file's buttons apart**: a tile's in its corners, 🗑 at the top right, ⚡ (or how far it is) at the bottom right; a row's side by side, 🗑 the last, a finger's width apart on a phone; a folder's: 🗑 all of it, ⚡ those chosen in it.
- **Lightning is paused**: a paused download getting files now is a paused one (a yellow ⚡, counted as paused); ▶ resumes all of it, the running tasks' pause stops it. A completed download's ⚡ (a file not chosen till then) runs it again, as a download (blue), till it's completed again.
- **Speeds hold steady**: a download's card keeps its last speed and ETA while a file of it starts (an open directory's, every second or so), 5 s at most; a stall shows none.
