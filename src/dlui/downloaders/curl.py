"""curl: plain HTTP(S) file downloads."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any
from urllib.parse import urlsplit

from dlui.downloaders.base import (
    Downloader,
    JobState,
    RunContext,
    find_binary,
    fit_name,
    host_folder,
    is_direct_file_url,
    limit_rate,
    url_basename,
)
from dlui.options import OptionSpec
from dlui.proxies import curl_proxy_args

_RESULT = "[dlui-result] "
# curl's progress meter, e.g.
# " 65  585k   65  384k    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
_METER = re.compile(
    r"^\s*(?P<pct>\d{1,3})\s+(?P<total>[\d.]+[kMGTP]?)\s+(?P<pct_recv>\d{1,3})\s+"
    r"(?P<recv>[\d.]+[kMGTP]?)\s+\d{1,3}\s+[\d.]+[kMGTP]?\s+(?P<avg>[\d.]+[kMGTP]?)\s+"
    r"[\d.]+[kMGTP]?\s+(?P<t_total>[\d:\-]+|--:--:--)\s+(?P<t_spent>[\d:\-]+|--:--:--)\s+"
    r"(?P<t_left>[\d:\-]+|--:--:--)\s+(?P<speed>[\d.]+[kMGTP]?)\s*$"
)
_UNITS = {"": 1, "k": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}
# curl may print its error right after a meter update, on the same line
_CURL_ERROR = re.compile(r"curl: \((\d+)\) (.*)$")
# The response headers (-D -): a status line, then "Name: value" lines.
_STATUS = re.compile(r"HTTP/[\d.]+ (\d{3})")
_RANGES = re.compile(r"accept-ranges:\s*bytes\b", re.I)
_PART = re.compile(r"content-range:\s*bytes\s+(\d+)-", re.I)  # where the part sent starts
# The name a server gives a file, as curl -J takes it: filename= (not filename*=), its last part
_DISPOSITION = re.compile(
    r"content-disposition:.*?;\s*filename=(?:\"([^\"]*)|'([^']*)|([^;]*))", re.I
)
# A pre-proxy in curl's config file, which a profile's proxy would be reached through.
_PREPROXY = re.compile(r"^[ \t]*(?:--)?preproxy\b.*\n?", re.M)


def _size(text: str) -> int:
    unit = text[-1] if text[-1] in _UNITS and not text[-1].isdigit() else ""
    number = text[:-1] if unit else text
    return int(float(number) * _UNITS[unit])


def _seconds(text: str) -> int | None:
    if "-" in text:
        return None
    total = 0
    for part in text.split(":"):
        total = total * 60 + int(part)
    return total


class Curl(Downloader):
    id = "curl"
    name = "curl"
    binary = "curl"
    homepage = "https://curl.se"
    description = "Plain file downloads over HTTP(S)."
    permanent_errors = re.compile(r"not supported|URL rejected|illegal format")
    options = (
        OptionSpec(
            "filename",
            "Filename",
            "text",
            "",
            placeholder="auto",
            pattern=r"(?!\.{1,2}$)[^/\\]+",
            help="Save as this name (lets interrupted downloads resume)",
            max_length=255,
        ),
        OptionSpec(
            "rate_limit",
            "Max speed",
            "text",
            "",
            advanced=True,
            placeholder="e.g. 5M",
            pattern=r"\d+(\.\d+)?[KMGkmg]?",
        ),
        OptionSpec(
            "referer",
            "Referer",
            "text",
            "",
            advanced=True,
            placeholder="https://…",
            pattern=r"https?://\S+",
            max_length=2000,
        ),
        OptionSpec("user_agent", "User-Agent", "text", "", advanced=True, max_length=300),
    )

    def score(self, url: str) -> int:
        return 100 if is_direct_file_url(url) else 1

    def parse_version(self, first_line: str) -> str:
        parts = first_line.split()  # "curl 8.14.1 (x86_64-pc-linux-gnu) libcurl/..."
        return parts[1] if len(parts) > 1 else first_line

    def output_name(self, url: str, options: dict[str, Any]) -> str | None:
        """The filename we pick up front, or None to let the server name it.

        A known name lets curl resume (``-C -``). curl can't combine resuming
        with ``-J`` (server-chosen names), so URLs without a file-like name
        are left to the server and restart from scratch on retry.
        """
        if options.get("filename"):
            return fit_name(options["filename"])
        name = url_basename(url)
        if name and is_direct_file_url(url) and name not in (".", ".."):
            return fit_name(name)
        if not name:
            return "index.html"
        return None

    def initial_title(self, url: str, options: dict[str, Any]) -> str | None:
        return self.output_name(url, options) or url_basename(url) or None

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        argv = [find_binary(self.binary), "-q"]  # -q must come first: ignore ~/.curlrc
        user_config = ctx.config_dir / "curl" / "curlrc"
        if user_config.is_file():
            text = user_config.read_text("utf-8", "replace")
            if ctx.proxy and _PREPROXY.search(text):  # curl turns down an empty --preproxy
                user_config = ctx.job_dir / "curlrc"
                user_config.write_text(_PREPROXY.sub("", text), "utf-8")
            argv += ["-K", str(user_config)]
        argv += "--fail --location --max-redirs 10 --retry 3 --connect-timeout 30".split()
        # A stalled transfer (no data for a minute) fails rather than hangs, and retries.
        argv += ["--speed-limit", "1", "--speed-time", "60"]
        argv += ["--proto", "=http,https", "--proto-redir", "=http,https", "--create-dirs"]
        argv += ["--output-dir", str(ctx.download_dir / host_folder(url))]
        argv += ["--write-out", f"\n{_RESULT}%{{json}}\n"]
        argv += ["-D", "-", "--suppress-connect-headers"]  # whether the server can resume
        name = self.output_name(url, options)
        if name:
            # Resume what's there, unless the server can't: then start over.
            argv += ["-o", name, *(["-C", "-"] if ctx.last.get("ranges") is not False else [])]
        else:
            # Starting over: what the last run left keeps its own name, so that the file gets
            # the server's again (--no-clobber would add ".1").
            if (left := ctx.last.get("partial")) and os.path.isfile(left):
                os.replace(left, f"{left}.partial.{time.strftime('%Y%m%d-%H%M%S')}")
            argv += ["-O", "-J", "--no-clobber", "--remove-on-error"]
        argv += limit_rate(options["rate_limit"])
        if options["referer"]:
            argv += ["--referer", options["referer"]]
        if agent := options["user_agent"] or ctx.user_agent:  # the option is more specific
            argv += ["--user-agent", agent]
        if ctx.cookies:
            argv += ["--cookie", str(ctx.cookies)]
        argv += curl_proxy_args(ctx.proxy and ctx.proxy.url)  # after any config file
        argv += ["--", url]
        return argv

    @staticmethod
    def _writing(state: JobState, ctx: RunContext) -> str | None:
        """The file curl is writing as -J names it (the server's name, else the link's, as
        it is), with --no-clobber's number if any: of those, the one written to just now."""
        name = state.notes.get("served") or urlsplit(ctx.url).path.rsplit("/", 1)[-1]
        folder = ctx.download_dir / host_folder(ctx.url)
        paths = [folder / name, *(folder / f"{name}.{n}" for n in range(1, 101))] if name else []
        fresh = [(path.stat().st_mtime, path) for path in paths if path.is_file()]
        fresh = [(when, path) for when, path in fresh if time.time() - when < 5]
        return str(max(fresh)[1]) if fresh else None

    def resumable(self, url: str, options: dict[str, Any], stats: dict[str, Any]) -> bool | None:
        # A name the server gives can't resume (-J); one known up front, if the server can.
        return stats.get("ranges") if self.output_name(url, options) else False

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if stream == "out" and line.startswith(_RESULT):
            try:
                info = json.loads(line[len(_RESULT) :])
            except ValueError:
                return True
            path = info.get("filename_effective")
            code = info.get("http_code")
            state.update(http_code=code)
            if path and info.get("exitcode", 0) == 0:
                # curl reports -J names relative to --output-dir
                if not os.path.isabs(path):
                    path = str(ctx.download_dir / host_folder(ctx.url) / path)
                state.update(partial=None)  # finished
                state.add_file(path)
                state.set_title(os.path.basename(path))
                size = info.get("size_download", 0)
                return f"[curl] saved {path} · HTTP {code} · {size} bytes this attempt"
            return f"[curl] HTTP {code}"
        if stream == "out":  # the response headers (-D -)
            if match := _STATUS.match(line):  # each response's: a redirect's, then the file's
                state.notes["ranges"] = match[1] == "206"  # a part, as asked: it resumes
                state.notes["offset"] = 0
            elif _RANGES.match(line):
                state.notes["ranges"] = True
            elif match := _PART.match(line):  # resumed: the file has what comes before
                state.notes["offset"] = int(match[1])
            elif match := _DISPOSITION.match(line):  # the first names it
                served = re.split(r"[/\\]", next(filter(None, match.groups()), ""))[-1]
                state.notes.setdefault("served", served.strip())
            return True
        if match := _METER.match(line):
            # Of this transfer, which a resumed download's file adds to: of all of the file.
            total, done = _size(match["total"]), _size(match["recv"])
            offset = state.notes.get("offset", 0)
            # The file is coming: its response said whether the server sends a part.
            told = done and "ranges" in state.notes
            if told:
                state.update(ranges=state.notes.pop("ranges"), partial=self._writing(state, ctx))
            if total:
                state.set_progress(100 * (offset + done) / (offset + total))
            state.update(
                stage="downloading",
                bytes_done=offset + done,
                bytes_total=offset + total if total else None,
                speed=_size(match["speed"]),
                eta=_seconds(match["t_left"]),
            )
            if told and not state.stats["ranges"]:
                return "[curl] the server can't resume downloads: paused, this one starts over"
            return True
        if "% Total" in line or line.lstrip().startswith("Dload"):
            return True  # meter header
        if match := _CURL_ERROR.search(line):
            state.add_error(match[2])
            if match[1] == "33":  # it can't resume after all: the next try starts over
                state.update(ranges=False)
        return None
