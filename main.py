import json
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

DB_PATH = Path(__file__).with_name("runs.sqlite3")


@asynccontextmanager
async def lifespan(app: FastAPI):
    with closing(sqlite3.connect(DB_PATH)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS runs "
            "(run_id TEXT PRIMARY KEY NOT NULL, response_json TEXT NOT NULL)"
        )
        db.commit()
    yield


app = FastAPI(title="AgentOS", lifespan=lifespan)


class RunRequest(BaseModel):
    text: str


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/runs")
def create_run(request: RunRequest):
    words = request.text.split()
    run = {
        "run_id": str(uuid4()),
        "status": "completed",
        "result": {
            "normalized_text": " ".join(words),
            "word_count": len(words),
        },
    }

    with closing(sqlite3.connect(DB_PATH)) as db:
        db.execute(
            "INSERT INTO runs (run_id, response_json) VALUES (?, ?)",
            (run["run_id"], json.dumps(run)),
        )
        db.commit()

    return run


@app.get("/runs/{run_id}")
def get_run(run_id: str):
    with closing(sqlite3.connect(DB_PATH)) as db:
        row = db.execute(
            "SELECT response_json FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()

    if row is None:
        raise HTTPException(status_code=404, detail="Run not found")

    return json.loads(row[0])