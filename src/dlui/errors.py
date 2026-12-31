"""Errors caused by a request, reported to the client as HTTP errors."""


class UserError(Exception):
    """A request that can't be carried out; ``status`` is its HTTP status (``headers``: of its
    answer, such as when to ask again: Retry-After)."""

    status = 422

    def __init__(
        self, message: str, status: int | None = None, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status or self.status
        self.headers = headers


class JobError(UserError):
    """A request that doesn't fit the job's current state."""

    status = 409


class NoSourceNow(UserError):
    """A video that its tool finds no source of one file for just now (one streamed in parts,
    or its site's answer for now): not "no video", but none of its clips for a while."""


class Unstreamable(UserError):
    """A video that cannot be streamed as a single file, for example because its site serves it
    only in segments (HLS), or video and audio separately. The message gives the reason."""

    status = 409


class OverQuota(OSError):
    """MEGA's transfer quota is used up (where its requests come from: their proxy profile's):
    nothing of a file comes for ``wait`` seconds, as MEGA says (None: it didn't say)."""

    def __init__(self, message: str, wait: int | None = None) -> None:
        super().__init__(message)
        self.wait = wait
