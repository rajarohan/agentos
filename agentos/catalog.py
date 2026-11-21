import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from uuid import uuid4

from agentos.definitions import AgentSpec, WorkflowSpec, demo_workflow

LOCAL_ACCOUNT = "local"
ROLES = {"viewer": 1, "editor": 2, "owner": 3}

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS aos_accounts (
        id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL,
        salt TEXT NOT NULL, password_hash TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS aos_projects (
        id TEXT PRIMARY KEY, name TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS aos_members (
        project_id TEXT NOT NULL REFERENCES aos_projects(id),
        account_id TEXT NOT NULL, role TEXT NOT NULL,
        PRIMARY KEY (project_id, account_id)
    )""",
    """CREATE TABLE IF NOT EXISTS aos_tokens (
        token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL,
        project_id TEXT, role TEXT, expires_at DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS aos_agents (
        project_id TEXT NOT NULL REFERENCES aos_projects(id),
        id TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY (project_id, id)
    )""",
    """CREATE TABLE IF NOT EXISTS aos_workflows (
        project_id TEXT NOT NULL REFERENCES aos_projects(id),
        id TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY (project_id, id, version)
    )""",
)


@dataclass(frozen=True)
class Principal:
    account_id: str
    project_id: str | None = None
    role: str | None = None


def _password_hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _add_project(db, project_id: str, name: str, owner: str) -> None:
    db.execute(
        "INSERT INTO aos_projects (id, name) VALUES (?, ?) ON CONFLICT (id) DO NOTHING",
        (project_id, name),
    )
    db.execute(
        "INSERT INTO aos_members (project_id, account_id, role) VALUES (?, ?, ?) "
        "ON CONFLICT (project_id, account_id) DO NOTHING",
        (project_id, owner, "owner"),
    )
    demo = demo_workflow().model_dump()
    db.execute(
        "INSERT INTO aos_workflows (project_id, id, version, payload) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (project_id, id, version) DO NOTHING",
        (project_id, "demo", 1, json.dumps(demo)),
    )


class Catalog:
    def __init__(self, store):
        self.store = store

    def init(self) -> None:
        with self.store.transaction(write=True) as db:
            for statement in SCHEMA:
                db.execute(statement)
            _add_project(db, "default", "Local workspace", LOCAL_ACCOUNT)

    def create_account(self, username: str, password: str) -> str | None:
        account_id = uuid4().hex
        salt = secrets.token_bytes(16)
        password_hash = _password_hash(password, salt)
        with self.store.transaction(write=True) as db:
            inserted = db.execute(
                "INSERT INTO aos_accounts (id, username, salt, password_hash) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (username) DO NOTHING",
                (account_id, username, salt.hex(), password_hash),
            ).rowcount
            if inserted != 1:
                return None
            _add_project(db, uuid4().hex, "My workspace", account_id)
        return account_id

    def verify_account(self, username: str, password: str) -> str | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT id, salt, password_hash FROM aos_accounts WHERE username = ?", (username,)
            ).fetchone()
        salt = bytes.fromhex(row["salt"]) if row else bytes(16)
        digest = _password_hash(password, salt)
        if row and hmac.compare_digest(digest, row["password_hash"]):
            return row["id"]
        return None

    def issue_token(
        self,
        account_id: str,
        *,
        project_id: str | None = None,
        role: str | None = None,
        ttl_hours: int = 12,
    ) -> dict:
        token = secrets.token_urlsafe(32)
        expires_at = time.time() + 3_600 * ttl_hours
        with self.store.transaction(write=True) as db:
            db.execute(
                "INSERT INTO aos_tokens (token_hash, account_id, project_id, role, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (_token_hash(token), account_id, project_id, role, expires_at),
            )
        return {"token": token, "expires_at": expires_at, "project_id": project_id, "role": role}

    def authenticate(self, token: str) -> Principal | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT account_id, project_id, role FROM aos_tokens "
                "WHERE token_hash = ? AND expires_at > ?",
                (_token_hash(token), time.time()),
            ).fetchone()
        return Principal(row["account_id"], row["project_id"], row["role"]) if row else None

    def revoke_token(self, token: str) -> bool:
        with self.store.transaction(write=True) as db:
            return db.execute(
                "DELETE FROM aos_tokens WHERE token_hash = ?", (_token_hash(token),)
            ).rowcount == 1

    def create_project(self, owner: str, name: str) -> dict:
        project_id = uuid4().hex
        with self.store.transaction(write=True) as db:
            _add_project(db, project_id, name, owner)
        return {"id": project_id, "name": name, "role": "owner"}

    def list_projects(self, principal: Principal) -> list[dict]:
        with self.store.transaction() as db:
            if principal.project_id:
                row = db.execute(
                    "SELECT id, name FROM aos_projects WHERE id = ?", (principal.project_id,)
                ).fetchone()
                return [dict(row) | {"role": principal.role}] if row else []
            rows = db.execute(
                "SELECT p.id, p.name, m.role FROM aos_projects p "
                "JOIN aos_members m ON m.project_id = p.id WHERE m.account_id = ? "
                "ORDER BY p.name, p.id",
                (principal.account_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def project_role(self, principal: Principal, project_id: str) -> str | None:
        if principal.project_id:
            return principal.role if principal.project_id == project_id else None
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT role FROM aos_members WHERE project_id = ? AND account_id = ?",
                (project_id, principal.account_id),
            ).fetchone()
        return row["role"] if row else None

    def create_agent(self, project_id: str, spec: AgentSpec) -> dict:
        agent_id = uuid4().hex
        with self.store.transaction(write=True) as db:
            db.execute(
                "INSERT INTO aos_agents (project_id, id, payload) VALUES (?, ?, ?)",
                (project_id, agent_id, spec.model_dump_json()),
            )
        return spec.model_dump() | {"id": agent_id}

    def list_agents(self, project_id: str) -> list[dict]:
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT id, payload FROM aos_agents WHERE project_id = ? ORDER BY id", (project_id,)
            ).fetchall()
        return [json.loads(row["payload"]) | {"id": row["id"]} for row in rows]

    def _workflow_payload(self, db, project_id: str, spec: WorkflowSpec) -> dict:
        payload = spec.model_dump()
        for step in payload["steps"]:
            agent_id = step["agent_id"]
            if agent_id is None:
                continue
            row = db.execute(
                "SELECT payload FROM aos_agents WHERE project_id = ? AND id = ?",
                (project_id, agent_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"Agent '{agent_id}' does not exist in this project")
            agent = json.loads(row["payload"])
            step["prompt"] = step["prompt"] or agent["prompt"]
            step["models"] = step["models"] or agent["models"]
        return payload

    def create_workflow(
        self, project_id: str, spec: WorkflowSpec, workflow_id: str | None = None
    ) -> dict | None:
        with self.store.transaction(write=True) as db:
            version = 1
            if workflow_id is None:
                workflow_id = uuid4().hex
            else:
                row = db.execute(
                    "SELECT MAX(version) AS newest FROM aos_workflows WHERE project_id = ? AND id = ?",
                    (project_id, workflow_id),
                ).fetchone()
                if row["newest"] is None:
                    return None
                version = row["newest"] + 1
            payload = self._workflow_payload(db, project_id, spec)
            db.execute(
                "INSERT INTO aos_workflows (project_id, id, version, payload) VALUES (?, ?, ?, ?)",
                (project_id, workflow_id, version, json.dumps(payload)),
            )
        return payload | {"id": workflow_id, "version": version}

    def list_workflows(self, project_id: str) -> list[dict]:
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT w.id, w.version, w.payload FROM aos_workflows AS w "
                "WHERE w.project_id = ? AND w.version = (SELECT MAX(v.version) "
                "FROM aos_workflows v WHERE v.project_id = w.project_id AND v.id = w.id) "
                "ORDER BY w.id",
                (project_id,),
            ).fetchall()
        return [json.loads(row["payload"]) | {"id": row["id"], "version": row["version"]} for row in rows]

    def get_workflow(self, project_id: str, workflow_id: str, version: int | None = None) -> dict | None:
        with self.store.transaction() as db:
            if version is None:
                row = db.execute(
                    "SELECT version, payload FROM aos_workflows WHERE project_id = ? AND id = ? "
                    "ORDER BY version DESC LIMIT 1",
                    (project_id, workflow_id),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT version, payload FROM aos_workflows WHERE project_id = ? AND id = ? AND version = ?",
                    (project_id, workflow_id, version),
                ).fetchone()
        return json.loads(row["payload"]) | {"id": workflow_id, "version": row["version"]} if row else None
