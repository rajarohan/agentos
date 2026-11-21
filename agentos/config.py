import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATABASE = str(Path.cwd() / "agentos.sqlite3")


def _enabled(key: str) -> bool:
    return os.getenv(key, "").strip().lower() in {"1", "true", "yes"}


@dataclass(frozen=True)
class Settings:
    database: str = DEFAULT_DATABASE
    embedded_workers: int = 2
    require_auth: bool = False
    allow_registration: bool = False
    admin_key: str | None = None
    max_active_runs: int = 20

    @classmethod
    def from_environment(cls):
        admin_key = os.getenv("AGENTOS_API_KEY") or None
        settings = cls(
            database=os.getenv("AGENTOS_DATABASE_URL") or DEFAULT_DATABASE,
            embedded_workers=int(os.getenv("AGENTOS_EMBEDDED_WORKERS", "2")),
            require_auth=bool(admin_key or _enabled("AGENTOS_REQUIRE_AUTH")),
            allow_registration=_enabled("AGENTOS_ALLOW_REGISTRATION"),
            admin_key=admin_key,
            max_active_runs=int(os.getenv("AGENTOS_MAX_ACTIVE_RUNS", "20")),
        )
        if not 0 <= settings.embedded_workers <= 32 or not 1 <= settings.max_active_runs <= 500:
            raise ValueError("Worker count must be 0–32 and active run limit must be 1–500")
        if admin_key and len(admin_key) < 16:
            raise ValueError("AGENTOS_API_KEY must have at least 16 characters")
        return settings
