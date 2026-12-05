"""dl-ui's own log, kept in memory for the server log window: the last lines of what dl-ui,
uvicorn and the libraries they use say, but uvicorn's line for each request made to dl-ui."""

from __future__ import annotations

import collections
import logging
from datetime import UTC, datetime
from typing import Any

SIZE = 5000  # lines kept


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

    def lines(self, level: str = "INFO", limit: int = 500, after: int = 0, text: str = "") -> dict:
        """The last ``limit`` lines at ``level`` or above, after line number ``after``, that
        have ``text`` in them (or their source), whatever its case; how many lines of each
        level are kept; and the number of the last line."""
        least, text = logging.getLevelName(level), text.casefold()
        self.acquire()  # (lines come from other threads too)
        try:
            kept = list(self._lines)
        finally:
            self.release()
        found = [
            line
            for line in kept
            if line[0] > after and line[2] >= least and text in f"{line[4]} {line[5]}".casefold()
        ][-limit:]
        return {
            "lines": [_shown(line) for line in found],
            "counts": collections.Counter(line[3] for line in kept),
            "last": kept[-1][0] if kept else 0,
        }


def _shown(line: tuple[int, float, int, str, str, str]) -> dict[str, Any]:
    number, created, _, level, source, message = line
    when = datetime.fromtimestamp(created, UTC).isoformat(timespec="milliseconds")
    return {"n": number, "time": when, "level": level, "source": source, "message": message}
