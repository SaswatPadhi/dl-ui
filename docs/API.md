# dl-ui API

Everything the web UI does goes through a JSON API under `/api`, which scripts and shortcuts can use too. A running dl-ui also serves interactive documentation at `/docs`, once you're signed in.

- [Authentication](#authentication)
- [Adding downloads](#adding-downloads)
- [Jobs](#jobs)
- [Choosing files](#choosing-files)
- [File hosts' captchas](#file-hosts-captchas)
- [The download folder](#the-download-folder)
- [Queue and settings](#queue-and-settings)
- [Proxy profiles](#proxy-profiles)
- [Server log and running tasks](#server-log-and-running-tasks)
- [Live updates](#live-updates)
- [Errors](#errors)

## Authentication

Create a token under **Settings → API tokens** (it's shown once) and send it with each request:

```sh
curl -H "Authorization: Bearer $DLUI_TOKEN" https://example.com/dl-ui/api/jobs
```

- **Paths** are under dl-ui's base path, if it has one (`DLUI_BASE_PATH`): `https://example.com/dl-ui/api/…`.
- **Tokens** can do anything but manage tokens and sign-ins, which takes signing in to the web UI, so a leaked token can't make more, or sign you out. Revoke one in Settings.
- **With `DLUI_AUTH=none`**, no token is needed.
- **Other sites** can't use your session: a request a browser sends from another site is refused, and the answer says which host it named (behind a reverse proxy that drops the port, see the README).
- **A new password** signs everyone out as dl-ui starts.

| Endpoint | What it does |
|---|---|
| `GET /api/health` | `{"ok": true, "version": "3.9"}`, signed in or not |
| `GET /api/auth/status` | whether sign-in is on, and who's asking (`via`: `session` or `token`) |
| `POST /api/auth/login`, `POST /api/auth/logout` | sign in (`{"username", "password"}`: a session cookie) and out |
| `GET /api/auth/tokens`, `POST /api/auth/tokens`, `DELETE /api/auth/tokens/{id}` | list, create (`{"name": "iOS Shortcut"}`: the answer has the token, once) and revoke tokens; signed in only |
| `GET /api/auth/sessions`, `DELETE /api/auth/sessions/{id}`, `DELETE /api/auth/sessions` | where dl-ui is signed in (`id`, `user_agent`, `created_at`, `last_seen_at`, `current`: this browser), signing one out, or all but this one (`{"ended": 2}`); signed in only |

## Adding downloads

`POST /api/jobs` adds one or more links, and answers `201` with the new jobs. New jobs go on top of the queue; they start oldest first.

- **A line with several links** separated by spaces is that many links; any other line is one link.
- **A link** is an `http://`, `https://`, `ftp://` or `ftps://` one. One without its scheme, a host and a path (`example.com/page`) or a host beginning with `www.`, is taken as `https://`, or `http://` for an IP address or `localhost`; anything else is refused (`422`), as a file's name is (`file.txt`), or an `sftp://` link. `POST /api/resolve` takes them so too, answering each as it was asked.
- **The same link twice** is added once, and a link already in the queue with the same tool is left out, written either way: `youtu.be/ID` is `youtube.com/watch?v=ID`, and share links' `?si=` and `utm_…` don't count (two videos of one playlist are two links). `409` if that leaves none. A link that a failed job of the same tool has files of is added, but its job fails as it starts, until the failed one is removed.
- **A link its tool can't take** (a MEGA link that isn't to a file or a folder, say) is refused with `422`, saying why, and none of them is added.

```sh
curl -H "Authorization: Bearer $DLUI_TOKEN" -H 'Content-Type: application/json' \
     -d '{"url": "https://www.youtube.com/watch?v=…", "proxy": "home-ssh"}' \
     https://example.com/dl-ui/api/jobs
```

| Field | Default | What it is |
|---|---|---|
| `url` or `urls` | | a link, or a list of up to 500; links on one line with spaces between them are each one, and a link with spaces in it has them as `%20` |
| `tool` | `auto` | `ytdlp`, `gallerydl`, `cyberdl` (cyberdrop-dl), `megatools`, `filehost`, `curl` or `opendir`; `auto` picks one for each link (of those that know its site, the best there: if it finds nothing at the link, the next that does takes the job over; for a link to a folder that no site's tool claims, `opendir`: if its page isn't a listing, the tool it would pick next takes the job over, with its options as given, and the job's `tool` says so; for another link no site claims, `curl`, whose server is asked as the job is added: if it's a web page, `ytdlp` takes it over, or `opendir` for a page at a folder's link) |
| `options` | | each tool's, by its id: `{"ytdlp": {"quality": "720"}}`; with a `tool` given, its own alone: `{"quality": "720"}` |
| `proxy` | the default profile | a profile's id, `direct`, `round-robin` (every profile in turn, Direct first) or `round-robin-proxied` (all but Direct) |
| `cookies` | none | the name of a cookies file in `/config/cookies` |
| `paused` | `false` | add them paused: their files are listed, to choose from, and they start once resumed |
| `refresh_hours` | `0` | look for new files: their files are listed again so many hours apart (as `PATCH /api/jobs/{id}` sets), a year (8760) at most; `0`: never |
| `own` | | a link's own `tool` and `options`, by link, over the request's (as the add form's sheet for a link sets them): `{"https://…": {"tool": "gallerydl", "options": {"gallerydl": {"range": "1-5"}}}}`; its options over the request's, option by option, flat for its own tool too; without a `tool`, the request's. A file name (curl's `filename`) goes with one link: each its own, never one for several |

Each tool's options, as `GET /api/tools` lists them:

| Tool | Options |
|---|---|
| `ytdlp` | `quality` (`best`, `2160`, `1440`, `1080`, `720`, `480` or `audio`), `container` (`mp4`, `mkv`, `webm`), `audio_format` (`m4a`, `mp3`, `opus`, `flac`), `subtitles`, `sub_langs` (`en.*,de`), `auto_subs` (the site's automatic ones too, for languages with no others; `true`), `embed_metadata` (`true`), `embed_thumbnail` (`true`; not into `webm`), `cut_sponsor`, `cut_selfpromo`, `cut_interaction` (SponsorBlock's segments of each, cut out: paid promotions, unpaid self-promotion, reminders to like or subscribe), `rate_limit` |
| `gallerydl` | `password` (a protected folder's or album's: Gofile, Koofr, Filester, Chevereto sites; as gallery-dl's `--password` gives it, in a file of its own, never on its command line or in the log), `rate_limit` |
| `cyberdl` | `password` (a protected file's or folder's; never on a command line or in the log; one in the link, as `?password=...`, becomes it), `rate_limit` |
| `curl` | `filename`, `referer`, `ftp_tls`, `rate_limit` |
| `filehost` | `filename`, `rate_limit` (as each run starts: one under way keeps its own) |
| `opendir` | `depth`, `files`, `folders` (how far its listing goes), `ftp_tls`, `rate_limit` |

`rate_limit` is a download's own speed limit, such as `"5M"` or `"500k"`, up to `"1024G"` (on the page, `filehost`'s, `opendir`'s and `cyberdl`'s follow curl's in Settings: an option's `follows`, in `GET /api/tools`). `ftp_tls` is an FTP link's TLS: `offered` (TLS if the server offers it, any certificate), `required` (its certificate checked) or `any` (required, any certificate); an `ftps://` link has it from the start, its certificate checked unless `any`. curl saves to `<host>/<file>`; a name taken already is `<file> (1)`, and so on, never another job's file. A file on disk already is skipped, whichever the tool; a playlist's link gets its videos (to choose from), a video's link inside a playlist the video alone; gallery-dl goes into a folder's subfolders, always (`recursive`). Options from before 3.4 are still taken, as those that took their place: yt-dlp's `embed` as both `embed_…`, `sponsorblock` as `cut_sponsor`; yt-dlp's `playlist` and `archive`, gallery-dl's `range`, `images_only` and `archive`, and curl's `user_agent` (the browser chosen, `agent`, is curl's too) are left out.

## Jobs

| Endpoint | What it does |
|---|---|
| `GET /api/jobs` | all jobs, top of the queue first |
| `GET /api/jobs/{id}` | one job, with all of its downloaded files |
| `PATCH /api/jobs/{id}` | change its own settings: `{"refresh_hours": 24}`, its files listed again so many hours apart (its card's options offer 6, 12, 24 and 168; a year, 8760, at most), after everything else, for new ones; `0`, as at first: never (curl's single files: `409`, nothing new to find). `{"hidden": true}`: hidden from the queue (it goes on as it was), `false`: shown again. `{"options": {...}}`: its tool's options, all of them, as its card's options have them (`422` if its tool doesn't take them): its runs' from now on, a running one's tool running again with them (but an open directory's `depth`, `files` and `folders`, which its listing alone goes by); its files are listed again for those and gallery-dl's `password`, and looked up again for yt-dlp's `quality` and `container`, which their sizes go by |
| `GET /api/jobs/{id}/folder` | `{"path"}`: the download folder's folder holding its downloaded files (`""`: the top), as the card's folder button opens it; `404` while it has none |
| `GET /api/jobs/{id}/log?tail=500` | its log's last lines (up to 20,000), as text: each run of its tool, with when it began and ended; `X-Log-Cut: 1` when there are more. `?whole=true`: all of it, as a file to save |
| `POST /api/jobs/{id}/pause` | pause it: a running one stops, keeping what it has; a finished one re-opens |
| `POST /api/jobs/{id}/resume` | queue it again: a paused one, for all of its chosen files. One getting files asked for now (`stats.grab`) goes on with the rest once those are in: running, at once (nothing stops); waiting its turn, with those first as it runs (`stats.first`), ahead of the downloads waiting still |
| `POST /api/jobs/{id}/next` | a waiting job starts next (one waiting to be retried, now; one that waits for its profile's MEGA quota too: once its data comes, so do the others that wait there); `409` for others |
| `POST /api/jobs/{id}/cancel` | cancel a queued, running or paused job |
| `POST /api/jobs/{id}/retry` | retry a finished job, or one waiting to be retried; with `{"tool", "proxy", "options"}`, another way |
| `DELETE /api/jobs/{id}` | remove it: its log, pictures and clips go, and what its files were said not to be copies of; the partial files it left of files it didn't finish are held for 7 days, hidden beside where they were (`.dl-ui-held-<token>`), for a job of the same link and tool to carry on from, then deleted; a finished one's are deleted at once (but those another job may use yet are left as they are: one of the same link and tool, or with that file listed and not downloaded); its downloaded files stay |
| `POST /api/jobs/pause` | pause the downloads waiting or running, those waiting first (so that none starts as the others stop), each as its own `pause` does: all but hidden ones, or `{"ids": [...]}`; one getting files asked for now (`stats.grab`) goes on. Answers `{"paused": [ids]}` (a tab's **Pause all**) |
| `POST /api/jobs/resume` | resume the paused downloads (those getting files asked for now too, the rest with them), each as its own `resume` does, all but hidden ones or `ids`; and the queue, if it's held. Answers `{"resumed": [ids]}` (a tab's **Resume all**) |
| `POST /api/jobs/clear` | remove the completed and cancelled jobs, all of them or of `{"ids": [...]}` (but hidden ones), as `DELETE` does |
| `POST /api/jobs/sort` | sort the queue, or a profile's jobs among themselves (`{"proxy": "home-ssh"}`; the others' stay where they are), those that tie as they were, `by`: `status` (downloading, waiting, paused, failed, cancelled, then completed jobs), `added` or `saved` (by when they were added or finished, those that haven't as if now; `finished`, as before 3.4, is `saved`), `name` (by title, numbers by value, case and accents aside), `size` (as each card says: what it's to download all told, or what its files take) or `tool` (by its name); by tool, within each by `then`, `{"by", "order"}` by anything else, else as the sort chosen before had them (as within each, if that was by tool too), else by name; `order`: `desc` or `asc`, by default the way each is first done (`name` and `tool` `asc`, A to Z; the others `desc`: downloading, the newest, the largest first); jobs with no title or size last either way. It answers the jobs' `positions` and the `sort`: every profile's now (`queue.sort` in the state: `null` until one is chosen), or with `proxy`, that one's (`queue.sorts`, by profile); kept across restarts. Nothing else moves a job: new ones go on top |

A job:

| Field | What it is |
|---|---|
| `id`, `url`, `site`, `title` | `site` is the link's (*YouTube*), else its domain (*mail.ru* of *cloud.mail.ru*); `title`, once known |
| `status` | `queued`, `running`, `paused`, `completed`, `failed` or `cancelled`; `failed` with no `error`: its run ended well but for files of it that failed each time they were tried, or that its site no longer has |
| `tool`, `requested_tool` | the tool it runs with, and the one asked for (`auto`, say) |
| `proxy`, `cookies`, `options` | how it downloads; a secret option that's set (gallery-dl's or cyberdrop-dl's `password`) shows as `••••`, which, given back (`PATCH`, `retry` with the same tool), stands for the one it has |
| `progress`, `stats` | how far it is (0 to 100), and its bytes, speed, ETA and file counts (`files_failed`: how many of its files failed, not for good; `files_gone`: how many its site no longer has; `left_out`: what of its link its last run ended without, as its `listing` has it); as it runs, what it's at (`stage`: *Merging*, or `downloading`), and `until` when, where it waits to try again |
| `files` | its downloaded files, under `/downloads` (the first 20, but in `GET /api/jobs/{id}`) |
| `error`, `why`, `exit_code`, `attempts`, `retry_at` | why it failed, as its tool says it and in a few words (*Sign in required*), and when it's tried again (`queued` till then: the whole of it, or, with no `error`, its files that failed alone) |
| `quota` | `true` while its profile's MEGA transfer quota holds it (`queued`, till its `retry_at`, *Over quota*); else not there |
| `listing` | its files, once listed: `state` (`listing`, `ready` or `error`), how many there are, are chosen and are done (and of those chosen, have `failed`, or are `missing`: its site no longer has them), and their sizes (`size_all`, of all of them still there, chosen or not: `unsized_all` have none); while they're being listed, how many are `found` so far (those are listed already); `cut`, where its listing's limits stopped it, with how far it went (an open directory's: `{"files": 100000}`, `depth`, `folders`), more files being there; `left_out`, what it couldn't get at (folders its server doesn't open, posts its site doesn't let gallery-dl see, all after a page that didn't come): `[{"what": "folder", "count": 3, "why": "Access denied"}]`, `count` null where it isn't known, `why` where its log alone says; `again`, listed again before the next run, for those |
| `position`, `resumable` | its place in the queue (smallest on top); `false` if pausing starts its download over |
| `refresh_hours` | how many hours apart it looks for new files, its files listed again; `0`: never |
| `solve` | a file host's captcha, whose turn it is and how it goes ([below](#file-hosts-captchas)); `null` for any other's |
| `learned` | `true` while there's a plugin to review that was learned from it ([below](#file-hosts-captchas)) |
| `hidden` | hidden from the queue (the page shows it again as asked); on every device |
| `created_at`, `started_at`, `finished_at` | when it came in line (added, or retried; to the microsecond: waiting jobs start in that order), last started and finished |
| `added_at` | when it was added (a retry doesn't change it); links added at once have the same |

## Choosing files

| Endpoint | What it does |
|---|---|
| `POST /api/jobs/{id}/list` | list its files (a job's are listed by themselves as it's added, queued or paused: its run waits for them, not for their sizes), then look up their sizes; a finished job's are those it downloaded, from disk, at once (nothing fetched; `/refresh` asks its site); a download of one file's (curl's, a file host's) is that file, once a run writes it or has saved it |
| `POST /api/jobs/{id}/refresh` | list them again, adding new ones (a curl download's: `409`) |
| `GET /api/jobs/{id}/items` | its files: `idx`, `key`, `name`, `size`, `duration`, `date`, `selected`, `done`, `gone` (why), `failed` (why it failed last, not for good: tried again), `new`, `trashed` (its file is in the trash: not `done`, nor `selected`), `deleted` (its file was deleted since it was downloaded, by anything but the trash, or purged from it: not `done`, nor `selected`; `done` again if it's put back where it was, as it was; dl-ui sees files go and come as they do); `thumb` and `preview` (null: no picture, no clips; a video without a picture has a frame of it, grabbed through the relay; MEGA's videos not downloaded have neither but with Settings' clips' `clips_quota`, but for frames grabbed before), `pictured` (its picture there already: a downloaded picture's or video's is made from it; no other downloaded file's, which has its site's, if any) and `clips` (those cut already); `dupes`, its copies among the jobs' files chosen or downloaded, pictures and videos (`[copies, downloaded]`: itself among them; null with none); `archive`, `true` for one that opens (`GET /api/files`); `width` and `height`, of a video not downloaded, as big as it's to be (yt-dlp's, in the job's quality), where its site says. With `?check=true`, files downloaded but no longer on disk (deleted, or moved) aren't `done` first, nor `selected`, to be chosen again |
| `PUT /api/jobs/{id}/items` | `{"selected": [0, 2, 5]}`: which to download, by `idx` (a finished job re-opens if that adds files; those `done` or `gone` stay as they are). While its files are being listed, of those found so far; add `"seen": 6`, how many files the choice was made from, and those found after them are chosen if all of those are (as files found later will be). A file in the trash that's chosen is put back (`done` again), not downloaded; one no longer there is downloaded again |
| `POST /api/jobs/{id}/items/{idx}/now` | a running job downloads this file next; a paused one, this file alone (with others asked for so), ahead of the downloads waiting, and is paused again (its `stats.grab` meanwhile: those files' indexes); a completed one (or one that failed for some of its files alone), chosen, runs again for it, ahead of the downloads waiting (its `stats.first`), and is as it was again |
| `POST /api/jobs/{id}/now` | `{"items": [3, 4]}`: those files now (a folder's), at once, as `…/items/{idx}/now` does one: a running job's next, then the others; a paused one's alone, then it's paused again; a completed one's, as it runs again. Those downloaded already, or that the site no longer has, aren't asked for (`409` if none is left) |
| `DELETE /api/jobs/{id}/folders/{folder}` | its folder (`Album/Disc 1`, as its files' names have it) to the trash, all of it (its file picker's 🗑): the folder its downloaded files are in, an entry of its own, partial files too (which `DELETE /api/files/{path}` leaves); none of its files chosen anymore. Where its tool doesn't keep the listing's folders, each of its downloaded files, as `DELETE …/items/{idx}/file` moves one. It answers the trash's `entries`, `failed` (`path`, `status`, `error`) and `unchosen`: those that were chosen (not downloaded), to choose again as it's put back. `404` for none such, or nothing of it downloaded; nothing moved, it's as it was and says why |
| `POST /api/jobs/{id}/items/choose` | `{"items": [2]}`: those chosen again (a folder's `unchosen`, put back: Undo), the job as it is (a finished one isn't re-opened, as `PUT …/items` re-opens it) |
| `GET /api/jobs/{id}/items/{idx}/thumb` | its picture (WebP). One that's the file itself (an open directory's, or gallery-dl's where it knows no smaller one) is fetched only with Settings' `full_images` (`thumb` is null without), not while the disk is too full for downloads; a chosen file's is kept as the file, downloaded |
| `GET /api/jobs/{id}/items/{idx}/about` | what's known of it past its listing, for its window: of a picture, `width` and `height` (as it's shown, turned as it says) and, from its EXIF, `taken` (its camera's clock: `2026-07-01T10:29:00`), `camera`, `lens`, `aperture`, `shutter` (seconds), `iso`, `place` (`[latitude, longitude]`), those it says: looked at as its picture is fetched from its site (its first 64 KB, and a part further on where those say), else now, ahead of the job's other pictures and clips; of a video, its `width` and `height`: as its site says, of the version that's downloaded (not the smaller one that its clips are cut from: yt-dlp's), else as its file says, as its clips are cut or now. If its link has expired, once its job's files are listed again. `{}` where nothing is known, or can be (MEGA's, without `clips_quota`; a server that sends nothing but all of a file) |
| `GET /api/jobs/{id}/items/{idx}/inside?path=&search=` | what's in a listed archive that isn't downloaded (any of its volumes: the same archive), as `GET /files` lists one in the download folder: a folder of it (`path`; `""`, its top), or what's found in it and below (`search`): `path`, `entries`, `more`, and `archive`: its `name` (its first volume's), whether its list is `cut` (some of its files aren't listed: a RAR 5's whose quick open block copies its big files' alone), its `more` (more files than are listed), which volume after its last is `missing`. Its list is fetched from its site the first time (its start and end, then what those say it's in: a zip's list, a 7z's header, a RAR 5's headers and their quick open copies; as Settings' File ends fetches a file's end, up to its Max; MEGA's with its switch alone; if its link has expired, once its job's files are listed again), and kept. 422 if it can't be opened (`detail`: why, as `a tar has no list of its files`), 404 if there's no such folder in it |
| `GET /api/jobs/{id}/items/{idx}/preview/{n}` | its video's clip `n` (0 to one less than Settings' clips, MP4); `404`: no such clip (none at all where its tool finds no video in it, or its server sends all of it when asked for a part; none of MEGA's, not downloaded, without `clips_quota`), `503`: not just now (a part its site didn't send, a cut stopped; with `Retry-After`, in seconds, where it's known when: MEGA's transfer quota, used up on the job's profile, or a video its site has streamed in parts alone, asked again after 10 minutes) |
| `GET /api/jobs/{id}/items/{idx}/file` | a downloaded file, to play or view, as it is: a picture, a video or music, a PDF, or text (by its extension, or by its start reading as text: `text/plain; charset=utf-8`, else `windows-1252`), with its `Content-Type` (`HEAD` asks that alone), in parts as asked for (`Range`: seeking); 415 for files browsers don't show. A page is sent as its text, never as a page (`X-Page: 1`: the viewer shows it as it looks, rebuilt without what would fetch or run anything), and an SVG as a picture only where it's one (`Sec-Fetch-Dest: image`, or `empty`: `fetch()`), else as its text: Chrome fetches what a page's links name to prerender, whatever its policy says. Opened by itself, a page of no site's (`Content-Security-Policy: sandbox`; a PDF's, without `sandbox`, which Safari won't show). The file a running job is on now, as far as it has it (its tool's partial file: gallery-dl's, yt-dlp's and megatools'), as the file it's to be, `Cache-Control: no-store` (there's more to come). `?size=N`: a file as it was with `N` bytes, however many it has by now, for a player, which asks for a part at a time and gives up on a file that's another size from one to the next (`409` if it isn't that big). A video or music still downloading whose end is there already (Settings' File ends) says how big it's to be, to a `HEAD`: `X-Whole: N` (`X-End: needed` if it doesn't play without that end). With that `size`, it's sent as all of it: what's there, and the rest as it comes (cut short if its download stops); a part that begins further on than it has come, and before its end, is a `409`. An end that's needed (an MP4's index, an Ogg's last page) is fetched as the `HEAD` asks, which is answered once it's there (or isn't to be) |
| `GET /api/jobs/{id}/items/{idx}/path` | `{"path"}`: where a downloaded file is in the download folder, or one being downloaded is to be (an `archive` is looked into there: `GET /api/files?path=`) |
| `DELETE /api/jobs/{id}/items/{idx}/file` | move a job's downloaded file to the trash, as `DELETE /api/files/{path}` does (its file picker's 🗑); or the file a running job is on, as far as it has it (no longer `selected`: its tool stopped first and run again without it; `409` if it didn't stop in time) |
| `GET /api/dupes?job=…&idx=…`, `?path=…` | a file's copies (counted in the page, with the file itself, as *items*), a job's (`job`, `idx`) or one in the downloads (`path`): the `file` and its `copies`, each as its own window lists it (`GET /api/jobs/{id}/items`, with `job`; `GET /api/files`, with `path`), with `width` and `height` where known (its own: not a thumbnail's, its site's picture of it) and the `tool` of the download that has it (null: none has), and each copy with how alike it is to the file, 0 to 1: `visual`, `named`, `overall` (null while what one looks like isn't known yet, or where one is a thumbnail of another shape than the other: cropped), `exact` (the same bytes); `comparing` (what some look like is on its way: the pictures the file and its copies lack, fetched first while the window asks again within 10 s), `thresholds` (Settings': `overall`, `visual`, `named`). Tagged: `304` while the same. `404` for a file not compared (but a picture or a video, chosen or downloaded, or in the downloads once they're walked: a minute after dl-ui first starts) |
| `POST /api/dupes/trash` | `{"file": …, "copies": […]}` (each `{"job", "idx"}` or `{"path"}`): those downloaded to the trash (`entries`: their `id`s), the others no longer chosen (`unchosen`: `job`, `idx`); `failed` (`name`, `error`) |
| `POST /api/dupes/ignore`, `/api/dupes/unignore` | the same body: those copies aren't the file's (nor once downloaded), or may be again |
| `GET /api/dupes/sets` | every file that has copies, in `sets` (the Duplicates window's): each the `file` to keep, the best of them (the most pixels, where they're known; then the biggest, one that's downloaded unless another's a tenth bigger), as `GET /api/dupes` has it (but `saved`), and its `copies`, each a copy of that one itself, the best first: where it is (`path`, or `job` and `idx`), `name`, `size` (null: not known), `overall` (null: alike by their names alone, so far) and `twin`, the first file of the set that's the same bytes, if one before it is (`0`: the one to keep, `1`: the first copy); and `updated`, when the last of its copies was found. A copy of two files kept is in both sets. `comparing`: some files are still to be compared. They're kept ready: asked for, they're there at once, as they were last listed. Tagged: `304` while the same |
| `POST /api/dupes/sets/trash` | `{"sets": [{"file": …, "copies": […]}]}`: each a file that stays, and copies of it that go, as `POST /api/dupes/trash` has them go (and answers). A file that stays never goes, whatever another set says; and a copy goes only while the file that stays is there: downloaded, if the copy is; else chosen, at least (it's `failed`, otherwise) |

## File hosts' captchas

A file host's download (`tool`: `filehost`) begins in dl-ui's browser, where its captcha is solved by you. Its `solve` says how that is (`null`: there's nothing to solve, as its file comes, or it starts by itself):

| `state` | |
|---|---|
| `ready` | its captcha can be solved now: it's its turn at its `host`, through its profile. `why` it's to be solved again, if it wasn't in time, or its browser went away |
| `line` | another's turn first: its `place` in that line |
| `wait` | its host's wait, `until` when; `POST /api/jobs/{id}/next` asks the host sooner |
| `take` | its `host` has no plugin: you can do it by hand, now ([BROWSER.md](BROWSER.md#by-hand)). `why` it's to be done again, if its browser went away |
| `told` | told to be solved, or done by hand, in line for a browser |
| `going` | its browser's open: `phase` is `opening`, `countdown`, `captcha` or `sent`, with the seconds `left` `of` so many, where there's a limit, and whether its captcha is `solved` (it goes on by itself). One that started by itself is `alone` till somebody comes to its captcha. While there's a captcha, `picture` counts its changes; it's so `width` and `height`, and with `typing`, has a field to type in. With `watch`, its screen can be watched (below). `stuck`: its plugin is, and its browser waits for you to take it over, `left` of `of` seconds (its option `take_over`: `0`, `120`, `300` or `600`, `300` at first; `0` doesn't wait), each thing you do in it starting that over; then it fails, its page kept. While a page watches its screen with `fields` (below), it waits on, `left` and `of` `null`. So does the browser of one that's done by hand, from the start, 5 minutes with `0` too; then it's `take` again. `popups`: those it closed, `[["ads.example", 2], ...]`, by their sites, and how many |
| `off` | `why` there's no browser to solve it in |

With `by_hand` (`true`), its host has no plugin.

| Endpoint | What it does |
|---|---|
| `POST /api/jobs/solve` | `{"ids": [...]}`: open a browser for each of these that's `ready`, or `take`, as many at once as there's room for, the others after them; one that's `alone` stays open for you (else its captcha is closed in 3 minutes). Answers `{"solving": [ids]}` (`409`: none is, `503`: there's no browser) |
| `POST /api/jobs/solve/stop` | `{"ids": [...]}`: close theirs, before anything's sent; they're to be solved again. Those solved go on |
| `GET /api/jobs/{id}/captcha` | its captcha as it looks now (PNG); `404` while there's none |
| `POST /api/jobs/{id}/captcha` | your hand on it: `{"points": [[x, y, down, ms], ...]}`, the way of a finger or a mouse on that picture, whether it's down, and the milliseconds since the point before (400 at most); or `{"text": "7Kq"}`, typed into the field tapped (`\b`: Backspace) |
| `GET /api/jobs/{id}/screen` | its browser's screen, as it changes, while it's open (`watch`; `409` otherwise), its JPEGs of `quality` (1 to 95; 75 if it's not given): bytes, little-endian. `S`, its width and height (2 bytes each), first and if they change; `F` for each frame: the mouse's x and y (2 bytes each; `0xFFFF`: not known), whether its button's down (1), how many parts follow (2), and each part that changed since the frame before: its x, y, width and height (2 bytes each), its JPEG's length (4) and the JPEG; `E` once the browser's closed. The first frame has all of the screen (Firefox's window, bars and all), and one that's slow to read gets fewer frames, never older ones. If its browser doesn't take it up within 15 s, `E`. With `fields=true`, while it's `stuck`: `T`, where its page's text fields are, as that changes: how many follow (2 bytes), and each one's x, y, width and height (2 bytes each), those a tap reaches |
| `POST /api/jobs/{id}/screen` | your hand on its screen, while it's `stuck`: `{"did": [...]}`, what you did, in its order (400 at most), each one of `{"mouse": [x, y, down, ms]}`, where your mouse or finger went on that screen, whether its button's down, and the milliseconds since the one before; `{"wheel": [x, y, down, right]}`, its wheel turned there, so many clicks down (or up, fewer than none) and right (20 each at most); `{"key": "Enter", "ctrl": false, "shift": false}`, a key pressed, as a page names it (the browser takes ASCII's letters and some keys alone: [BROWSER.md](BROWSER.md)); `{"text": "7Kq"}`, typed where the page's cursor is. Its wait starts over. `409` once it doesn't wait for you |
| `POST /api/jobs/{id}/screen/popup` | `{"site": "ads.example"}`: open the last pop-up of a site's that it closed (`popups`), after all; that site's are let through from then on |
| `POST /api/jobs/{id}/screen/meaning` | `{"means": "limit", "x": 300, "y": 200}`: what the page there means, by the sentence at that place on its screen: a download `limit` (it waits for as long as that says; where it gives no time, as its option `limit_wait` does: `900`, `1800`, `3600`, `7200`, `10800` or `21600` seconds, `3600` at first), the file `gone`, or `refused` (for those who pay alone). It's over at once, as it would be by a plugin, and the sentence goes into the host's. `422`: there's no text there |
| `GET /api/jobs/{id}/plugin` | the plugin learned from it (`learned`), as its host's would be: its file's name (`plugin`), whether it's `new`, its `text`, and the lines `added` to one that's there (from 1); `notes`, where lines are from (`line`, `about`, `text`); and how many presses were left out: those that opened `ads` alone, and those that led `nowhere`. `404`: there's none |
| `POST /api/jobs/{id}/plugin` | `{"text": "..."}`: save that as the plugin; `409` if it isn't what it would be any more (the plugin was edited, say) |
| `DELETE /api/jobs/{id}/plugin` | forget it, and its recording |
| `GET /api/jobs/{id}/recording` | what happened in its browser while it was yours, that the plugin is from: a HAR, without the cookies' values, the exit's address, and what you typed |
| `GET /api/jobs/{id}/page` | the page its browser gave up on (`stats.page`), as a ZIP: its source, its picture, and what was done till then |

## The download folder

The downloads' files, their pictures and clips are sent as they are (never compressed: most are already, and viewing is to take as little as it can from downloading), a MiB at a time; so is a browser's screen (its JPEGs, as they come). The rest of the API's answers, and the page, are gzipped.

| Endpoint | What it does |
|---|---|
| `GET /api/files?path=site/gallery` | a folder of the download folder (its top without `path`): `{"path", "entries"}`, its folders, then its files, by name. Each has its `name`, when it was `modified` and when it was `saved` (it came: its change time, which deleting and restoring it change too); a folder, `"folder": true`, its `size` and number of `files`, all the way down, and when the last of them was `saved` (null until they're counted: again every few seconds); a file, its `size` and `kind`, what it is by its name (`image`, `video`, `audio`, `pdf`, `page`, `text`, `archive`; null: something else, maybe text). A picture or a video has `thumb` (for `GET /api/thumbs/{path}?v=`; null once it's found to have none), a video `preview` (for `GET /api/clips/{n}/{path}?v=`), its `clips` cut so far and its `duration` once known; one with copies, `dupes` (`[copies, downloaded]`, itself among them: as on a job's files). dl-ui's own folders (`.dl-ui`, `.trash`) are never listed nor reached, nor is anything out of the download folder (`..`, a link out): `404`. Hidden ones (a name starting with `.`, and `film.rar_<ID>.id`, there for the ID of the archive beside it, which goes where that goes) are listed with `hidden=1`, each `"hidden": true`; the files the tools are still writing or working on (`x.mp4.part`; yt-dlp's streams till they're merged, FFmpeg's `x.temp.mp4`), told by their names and by what's beside them, and a folder of only those, with `partial=1`, each `"partial": true`. A file a download is writing now is `"writing": true` (curl's has its finished name), and with `partial=1`, so is a partial file of the same file's as that, or as one changed in the last minute. Folders are counted as they're listed. `counts`: how many there are, shown or not (`all`, `hidden`, `partial`). Searched, what's in a hidden folder or one of the tools' is as that folder is, and looked through only where it's shown. Tagged (`ETag`): asked again with that tag (`If-None-Match`), `304` with nothing more while it's the same |
| `GET /api/files?path=site&search=moon` | the names that hold `moon` (any case) in the folder and in every folder below it, the nearest first, each with `path`, the folder it's in from `path` (`""`: that one): at most a thousand, and `"more": true` if there were others (or looking took too long) |
| `GET /api/files?path=site/photos.zip/Day 1` | what's in an archive (a zip, 7z, RAR or tar, or any volume of one), listed and searched as a folder is, with nothing extracted. A file in one has an address as any other has: `GET /api/files/site/photos.zip/Day 1/a.jpg`, its `thumbs` and `clips` too (`404` where all before a clip would be to unpack first). `archive` says of it: its `path`; `locked`: it has a password (below), and nothing's listed till then; `error`: why it can't be opened; `missing`: a volume that isn't there, by name; `more`: how many of its files are listed, where it has more. While it's being downloaded, a file in it that isn't there yet is `"later": true`. A file's `403`: it has a password; `409`: it isn't downloaded yet; `413`: it takes more memory to unpack than dl-ui gives. Nothing in one can be deleted |
| `POST /api/files/unlock` | `{"path": "site/photos.zip", "password": "…"}`: an archive's password, for it to be opened: `403` if it isn't the right one. It's kept in memory alone, till dl-ui stops |
| `GET /api/thumbs/site/gallery/1.jpg` | a downloaded file's picture (a picture's, smaller, or a frame of a video's), made from the file as it's first asked for (`image/webp`; `404` for none). Kept in `.dl-ui/files` as long as the file's there as it was, or in the trash |
| `GET /api/clips/{n}/site/gallery/clip.mp4` | clip `n` of a downloaded video, cut from the file as it's first asked for (as a job's listed videos have: `GET /api/jobs/{id}/items/{idx}/preview/{n}`); `404` for none, `503`: not cut in time (no CPU to spare, as downloads run) |
| `GET /api/files/site/gallery/1.jpg` | a file of the download folder, as `/api/jobs/{id}/items/{idx}/file` serves a job's (`HEAD` and `size` too; `Cache-Control: no-cache`: as it is now; `no-store` for one a download is writing). A partial file is what the name before `.part` says (`1.jpg.part`: a picture), and once it's whole, it's found by that name too |
| `DELETE /api/files/site/gallery` | move a file or folder to the trash (the downloads' `.trash`, hidden): its entry, as `GET /api/trash` lists them. A link goes itself, never what it points to. What's downloaded alone: downloads' files in it are `trashed` for them (not `done`, nor `selected`); what the tools are still writing, or working on (their partial files, which listings hide, and a file a running download is writing), stays where it is, with the folders on its way, their downloads going on, nothing of them unchosen (`409` if that's all of it); with `partial=1` (`POST /api/files/delete`: `"partial": true`), and for a partial file by itself, only those still being written (`"writing"`). `409` for what's on another drive than the trash, or holds one (a folder mounted in the downloads) |
| `POST /api/files/delete` | `{"paths": [...]}`: move each to the trash, as `DELETE` does one: `{"moved": [entries], "failed": [{"path", "status", "error"}]}` |

## The trash

What's deleted stays in the trash for 30 days, then it's purged (every hour, dl-ui looks).

| Endpoint | What it does |
|---|---|
| `GET /api/trash` | `{"entries", "count", "size"}`, the last deleted first: each entry's `id`, `name`, where it was (`path`), whether it's a `folder` (else its `kind`), its `size` and `files` (null until they're counted), when it was deleted (`deleted_at`) and when it's purged (`expires_at`); a picture's or a video's `thumb` (null: none) |
| `GET /api/trash/{id}/files?path=sub` | what's in a folder in the trash (`path` in the entry, a folder: none for that itself), as `GET /api/files` lists one of the download folder's: its folders (`size`, `files`), then its files (`size`, `modified`, `kind`, `thumb`); hidden ones left out, nothing through a link. `{"path", "was", "entries"}`: `was`, where it was in the downloads |
| `GET /api/trash/{id}/thumb?path=sub/a.jpg&v=` | a file's picture in the trash (`path` in the entry: none for that itself), the one it had in the downloads if it was made there; `404` for none |
| `POST /api/trash/{id}/restore` | put it back where it was: the folders on its way made again, into a folder of the same name that's there now, beside anything else there, named anew (`a (2).jpg`). `{"path"}`: where it went. Jobs' files in it are `done` again, and `selected` |
| `POST /api/trash/restore` | `{"ids": [...]}`: put each back, as `POST /api/trash/{id}/restore` does one: `{"restored": [{"path"}], "failed": [{"id", "status", "error"}]}` |
| `POST /api/trash/{id}/parts/restore` | `{"paths": ["sub/a.jpg"]}`: put files or folders in an entry back where they were, each as an entry is put back (the folders on its way made again), the rest of it staying: `{"restored": [{"path"}], "failed": [{"path", "status", "error"}]}`. The entry goes once nothing's left of it |
| `POST /api/trash/{id}/parts/purge` | `{"paths": [...]}`: purge files or folders in an entry, the rest of it staying: `{"purged": n, "failed": [{"path", "status", "error"}]}` |
| `DELETE /api/trash/{id}` | purge it (jobs' files in it: not downloaded, to be chosen again) |
| `POST /api/trash/purge` | `{"ids": [...]}`: purge each: `{"purged": n, "failed": [{"id", "status", "error"}]}` |
| `DELETE /api/trash` | empty the trash: purge everything in it |

## Queue and settings

| Endpoint | What it does |
|---|---|
| `POST /api/queue/pause`, `POST /api/queue/resume` | hold the queue (nothing starts; running downloads go back in line, to carry on), as it is as the disk fills; and carry on |
| `PUT /api/settings` | any of `default_proxy`, `speed_limit` (each download's: `"5M"`, up to `"1024G"`; `""` for none), `max_active` (downloads at once, 1 to 32), `profile_max_active` (`{"direct": 1}`; `null` for as many as overall), `profile_lookups` (lookups at once through a profile, of sizes and of pictures and clips ahead of time, 1 to 32: `{"direct": 8}`; `null` for 4), and `auto`, what `auto` goes by, either or both: `priority`, the order of the tools that know many sites, for those where none of them is best (`["gallerydl", "ytdlp", "cyberdl"]` at first; those left out come last), and `exceptions`, the sites that always have one tool, `{"example.com": "curl"}` (domains, each with its subdomains, at most 1000; `gallerydl`, `ytdlp`, `cyberdl`, `curl` or `opendir`; none at first), all of them as given; `null` for its default; and `previews`, how the file picker's pictures and clips are fetched, any of: `prefetch` (the first files of each order whose pictures and first clips are fetched before the picker opens, 0 to 500, the other files' pictures as their proxy profile is idle; 0: none), `pictures_at_once` (each download's, 1 to 16), `full_images` (images fetched in full for their pictures, where their site has no smaller one: `false` at first; ahead of time, only those chosen), `prefetch_clips` (and downloaded videos' clips, all of them, cut from the files), `prefetch_quota` (MEGA's too: its transfer quota counts them; with `clips_quota` alone), `clips_at_once` (each download's, 1 to 8), `clips_quota` (clips of MEGA's videos not downloaded, and frames of those without a picture: `true` by default; `false`, none), `clip_seconds` (1 to 10), `clip_count` (1 to 8, spread evenly) or `clip_places` (where each clip starts, 1 to 8 fractions of a video from 0 to under 1, in order) and `sleep` (seconds before each request to a site for a picture or a clip, at random, at most; 0 to 10), and of a file still downloading, its end fetched beside it, so that it opens as it downloads (a video's index, an archive's list of files, as much as its format needs): `ends_videos`, `ends_audio` and `ends_archives` (of which kinds of file; all at first), `ends_quota` (MEGA's too: its transfer quota counts them; `false` at first) and `ends_most` (MB at most, 1 to 50; 5 at first); and `duplicates`, when files are copies, any of: `fingerprints` and `checksums` (made at once, 1 to 8: fingerprints, of each kind), `overall` (the threshold, 0.5 to 1), `weight` (of what they look like, overall, 0 to 1: their names count the rest), `named` (the threshold of names alone, while what one looks like isn't known, 0.5 to 1), `named_most` (a name that matches more files than this says nothing by itself, 5 to 100), `shapes` and `lengths` (overall, times how close their shapes are, and videos' lengths), `visual` (what they look like, shown as alike over it, 0.5 to 1), `crop` (a thumbnail this far off its file's shape at most is compared by what it looks like, 0 to 0.2), `picture_apart` (bits, 0 to 10: pictures looked for by what they look like so far apart at most, further by their names; which copies are found doesn't change) and `frame_apart` (bits, 0 to 6: videos' frames of the same moment so far apart at most), files compared anew as it changes; `reset`, all as by default first; and `retries`, how a download that fails (or its files that do) is tried again by itself, either or both: `max` (times, 0 to 10; `null`, with no end; 3 at first) and `every` (seconds apart: 60, 120, 300, 600, 900, 1800, 3600, 7200 or 21600; 300 at first); `restarting` in the answer: running downloads starting over where they stopped, to take a new speed limit; `previews`, `duplicates` and `retries` in it (and in the queue's state, `queue` events), as Settings has them |
| `GET /api/state` | everything at once: jobs, the queue, profiles, tools, cookies files, browsers, `auto` as it is and as it is to begin with (`auto_defaults`), how much is in the trash (`trash`: `{"count", "size"}`), the navbar's counts (`tasks`: running or waiting; `sets`: of copies), and what time it is there (`now`) |
| `GET /api/cookies` | the cookies files in `/config/cookies`, as they are now |
| `GET /api/tools` | the tools, their versions and their options; `can_list`: its jobs' files can be listed, `one_file`: a job's is the one file it downloads, once a run writes it (curl, file hosts), `folders`: its files are named by their paths from the folder they all share (`photos/1.jpg`: megatools, gallery-dl, opendir), `plugin_kind`: what its plugins are, for those that take some (`modules`: gallery-dl's and cyberdrop-dl's, `packages`: yt-dlp's, `hosts`: file-host's; else null), `plugins`: the names of the user's plugins, as they're in `/config` now, and `loaded_plugins`: those it loads (not one that names bugs of the tool it works around, `# dl-ui: until <issue>`, all fixed in the version installed; nor one it can't load: Python that doesn't compile, a file host's that isn't one). Plugins' issues not looked at yet are, as it's asked; a `tools` event sends the tools again if that changes them. `status`, of `opendir` and `filehost` (null for the others): the `parts` that it runs on (curl; dl-ui's browser and its Firefox), each one's `name`, its `version` (null: it isn't there), a page about that (`url`), and whether it's what's `wrong`; whether its own version is; and the `problem` (null: none) |
| `GET /api/tools/{tool}/plugins` | a tool's plugins, as Settings' editor has them: the files in its folder in `/config` (`folder`), each one's `path` there, the `plugin` it's of, whether it's `editable` and if not, why (`locked`: a link, a packed yt-dlp package, a file that isn't UTF-8 text, is over 1 MB or can't be read) and `why` the tool doesn't load it (Python that doesn't compile, a file host's that isn't one, its bugs fixed upstream, a file it can't read; else null); whether the folder is `writable`, and the `language` they're in (`python`, `json`). 404 for a tool that takes none |
| `GET`, `PUT`, `DELETE /api/tools/{tool}/plugins/{path}` | one of them: its `text` (a byte order mark left out: it's saved without one); written (`{"text"}`, new or in its place, the folders it's in made) once it's checked: Python that compiles, a file host's that's a JSON object, 1 MB at most, else 422 saying why (`"SyntaxError: invalid syntax (line 4)"`); deleted (a package's folders it leaves empty too). Writing and deleting answer as the list does, and send the tools again (a `tools` event). Only a file of the tool's plugins, as it finds them (a new one's named as a module, or a file host's by its host), never through a link (409); 403 where the folder can't be written to, or the file read; 422 where it's no text to edit |
| `POST /api/resolve` | `{"urls": [...]}`: the tool `auto` would pick for each; `fallback`, where there's one: the tool that's next, if that one has nothing for the link (a web page, for `curl`); `key`, the same for every link to the same thing, and `jobs`, where there are any: those in the queue that have it already, not finished (added with the same tool as one of them, or as one before it, a link is left out) |

## Proxy profiles

| Endpoint | What it does |
|---|---|
| `GET /api/proxies` | the profiles (Direct first, passwords masked), each with its limits (`max_active`: downloads at once, `null` for as many as overall; `lookups`: lookups at once, of sizes and of pictures and clips ahead of time), the default one, and the colors and icons to choose from |
| `POST /api/proxies` | add one: `{"name": "Home SSH", "url": "socks5h://host:1080", "color": "teal", "icon": "house-door", "make_default": false}`; its name has 8 characters at most (a queue tab's, on a phone too); a color named as before 4.0 (`blue`, `violet`, `green`) is taken as the one it is now (`cyan`, `brown`, `olive`) |
| `PUT /api/proxies/{id}` | change one; a masked password stands for the saved one, for the same host, port and user (a name longer than 8 characters, from before 3.4, is to be shortened) |
| `DELETE /api/proxies/{id}` | delete one: not the default, nor one that unfinished jobs (waiting, running or paused) use |
| `POST /api/proxies/test` | `{"id": "home-ssh"}`, or `{"url": "socks5h://…"}` before saving: status, latency, exit IP and location |
| `POST /api/proxies/live` | whether each profile works now (Direct too), asked again and again for 15 s from now, each one 5 s after its last answer, as `POST /api/proxies/test` asks: each answer in a `live` event (`{"profile", ...}`, as that has it; its `profile` alone once it goes to another proxy, whose answer isn't known yet); the last answers there are, by profile. A page says it again every 5 s while it shows them; nothing's kept once none does |
| `POST /api/proxies/{id}/browser` | a browser through a profile (Direct too), the user's from a blank page, to see how sites answer there and what a page can tell of it: one at a time, in place of another profile's; closed once no window has shown it for 5 minutes. `409` while all of dl-ui's browsers are in use, or with an image too old for it |
| `DELETE /api/proxies/{id}/browser` | its browser closed, nothing of it left |
| `GET /api/proxies/{id}/browser/screen` | its screen, as it changes, as a download's is (`GET /api/jobs/{id}/screen`, `quality` and `fields` too: Firefox's address bar first), once it's open; `404` once it has closed |
| `POST /api/proxies/{id}/browser/screen` | the user's hand on its screen, as on a stuck download's (`POST /api/jobs/{id}/screen`); `409` while it isn't open |
| `POST /api/proxies/{id}/mega-quota/check` | ask MEGA again, through a profile, whether its transfer quota is used up there (about a file of one of its MEGA jobs: its download answer, then its first 16 bytes): `{"until"}`, when it lets them come if so, else null, and its MEGA downloads and clips that waited go on now (`502`: MEGA couldn't be asked). They do by themselves once the profile goes to another proxy, or once `POST /api/proxies/live` finds another exit IP than before |

## Server log and running tasks

| Endpoint | What it does |
|---|---|
| `GET /api/logs` | dl-ui's own log, never a line for a request made to it: from `level` up (`DEBUG`, `INFO`, `WARNING` or `ERROR`; `INFO` by default), the last `limit` lines (up to 5,000; 500 by default), after line `after`, with `text` in them (or naming a job whose title has it) |
| `GET /api/tasks` | jobs' downloads (under way or in line) and background work, by profile, job (with its `site`) and kind (`download`, `files`, `sizes`, `pictures`, `clips`, `hashing`, `title`); before them, dl-ui's own, as if through a profile, `:server`, and of jobs of its own: the download folder's, `downloads` (its files' `pictures` and `clips` being made, and their `hashing`: clips' frames, checksums); and all files compared with each other (as dl-ui starts, or as Settings' *Duplicates* change), `duplicates` (`comparing`), once that has taken a second |
| `GET /api/machine` | the machine, for the top of the Tasks window: `cpu` (`used`, percent busy, and `cores`), `memory` (`used` and `total`, in bytes), `disk` (`used`, percent of the time that programs waited for a disk, `null` where the kernel doesn't count it; `speed`, bytes read and written a second; `pending`, bytes written that aren't on a disk yet) and `load` (averages over 1, 5 and 15 minutes), all four `null` where the machine can't be read; CPU, memory and disk each with dl-ui's share, `dlui` (its container and its browser's together, of the disk its own container's; `null` until known); `browsers`: how many of dl-ui's browsers are open (`used`) out of how many its browser's container has room for (`room`, 0 when it isn't running); and `storage`: the bytes that previews, thumbnails, partial files of removed downloads, logs and caches take (`used`, measured about once a minute while it's asked for, `null` until it first is), and how much is `free` on the downloads' disk, and how `full` that is, in percent (`null` where the download folder isn't there) |
| `POST /api/tasks/stop` | stop what goes through a profile, `{"profile": "home-ssh"}` (`":server"`: dl-ui's own), or of that, what's from a `site`, or is a job's, `{"job": "…"}` (`"downloads"`: the download folder's): all of it, all of a `kind`, or one `task` of a job's |

A download stopped pauses, keeping what it has, with nothing a pause sets off going through its profile (resume it with `POST /api/jobs/{id}/resume`); stopped with a profile, those in line pause first. Other work stopped is done again when it's needed: a job's files when they're asked for, say. `GET /api/tasks` answers:

```json
[{"profile": "direct", "jobs": [{"id": "1ed71aa5fb", "site": "example.com", "groups": [
  {"kind": "sizes", "waiting": 6, "tasks": [
    {"id": "4", "what": "1–10 of 80", "began": "2026-12-05T20:12:18+00:00"}
  ]}
]}]}]
```

A task's `what` is empty where its kind says it all (a title being found, say), its `began` is `null` while it waits its turn, and `waiting` counts those yet to start. One that can't be stopped has `"stops": false`.

`GET /api/machine` answers:

```json
{"cpu": {"used": 86.4, "dlui": 12.2, "cores": 4},
 "memory": {"used": 3113851289, "total": 8268218368, "dlui": 1181116006},
 "disk": {"used": 7.3, "dlui": 5.1, "speed": 27262976, "pending": 41943040},
 "load": [2.37, 1.84, 1.12],
 "browsers": {"used": 1, "room": 2},
 "storage": {"used": 1395864371, "free": 1319413953331, "full": 41.7}}
```

## Live updates

`GET /api/events` is a stream of Server-Sent Events: `state` first (as `GET /api/state` answers), then `job` (a job, changed), `job_removed` (`{"id"}`), `order` (`{"positions"}`, after sorting), `queue` (paused or not and why, downloads running, free space, the queue's `sort` and `sorts`, `anonymous_volumes`: dl-ui's folders that Docker made as nothing was mounted there, and `mega_quota`: by profile, until when MEGA's transfer quota is used up on it) `proxies` (as `GET /api/proxies` answers), `auto` (`{"priority", "exceptions"}`, changed), `trash` (`{"count", "size"}`, as things go in or out, or are counted), `tasks` and `sets` (`{"count"}`, as they change), `browser` (the file hosts' tool's `status`, as dl-ui's browser comes or goes), `live` (whether a profile works now, while a page wants to know: `POST /api/proxies/live`) and `tools` (as `GET /api/tools` answers, once a look at plugins' issues changes what it says, or a plugin's written or deleted). It ends as dl-ui stops; browsers connect again by themselves.

## Errors

Errors answer JSON, such as `{"detail": "No such job"}`:

| Status | Why |
|---|---|
| `401` | not signed in, or the token was revoked |
| `403` | a token managing tokens or sign-ins, or a request from another site |
| `404` | no such job, file or profile |
| `409` | it can't be done now: the link is queued already, the profile is in use, the job isn't waiting |
| `422` | something in the request is wrong; `detail` says what (a list, for a field of the wrong type, or JSON that doesn't parse or holds text that isn't Unicode: a lone surrogate) |
| `429` | too many failed sign-ins: try again later |
| `503` | dl-ui can't use its database just now (a full disk, say) |
