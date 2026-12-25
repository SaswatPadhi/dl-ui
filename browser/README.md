# dl-ui's browser

A container of its own for links that need a browser: file hosts whose free downloads have a countdown and a captcha. For each link it opens a Firefox that has never been anywhere, does the host's steps, has the user solve the captcha, and hands dl-ui the request for the file, for its curl to make. Then there's nothing left of that browser.

- **No network.** The container has none at all. Firefox's way out is a local socket of dl-ui's, one for each browser, which leads through that download's proxy profile. With dl-ui gone, it leads nowhere.
- **Jailed,** each in dl-ui's own jail (`src/dlui/jail`), so that browsers on different profiles can't get to each other.
- **Mozilla's own Firefox,** its folder as Mozilla ships it. What dl-ui sets is beside it: `policies.json`, and each run's profile.
- **As any other.** Each is on a real Linux desktop, drawn by how common it is. What a page can't see is switched off; what it can see is as Mozilla ships it, which the tests compare.
- **For Intel and AMD alone.** On ARM, a page can tell the processor by its arithmetic, and hardly anyone browses with Firefox there.

## Running it

```yaml
services:
  dl-ui:
    # … as ever, plus:
    volumes:
      - browser:/run/dl-ui-browser
  browser:
    image: ghcr.io/saswatpadhi/dl-ui-browser
    restart: unless-stopped
    network_mode: none
    sysctls:
      net.ipv6.conf.all.disable_ipv6: 1   # leave this out if the host has no IPv6
    read_only: true
    tmpfs:
      - /tmp:noexec,nosuid,nodev,mode=1777,size=16m
      - /runs:noexec,nosuid,nodev,mode=1777,size=2g
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    pids_limit: 2048
    mem_limit: 2500m                      # about 750 MB for each browser at once
    volumes:
      - browser:/run/dl-ui-browser:ro
volumes:
  browser:
```

Then `docker compose up -d`, and Settings has its Firefox beside the *file host* tool. It needs what dl-ui needs of the kernel (Linux 6.0 or later, with Landlock); from Linux 6.12 on, a page that took a browser over can't end another's either. At rest, it's one small Python process. Where Docker goes by SELinux (Fedora's can be told to), two containers only talk through a socket if both services have the same label: `security_opt: ["label=level:s0:c100,c200"]`. That hasn't been tried.

## What the two say

dl-ui listens on `control.sock` in the folder they share, and the browser's container connects, again and again until it's there. Each says JSON, a line each (up to 16 MB). All of it is about a run, by the name dl-ui gave it. Numbers of seconds may have a fraction.

**The container** says (`say`):

| | |
|---|---|
| `hello` | First of all: `protocol` (1), `firefox` (162.0.2) and the day it was `built`; `curl`, how `curl_cffi` says hello as that Firefox does; `room`, how many browsers at once there's memory for; `problem`, why nothing works here (`null`: it does) |
| `opened` | The link is being opened, on this `desktop` |
| `title` | What the page calls the file: `text` |
| `pressed` | A `step` of the recipe is done: its name |
| `wait` | The host's countdown began: `seconds`; `alone`: the user isn't needed after it either |
| `captcha` | Its `picture` (PNG, base64), each time it changes, `width` by `height`; `typing`: it has a text field; `seconds` left to answer it, if the recipe has a limit. No `picture`: it's answered, or gone |
| `ended` | `how`, below. Nothing's left of that browser by then |

| `how` | |
|---|---|
| `link` | The file's request, as Firefox had it ready: `link` has its `url`, `method`, `headers` (all of them, in their order) and, by a form (`POST`), its fields as they're sent (`body`). `asked`: the host has been asked for it once already, which a link that works once may not outlive |
| `limit` | Not now: the host's `text`, and the `seconds` till it is |
| `gone`, `refused` | There's no such file, or not without paying: the host's `text` |
| `late` | The captcha wasn't answered in time. Nothing was sent |
| `stopped` | dl-ui ended it |
| `failed` | `why`; and where a page was open, `page` (its `address`, `title` and `status`), its `picture`, and its `html` if no step was for it: what a recipe is mended by |

**dl-ui** says (`do`):

| | |
|---|---|
| `run` | A new one: its name (`run`); `relay`, the name of its socket in the shared folder (SOCKS5, host names and all); `link`; `exit`, what's known of its profile's: `address`, `timezone`, and `trip`, the seconds there and back; and the host's `recipe` |
| `point` | The user's finger on the captcha's picture: `x`, `y`, and whether it's `down`. A tap is one that is, and one that isn't |
| `write` | `text` they typed, into the field they tapped, in place of what's in it: 400 keys at most, ASCII's letters and Enter (`\n`) |
| `end` | That's enough |

What a page made the browser say is the page's word, more or less. The container takes only what it knows of it, and dl-ui should too.

## Recipes

How to go about a host: dl-ui's plugins for them, `/config/file-host/plugins/<host>.json`. They come with each run, so that a host's change needs no new image. Patterns are JavaScript's, whatever the case of the letters; elements are named by CSS selectors.

```json
{
  "name": "Example",
  "links": "^https?://example\\.com/file/(?<id>\\w+)(/(?<name>[^/?#]+))?",
  "between": 7200,
  "pages": "^https?://([^/]+\\.)?example\\.com/",
  "file": ["^https?://[^/]+\\.example\\.com/dl/"],
  "title": "h1.name",
  "captcha": {"box": "#tiles", "within": 100},
  "steps": [
    {"gone": "File not found"},
    {"limit": "wait (?:(?<hours>\\d+) hours?, )?(?<minutes>\\d+) minutes?", "seconds": 7200},
    {"name": "start", "press": "a.free", "wait": "var secs = (\\d+)"},
    {"name": "send", "press": "#captcha button"},
    {"name": "download", "press": "a.download"}
  ]
}
```

- **`name`**, **`links`** and **`between`** are for dl-ui alone: what the host is called; which links are its, with what one is of in the group `id` (however the link is written) and, where it says, the file's `name`; and how many seconds it wants from one free download to the next, if it does. So are **`alone`** (`true`: it mostly asks for nothing that's seen, so its downloads start by themselves, and ask for the user only if a captcha comes), **`like`**, another plugin that this one has all else of (a sister site: `"like": "example"`), and **`notes`**, yours.
- **`pages`**: the host's own pages, which the steps are for. One that opens in a new tab is the run's from then on; any other site's there is an ad, and closed.
- **`file`**: the addresses of files. They're never asked for here: their requests are handed over.
- **`title`**: what has the file's name on the page, for its card to have one before the file comes.
- **`steps`**: a few times a second, the first that applies is done.
  - `press`: a button, once it's there to be pressed; with `says`, the one of those named whose words are such (`"press": "button", "says": "^Free"`). If its click lands on something over it, such as an ad, it's pressed again. `wait`: the countdown it starts.
  - `wait` by itself: a countdown that's on the page.
  - `alone`, with either: by then the captcha is solved, if there was any to see, so the user needn't stay.
  - `limit`, `gone`, `refused`: words on the page that end it. A limit's length is in the pattern's groups (`days`, `hours`, `minutes`, `seconds`, or the first, in seconds), or else in `seconds`.
  - `on`: only at these addresses. `name`: what it's called in `pressed`, and where it fails.
- **`captcha`**: Cloudflare's, hCaptcha's and Google's are found by themselves, on any page, and nothing's pressed until one is answered (nor before it has come, where the page has its place). `box`: another kind's, with its own button in it; what the selector names is shown, all of it together. A button alone will do, on a host that wants a person's own press. `within`: how many seconds an answer is good for; then the browser is closed, before anything is sent. `typing`: `true` for one that's typed into in another site's frame, which can't be seen from the page (a field of the page's own is found by itself).

## Working on it

```sh
docker build -f browser/Dockerfile -t dl-ui-browser .
uv run pytest tests/browser                                         # the driver's parts
DLUI_BROWSER_IMAGE=dl-ui-browser uv run pytest tests/browser        # and the image (Docker, 7 minutes)
```

One of them, over HTTP/2, needs `uv pip install h2` first.

With `DLUI_BROWSER_OPTIONS="-v $PWD/browser/dlui_browser:/opt/dl-ui/dlui_browser:ro"`, the tests run what's in this folder rather than what's in the image.

- `dlui_browser/`: the driver, all that the container runs, and its extension for Firefox (`extension/`).
- `Dockerfile`, `firefox.sh` (fetched and its signature checked), `fonts.py` (the desktops'), `pick.py` with `keep.txt` (the image, picked file by file out of a whole Ubuntu: a package's new timer or startup script can't come along).

CI builds and tests it whenever something of it changes, publishes it as dl-ui's image is (`testing`, a release's `X.Y` and `latest`), and looks for a new Firefox every day. A test that fails with a new Firefox says what a page or a host could tell by it.
