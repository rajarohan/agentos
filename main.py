from uuid import uuid4

from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="AgentOS")


class RunRequest(BaseModel):
    text: str


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/runs")
def create_run(request: RunRequest):
    words = request.text.split()
    return {
        "run_id": str(uuid4()),
        "status": "completed",
        "result": {
            "normalized_text": " ".join(words),
            "word_count": len(words),
        },
    }