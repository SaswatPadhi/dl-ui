# dl-ui's browser

An optional container beside dl-ui, for links that need a browser: file hosts whose free downloads have a countdown and a captcha. For each link it opens a Firefox that has never been anywhere, does the host's steps, has the user solve the captcha, and hands dl-ui the request for the file, for its curl to make. And sites that take one of dl-ui's tools for a bot: it gets past their check, for the tool to go on with its cookies. Then there's nothing left of that browser. Where the steps get stuck, the user can take it over for a while, as dl-ui says.

How to add it is in [dl-ui's README](../README.md#adding-the-browser); how to build and test it, in [DEVELOPMENT.md](DEVELOPMENT.md#the-browser).

- **No network.** The container has none at all. Firefox's way out is a local socket of dl-ui's, one for each browser, which leads through that download's proxy profile. With dl-ui gone, it leads nowhere.
- **Jailed,** each in dl-ui's own jail (`src/dlui/jail`), so that browsers on different profiles can't get to each other. (Before Linux 6.12, one that a page has taken over could end another's, and no more than that.)
- **Mozilla's own Firefox,** its folder as Mozilla ships it. What dl-ui sets is beside it: `policies.json`, and each run's profile.
- **As any other.** Each is on a real Linux desktop, drawn by how common it is, but never one that fewer than 1 in 2^15 people have, all of it together (its screen, fonts, colors, panels, processors and voices: their shares multiplied). What a page can't see is switched off; what it can see is as Mozilla ships it, which the tests compare.
- **At a site that checks who comes** (a *visit*), there's no recipe: it opens the page, and once the site has let it in, tells dl-ui its cookies there. A box to tick is ticked, once, as it comes to rest; if that isn't all, the captcha is the user's, as a file host's is. A site that goes on checking for 45 seconds, however many pages it takes for it, has it stuck. Its Firefox is one by Mozilla's own name, as dl-ui's tools go by that one.
- **For Intel and AMD alone.** On ARM, a page can tell the processor by its arithmetic, and hardly anyone browses with Firefox there.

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

## Communication protocol

<details>
<summary><b>Messages:</b> what the container says to dl-ui, and dl-ui to it</summary>

dl-ui listens on `control.sock` in the folder they share, and the browser's container connects, again and again until it's there. Each says JSON, a line each (up to 16 MB). All of it is about a run, by the name dl-ui gave it. Numbers of seconds may have a fraction.

**The container** says (`say`):

| | |
|---|---|
| `hello` | First of all: `protocol` (1), `firefox` (162.0.2) and the day it was `built`; `curl`, how `curl_cffi` says hello as that Firefox does; `room`, how many browsers at once there's memory for; `problem`, why nothing works here (`null`: it does); `watch` (`true`), that it sends a run's screen as dl-ui asks (below: an image from before says nothing of it); `browse` (`true`), that it opens a profile's browser (`run`, below); `visit` (`true`), that it goes to sites that check who comes |
| `opened` | The link is being opened, on this `desktop` |
| `title` | What the page calls the file: `text` |
| `pressed` | A `step` of the recipe is done: its name. Or a visit's box is ticked |
| `wait` | The host's countdown began: `seconds`; `alone`: the user isn't needed after it either |
| `captcha` | Its `picture` (PNG, base64), each time it changes, `width` by `height`; `typing`: it has a text field; `seconds` left to answer it, if the recipe has a limit. No `picture`: it's answered, or gone |
| `stuck` | The recipe's stuck, and the run held for the user (`hold`): `why`, `page`, `picture` and `html`, as `failed` has them. Its browser waits for them till dl-ui ends it, on the pages they go to too; nothing of the recipe's is done from then on but what ends it: the file's request, or the host's `limit`, `gone` or `refused` |
| `fields` | While it's held: where the page's text fields are on its window, as it's sent (below), each time that changes: `boxes`, each its x, y, width and height (32 at most). Those a tap reaches alone: in view, and not under anything else. In a profile's browser (`browse`), Firefox's address bar first, from the start |
| `ended` | `how`, below. Nothing's left of that browser by then |

| `how` | |
|---|---|
| `link` | The file's request, as Firefox had it ready: `link` has its `url`, `method`, `headers` (all of them, in their order) and, by a form (`POST`), its fields as they're sent (`body`). `asked`: the host has been asked for it once already, which a link that works once may not outlive |
| `in` | A visit's: the site has let it in, at this `address`. What it calls itself (`agent`), and the `cookies` that go with what's asked for there (200 at most), each its `name`, `value`, `domain` and `path`, whether it's for that host `alone`, `secure`, kept from scripts (`http`), and `until` when (seconds since 1970; `null`: till it's closed) |
| `limit` | Not now: the host's `text`, and the `seconds` till it is |
| `gone`, `refused` | There's no such file, or not without paying: the host's `text` |
| `late` | The captcha wasn't answered in time. Nothing was sent |
| `stopped` | dl-ui ended it |
| `failed` | `why`; and where a page was open, `page` (its `address`, `title` and `status`), its `picture`, and its `html` (3 MB of it at most) if no step was for it: what a recipe is mended by |

**dl-ui** says (`do`):

| | |
|---|---|
| `run` | A new one: its name (`run`); `relay`, the name of its socket in the shared folder (SOCKS5, host names and all); `link`; `exit`, what's known of its profile's: `address`, `timezone`, and `trip`, the seconds there and back; the host's `recipe`; and with `hold` (`true`), stuck, it waits for the user (`stuck`) rather than failing. With `browse` (`true`), a profile's browser, with neither `link` nor `recipe`: a blank page, the user's from the start (`mouse`, `wheel`, `key`, `type`) till dl-ui ends it; it says `opened`, then `fields` as they change, those of the tab in view; its tabs are all the user's, none of them closed for them (an ad's, say); a file's request is stopped, as ever, and ends nothing. With `visit` (`true`), a page of a site's that checks who comes: `link`, and no `recipe`; it ends `in`, and a file or anything else that the site answers with at that address is as good as a page |
| `point` | The user's finger on the captcha's picture: `x`, `y`, and whether it's `down`. A tap is one that is, and one that isn't |
| `write` | `text` they typed, into the field they tapped, in place of what's in it: 400 keys at most, ASCII's letters and Enter (`\n`) |
| `mouse` | While it's held: the user's mouse, or finger, moved to `x`, `y` on its window, as it's sent (below), and whether its button's `down` |
| `wheel` | While it's held: its wheel, turned at `x`, `y`: so many clicks `down` (fewer than none: up), and `right` (left), 20 each at most |
| `key` | While it's held: a key they pressed, by its name as a page has it (`KeyboardEvent.key`): one of ASCII's letters, or `Enter`, `Backspace`, `Tab`, `Delete`, the arrows, `Home`, `End`, `PageUp`, `PageDown` or `F5`; with `shift`, and with `ctrl`, which goes with `a`, `c`, `v`, `x`, `y`, `z`, `Backspace`, `Delete`, `ArrowLeft`, `ArrowRight`, `Home` and `End` alone (none that closes the browser, or opens another) |
| `type` | While it's held: `text` they typed, where the page's cursor is, as `write` has it |
| `watch` | Its screen, sent to `screen`, the name of a socket of dl-ui's in the shared folder, once its browser is up, for as long as dl-ui keeps that open (another `watch` takes its place) |
| `end` | That's enough |

What a page made the browser say is the page's word, more or less. The container takes only what it knows of it, and dl-ui should too.

**Its screen** (`watch`): Firefox's window, bars and all, where its desktop has it (where its page said it was came out wrong: the bars in it, and as much of the page's foot cut off). Frames, a frame at a time, each sent once dl-ui has said it has the one before (a byte, `1`), 30 a second at most, and only as something's drawn or the mouse moves. Little-endian: `F`, how many bytes follow (4 bytes); the screen's width and height (2 bytes each); the mouse's x and y (2 bytes each; `0xFFFF`: not known, or not on it) and whether its button's down (1); how many parts follow (2); and each part: its x, y, width and height (2 bytes each), then its pixels, row by row, 4 bytes each (blue, green, red, and one that isn't anything). The first frame has all of the screen; each after it, the 64 px tiles that changed since, as rectangles of them.

</details>
