"""Errors caused by a request, reported to the client as HTTP errors."""


class UserError(Exception):
    """A request that can't be carried out; ``status`` is its HTTP status."""

    status = 422

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status or self.status
