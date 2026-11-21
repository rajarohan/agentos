from collections import deque
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

StepID = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,49}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
ModelID = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Policy = Literal["cheapest", "strongest", "rules", "adaptive"]
StepKind = Literal["normalize", "word_count", "combine", "agent", "json_extract", "validate"]


class ProjectSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name


class AgentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    prompt: str = Field(min_length=1, max_length=8_000)
    models: list[ModelID] = Field(default_factory=list, max_length=12)


class StepSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: StepID
    kind: StepKind
    depends_on: list[StepID] = Field(default_factory=list, max_length=32)
    prompt: str | None = Field(default=None, max_length=8_000)
    agent_id: str | None = Field(default=None, max_length=64)
    models: list[ModelID] = Field(default_factory=list, max_length=12)
    timeout_seconds: float = Field(default=15, gt=0, le=300)
    retries: int = Field(default=1, ge=0, le=5)
    max_output_tokens: int = Field(default=300, ge=1, le=4_096)
    complexity: float = Field(default=0.5, ge=0, le=1)
    quality: float = Field(default=0.5, ge=0, le=1)
    expected: str | None = Field(default=None, max_length=4_000)

    @model_validator(mode="after")
    def validate_agent(self):
        if self.kind == "agent" and not (self.agent_id or (self.prompt and self.prompt.strip())):
            raise ValueError("agent steps require a prompt or agent_id")
        if self.kind != "agent" and self.agent_id is not None:
            raise ValueError("agent_id is supported only on agent steps")
        return self


class WorkflowSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    steps: list[StepSpec] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_graph(self):
        topological_order(self.steps)
        return self


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=30_000)


class RunSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_id: str = Field(min_length=1, max_length=64)
    workflow_version: int | None = Field(default=None, ge=1)
    input: RunInput
    budget_micros: int = Field(default=50_000, ge=0, le=1_000_000_000)
    deadline_seconds: float = Field(default=60, gt=0, le=3_600)
    policy: Policy = "rules"


def topological_order(steps: list[StepSpec]) -> list[str]:
    step_ids = {step.id for step in steps}
    if len(step_ids) != len(steps):
        raise ValueError("step IDs must be unique")

    children: dict[str, list[str]] = {step.id: [] for step in steps}
    pending = {}
    for step in steps:
        parents = set(step.depends_on)
        if len(parents) != len(step.depends_on):
            raise ValueError(f"step {step.id!r} repeats a dependency")
        missing = parents - step_ids
        if missing:
            raise ValueError(f"step {step.id!r} depends on unknown steps: {', '.join(sorted(missing))}")
        pending[step.id] = len(parents)
        for parent in step.depends_on:
            children[parent].append(step.id)

    ready = deque(step.id for step in steps if pending[step.id] == 0)
    order = []
    while ready:
        step_id = ready.popleft()
        order.append(step_id)
        for child in children[step_id]:
            pending[child] -= 1
            if pending[child] == 0:
                ready.append(child)

    if len(order) != len(steps):
        raise ValueError("workflow dependencies contain a cycle")
    return order


def demo_workflow() -> WorkflowSpec:
    return WorkflowSpec(
        name="Text analysis",
        steps=[
            StepSpec(id="clean", kind="normalize"),
            StepSpec(id="count", kind="word_count"),
            StepSpec(id="report", kind="combine", depends_on=["clean", "count"]),
        ],
    )
