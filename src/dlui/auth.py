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
SEEN_EVERY = timedelta(minutes=5)  # how often a session's or token's last use is saved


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
    db: Database  # set during app startup, once the database is connected

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.enabled = settings.auth_enabled
        self.username = settings.username
        # Resolved eagerly so a missing password fails at startup, not at login.
        self._password = settings.resolve_password() if self.enabled else ""
        self.throttle = LoginThrottle()

    def check_credentials(self, username: str, password: str) -> bool:
        user_ok = secrets.compare_digest(username.encode(), self.username.encode())
        pass_ok = secrets.compare_digest(password.encode(), self._password.encode())
        return self.enabled and user_ok and pass_ok

    def _fingerprint(self, salt: bytes) -> str:
        """The username and password, as a slow salted hash (scrypt): what the database
        keeps to tell whether they've changed, never the password."""
        secret = f"{self.username}\0{self._password}".encode()
        return hashlib.scrypt(secret, salt=salt, n=2**14, r=8, p=1).hex()

    async def sign_out_if_changed(self) -> int:
        """Sign everyone out if the username or password changed since the last start (a
        leaked password, changed, leaves no one signed in with it); how many sessions ended.
        On the first start that keeps them (1.6), they're kept."""
        if not self.enabled:
            return 0
        row = await self.db.fetchone("SELECT value FROM settings WHERE key = 'credentials'")
        if row and "$" in row["value"]:
            salt, kept = row["value"].split("$", 1)
            if secrets.compare_digest(self._fingerprint(bytes.fromhex(salt)), kept):
                return 0
        ended = await self.db.execute("DELETE FROM sessions") if row else 0
        salt = secrets.token_bytes(16)
        await self.db.execute(
            "INSERT INTO settings (key, value) VALUES ('credentials', ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (f"{salt.hex()}${self._fingerprint(salt)}",),
        )
        return ended

    # --- sessions -------------------------------------------------------------

    @property
    def session_ttl(self) -> timedelta:
        return timedelta(days=self.settings.session_days)

    async def create_session(self, user_agent: str | None) -> str:
        session_id = secrets.token_urlsafe(32)
        now = _now()
        await self.db.execute(
            "INSERT INTO sessions (token_hash, created_at, expires_at, user_agent, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                digest(session_id),
                _iso(now),
                _iso(now + self.session_ttl),
                (user_agent or "")[:300],
                _iso(now),
            ),
        )
        await self.db.execute("DELETE FROM sessions WHERE expires_at < ?", (_iso(now),))
        return session_id

    async def session_principal(self, session_id: str | None) -> Principal | None:
        if not session_id:
            return None
        row = await self.db.fetchone(
            "SELECT expires_at, last_seen_at FROM sessions WHERE token_hash = ?",
            (digest(session_id),),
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
        seen = row["last_seen_at"]
        if seen is None or now - datetime.fromisoformat(seen) > SEEN_EVERY:
            await self.db.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                (_iso(now), digest(session_id)),
            )
        return Principal("session", self.username)

    async def delete_session(self, session_id: str) -> None:
        await self.db.execute("DELETE FROM sessions WHERE token_hash = ?", (digest(session_id),))

    async def list_sessions(self, current: str | None) -> list[dict[str, Any]]:
        """Where dl-ui is signed in: each sign-in's id (a part of its hash, never the
        session), browser, and when it began and was last used; ``current`` is this one's."""
        rows = await self.db.fetchall(
            "SELECT token_hash, user_agent, created_at, last_seen_at FROM sessions"
            " WHERE expires_at >= ? ORDER BY last_seen_at DESC",
            (_iso(_now()),),
        )
        mine = digest(current) if current else None
        return [
            {
                "id": row["token_hash"][:16],
                "user_agent": row["user_agent"] or "",
                "created_at": row["created_at"],
                "last_seen_at": row["last_seen_at"] or row["created_at"],
                "current": row["token_hash"] == mine,
            }
            for row in rows
        ]

    async def end_sessions(self, session_id: str | None = None, but: str | None = None) -> int:
        """End one sign-in (``session_id``: its id, as listed), or all of them but ``but``
        (a session): how many ended."""
        if session_id:
            return await self.db.execute(
                "DELETE FROM sessions WHERE substr(token_hash, 1, 16) = ?", (session_id,)
            )
        return await self.db.execute(
            "DELETE FROM sessions WHERE token_hash != ?", (digest(but) if but else "",)
        )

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
        if last is None or now - datetime.fromisoformat(last) > SEEN_EVERY:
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
