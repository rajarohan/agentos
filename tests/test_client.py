import json
import unittest
from unittest.mock import patch

import httpx

from agentos.client import AgentOSClient


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ClientTests(unittest.TestCase):
    def test_projects_workflows_and_run_actions(self):
        calls = []

        def handler(request):
            self.assertEqual(request.headers["Authorization"], "Bearer test-token")
            calls.append((request.method, request.url.path))
            match request.method, request.url.path:
                case "GET", "/api/v1/projects":
                    return httpx.Response(200, json={"projects": [{"id": "project-1"}]})
                case "GET", "/api/v1/projects/project-1/workflows":
                    return httpx.Response(200, json=[{"id": "workflow-1"}])
                case "POST", "/api/v1/projects/project-1/runs":
                    self.assertEqual(json.loads(request.content), {
                        "workflow_id": "workflow-1",
                        "input": {"text": "example text"},
                        "budget_micros": 50_000,
                        "deadline_seconds": 60,
                        "policy": "rules",
                    })
                    return httpx.Response(202, json={"run_id": "run-1", "status": "queued"})
                case "GET", "/api/v1/runs/run-1":
                    return httpx.Response(200, json={"run_id": "run-1", "status": "running"})
                case "POST", "/api/v1/runs/run-1/cancel":
                    return httpx.Response(200, json={"run_id": "run-1", "status": "cancelled"})
                case "POST", "/api/v1/runs/run-1/replay":
                    return httpx.Response(201, json={"run_id": "run-2", "status": "queued"})
            raise AssertionError(f"Unexpected request: {request}")

        with AgentOSClient(token="test-token", transport=httpx.MockTransport(handler)) as client:
            self.assertEqual(client.list_projects(), [{"id": "project-1"}])
            self.assertEqual(client.list_workflows("project-1"), [{"id": "workflow-1"}])
            self.assertEqual(client.start_run("project-1", "workflow-1", "example text")["status"], "queued")
            self.assertEqual(client.get_run("run-1")["status"], "running")
            self.assertEqual(client.cancel_run("run-1")["status"], "cancelled")
            self.assertEqual(client.replay_run("run-1")["run_id"], "run-2")
        self.assertEqual(len(calls), 6)
        with self.assertRaises(RuntimeError):
            client.list_projects()

    def test_poll_only_returns_terminal_states_and_does_not_reissue_actions(self):
        clock = Clock()
        states = iter(("queued", "running", "failed"))

        def handler(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/runs/run-1")
            return httpx.Response(200, json={"status": next(states)})

        with (
            patch("agentos.client.monotonic", clock.monotonic),
            patch("agentos.client.sleep", clock.sleep),
            AgentOSClient(transport=httpx.MockTransport(handler)) as client,
        ):
            self.assertEqual(client.wait_for_run("run-1")["status"], "failed")
        self.assertEqual(clock.now, 0.5)

    def test_wait_deadline_limits_sleep_and_individual_requests(self):
        clock = Clock()
        request_timeouts = []

        def handler(request):
            request_timeouts.append(request.extensions["timeout"]["read"])
            return httpx.Response(200, json={"status": "queued"})

        with (
            patch("agentos.client.monotonic", clock.monotonic),
            patch("agentos.client.sleep", clock.sleep),
            AgentOSClient(transport=httpx.MockTransport(handler)) as client,
        ):
            with self.assertRaisesRegex(TimeoutError, "terminal state"):
                client.wait_for_run("run-1", timeout=0.75, poll_interval=0.5)
        self.assertEqual(request_timeouts, [0.75, 0.25])
        self.assertEqual(clock.now, 0.75)

    def test_http_error_is_preserved_and_identifier_stays_in_the_path(self):
        def handler(request):
            self.assertEqual(request.url.raw_path, b"/api/v1/runs/missing%3Fid")
            return httpx.Response(404, json={"detail": "Run not found"})

        with AgentOSClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(httpx.HTTPStatusError) as caught:
                client.get_run("missing?id")
            self.assertEqual(caught.exception.response.status_code, 404)
