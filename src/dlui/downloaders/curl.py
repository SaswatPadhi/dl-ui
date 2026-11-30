"""curl: plain HTTP(S) file downloads."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from dlui.downloaders.base import (
    Downloader,
    JobState,
    Outcome,
    RunContext,
    find_binary,
    host_folder,
    is_direct_file_url,
    url_basename,
)
from dlui.options import OptionSpec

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
    options = (
        OptionSpec(
            "filename",
            "Filename",
            "text",
            default="",
            placeholder="auto",
            help="Save as this name (lets interrupted downloads resume)",
            pattern=r"(?!\.{1,2}$)[^/\\]+",
            max_length=255,
        ),
        OptionSpec(
            "rate_limit",
            "Max speed",
            "text",
            default="",
            advanced=True,
            placeholder="e.g. 5M",
            pattern=r"\d+(\.\d+)?[KMGkmg]?",
        ),
        OptionSpec(
            "referer",
            "Referer",
            "text",
            default="",
            advanced=True,
            placeholder="https://…",
            pattern=r"https?://\S+",
            max_length=2000,
        ),
        OptionSpec(
            "user_agent",
            "User-Agent",
            "text",
            default="",
            advanced=True,
            max_length=300,
        ),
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
            return options["filename"]
        name = url_basename(url)
        if name and is_direct_file_url(url) and name not in (".", ".."):
            return name
        if not name:
            return "index.html"
        return None

    def initial_title(self, url: str, options: dict[str, Any]) -> str | None:
        return self.output_name(url, options) or url_basename(url) or None

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        argv = [find_binary(self.binary), "-q"]  # -q must come first: ignore ~/.curlrc
        user_config = ctx.config_dir / "curl" / "curlrc"
        if user_config.is_file():
            argv += ["-K", str(user_config)]
        argv += [
            "--fail",
            "--location",
            "--max-redirs",
            "10",
            "--proto",
            "=http,https",
            "--proto-redir",
            "=http,https",
            "--retry",
            "3",
            "--connect-timeout",
            "30",
            "--create-dirs",
            "--output-dir",
            str(ctx.download_dir / host_folder(url)),
            "--write-out",
            f"\n{_RESULT}%{{json}}\n",
        ]
        name = self.output_name(url, options)
        if name:
            argv += ["-o", name, "-C", "-"]
        else:
            argv += ["-O", "-J", "--no-clobber", "--remove-on-error"]
        if options["rate_limit"]:
            argv += ["--limit-rate", options["rate_limit"]]
        if options["referer"]:
            argv += ["--referer", options["referer"]]
        if options["user_agent"]:
            argv += ["--user-agent", options["user_agent"]]
        if ctx.cookies:
            argv += ["--cookie", str(ctx.cookies)]
        if ctx.proxy is None:
            argv += ["--noproxy", "*"]
        else:
            argv += ["--proxy", ctx.proxy.url]
        argv += ["--", url]
        return argv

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
                state.add_file(path)
                state.set_title(os.path.basename(path))
                size = info.get("size_download", 0)
                return f"[curl] saved {path} · HTTP {code} · {size} bytes this attempt"
            return f"[curl] HTTP {code}"
        if stream != "err":
            return None
        if match := _METER.match(line):
            total = _size(match["total"])
            done = _size(match["recv"])
            if total:
                state.set_progress(float(match["pct_recv"]))
            state.update(
                stage="downloading",
                bytes_done=done,
                bytes_total=total or None,
                speed=_size(match["speed"]),
                eta=_seconds(match["t_left"]),
            )
            return True
        if "% Total" in line or line.lstrip().startswith("Dload"):
            return True  # meter header
        if match := _CURL_ERROR.search(line):
            state.add_error(match[2])
        return None

    def finish(self, returncode: int, state: JobState, ctx: RunContext) -> Outcome:
        if returncode == 0:
            state.set_progress(100)
        return super().finish(returncode, state, ctx)
