"""Authentication: password sign-in with session cookies, and API tokens.

The web UI signs in with the configured username and password and receives an
HttpOnly session cookie. Scripts use API tokens (``Authorization: Bearer ...``)
created in Settings. Only SHA-256 hashes of session ids and tokens are stored;
both are 256-bit random values, so a fast hash is sufficient.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from dlui.config import Settings
from dlui.db import Database

SESSION_COOKIE = "dlui_session"
TOKEN_PREFIX = "dlui_"


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass(frozen=True)
class Principal:
    """Who made a request."""

    kind: Literal["session", "token", "anonymous"]
    name: str


ANONYMOUS = Principal("anonymous", "anonymous")


class LoginThrottle:
    """Refuse sign-in attempts after too many failures from one client."""

    def __init__(self, limit: int = 10, window: float = 900.0) -> None:
        self.limit = limit
        self.window = window
        self._failures: dict[str, deque[float]] = {}

    def _recent(self, key: str) -> deque[float]:
        failures = self._failures.setdefault(key, deque())
        cutoff = time.monotonic() - self.window
        while failures and failures[0] < cutoff:
            failures.popleft()
        return failures

    def retry_after(self, key: str) -> float:
        """Seconds until ``key`` may try again (0 if it may try now)."""
        failures = self._recent(key)
        if len(failures) < self.limit:
            return 0.0
        return max(0.0, failures[0] + self.window - time.monotonic())

    def failed(self, key: str) -> None:
        self._recent(key).append(time.monotonic())

    def succeeded(self, key: str) -> None:
        self._failures.pop(key, None)


class Authenticator:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._db: Database | None = None
        self.enabled = settings.auth_enabled
        self.username = settings.username
        # Resolved eagerly so a missing password fails at startup, not at login.
        self._password = settings.resolve_password() if self.enabled else ""
        self.throttle = LoginThrottle()

    def attach(self, db: Database) -> None:
        """Use ``db`` (connected during app startup) for sessions and tokens."""
        self._db = db

    @property
    def db(self) -> Database:
        if self._db is None:
            raise RuntimeError("authenticator is not attached to a database")
        return self._db

    def check_credentials(self, username: str, password: str) -> bool:
        user_ok = secrets.compare_digest(username.encode(), self.username.encode())
        pass_ok = secrets.compare_digest(password.encode(), self._password.encode())
        return self.enabled and user_ok and pass_ok

    # --- sessions -------------------------------------------------------------

    @property
    def session_ttl(self) -> timedelta:
        return timedelta(days=self.settings.session_days)

    async def create_session(self, user_agent: str | None) -> str:
        session_id = secrets.token_urlsafe(32)
        now = _now()
        await self.db.execute(
            "INSERT INTO sessions (token_hash, created_at, expires_at, user_agent) "
            "VALUES (?, ?, ?, ?)",
            (digest(session_id), _iso(now), _iso(now + self.session_ttl), (user_agent or "")[:300]),
        )
        await self.db.execute("DELETE FROM sessions WHERE expires_at < ?", (_iso(now),))
        return session_id

    async def session_principal(self, session_id: str | None) -> Principal | None:
        if not session_id:
            return None
        row = await self.db.fetchone(
            "SELECT expires_at FROM sessions WHERE token_hash = ?", (digest(session_id),)
        )
        if row is None:
            return None
        now = _now()
        expires = datetime.fromisoformat(row["expires_at"])
        if expires < now:
            await self.delete_session(session_id)
            return None
        # Sliding expiry: renew sessions that are past half their lifetime.
        if expires - now < self.session_ttl / 2:
            await self.db.execute(
                "UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
                (_iso(now + self.session_ttl), digest(session_id)),
            )
        return Principal("session", self.username)

    async def delete_session(self, session_id: str) -> None:
        await self.db.execute("DELETE FROM sessions WHERE token_hash = ?", (digest(session_id),))

    # --- API tokens --------------------------------------------------------------

    async def create_token(self, name: str) -> tuple[dict[str, Any], str]:
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        record = {
            "id": secrets.token_hex(4),
            "name": name,
            "hint": f"{token[: len(TOKEN_PREFIX) + 4]}…",
            "created_at": _iso(_now()),
            "last_used_at": None,
        }
        await self.db.execute(
            "INSERT INTO api_tokens (id, name, token_hash, hint, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (record["id"], name, digest(token), record["hint"], record["created_at"]),
        )
        return record, token

    async def list_tokens(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT id, name, hint, created_at, last_used_at FROM api_tokens ORDER BY created_at"
        )
        return [dict(r) for r in rows]

    async def revoke_token(self, token_id: str) -> bool:
        return await self.db.execute("DELETE FROM api_tokens WHERE id = ?", (token_id,)) > 0

    async def token_principal(self, token: str) -> Principal | None:
        if not token.startswith(TOKEN_PREFIX):
            return None
        row = await self.db.fetchone(
            "SELECT id, name, last_used_at FROM api_tokens WHERE token_hash = ?", (digest(token),)
        )
        if row is None:
            return None
        now = _now()
        last = row["last_used_at"]
        if last is None or now - datetime.fromisoformat(last) > timedelta(minutes=5):
            await self.db.execute(
                "UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (_iso(now), row["id"])
            )
        return Principal("token", row["name"])

    # --- requests --------------------------------------------------------------------

    async def authenticate(self, headers: Any, cookies: dict[str, str]) -> Principal | None:
        """The principal behind a request, or None if it isn't authenticated."""
        if not self.enabled:
            return ANONYMOUS
        authorization = headers.get("authorization", "")
        if authorization[:7].lower() == "bearer ":
            return await self.token_principal(authorization[7:].strip())
        return await self.session_principal(cookies.get(SESSION_COOKIE))
