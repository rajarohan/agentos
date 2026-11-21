"""Check a running AgentOS server over HTTP, including its worker and database."""

import argparse
import json
import os
from time import monotonic, sleep
from urllib.request import Request, urlopen


def check(base_url: str, token: str | None = None) -> None:
    base_url = base_url.rstrip("/")

    def api(path: str, payload=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(
            base_url + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers=headers,
        )
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    if api("/health") != {"status": "ok"}:
        raise RuntimeError("The health endpoint returned an unexpected result")
    projects = api("/api/v1/projects")
    project_id = projects[0]["id"]
    run = api(f"/api/v1/projects/{project_id}/runs", {
        "workflow_id": "demo", "workflow_version": 1, "input": {"text": "AgentOS   smoke test"},
    })
    run_path = f"/api/v1/runs/{run['run_id']}"
    deadline = monotonic() + 20
    while monotonic() < deadline:
        run = api(run_path)
        if run["status"] == "completed":
            break
        if run["status"] in ("failed", "cancelled"):
            raise RuntimeError(f"Smoke workflow ended with status {run['status']}")
        sleep(0.1)
    else:
        raise RuntimeError("Smoke workflow did not complete")

    result = run["result"]
    if result["clean"]["normalized_text"] != "AgentOS smoke test" or result["count"]["word_count"] != 3:
        raise RuntimeError("Smoke workflow result did not match the fixture")
    if api(f"{run_path}/events")[-1]["type"] != "run.completed":
        raise RuntimeError("The workflow completion event was not persisted")
    print("AgentOS HTTP smoke test passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url", nargs="?", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    check(args.base_url, os.getenv("AGENTOS_API_KEY"))
