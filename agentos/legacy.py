"""Compatibility endpoints for text runs created by the initial prototype."""

import json
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException

from agentos.definitions import RunInput


def legacy_router(database: Path) -> APIRouter:
    @asynccontextmanager
    async def lifespan(app):
        with closing(sqlite3.connect(database)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS runs "
                "(run_id TEXT PRIMARY KEY NOT NULL, response_json TEXT NOT NULL)"
            )
            conn.commit()
        yield

    router = APIRouter(lifespan=lifespan, tags=["Legacy text runs"])

    @router.post("/runs")
    def create_run(request: RunInput):
        words = request.text.split()
        run = {
            "run_id": str(uuid4()),
            "status": "completed",
            "result": {"normalized_text": " ".join(words), "word_count": len(words)},
        }
        with closing(sqlite3.connect(database)) as conn:
            conn.execute(
                "INSERT INTO runs (run_id, response_json) VALUES (?, ?)",
                (run["run_id"], json.dumps(run)),
            )
            conn.commit()
        return run

    @router.get("/runs/{run_id}")
    def get_run(run_id: str):
        with closing(sqlite3.connect(database)) as conn:
            row = conn.execute(
                "SELECT response_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise HTTPException(404, "Run not found")
        return json.loads(row[0])

    return router
