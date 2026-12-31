"""Has yt-dlp's or cyberdrop-dl's own code read a config file, in its own Python, to say whether it
takes it.

    python -I config_run.py ytdlp|cyberdl FILE

If it doesn't, the last line says why, and which line of the file that's about, and it exits with 1.
"""

import optparse
import re
import shlex
import sys


def refused(why: str, line: int | None = None) -> None:
    print(f"{why} (line {line})" if line else why)
    sys.exit(1)


def ytdlp(path: str) -> None:
    from yt_dlp import parse_options

    def wrong(*args: str) -> str | None:
        try:
            parse_options(["--ignore-config", *args])
        except (optparse.OptParseError, ValueError) as exc:  # (ValueError: an open quote)
            said = str(exc).strip().split("error: ", 1)[-1].replace("\n", " ")
            return re.sub(r'Unable to parse "[^"]*": ', "", said)
        except SystemExit as exc:  # (--version, say; or as it says)
            said = exc.code if isinstance(exc.code, str) else ""
            return said.removeprefix("ERROR: ") or "option not supported in a config file"
        return None

    if why := wrong("--config-locations", path):
        with open(path, encoding="utf-8") as file:
            lines = file.read().split("\n")
        for number in range(1, len(lines) + 1):  # the first with which it goes wrong
            try:
                said = wrong(*shlex.split("\n".join(lines[:number]), comments=True))
            except ValueError as exc:
                said = str(exc)
            if said == why:
                refused(why, number)
        refused(why)


def cyberdl(path: str) -> None:
    import yaml
    from cyberdrop_dl.config import Config
    from pydantic import ValidationError

    with open(path, encoding="utf-8") as file:
        text = file.read()
    try:
        said = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        refused(getattr(exc, "problem", None) or "invalid YAML", mark and mark.line + 1)
    if said is not None and not isinstance(said, dict):
        refused("top level must be a mapping")
    try:
        Config.load(said or {})
    except ValidationError as exc:
        first = exc.errors()[0]
        names = [str(name) for name in first["loc"]]
        why = "unknown setting" if first["type"] == "extra_forbidden" else first["msg"]
        key = re.compile(rf"""\s*(?:- +)?["']?{re.escape(names[-1])}["']?\s*:""")
        lines = [n for n, line in enumerate(text.split("\n"), 1) if key.match(line)]
        refused(f"{'.'.join(names)}: {why}", lines[0] if len(lines) == 1 else None)


if __name__ == "__main__":
    {"ytdlp": ytdlp, "cyberdl": cyberdl}[sys.argv[1]](sys.argv[2])
