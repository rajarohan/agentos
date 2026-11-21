import asyncio
import hmac
import json
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, SecretStr, StringConstraints

from agentos.benchmark import run_benchmark
from agentos.catalog import LOCAL_ACCOUNT, ROLES, Catalog, Principal
from agentos.config import Settings
from agentos.definitions import AgentSpec, ProjectSpec, RunSpec, WorkflowSpec
from agentos.model_providers import get_models
from agentos.store import RunLimitExceeded, Store
from agentos.worker import TOOL_DESCRIPTIONS, WorkerGroup

STATIC_DIR = Path(__file__).with_name("static")
TERMINAL = {"completed", "failed", "cancelled"}


class Credentials(BaseModel):
    username: Annotated[
        str, StringConstraints(strip_whitespace=True, pattern=r"^[a-zA-Z0-9_.-]{3,80}$")
    ]
    password: Annotated[SecretStr, StringConstraints(min_length=10, max_length=256)]


class TokenSpec(BaseModel):
    role: Literal["viewer", "editor"] = "viewer"


class LoginLimiter:
    def __init__(self):
        self.attempts = {}
        self.lock = Lock()
        self.cleanup_at = 0.0

    def check(self, request: Request) -> None:
        address = request.client.host if request.client else "unknown"
        now = monotonic()
        with self.lock:
            if now >= self.cleanup_at:
                self.attempts = {
                    ip: attempts for ip, attempts in self.attempts.items() if attempts[-1] > now - 60
                }
                self.cleanup_at = now + 60
            attempts = self.attempts.setdefault(address, deque())
            while attempts and attempts[0] <= now - 60:
                attempts.popleft()
            if len(attempts) >= 15:
                raise HTTPException(429, "Too many authentication attempts", headers={"Retry-After": "60"})
            attempts.append(now)


@lru_cache(maxsize=1)
def benchmark_results():
    return run_benchmark()


def _bearer_token(request: Request) -> str | None:
    value = request.headers.get("Authorization")
    if value is None:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 512 or " " in token:
        raise HTTPException(401, "Invalid Bearer token", headers={"WWW-Authenticate": "Bearer"})
    return token


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_environment()
    store = Store(settings.database)
    catalog = Catalog(store)
    login_limiter = LoginLimiter()

    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(store.init)
        await asyncio.to_thread(catalog.init)
        workers = WorkerGroup(store, settings.embedded_workers)
        workers.start()
        try:
            yield
        finally:
            await asyncio.to_thread(workers.stop)
            store.close()

    app = FastAPI(title="AgentOS", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    router = APIRouter(prefix="/api/v1")

    def principal(request: Request) -> Principal:
        token = _bearer_token(request)
        if token is None and not settings.require_auth:
            return Principal(LOCAL_ACCOUNT)
        if token is not None:
            if settings.admin_key and hmac.compare_digest(token.encode(), settings.admin_key.encode()):
                return Principal(LOCAL_ACCOUNT)
            authenticated = catalog.authenticate(token)
            if authenticated is not None:
                return authenticated
        raise HTTPException(401, "Valid Bearer token required", headers={"WWW-Authenticate": "Bearer"})

    def project_access(actor: Principal, project_id: str, minimum: str = "viewer") -> None:
        role = catalog.project_role(actor, project_id)
        if role is None:
            raise HTTPException(404, "Project not found")
        if ROLES[role] < ROLES[minimum]:
            raise HTTPException(403, "This action requires a higher project role")

    def run_access(actor: Principal, run_id: str, minimum: str = "viewer") -> dict:
        run = store.get_run(run_id)
        if run is None or catalog.project_role(actor, run["project_id"]) is None:
            raise HTTPException(404, "Run not found")
        project_access(actor, run["project_id"], minimum)
        return run

    def enqueue(project_id, workflow, input_data, budget_micros, deadline_seconds, policy):
        try:
            return store.create_run(
                workflow, input_data, budget_micros, deadline_seconds, project_id,
                policy=policy, max_active_runs=settings.max_active_runs,
            )
        except RunLimitExceeded as error:
            raise HTTPException(429, str(error)) from error

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    def home():
        if (STATIC_DIR / "index.html").is_file():
            return FileResponse(STATIC_DIR / "index.html")
        return RedirectResponse("/docs")

    @router.get("/auth/mode")
    def auth_mode():
        return {"required": settings.require_auth, "registration": settings.allow_registration}

    @router.post("/auth/register", status_code=201)
    def register(credentials: Credentials, request: Request):
        if not settings.allow_registration:
            raise HTTPException(403, "Account registration is disabled")
        login_limiter.check(request)
        account_id = catalog.create_account(credentials.username.lower(), credentials.password.get_secret_value())
        if account_id is None:
            raise HTTPException(409, "Username is unavailable")
        return catalog.issue_token(account_id)

    @router.post("/auth/login")
    def login(credentials: Credentials, request: Request):
        login_limiter.check(request)
        account_id = catalog.verify_account(credentials.username.lower(), credentials.password.get_secret_value())
        if account_id is None:
            raise HTTPException(401, "Invalid username or password")
        return catalog.issue_token(account_id)

    @router.post("/auth/logout")
    def logout(request: Request, actor: Principal = Depends(principal)):
        token = _bearer_token(request)
        return {"revoked": bool(token and catalog.revoke_token(token))}

    @router.get("/projects")
    def list_projects(actor: Principal = Depends(principal)):
        return catalog.list_projects(actor)

    @router.post("/projects", status_code=201)
    def create_project(spec: ProjectSpec, actor: Principal = Depends(principal)):
        if actor.project_id is not None:
            raise HTTPException(403, "Project-scoped tokens cannot create projects")
        return catalog.create_project(actor.account_id, spec.name)

    @router.post("/projects/{project_id}/tokens", status_code=201)
    def create_project_token(project_id: str, spec: TokenSpec, actor: Principal = Depends(principal)):
        project_access(actor, project_id, "owner")
        return catalog.issue_token(actor.account_id, project_id=project_id, role=spec.role)

    @router.get("/projects/{project_id}/agents")
    def list_agents(project_id: str, actor: Principal = Depends(principal)):
        project_access(actor, project_id)
        return catalog.list_agents(project_id)

    @router.post("/projects/{project_id}/agents", status_code=201)
    def create_agent(project_id: str, spec: AgentSpec, actor: Principal = Depends(principal)):
        project_access(actor, project_id, "editor")
        return catalog.create_agent(project_id, spec)

    @router.get("/projects/{project_id}/workflows")
    def list_workflows(project_id: str, actor: Principal = Depends(principal)):
        project_access(actor, project_id)
        return catalog.list_workflows(project_id)

    @router.post("/projects/{project_id}/workflows", status_code=201)
    def create_workflow(project_id: str, spec: WorkflowSpec, actor: Principal = Depends(principal)):
        project_access(actor, project_id, "editor")
        try:
            return catalog.create_workflow(project_id, spec)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.get("/projects/{project_id}/workflows/{workflow_id}")
    def get_workflow(
        project_id: str,
        workflow_id: str,
        version: Annotated[int | None, Query(ge=1)] = None,
        actor: Principal = Depends(principal),
    ):
        project_access(actor, project_id)
        workflow = catalog.get_workflow(project_id, workflow_id, version)
        if workflow is None:
            raise HTTPException(404, "Workflow not found")
        return workflow

    @router.post("/projects/{project_id}/workflows/{workflow_id}/versions", status_code=201)
    def create_workflow_version(
        project_id: str, workflow_id: str, spec: WorkflowSpec, actor: Principal = Depends(principal)
    ):
        project_access(actor, project_id, "editor")
        try:
            workflow = catalog.create_workflow(project_id, spec, workflow_id)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        if workflow is None:
            raise HTTPException(404, "Workflow not found")
        return workflow

    @router.post("/projects/{project_id}/runs", status_code=202)
    def start_run(project_id: str, spec: RunSpec, actor: Principal = Depends(principal)):
        project_access(actor, project_id, "editor")
        workflow = catalog.get_workflow(project_id, spec.workflow_id, spec.workflow_version)
        if workflow is None:
            raise HTTPException(404, "Workflow not found")
        return enqueue(
            project_id, workflow, spec.input.model_dump(), spec.budget_micros,
            spec.deadline_seconds, spec.policy,
        )

    @router.get("/projects/{project_id}/runs")
    def list_runs(
        project_id: str,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        actor: Principal = Depends(principal),
    ):
        project_access(actor, project_id)
        return store.list_runs(project_id, limit=limit)

    @router.get("/runs/{run_id}")
    def get_run(run_id: str, actor: Principal = Depends(principal)):
        return run_access(actor, run_id)

    @router.post("/runs/{run_id}/cancel")
    def cancel_run(run_id: str, actor: Principal = Depends(principal)):
        run = run_access(actor, run_id, "editor")
        return store.cancel_run(run_id, run["project_id"])

    @router.post("/runs/{run_id}/replay", status_code=202)
    def replay_run(run_id: str, actor: Principal = Depends(principal)):
        run = run_access(actor, run_id, "editor")
        return enqueue(
            run["project_id"], run["workflow"], run["input"], run["budget_micros"],
            run["deadline_seconds"], run["policy"],
        )

    @router.get("/runs/{run_id}/events")
    def run_events(
        run_id: str,
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 200,
        actor: Principal = Depends(principal),
    ):
        run = run_access(actor, run_id)
        return store.get_events(run_id, run["project_id"], after=after, limit=limit)

    @router.get("/runs/{run_id}/stream")
    def stream_run(
        run_id: str,
        request: Request,
        after: Annotated[int, Query(ge=0)] = 0,
        actor: Principal = Depends(principal),
    ):
        run = run_access(actor, run_id)
        project_id = run["project_id"]

        async def events():
            cursor = after
            while not await request.is_disconnected():
                batch = await asyncio.to_thread(
                    store.get_events, run_id, project_id, after=cursor, limit=100
                )
                for event in batch or []:
                    cursor = event["seq"]
                    yield f"id: {cursor}\ndata: {json.dumps(event)}\n\n"
                if batch and len(batch) == 100:
                    continue
                current = await asyncio.to_thread(store.get_run, run_id, project_id)
                if current is None:
                    return
                if current["status"] in TERMINAL:
                    tail = await asyncio.to_thread(store.get_events, run_id, project_id, after=cursor)
                    for event in tail or []:
                        yield f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n"
                    return
                if not batch:
                    yield ": waiting\n\n"
                await asyncio.sleep(0.3)

        return StreamingResponse(
            events(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.get("/projects/{project_id}/analytics")
    def analytics(
        project_id: str,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
        actor: Principal = Depends(principal),
    ):
        project_access(actor, project_id)
        runs = store.list_runs(project_id, limit=limit)
        statuses = defaultdict(int)
        for run in runs:
            statuses[run["status"]] += 1
        return {
            "runs_in_sample": len(runs),
            "statuses": dict(statuses),
            "total_spent_micros": sum(run["spent_micros"] for run in runs),
        }

    @router.get("/models")
    def list_models(actor: Principal = Depends(principal)):
        return [
            {
                "id": model.id, "provider": model.provider, "latency_ms": model.latency_ms,
                "input_micros_per_million": model.input_micros_per_million,
                "output_micros_per_million": model.output_micros_per_million,
            }
            for model in get_models().values()
        ]

    @router.get("/tools")
    def list_tools(actor: Principal = Depends(principal)):
        return [{"id": kind, "description": description} for kind, description in TOOL_DESCRIPTIONS.items()]

    @router.get("/benchmarks")
    def benchmarks(actor: Principal = Depends(principal)):
        return benchmark_results()

    app.include_router(router)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
