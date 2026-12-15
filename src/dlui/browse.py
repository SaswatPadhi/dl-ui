"""How a downloaded file is shown: as the browser shows it (each browser what it can), and opened
by itself (its address in a tab), as a page of no site's."""

from __future__ import annotations

from pathlib import Path

# What a file is shown as, by its extension: pictures, videos, music, PDFs and pages, which
# browsers show as they are. Other files that read as text are shown as text.
SHOWN = {
    **dict.fromkeys((".mp4", ".m4v"), "video/mp4"),
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".ogv": "video/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    **dict.fromkeys((".opus", ".ogg", ".oga"), "audio/ogg"),
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    **dict.fromkeys((".jpg", ".jpeg", ".jpe"), "image/jpeg"),
    ".png": "image/png",
    ".apng": "image/apng",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".jxl": "image/jxl",
    **dict.fromkeys((".heic", ".heif"), "image/heic"),
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    **dict.fromkeys((".html", ".htm"), "text/html"),
}
# Text by its extension, whatever's in it (a page's source, a script: as text, never run).
TEXT = frozenset(
    ".txt .text .log .md .markdown .rst .json .jsonl .ndjson .csv .tsv .xml .yaml .yml .toml"
    " .ini .cfg .conf .nfo .srt .vtt .ass .ssa .lrc .description .m3u .m3u8 .cue .url .css .js"
    " .mjs .sh .py .diff .patch .sfv .md5 .sha1 .sha256".split()
)
TEXT_HEAD = 8192  # read of a file of another extension, to tell whether it's text
# Control characters in text: none but these (a log's colors, say), and those only now and then.
CONTROLS = bytes(sorted(set(range(32)) - set(b"\t\n\v\f\r\x1b")))

# A file opened by itself (its address in a tab) is a page of no site's: whatever it holds (a
# page, a script) can't run as dl-ui, nor fetch anything but from dl-ui (its pictures, say).
INERT = "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'self' 'unsafe-inline'"
SANDBOX = f"sandbox; {INERT}"


def policy(media_type: str) -> str:
    """A shown file's ``Content-Security-Policy``: SANDBOX, but for a PDF, which Safari doesn't
    show sandboxed. A PDF doesn't run as a page (its type is fixed: nosniff), and its scripts
    run in the PDF viewer's own sandbox, with no way to the network as it opens (as Chrome 158
    was seen to do: scripts that ask for one, as a PDF opens, get none)."""
    return INERT if media_type == "application/pdf" else SANDBOX


def media_type(path: Path) -> str | None:
    """What a file is shown as (its ``Content-Type``), or None if it isn't: a picture, a video
    or music, a PDF or a page (in the charset it says) by its extension; else text, by its
    extension or if its start reads as text (no NULs, hardly a control character): UTF-8 if
    it reads as that, else as the web reads old text (Windows-1252)."""
    ext = path.suffix.lower()
    if shown := SHOWN.get(ext):
        return shown
    charset = _charset(path)
    if charset is None and ext not in TEXT:
        return None
    return f"text/plain; charset={charset or 'windows-1252'}"


def _charset(path: Path) -> str | None:
    """A file's charset if it reads as text, else None."""
    try:
        with path.open("rb") as file:
            head = file.read(TEXT_HEAD)
    except OSError:
        return None
    if b"\0" in head or 100 * (len(head) - len(head.translate(None, CONTROLS))) > len(head):
        return None
    try:
        head.decode()
    except UnicodeDecodeError as e:
        if len(head) < TEXT_HEAD or e.start < len(head) - 3:  # (not a character cut short)
            return "windows-1252"
    return "utf-8"
