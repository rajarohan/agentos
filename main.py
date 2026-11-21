from pathlib import Path

from agentos.api import create_app
from agentos.config import Settings
from agentos.legacy import legacy_router

settings = Settings.from_environment()
app = create_app(settings)
if not settings.require_auth:
    app.include_router(legacy_router(Path(__file__).with_name("runs.sqlite3")))
