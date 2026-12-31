"""Runtime settings, read from ``DLUI_*`` environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from dlui.proxies import GEO_URL

# Reverse proxies here may set X-Forwarded-For/-Proto: one elsewhere is to be listed, or any
# machine there could say it's any client (around the sign-in limit, say).
LOCALHOST = "127.0.0.1,::1"
MOUNTED_DOWNLOADS = Path("/downloads")  # the container's: a volume, never made by dl-ui


class ConfigError(RuntimeError):
    """Raised for settings that prevent dl-ui from starting."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DLUI_", extra="ignore", validate_assignment=True)

    host: str = "0.0.0.0"
    port: int = 8080
    # URL prefix when served under a subpath by a reverse proxy, e.g. "/dl-ui".
    base_path: str = ""
    config_dir: Path = Path("/config")
    download_dir: Path = MOUNTED_DOWNLOADS

    # Authentication. "password" (default) requires signing in to the UI, and
    # a session cookie or an API token for the API. "none" disables it, e.g.
    # behind a reverse proxy that already authenticates users.
    auth: Literal["password", "none"] = "password"
    username: str = "admin"
    password: SecretStr | None = None
    password_file: Path | None = None
    session_days: int = Field(default=30, ge=1, le=365)

    # Proxies allowed to set X-Forwarded-For/-Proto (IPs or CIDRs, comma
    # separated; "*" trusts everyone).
    trusted_proxies: str = LOCALHOST
    # Only used with DLUI_AUTH=none: extra host names accepted in the Host
    # header (DNS-rebinding guard). "*" turns the check off.
    allowed_hosts: str = ""

    # The folder shared with dl-ui's browser, which file hosts' links take (README: File hosts)
    browser_dir: Path = Path("/run/dl-ui-browser")

    min_free_gb: float = Field(default=2.0, ge=0)
    proxy_test_url: str = GEO_URL
    log_level: str = "info"

    @field_validator("base_path")
    @classmethod
    def _normalize_base_path(cls, value: str) -> str:
        value = value.strip().strip("/")
        return f"/{value}" if value else ""

    @property
    def auth_enabled(self) -> bool:
        return self.auth != "none"

    @property
    def db_path(self) -> Path:
        return self.config_dir / "dlui.db"

    @property
    def logs_dir(self) -> Path:
        return self.config_dir / "logs"

    @property
    def jobs_dir(self) -> Path:
        return self.config_dir / "jobs"

    @property
    def previews_dir(self) -> Path:
        """Pictures and clips of listed files, a folder for each job: with the downloads, as
        they take room, and hidden, so that media servers skip them. Made as it's needed."""
        return self.download_dir / ".dl-ui"

    @property
    def recordings_dir(self) -> Path:
        """File hosts' recordings, a folder for each host, by its plugin's name."""
        return self.config_dir / "file-host" / "recordings"

    @property
    def cookies_dir(self) -> Path:
        return self.config_dir / "cookies"

    def allowed_host_list(self) -> list[str]:
        return [h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip()]

    def resolve_password(self) -> str:
        """The configured password; raises ConfigError if auth needs one."""
        if self.password is not None and self.password.get_secret_value():
            return self.password.get_secret_value()
        if self.password_file is not None:
            try:
                secret = self.password_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise ConfigError(f"Cannot read DLUI_PASSWORD_FILE: {exc}") from None
            if secret:
                return secret
            raise ConfigError(f"DLUI_PASSWORD_FILE ({self.password_file}) is empty")
        raise ConfigError(
            "Set DLUI_PASSWORD (or DLUI_PASSWORD_FILE) to protect dl-ui, "
            "or set DLUI_AUTH=none to turn authentication off."
        )

    def ensure_dirs(self) -> None:
        """dl-ui's folders, and the download folder unless it's the container's /downloads:
        a volume to mount, so that a missing one shows (the queue waits for it) rather than
        downloads filling the container, to be lost with it."""
        for path in (
            self.config_dir,
            self.logs_dir,
            self.jobs_dir,
            self.cookies_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
        if self.download_dir != MOUNTED_DOWNLOADS:
            self.download_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
