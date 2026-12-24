import os
import re
import warnings
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


_DATABASE_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _local_data_dir() -> Path:
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "MARDA"
    return Path.home() / "AppData" / "Local" / "MARDA"


@dataclass(frozen=True, repr=False)
class Settings:
    project_root: Path
    data_dir: Path | None = None
    port: int = 8000
    session_ttl_seconds: int = 1800
    log_level: str = "INFO"
    ai_provider: str = "none"
    ai_model: str = ""
    sqlite_busy_timeout_ms: int = 5000
    local_auto_login: bool = False

    def __post_init__(self) -> None:
        if self.data_dir is None:
            object.__setattr__(self, "data_dir", _local_data_dir())
        if not 1 <= self.port <= 65535:
            raise ValueError("MARDA port must be between 1 and 65535.")
        if self.session_ttl_seconds < 60:
            raise ValueError("Session lifetime must be at least 60 seconds.")
        if self.log_level.upper() not in {
            "DEBUG",
            "INFO",
            "WARNING",
            "ERROR",
            "CRITICAL",
        }:
            raise ValueError("Invalid log level.")
        if self.ai_provider not in {"none", "gemini", "ollama"}:
            raise ValueError("AI_PROVIDER must be 'none', 'gemini', or 'ollama'.")
        if self.sqlite_busy_timeout_ms < 0:
            raise ValueError("SQLite busy timeout cannot be negative.")

    @classmethod
    def from_environment(cls, project_root: Path | None = None) -> "Settings":
        root = (project_root or Path(__file__).resolve().parents[2]).resolve()
        load_dotenv(root / ".env", override=False)

        try:
            port = int(os.getenv("MARDA_PORT", "8000"))
            session_ttl_seconds = int(os.getenv("MARDA_SESSION_TTL_SECONDS", "1800"))
            sqlite_busy_timeout_ms = int(
                os.getenv("MARDA_SQLITE_BUSY_TIMEOUT_MS", "5000")
            )
        except ValueError as exc:
            raise ValueError(
                "MARDA_PORT, MARDA_SESSION_TTL_SECONDS, and "
                "MARDA_SQLITE_BUSY_TIMEOUT_MS must be integers."
            ) from exc

        configured_data_dir = os.getenv("MARDA_DATA_DIR", "").strip()
        ai_provider = os.getenv("AI_PROVIDER", "none").lower()
        if ai_provider == "local":
            warnings.warn(
                "AI_PROVIDER=local is treated as none; configure 'ollama' explicitly "
                "after its adapter is available.",
                RuntimeWarning,
                stacklevel=2,
            )
            ai_provider = "none"
        data_dir = (
            Path(configured_data_dir).expanduser().resolve()
            if configured_data_dir
            else _local_data_dir()
        )
        return cls(
            project_root=root,
            data_dir=data_dir,
            port=port,
            session_ttl_seconds=session_ttl_seconds,
            log_level=os.getenv("MARDA_LOG_LEVEL", "INFO").upper(),
            ai_provider=ai_provider,
            ai_model=os.getenv("AI_MODEL", "").strip(),
            sqlite_busy_timeout_ms=sqlite_busy_timeout_ms,
            local_auto_login=os.getenv("MARDA_LOCAL_AUTO_LOGIN", "").strip().lower() in {"1", "true", "yes", "on"},
        )

    @property
    def database_path(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir / "data" / "marda.sqlite3"

    @property
    def log_dir(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir / "logs"


@dataclass(frozen=True, repr=False)
class LegacyMySQLSettings:
    host: str = "127.0.0.1"
    port: int = 3306
    name: str = "marda"
    user: str = ""
    password: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if self.host not in _LOOPBACK_HOSTS:
            raise ValueError("Legacy MySQL host must be a loopback address.")
        if not _DATABASE_NAME_PATTERN.fullmatch(self.name):
            raise ValueError(
                "Invalid legacy MySQL database name; use letters, numbers, "
                "and underscores."
            )
        if not 1 <= self.port <= 65535:
            raise ValueError("Legacy MySQL port must be between 1 and 65535.")

    @classmethod
    def from_environment(cls, project_root: Path | None = None) -> "LegacyMySQLSettings":
        root = (project_root or Path(__file__).resolve().parents[2]).resolve()
        load_dotenv(root / ".env", override=False)
        try:
            port = int(os.getenv("MARDA_DB_PORT", "3306"))
        except ValueError as exc:
            raise ValueError("MARDA_DB_PORT must be an integer.") from exc

        settings = cls(
            host=os.getenv("MARDA_DB_HOST", "127.0.0.1").strip(),
            port=port,
            name=os.getenv("MARDA_DB_NAME", "marda").strip(),
            user=os.getenv("MARDA_DB_USER", "").strip(),
            password=os.getenv("MARDA_DB_PASSWORD", ""),
        )
        if not settings.user or not settings.password:
            raise RuntimeError(
                "Legacy MySQL credentials are not configured. Set MARDA_DB_USER "
                "and MARDA_DB_PASSWORD in the project .env file."
            )
        return settings
