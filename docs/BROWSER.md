# dl-ui's browser

An optional container beside dl-ui, for links that need a browser: file hosts whose free downloads have a countdown and a captcha. For each link it opens a Firefox that has never been anywhere, does the host's steps, has the user solve the captcha, and hands dl-ui the request for the file, for its curl to make. Then there's nothing left of that browser. Where the steps get stuck, the user can take it over for a while, as dl-ui says; and where there are none yet, they do it all by hand, once, for dl-ui to learn them.

How to add it is in [dl-ui's README](../README.md#adding-the-browser); how to build and test it, in [DEVELOPMENT.md](DEVELOPMENT.md#the-browser).

- **No network.** The container has none at all. Firefox's way out is a local socket of dl-ui's, one for each browser, which leads through that download's proxy profile. With dl-ui gone, it leads nowhere.
- **Jailed,** each in dl-ui's own jail (`src/dlui/jail`), so that browsers on different profiles can't get to each other. (Before Linux 6.12, one that a page has taken over could end another's, and no more than that.)
- **Mozilla's own Firefox,** its folder as Mozilla ships it. What dl-ui sets is beside it: `policies.json`, and each run's profile.
- **As any other.** Each is on a real Linux desktop, drawn by how common it is, but never one that fewer than 1 in 2^15 people have, all of it together (its screen, fonts, colors, panels, processors and voices: their shares multiplied). What a page can't see is switched off; what it can see is as Mozilla ships it, which the tests compare. What Firefox would ask over a page isn't shown, except in a profile's browser: whether the page may send notifications or know the location stays unanswered, and one that asks not to be left is left.
- **Its health** (`docker ps`): *healthy* while it's connected to dl-ui, on a host that lets it isolate Firefox; `docker inspect` says what's wrong otherwise. Checked every 30 seconds, as dl-ui's own is.
- **For Intel and AMD alone.** On ARM, a page can tell the processor by its arithmetic, and hardly anyone browses with Firefox there.

## Plugins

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
    {"limit": "Come back in", "in": "#notice", "seconds": 7200},
    {"name": "start", "press": "a.free", "wait": "var secs = (\\d+)"},
    {"name": "send", "press": "#captcha button"},
    {"name": "download", "press": "a.download"}
  ]
}
```

- **`name`**, **`links`** and **`between`** are for dl-ui alone: what the host is called; which links are its, with what one is of in the group `id` (however the link is written) and, where it says, the file's `name`; and how many seconds it wants from one free download to the next, if it does. So are **`parallel`** (how many downloads at once it lets an address have, 1 to 20; 1 without it), **`alone`** (`true`: it mostly asks for nothing that's seen, so its downloads start by themselves, and ask for the user only if a captcha comes), **`no_resume`** (`true`: it never sends part of a file, even if its server says that it does, so a download that stops starts over, and its file's end isn't asked for), **`like`**, another plugin that this one has all else of (a sister site: `"like": "example"`), and **`notes`**, yours.
- **`pages`**: the host's own pages, which the steps are for. One that opens in a new tab is the run's from then on; any other site's there is an ad, and closed, even if an address of the host's leads to it. If a click leads the run's own tab to another site's page, the run goes back after 15 seconds (3 times at most), unless it's led back to the host by then, or that page has a captcha. So a page of another site's that's on the way to the file belongs in here too.
- **`file`**: the addresses of files. They're never asked for here: their requests are handed over.
- **`title`**: what has the file's name on the page, for its card to have one before the file comes.
- **`steps`**: a few times a second, the first that applies is done.
  - `press`: a button, once it's there to be pressed; with `says`, the one of those named whose words are such (`"press": "button", "says": "^Free"`). If its click lands on something over it, such as an ad, it's pressed again. `wait`: the countdown it starts.
  - `close`, with or without `says`: a button that puts away what covers the page, pressed as `press` is, but before a captcha is answered too, as it may cover that.
  - `wait` by itself: a countdown that's on the page.
  - `alone`, with either: by then the captcha is solved, if there was any to see, so the user needn't stay.
  - `limit`, `gone`, `refused`: words on the page that end it. A limit's length is in the pattern's groups (`days`, `hours`, `minutes`, `seconds`, or the first, in seconds), or else in `seconds`.
  - `in`, with any of these three or `wait`: the element that has the words, by a selector: they're looked for in it alone. How long it says is read from its text then, however that's written ("1 hour, 5 minutes", "2h 5m", "an hour", "1:05:00"), with no groups; of several times, the shortest. A countdown's number by itself (`"wait": "^\\d+$"`) is of seconds, and one of more than 5 minutes is taken for a limit, not waited for.
  - `on`: only at these addresses. `name`: what it's called in `pressed`, and where it fails.
- **`captcha`**: Cloudflare's, hCaptcha's and Google's are found by themselves, on any page, and nothing's pressed until one is answered (nor before it has come, where the page has its place). `box`: another kind's, with its own button in it; what the selector names is shown, all of it together. A button alone will do, on a host that wants a person's own press. `within`: how many seconds an answer is good for; then the browser is closed, before anything is sent. `typing`: `true` for one that's typed into in another site's frame, which can't be seen from the page (a field of the page's own is found by itself).
- **What a page says or asks in a box** of its own (`alert`, `confirm`, `prompt`) is answered with OK after 2 to 3 seconds, as nothing on it can be pressed till then. Where there's no plugin yet, and it's all done by hand, that's yours to answer.

## By hand

A host without a plugin has none of its pages gone through by itself. Take over its download, and get to the file as you would in any browser: dl-ui learns a plugin from what you did. It's to be reviewed first (**Review plugin**, on the download's card): each line says where it's from, and nothing is used before you merge it.

- **What it learns:** which links are the host's, from the one you added; where the file came from; each button that led to it, and none that did nothing; countdowns; a captcha of the host's own, and what closes a box that covers the page. What it can't know from one download, it leaves out: how long the host wants between two (`between`), say.
- **Ads:** another site's page that would open in a new tab is closed before it loads (or as it's answered, if an address of the host's led there). The window says so for 5 seconds, with a button that opens it after all.
- **What it finds** is outlined on the page. A countdown is shown as it goes. What may be the host's limit ("Come back in 1 hour and 5 minutes": from 5 minutes to 2 days, beside a word such as *wait*, *limit*, *again* or *next*), or say that the file was removed ("The owner took this file down"), is asked about once it's been there for 3 seconds: confirmed, the download waits that long, or fails, and it's in the plugin.
- **What it doesn't find,** you can show it: **Select element** (the target in the window's bar), then the part of the page, then what that is: a countdown, a captcha, a download limit, a removed file or premium alone. The last three end it at once, as the plugin will from then on. What's inside another site's frame can't be selected, nor can words in a picture be read.
- **By their elements:** a plugin has where these are on the page (`in`, above), so that each time, what's there then is read. A limit that gives no time, or gives it in another language than English, takes as long as its download's *Wait if limited* says.
- **A plugin that got stuck** is learned from in the same way, as you take over: the window says which button it's missing, and it only gets lines added.
- **A plugin that works** may be shown to be better by a download it did by itself: that one's card has **Improve plugin**, to be reviewed in the same way, each change with its reason. It's for what such a run tells: a countdown, a limit, a removed file or premium alone that the plugin looks for on the whole page, read from its own element (`in`) instead; the file's address (`file`), so that it's requested once, not twice; another site's page on the way (`pages`); no captcha (`alone`); no part of the file to be had (`no_resume`). Its buttons stay as they are. One download of a host's has that at a time, and what you ignore isn't suggested again.
- **What was what:** *Recording* has all that you did, page by page, and what each was taken for: a step, a captcha, a button that only closes what's over the page, a countdown, or nothing, and why. If one was something else, say so: the plugin is made again with it.
- **Tried on the recording:** at each change, the plugin goes through the recorded pages, without asking the host for anything: what it gets past is ticked, and what it stops at says why. (A click left out that changed nothing to be seen can't be told from one that did nothing.)
- **Saved recordings:** the one that each change of a plugin came from is saved, and that of a download which the plugin got through by another route than in any that is: other buttons, another order, another captcha. The last 20 of each host are (or as Settings has it), a few KB each, in `/config/file-host/recordings/<plugin>/`, with made-up names in place of the file's, its link's and other codes. *Review plugin* and the plugin editor try the plugin on all of them, as it's edited (*Works on 4 of 5*).
- **The recording** is a HAR, as a browser's own developer tools save it, for you to look at or to mend a plugin by. The cookies' values, your address and what you typed aren't in it. It's kept with the download, till its plugin is merged or ignored.

## Communication protocol

<details>
<summary><b>Messages:</b> what the container says to dl-ui, and dl-ui to it</summary>

dl-ui listens on `control.sock` in the folder they share, and the browser's container connects, again and again until it's there. Each says JSON, a line each (up to 16 MB). All of it is about a run, by the name dl-ui gave it, except `hello` and `usage`. Numbers of seconds may have a fraction.

**The container** says (`say`):

| | |
|---|---|
| `hello` | First of all: `version` (2.0), this image's own: it works with a dl-ui whose file-host has the same first number (`protocol`: that number by itself, which dl-ui 3.9 and before go by); `firefox` (162.0.2) and the day it was `built`; `curl`, how `curl_cffi` says hello as that Firefox does; `room`, how many browsers at once there's memory for; `problem`, why nothing works here (`null`: it does) |
| `usage` | Not about a run: the CPU time and memory its container has used, as dl-ui asks (`usage`, below). `at`, when it was read (seconds on the container's monotonic clock); `cpu`, microseconds of CPU time since the container started; `memory`, bytes in use, counted as `docker stats` does. `null` where its cgroup can't be read. dl-ui adds them to its own share in the Tasks window |
| `opened` | The link is being opened, on this `desktop` |
| `title` | What the page calls the file: `text` |
| `pressed` | A `step` of the plugin is done: its name |
| `wait` | The host's countdown began: `seconds`; `alone`: the user isn't needed after it either |
| `captcha` | Its `picture` (PNG, base64), each time it changes, `width` by `height`; `typing`: it has a text field; `seconds` left to answer it, if the plugin has a limit. No `picture`: it's answered, or gone. While there's one, the user's hand may go to it anywhere on the window too (`mouse`, `wheel`, `key`, `type`), after which the plugin goes on |
| `stuck` | The plugin's stuck, and the run held for the user (`hold`): `why`, `page`, `picture` and `html`, as `failed` has them. Its browser waits for them till dl-ui ends it, on the pages they go to too; nothing of the plugin's is done from then on but what ends it: the file's request, or the host's `limit`, `gone` or `refused` |
| `fields` | While it's held, or a captcha waits: where the page's text fields are on its window, as it's sent (below), each time that changes: `boxes`, each its x, y, width and height (32 at most). Those a tap reaches alone: in view, and not under anything else. In a profile's browser (`browse`), Firefox's address bar first, from the start |
| `marks` | What's to be outlined on its page, each time that changes: `marks`, each what it is (`as`): what the plugin presses (`press`, `close`), a `captcha`, the page's countdown (`count`), or what ends it (`limit`, `gone`, `refused`); while it's held, the countdown, or what may be the host's `limit`, or say that the file's `gone`. Each has its `box` on that window (x, y, width and height; `null`: out of view), the `text` there, how many `seconds` that says, and `by`, a selector for its element |
| `seen` | What happens in a run, each thing as it does, for dl-ui to learn a plugin from what the user did, and to try plugins on (`seen`: its kind is `k`, its time `t`, in milliseconds since 1970; below). Nothing of a profile's browser |
| `read` | What's at a place, as dl-ui asked (`read`, below): `found`, its `box`, `text`, `seconds` and `by`, as `marks` has them (`null`: there's nothing) |
| `ended` | `how`, below. Nothing's left of that browser by then |

| `how` | |
|---|---|
| `link` | The file's request, as Firefox had it ready: `link` has its `url`, `method`, `headers` (all of them, in their order) and, by a form (`POST`), its fields as they're sent (`body`). `asked`: the host has been asked for it once already, which a link that works once may not outlive |
| `limit` | Not now: the host's `text`, and the `seconds` till it is |
| `gone`, `refused` | There's no such file, or not without paying: the host's `text`. With these and `limit`, `by`: a selector for what has it, where the plugin looked on the whole page |
| `late` | The captcha wasn't answered in time. Nothing was sent |
| `stopped` | dl-ui ended it |
| `failed` | `why`; and where a page was open, `page` (its `address`, `title` and `status`), its `picture`, and its `html` (3 MB of it at most) if no step was for it: what a plugin is mended by |

| `k` | |
|---|---|
| `page`, `again` | A page came, or was gone back to: its `url`, its `tab`, and `doc`, a name of its own, which all that it tells after that has too |
| `look` | What there is on it to be pressed, each time that changes: `on`, by numbers, and `fresh`, what each new one is, or says now: its `tag`, `type`, words (`says`; an icon's `label`), where it `leads`, and `names`, the CSS selectors it answers to. `nodes`: where they are, by numbers: what each is in (`0`: nothing), its tag and its attributes, and the same of all that it's in; each once, and again as its attributes change (8 times at most) |
| `press` | One of them was pressed, by the plugin or the user (`n`, and `el`, as `fresh` has it), or another part of the page (`button`: `false`); on a `picture` or not. `by`: the steps that would press it and no other, the most telling first; `known`: the plugin's own that would; `up`: it and what it's in, each with its `size`, whether it's `over` the page, and `by`, a selector for it. `under`: it says nothing, and was over a button that says this (an ad's empty layer). `nodes`, as `look` has them |
| `after` | 0.7 s later: which of those had `gone` |
| `typed` | They typed in a field: which, and never what |
| `text` | `lines` of the page's text that are new, but for their numbers |
| `count` | A `line` of the page counts down, `from` so many seconds, in the element that the selector `by` names, which `says` this by itself; `marked`: the user says so |
| `mark` | The user says that a part of the page is its captcha: `n`, `up` and `nodes`, as `press` has them |
| `captcha` | One of a `kind` known has come, is `answered`, or is gone (`null`) |
| `names` | What there is on the page that looks like a file's name, and a selector for each |
| `tab`, `ad` | A page opened another in a new tab: the host's own, which the run goes on in, or another site's (`url`), closed before it was asked for. Both, if an address of the host's led to another site's page: closed as it was answered |
| `ask`, `sent`, `answer`, `body`, `done`, `failed` | A request, by its `id`: what was asked for and by which page, the headers sent, the answer's, its body (text and pictures, base64: 3 MB each at most, 30 MB in all), and how it ended. No headers or bodies before the run is the user's |

**dl-ui** says (`do`):

| | |
|---|---|
| `run` | A new one: its name (`run`); `relay`, the name of its socket in the shared folder (SOCKS5, host names and all); `link`; `referer`, the page that the link is said to come from (whole, but a page of `https://` isn't told to a site of `http://`, as in any browser; without one, the link is typed, and comes from none): it's opened as if it were clicked there, so its host is told that page (`Referer`), and so are its page's own scripts (`document.referrer`), and the page itself is never asked for; `exit`, what's known of its profile's: `address`, `timezone`, and `trip`, the seconds there and back; the host's `plugin`; and with `hold` (`true`), stuck, it waits for the user (`stuck`) rather than failing. Without a `plugin`, it's the user's from the start: a page of a site that it has been at, opened in a new tab, stays, any other site's is closed (`open`, below), and the first file asked for ends it (`asked`, as no plugin knows it by its address). With `browse` (`true`), a profile's browser, with neither `link` nor `plugin`: a blank page, the user's from the start (`mouse`, `wheel`, `key`, `type`) till dl-ui ends it; it says `opened`, then `fields` as they change, those of the tab in view; its tabs are all the user's, none of them closed for them (an ad's, say); a file's request is stopped, as ever, and ends nothing |
| `point` | The user's finger on the captcha's picture: `x`, `y`, and whether it's `down`. A tap is one that is, and one that isn't |
| `write` | `text` they typed, into the field they tapped, in place of what's in it: 400 keys at most, ASCII's letters and Enter (`\n`) |
| `mouse` | While it's held, or a captcha waits: the user's mouse, or finger, moved to `x`, `y` on its window, as it's sent (below), and whether its button's `down`. Pressed where the mouse isn't (a phone's tap), the mouse glides there first, along a hand's curve, as a plugin's presses do. What comes meanwhile keeps the gaps it came with (a quarter of a second at most), as all of the user's input does: the click's release, a drag's moves |
| `wheel` | As `mouse`: its wheel, turned at `x`, `y`: so many clicks `down` (fewer than none: up), and `right` (left), 20 each at most; where the mouse isn't (a phone's drag), it glides there first |
| `key` | As `mouse`: a key they pressed, by its name as a page has it (`KeyboardEvent.key`): one of ASCII's letters, or `Enter`, `Backspace`, `Tab`, `Delete`, the arrows, `Home`, `End`, `PageUp`, `PageDown` or `F5`; with `shift`, and with `ctrl`, which goes with `a`, `c`, `v`, `x`, `y`, `z`, `Backspace`, `Delete`, `ArrowLeft`, `ArrowRight`, `Home` and `End` alone (none that closes the browser, or opens another) |
| `type` | As `mouse`: `text` they typed, where the page's cursor is, as `write` has it |
| `open` | While it's held: a pop-up that was closed (`ad`), after all, by its `link`. Its site's are let through from then on |
| `read` | While it's held: what's at `x`, `y` on its window, to be told (`read`, above) |
| `mark` | While it's held: that is the page's countdown (`as`: `count`) or its `captcha`, in the user's word, to be recorded (`seen`) |
| `watch` | Its screen, sent to `screen`, the name of a socket of dl-ui's in the shared folder, once its browser is up, for as long as dl-ui keeps that open (another `watch` takes its place) |
| `end` | That's enough |
| `usage` | Not about a run: how much CPU time and memory the container has used (`usage`, above). dl-ui asks once a second while a page shows the Tasks window, and only if the `hello` said `usage` |

What a page made the browser say is the page's word, more or less. The container takes only what it knows of it, and dl-ui should too.

**Its screen** (`watch`): Firefox's window, bars and all, where its desktop has it (where its page said it was came out wrong: the bars in it, and as much of the page's foot cut off). Frames, a frame at a time, each sent once dl-ui has said it has the one before (a byte, `1`), 30 a second at most, and only as something's drawn or the mouse moves. Little-endian: `F`, how many bytes follow (4 bytes); the screen's width and height (2 bytes each); the mouse's x and y (2 bytes each; `0xFFFF`: not known, or not on it) and whether its button's down (1); how many parts follow (2); and each part: its x, y, width and height (2 bytes each), then its pixels, row by row, 4 bytes each (blue, green, red, and one that isn't anything). The first frame has all of the screen; each after it, the 64 px tiles that changed since, as rectangles of them.

</details>
