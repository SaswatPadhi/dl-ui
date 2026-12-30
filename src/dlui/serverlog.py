"""dl-ui's own log, kept in memory for the server log window: the last lines of what dl-ui,
uvicorn and the libraries they use say, but uvicorn's line for each request made to dl-ui."""

from __future__ import annotations

import collections
import logging
import re
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

SIZE = 5000  # lines kept
_JOB = re.compile(r"\b[Jj]ob ([0-9a-f]{8,16})\b")  # a job named in a line, by its id


class ServerLog(logging.Handler):
    """Keeps the last ``size`` lines logged, numbered, from when it's attached."""

    def __init__(self, size: int = SIZE) -> None:
        super().__init__()
        self.setFormatter(logging.Formatter("%(message)s"))  # (and its traceback, if any)
        self.addFilter(lambda record: record.name != "uvicorn.access")  # (however it's set up)
        self._lines: collections.deque[tuple[int, float, int, str, str, str]] = collections.deque(
            maxlen=size
        )
        self._last = 0
        self._loggers: list[logging.Logger] = []

    def attach(self) -> None:
        """Keep what reaches the root logger (asyncio's, say), and dl-ui's and uvicorn's where
        they don't go on up to it: each line once. Never uvicorn's access log (its line for each
        request), which doesn't go up either."""
        self._loggers = [logging.getLogger()]
        for name in ("dlui", "uvicorn"):
            if not (logger := logging.getLogger(name)).propagate:
                self._loggers.append(logger)
        for logger in self._loggers:
            logger.addHandler(self)

    def detach(self) -> None:
        for logger in self._loggers:
            logger.removeHandler(self)
        self._loggers = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._last += 1  # (under the handler's lock)
            line = (
                record.created,
                record.levelno,
                record.levelname,
                record.name,
                self.format(record),
            )
            self._lines.append((self._last, *line))
        except Exception:
            self.handleError(record)

    def lines(
        self,
        level: str = "INFO",
        limit: int = 500,
        after: int = 0,
        text: str = "",
        jobs: Collection[str] = (),
    ) -> dict:
        """The last ``limit`` lines at ``level`` or above, after line number ``after``, that
        have ``text`` in them (or their source), whatever its case, or name one of ``jobs``
        (those whose titles have it, as the log window shows them after their ids); how many
        lines of each level are kept; and the number of the last line."""
        least, text, jobs = logging.getLevelName(level), text.casefold(), set(jobs)
        self.acquire()  # (lines come from other threads too)
        try:
            kept = list(self._lines)
        finally:
            self.release()

        def has(line: tuple[int, float, int, str, str, str]) -> bool:
            if text in f"{line[4]} {line[5]}".casefold():
                return True
            return bool(jobs) and not jobs.isdisjoint(_JOB.findall(line[5]))

        found = [line for line in kept if line[0] > after and line[2] >= least and has(line)][
            -limit:
        ]
        return {
            "lines": [_shown(line) for line in found],
            "counts": collections.Counter(line[3] for line in kept),
            "last": kept[-1][0] if kept else 0,
        }


def _shown(line: tuple[int, float, int, str, str, str]) -> dict[str, Any]:
    number, created, _, level, source, message = line
    when = datetime.fromtimestamp(created, UTC).isoformat(timespec="milliseconds")
    return {"n": number, "time": when, "level": level, "source": source, "message": message}
