"""Why a download failed, in a few plain words, for its card: its tool says it in its own, for a
command line (which option to give it, at which link), and those are its log's."""

from __future__ import annotations

import re
from collections.abc import Iterable

MOST = 80  # characters: what no row below has words for is cut there

# What an error means, by the words in it: the first row any of whose it has. (As curl, gallery-dl,
# megatools and yt-dlp word them, and dl-ui its own.)
_ROWS = (
    # dl-ui's own
    (
        "Blocked by killswitch",
        r"killswitch (?:refused|blocked)|(?:around|bypassing) the proxy profile",
    ),
    (
        "Browser not running",
        r"^dl-ui's browser (?:isn't running|is not running|went away|disconnected)",
    ),
    ("Browser out of date", r"^dl-ui's browser is too old"),
    ("dl-ui out of date", r"^dl-ui is too old"),
    ("Web page, not a file", r"^a web page\b"),
    ("Not an open directory", r"^not an open directory"),
    (
        "Can't read listing",
        r"^its listing isn't one\b|^unrecognized listing format\b"
        r"|\bnot a (?:bucket(?:'s)? )?listing\b",
    ),
    ("Redirected", r"^(?:it led|redirected) elsewhere"),
    ("Name can't be saved", r"^(?:its|file) name can(?:'t| ?not) be saved"),
    ("Not installed", r"\bis(?:n't| not) installed$"),
    ("Too slow", r"^too slow\b"),
    ("Internal error", r"^internal error"),
    ("No space left", r"no space left|disk is full"),
    ("Can't write to Downloads", r"permission denied: '|read-only file system"),
    ("File name too long", r"file ?name too long"),
    ("Converting failed", r"^postprocessing\b|\bffmpeg exited|conversion failed"),
    # (what its site said, before its tool's last word: not found)
    ("Access denied", r"^HTTP Error 403 \(before "),
    ("Server error", r"^HTTP Error 503 \(before "),
    # Its site's limits
    ("Over quota", r"transfer quota|over quota|\bEOVERQUOTA\b"),
    ("Too many requests", r"\b429\b|too many requests|rate.?limit"),
    # There, but not from here, not for everyone, or not yet
    (
        "Not available in your country",
        r"\bcountr(?:y|ies)\b|\bregion\b|geo.?(?:restrict|block)|your location|licensed to users in"
        r"|available in \w+ only",
    ),
    (
        "Taken down",
        r"\bEBLOCKED\b|taken down|\bcopyright\b|\bterminated\b|terms of (?:service|use)",
    ),
    ("Private video", r"\bprivate (?:video|show)\b|\bvideo is private"),
    ("Private", r"\bprivate\b"),
    ("Members only", r"\bmembers?\b|\bsubscri\w+|\bpremium\b|\bTV providers?\b"),
    ("Paid only", r"\bpurchase\w*|\brent(?:al|ed)?\b|\bpaid\b|\bpay(?:ment|ing)?\b"),
    ("DRM-protected", r"\bDRM\b"),
    (
        "Wrong password",
        r"(?:wrong|invalid|incorrect|bad)\b[^.]{0,24}\bpassword|password\b[^.]{0,24}\bcorrect"
        r"|password, not the one given",
    ),
    ("Password required", r"\bpassword\b(?!, or --netrc|, --netrc)|\bpasscode\b"),
    ("Captcha required", r"\bcaptcha\b"),
    (
        "Sign in required",
        r"\b(?:sign|log)(?:ged|ging)?[ -]?in\b|\blog into\b|\blogin\b|\bcookies?\b|\baccount\b"
        r"|\bregister\w*|\bcredentials\b|\bauthenticat\w+|\bauthoriz\w+|\bAuthRequired\b|\b401\b"
        r"|\bage\b|\badult\b",
    ),
    (
        "Blocked by site",
        r"\bbots?\b|\bcloudflare\b|\bddos-guard\b|\bchallenge\b|\bblocked\b|\brejected by",
    ),
    (
        "Not available yet",
        r"will (?:begin|start|be available)|premieres? (?:in|will)|\bupcoming\b|\bscheduled\b"
        r"|not (?:yet )?(?:started|available yet)|still (?:being )?(?:upload|process)\w*|not yet",
    ),
    ("Not live now", r"\bis (?:now )?offline\b|not (?:currently )?(?:live|streaming|broadcasting)"),
    # Not there
    ("Not found", r"\b404\b|\b410\b|\bENOENT\b|not found\b(?!: )|\bnot be found|n[o']t exist"),
    ("Removed", r"\bremoved\b|\bdeleted\b|no longer available"),
    (
        "Unavailable for now",
        r"\b(?:temporar\w+|currently) unavailable|\bmaintenance\b|try again later",
    ),
    ("Quality not available", r"requested format is not available"),
    ("Unavailable", r"(?<!service )\bunavailable\b|\bnot available\b"),
    (
        "Unsupported link",
        r"^unsupported url|not a valid url|\bEKEY\b|wrong key|invalid key$|invalid mega",
    ),
    (
        "Nothing to download",
        r"^no (?:files|results)|\bno (?:valid |suitable |supported |playable )*"
        r"(?:video|audio|media|formats?|streams?|sources?|episodes?)\b|(?:does|do)(?: not|n't)"
        r" (?:have|contain) (?:a |any )?(?:video|audio|track)|is not a (?:video|media)",
    ),
    # On the way there
    (
        "Proxy not answering",
        r"resolve proxy|\bproxy connect aborted\b|connect(?:ion)? to (?:the )?proxy"
        r"|\bsocks[45]?\b|\bproxyerror\b",
    ),
    ("Site not found", r"resolve host|name or service not known|getaddrinfo"),
    ("Certificate problem", r"certificate|\bSSL\b|\bTLS\b"),
    (
        "No answer",
        r"\b408\b|timed? ?-?out|no answer|no response|empty reply|unreachable"
        r"|connection (?:refused|reset|aborted|error|broken)|closed connection"
        r"|failed to establish a new connection"
        r"|(?:could ?n.t|could not|failed to) connect|\bETEMPUNAVAIL\b|\bEAGAIN\b",
    ),
    ("Damaged", r"\bMAC mismatch\b"),
    (
        "Connection lost",
        r"size mismatch|content too short|partial file|incomplete|did not get any data"
        r"|transfer closed|broken pipe",
    ),
    ("Access denied", r"\b403\b|\bforbidden\b|\bdenied\b|not allowed|\bEACCESS\b"),
    ("Server error", r"\b5\d\d\b(?! \w*bytes)|server error|service unavailable"),
    # Its site isn't as the tool knows it (as a newer one may)
    (
        "Can't read page",
        r"\b(?:unable|could ?n.t|could not|can ?not|can.t|failed) (?:to )?(?:extract|find|parse|"
        r"decode|decrypt|recognize|solve|get|obtain|fetch|retrieve|identify|resolve)\b"
        r"|^(?:unexpected|missing|unknown|unrecognized|unsupported|its page:|host page:) ",
    ),
    (
        "Can't list files",
        r"^couldn't list its files|^its files weren't listed|^could not list the files\b"
        r"|^the files were not listed",
    ),
)
_MEANS = tuple((re.compile(words, re.I), means) for means, words in _ROWS)
# Those that may be over by themselves, asked again a while later
FOR_NOW = frozenset(
    {
        *("Too many requests", "Unavailable for now", "Proxy not answering", "Site not found"),
        *("No answer", "Connection lost", "Server error"),
    }
)
# Those that may be the tool's own doing, as may what no row has words for: another that knows the
# site may find something there (``queue.hunches``). A site that says no, or wants a sign-in or a
# captcha, isn't asked by one tool after another
ITS_OWN = frozenset(
    {"Nothing to download", "Unsupported link", "Can't read page", "Can't list files"}
)
# A site that looks at who comes before it answers, by a tool's words for it (or scripts/firefox's)
_CHECKS = re.compile(
    r"\b(?:cloudflare|ddos-guard|powblock)\b.{0,20}\b(?:challenge|captcha|protection)\b"
    r"|\banti-?bot\b|\bnot a (?:ro)?bot\b|^\[dl-ui\] turned down \(\d+, a check\)",
    re.I,
)
# How it answered, by HTTP's status in an error
_STATUS = re.compile(r"(?:\bHTTP Error |\breturned error: |\bstatus (?:code )?|['(])([45]\d\d)\b")
# Which part of the tool says so, of which video ("[youtube] dQw4w9WgXcQ: "), or as it did what; and
# of an error that no row has words for, its kind ("HttpError: "), its links, and what to tell the
# tool
_FROM = re.compile(
    r"^(?:(?:ERROR: )?\[[^\]]+\] (?:[^\s:]+: )?|(?:Couldn't|Could not) list the files: )"
)
_KIND = re.compile(r"^\w*(?:Error|Exception): ")
_LINK = re.compile(r" *(?:\b(?:for|at|from) )?(?:'\w+://[^']*'|\w+://\S+)")
_ADVICE = re.compile(
    r"[.;,]? *\b(?:use|see|pass|try|please)\b.*(?:--|\w+://|report).*$", re.I | re.S
)
_WORD = re.compile(r"[a-z]+(?![-\w])")  # (not a name: "gallery-dl")


def known(error: str) -> str | None:
    """What ``error`` means, by the words in it; None: none of the rows above has any."""
    text = _FROM.sub("", error)
    return next((means for words, means in _MEANS if words.search(text)), None)


def checked(said: Iterable[str]) -> bool:
    """Whether a site looked at who came first, by what a tool said."""
    return any(_CHECKS.search(line) for line in said)


def is_forbidden(error: str) -> bool:
    """Whether a site answered a 403: no, and by itself no word of a check (``checked``)."""
    status = _STATUS.search(error)
    return bool(status and status[1] == "403")


def short(error: str | None) -> str | None:
    """``error`` (a tool's, or dl-ui's own) in a few words, for people; None: there's none."""
    if not error:
        return None
    if means := known(error):
        return means
    text = _KIND.sub("", _FROM.sub("", error))
    text = _LINK.sub("", _ADVICE.sub("", text)).split("\n")[0].strip(" :.,;")
    if len(text) > MOST:
        text = f"{text[:MOST].rsplit(' ', 1)[0].rstrip(' :.,;')}…"
    if _WORD.match(text):
        text = text[0].upper() + text[1:]
    return text or "See log"
