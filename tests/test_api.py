import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from fastapi.testclient import TestClient

from agentos.api import create_app
from agentos.config import Settings
from agentos.legacy import legacy_router

BASE = "/api/v1"
DEFAULT = f"{BASE}/projects/default"
TERMINAL = {"completed", "failed", "cancelled"}


class APITests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory())
        self.database = str(Path(scratch) / "runtime.sqlite3")
        self.legacy_database = Path(scratch) / "runs.sqlite3"

    def client(self, **options):
        return TestClient(create_app(Settings(database=self.database, **options)))

    def start(self, client, workflow_id="demo", **overrides):
        response = client.post(
            f"{DEFAULT}/runs",
            json={"workflow_id": workflow_id, "input": {"text": "AgentOS   runs workflows"}} | overrides,
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def wait(self, client, run_id, timeout=8):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            response = client.get(f"{BASE}/runs/{run_id}")
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            if result["status"] in TERMINAL:
                return result
            sleep(0.025)
        self.fail("Workflow did not become terminal within the test timeout")

    def test_demo_runs_persists_events_and_streams_after_restart(self):
        with self.client() as client:
            self.assertEqual(client.get("/health").json(), {"status": "ok"})
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get(f"{DEFAULT}/workflows").json()[0]["id"], "demo")
            submitted = self.start(client)
            run_id = submitted["run_id"]
            result = self.wait(client, run_id)
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(result["result"], {
                "clean": {"normalized_text": "AgentOS runs workflows"},
                "count": {"word_count": 3},
            })
            self.assertEqual(len(result["steps"]), 3)

        with self.client() as client:
            persisted = client.get(f"{BASE}/runs/{run_id}").json()
            self.assertEqual(result, persisted)
            events = client.get(f"{BASE}/runs/{run_id}/events").json()
            self.assertEqual(events[-1]["type"], "run.completed")
            stream = client.get(f"{BASE}/runs/{run_id}/stream?after={events[-1]['seq'] - 1}")
            self.assertIn("text/event-stream", stream.headers["content-type"])
            self.assertIn("run.completed", stream.text)
            analytics = client.get(f"{DEFAULT}/analytics").json()
            self.assertEqual(analytics["statuses"], {"completed": 1})

    def test_replay_preserves_version_and_cancel_releases_capacity(self):
        with self.client(embedded_workers=0, max_active_runs=1) as client:
            initial = self.start(client)
            run_url = f"{BASE}/runs/{initial['run_id']}"
            limit_response = client.post(f"{DEFAULT}/runs", json={"workflow_id": "demo", "input": {"text": "repeat"}})
            self.assertEqual(limit_response.status_code, 429)
            new_version = client.post(
                f"{DEFAULT}/workflows/demo/versions",
                json={"name": "Edited", "steps": [{"id": "other", "kind": "word_count"}]},
            )
            self.assertEqual(new_version.status_code, 201)
            self.assertEqual(new_version.json()["version"], 2)
            self.assertEqual(client.post(f"{run_url}/cancel").json()["status"], "cancelled")
            replay = client.post(f"{run_url}/replay").json()
            self.assertNotEqual(replay["run_id"], initial["run_id"])
            self.assertEqual(replay["workflow"], initial["workflow"])
            self.assertEqual(replay["input"], initial["input"])

    def test_agent_snapshots_runs_with_mock_and_obeys_budget(self):
        with self.client() as client:
            agent = client.post(f"{DEFAULT}/agents", json={
                "name": "Test assistant", "prompt": "Summarize the input", "models": ["mock-small"],
            })
            self.assertEqual(agent.status_code, 201)
            spec = {
                "name": "Model run", "steps": [
                    {"id": "summarize", "kind": "agent", "agent_id": agent.json()["id"]},
                ],
            }
            workflow = client.post(f"{DEFAULT}/workflows", json=spec)
            self.assertEqual(workflow.status_code, 201, workflow.text)
            workflow_id = workflow.json()["id"]
            completed = self.wait(client, self.start(client, workflow_id)["run_id"])
            self.assertEqual(completed["status"], "completed", completed)
            self.assertEqual(completed["result"]["model_id"], "mock-small")
            self.assertGreater(completed["spent_micros"], 0)
            too_expensive = self.wait(client, self.start(client, workflow_id, budget_micros=0)["run_id"])
            self.assertEqual(too_expensive["status"], "failed")
            self.assertEqual(too_expensive["spent_micros"], 0)

    def test_auth_scopes_projects_tokens_and_runs(self):
        with self.client(require_auth=True, allow_registration=True, embedded_workers=0) as client:
            self.assertEqual(client.get(f"{BASE}/projects").status_code, 401)
            headers = {}
            projects = {}
            for name in ("owner_1", "owner_2"):
                credentials = {"username": name, "password": "test-passphrase"}
                created = client.post(f"{BASE}/auth/register", json=credentials)
                self.assertEqual(created.status_code, 201, created.text)
                login = client.post(f"{BASE}/auth/login", json=credentials)
                self.assertEqual(login.status_code, 200)
                headers[name] = {"Authorization": f"Bearer {login.json()['token']}"}
                projects[name] = client.get(f"{BASE}/projects", headers=headers[name]).json()[0]["id"]

            project = projects["owner_1"]
            path = f"{BASE}/projects/{project}"
            run = client.post(
                f"{path}/runs", json={"workflow_id": "demo", "input": {"text": "private"}},
                headers=headers["owner_1"],
            )
            self.assertEqual(run.status_code, 202, run.text)
            run_url = f"{BASE}/runs/{run.json()['run_id']}"
            self.assertEqual(client.get(run_url, headers=headers["owner_2"]).status_code, 404)
            viewer = client.post(f"{path}/tokens", json={"role": "viewer"}, headers=headers["owner_1"])
            self.assertEqual(viewer.status_code, 201)
            viewer_headers = {"Authorization": f"Bearer {viewer.json()['token']}"}
            self.assertEqual(client.get(run_url, headers=viewer_headers).status_code, 200)
            self.assertEqual(client.post(f"{run_url}/cancel", headers=viewer_headers).status_code, 403)
            self.assertTrue(client.post(f"{BASE}/auth/logout", headers=viewer_headers).json()["revoked"])
            self.assertEqual(client.get(run_url, headers=viewer_headers).status_code, 401)

    def test_legacy_runs_keep_previous_database_and_response(self):
        app = create_app(Settings(database=self.database, embedded_workers=0))
        app.include_router(legacy_router(self.legacy_database))
        with TestClient(app) as client:
            created = client.post("/runs", json={"text": "Legacy    demo"}).json()
            run_id = created["run_id"]
            self.assertEqual(created["result"], {"normalized_text": "Legacy demo", "word_count": 2})
        with TestClient(app) as client:
            self.assertEqual(client.get(f"/runs/{run_id}").json(), created)
        with sqlite3.connect(self.legacy_database) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
