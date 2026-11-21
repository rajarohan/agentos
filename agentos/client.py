"""Synchronous Python client for the AgentOS HTTP API."""

from math import isfinite
from time import monotonic, sleep
from urllib.parse import quote

import httpx


_TERMINAL = {"completed", "failed", "cancelled"}


def _segment(identifier: str) -> str:
    if not identifier or identifier in (".", ".."):
        raise ValueError("Expected a resource ID")
    return quote(identifier, safe="")


def _items(payload, key: str) -> list[dict]:
    items = payload if isinstance(payload, list) else payload[key]
    if not isinstance(items, list):
        raise TypeError(f"Expected a list of {key} in the API response")
    return items


class AgentOSClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        token: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10,
    ):
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("Request timeout must be positive and finite")
        self._timeout = timeout
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.Client(
            base_url=base_url,
            headers=headers,
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )

    def __enter__(self):
        self._http.__enter__()
        return self

    def __exit__(self, *exc):
        return self._http.__exit__(*exc)

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kwargs):
        response = self._http.request(method, f"/api/v1{path}", **kwargs)
        response.raise_for_status()
        return response.json()

    def list_projects(self) -> list[dict]:
        return _items(self._request("GET", "/projects"), "projects")

    def list_workflows(self, project_id: str) -> list[dict]:
        payload = self._request("GET", f"/projects/{_segment(project_id)}/workflows")
        return _items(payload, "workflows")

    def start_run(
        self,
        project_id: str,
        workflow_id: str,
        text: str,
        budget_micros: int = 50_000,
        deadline_seconds: float = 60,
        policy: str = "rules",
    ) -> dict:
        return self._request(
            "POST",
            f"/projects/{_segment(project_id)}/runs",
            json={
                "workflow_id": workflow_id,
                "input": {"text": text},
                "budget_micros": budget_micros,
                "deadline_seconds": deadline_seconds,
                "policy": policy,
            },
        )

    def get_run(self, run_id: str) -> dict:
        return self._request("GET", f"/runs/{_segment(run_id)}")

    def wait_for_run(self, run_id: str, timeout: float = 60, poll_interval: float = 0.25) -> dict:
        """Return the terminal run or raise TimeoutError when waiting expires."""
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("Wait timeout must be positive and finite")
        if not isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("Poll interval must be positive and finite")

        path = f"/runs/{_segment(run_id)}"
        deadline = monotonic() + timeout
        remaining = deadline - monotonic()
        while remaining > 0:
            try:
                run = self._request("GET", path, timeout=min(self._timeout, remaining))
            except httpx.TimeoutException:
                if monotonic() < deadline:
                    raise
                break
            remaining = deadline - monotonic()
            if run["status"] in _TERMINAL and remaining >= 0:
                return run
            if remaining > 0:
                sleep(min(poll_interval, remaining))
            remaining = deadline - monotonic()
        raise TimeoutError(f"Run {run_id!r} did not reach a terminal state in {timeout:g} seconds")

    def cancel_run(self, run_id: str) -> dict:
        return self._request("POST", f"/runs/{_segment(run_id)}/cancel")

    def replay_run(self, run_id: str) -> dict:
        return self._request("POST", f"/runs/{_segment(run_id)}/replay")
