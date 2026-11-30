"""Runtime settings, read from ``DLUI_*`` environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DLUI_", extra="ignore")

    host: str = "0.0.0.0"
    port: int = 8080
    config_dir: Path = Path("/config")
    download_dir: Path = Path("/downloads")
    max_concurrent: int = Field(default=2, ge=1, le=32)
    # When set, every request (except /api/health) needs HTTP Basic auth with
    # this password. Any username is accepted.
    password: SecretStr | None = None
    # Extra host names accepted in the Host header, comma separated. "*" turns
    # the check off. IPs, localhost, single-label names and .lan/.local/
    # .home.arpa/.internal names are always accepted.
    allowed_hosts: str = ""
    min_free_gb: float = Field(default=2.0, ge=0)
    log_retention_days: int = Field(default=14, ge=1)
    proxy_test_url: str = "https://api.ipify.org"
    log_level: str = "info"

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
    def cookies_dir(self) -> Path:
        return self.config_dir / "cookies"

    @property
    def archive_dir(self) -> Path:
        return self.config_dir / "archive"

    def allowed_host_list(self) -> list[str]:
        return [h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip()]

    def ensure_dirs(self) -> None:
        for path in (
            self.config_dir,
            self.logs_dir,
            self.jobs_dir,
            self.cookies_dir,
            self.archive_dir,
            self.download_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
