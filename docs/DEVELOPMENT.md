# Development

How dl-ui works, and the rules its code keeps, is in [PLAN.md](PLAN.md); what it's for, and why it's so, in [GOALS.md](GOALS.md); the API in [API.md](API.md).

## Running it

It needs Linux 6.0 or later with Landlock, as the image does (the tools' jail is the kernel's), [uv], curl and FFmpeg.

```sh
uv sync
DLUI_AUTH=none DLUI_CONFIG_DIR=data/config DLUI_CACHE_DIR=data/cache \
  DLUI_DOWNLOAD_DIR=data/downloads uv run dlui
# then open http://localhost:8080
```

The page is plain JavaScript modules, with no build step: reload it to see a change.

For MEGA, build megatools with dl-ui's patches, as the image does (a distribution's has none of them):

```sh
# what the build needs, on Debian and Ubuntu
sudo apt install build-essential gpg meson ninja-build pkg-config \
  libglib2.0-dev libcurl4-openssl-dev libssl-dev
sh scripts/megatools/build.sh ~/megatools
export PATH="$HOME/megatools/usr/bin:$PATH"
```

For shared files, install cyberdrop-dl in an environment of its own, as the image does:

```sh
uv tool install cyberdrop-dl-patched    # after 10.18.0: cyberdrop-dl
```

For archives, install 7-Zip as the image does (a distribution's may leave RAR out):

```sh
sh scripts/7zip/install.sh ~/7zip
export PATH="$HOME/7zip/usr/bin:$PATH"
```

## Tests

```sh
uv run pytest -n auto                          # all but the page's, offline, on every core
uv run pytest tests/test_trash.py -k folder    # some of them
uv run ruff check . && uv run ruff format --check . && uv run ty check
npm install --no-save eslint @eslint/js && npx eslint src    # the page's code
```

They run the real tools against local servers, through a local proxy that alone can resolve the test host, so a download passes only if it went through the proxy. MEGA's are skipped without megatools, shared files' without cyberdrop-dl, archives' without 7-Zip. CI runs them all on amd64 and arm64, and in the image.

**The page's tests** (`tests/web`) run in a browser, and are skipped where there's none:

```sh
uv run --with playwright playwright install chromium    # (or Google Chrome, as installed)
uv run --with playwright pytest tests/web
```

- `DLUI_WEB_BROWSER=webkit` runs them in WebKit, Safari's engine. CI runs both.
- Wait for what a test looks for (`until`), not for a set time.
- One that fails now and then is best run as it failed: many times, beside others (`-n 4`).

**The performance tests** (`tests/perf`) go through dl-ui and its page with a big library: tens of thousands of files, thousands of duplicates, a thousand downloads over five profiles, a zip of twenty thousand files. They're for what gets ten times slower, not a tenth: what each thing takes may be several times what it does now, and is the least of three tries. A feature that can grow with a big library gets a test there as it's built. They need the machine to themselves, so they run only when they're asked for, and CI has a job for them, beside the others (with 7-Zip and cyberdrop-dl, as the tests' own job has them):

```sh
uv run --with playwright pytest tests/perf    # 8 minutes; at its end, a table of what each thing took
```

**The leak check** (`tests/image`) runs dl-ui's image on a network of Docker's that leads nowhere. Every tool lists, shows and downloads files, by `http://` and `https://`, through two profiles and Direct, while each packet that leaves is noted, and secrets are planted for the sites to find. CI runs it on every image, before it's published:

```sh
docker build -t dl-ui .
DLUI_IMAGE=dl-ui uv run pytest tests/image    # Linux, 3 minutes
```

**dl-ui's browser** has tests of its own, which need Docker and its image ([below](#the-browser)).

**The screenshots** ([SCREENSHOTS.md](SCREENSHOTS.md)'s, and the README's) are retaken against the tests' servers, in Google Chrome, each window on a desktop and on a phone: all of them, in two minutes, or those named.

```sh
uv run --with playwright python scripts/screenshots.py [settings tasks ...]
```

Keep those that show something new. cyberdrop-dl has to be on `PATH`, or the overview's shared links are other tools'.

## Changing it

- **PLAN.md goes with the code:** a change to how dl-ui works changes it too. Its *Invariants* are what every change keeps, and its layout says which package may import which.
- **A commit is one change**, with a conventional subject (`fix(web): …`). Moving code and changing it are two commits.
- **Tests guard what dl-ui does**, not how it looks.

## Adding a downloader

Subclass `dlui.downloaders.Downloader`. It needs:

- `id`, `name`, `binary`, `homepage` and `description`, and its `options`
- `score(url)`: how well it fits a link, for Auto (0: not at all)
- `build_command(url, options, ctx)`: the command that downloads it, run in the tools' jail, through the job's profile
- `parse_line(…)`: its progress, files and errors, from what it prints
- `can_list` and `list_items(…)`, if its files can be chosen from
- `config`, if it has a config file (`ConfigFile`), with `configured(…)` (what one says of its options), `refuses_config(…)` (what's wrong with one, by the tool itself), `beaten(…)` (the lines that dl-ui goes over) and `unknown(…)` (those of settings that the tool doesn't know, if it doesn't say so itself)

It also needs a link in the leak check (`LINKS`, in `tests/image/test_leaks.py`): an image with a tool that isn't looked at fails it.

The smallest one is the tests' stand-in, `tests/support/dummy.py`. Register it in `downloaders/registry.py`, or ship it as a package of its own, installed beside dl-ui:

```toml
[project.entry-points."dlui.downloaders"]
mytool = "my_package:MyTool"
```

## Plugins

yt-dlp's, gallery-dl's and cyberdrop-dl's plugins go in `/config`. They run in the tool's jail, never in dl-ui. Settings lists those loaded, and each tool's *Config* button opens them all in an editor, beside its [config files](../README.md#config-files); one is saved only once it compiles.

- **yt-dlp:** `yt-dlp/plugins/<package>/yt_dlp_plugins/extractor/*.py`, or `yt-dlp/plugins/<package>.zip`
- **gallery-dl:** `gallery-dl/plugins/*.py`
- **cyberdrop-dl:** `cyberdrop-dl/plugins/*.py`. It has no plugins itself: dl-ui loads these before its crawlers are listed, so one can add a crawler (a subclass of its `Crawler`) or change one of its own.

A plugin that works around a bug can name its issue, on GitHub or Codeberg, in a line of its source:

```python
# dl-ui: until https://github.com/<owner>/<repo>/issues/<n>
```

It's no longer loaded once the installed tool has the fix (Settings leaves it out of those loaded; the editor grays it out). dl-ui asks about these issues as it starts, then once a day.

A **file host's** plugin is no code but JSON, for dl-ui's browser: `file-host/plugins/<host>.json` ([how to write one](BROWSER.md#plugins)).

## The browser

dl-ui's optional [browser](BROWSER.md), for file hosts, is an image of its own. Its tests are `tests/browser`:

```sh
docker build -f docker/dlui_browser/Dockerfile -t dl-ui-browser .
# the driver's parts
uv run pytest tests/browser
# and the image (Docker, 7 minutes)
DLUI_BROWSER_IMAGE=dl-ui-browser uv run pytest tests/browser
```

- With `DLUI_BROWSER_OPTIONS="-v $PWD/src/dlui_browser:/opt/dl-ui/dlui_browser:ro"`, they run the driver as it is in the folder, rather than the image's.

Where it is:

- `src/dlui_browser/`: the driver, all that the container runs, and its extension for Firefox (`extension/`). It uses dl-ui's jail (`src/dlui/jail/`); dl-ui's own package and image have none of it.
- `docker/dlui_browser/`: `Dockerfile`, Firefox's `policies.json`, `firefox.sh` (fetched and its signature checked), `fonts.py` (the desktops'), `pick.py` with `keep.txt` (the image, picked file by file out of a whole Ubuntu: a package's new timer or startup script can't come along).

CI builds and tests it whenever something of it changes, publishes it on GHCR and Docker Hub (`testing`, or a release's by its version and its Firefox's: `3.8_162.0.2`, say, and `latest`), and looks for a new Firefox every day. A test that fails with a new Firefox says what a page or a host could tell by it.

## Releasing

1. **Set the version** in `pyproject.toml`, and run `uv lock`. It's also in `docs/API.md` (the answer of `/api/health`) and in the table of `docs/GOALS.md`.
2. **open-dir, file-host and the browser have versions of their own**, `VERSION` in `downloaders/opendir.py`, `filehosts/browser.py` and `dlui_browser/protocol.py`. A release that changes what one does raises its second number, once. The first is for what people rely on, such as where files are saved. file-host's and the browser's first numbers are always the same: both go up when the two images have to be updated together.
3. **Retake Settings' screenshots** (`settings proxies`), which show the version (`uv sync` first, or it's the old one).
4. **Commit, push**, and wait for CI and Docker to pass.
5. **Push an annotated tag** on that commit, with the release's notes as its message:

```sh
git tag -s v1.1 --cleanup=whitespace -F notes.md && git push origin v1.1
```

CI publishes the `1.1` image (and `latest`, if it's the newest release), and a GitHub release with those notes. `--cleanup=whitespace` keeps their headings, which git takes for comments; `-s` signs the tag.

[uv]: https://docs.astral.sh/uv/
