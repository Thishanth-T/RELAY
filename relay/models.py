from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from relay.accountability import AuditedDecision

WORKFLOW_ID = "fixture-release-readiness"
TASK = "Verify that the fixture release can be handed off while its owner is unavailable."
WORKFLOW_OWNER = "Fixture release owner"
Mode = Literal["fixture", "meko"]
ReasoningMode = Literal["deterministic", "model"]
Scenario = Literal["missing-prerequisite", "conflicting", "stale", "unauthorized", "interrupted", "complete",
                   "missing-profile", "missing-console", "negative-control"]
Agent = Literal["discovery", "execution", "audit", "learning"]
Action = Literal["prepare-db-v1", "prepare-db-v2", "load-profile-east", "load-profile-west",
                 "restore-console-legacy", "restore-console-release"]
Check = Literal["frontend", "backend", "database"]
CHECKS: tuple[Check, ...] = ("frontend", "backend", "database")
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]
Reviewer = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                             pattern=r"^[a-zA-Z0-9 ._-]+$")]


def new_id() -> str:
    return uuid4().hex


def now() -> datetime:
    return datetime.now(UTC)


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartRequest(RequestModel):
    mode: Mode = "fixture"
    reasoning: ReasoningMode = "deterministic"
    scenario: Scenario = "missing-prerequisite"
    source_document_id: Identifier | None = None
    source_document_ids: list[Identifier] = Field(default_factory=list, max_length=4)


class ReviewRequest(RequestModel):
    reviewer: Reviewer
    decision: Literal["approve", "reject"]
    approve_sharing: bool = False


class Evidence(BaseModel):
    id: Identifier
    kind: Literal["document", "collective_memory", "private_memory", "conversation", "message", "artifact"]
    document_id: Identifier | None = None
    memory_id: Identifier | None = None
    content_version: str | None = None


class Discovery(BaseModel):
    runbook: bool
    authorized: bool
    actions: list[Action]
    evidence: list[Evidence]
    blocked_reason: str | None = None


class Observation(BaseModel):
    check: Check
    status_code: int
    observed: str
    latency_ms: float


class Execution(BaseModel):
    actions_applied: list[Action]
    observations: list[Observation]
    skipped: str | None = None


class Verdict(BaseModel):
    outcome: Literal["passed", "blocked"]
    code: str
    reason: str
    criteria: dict[Check, bool]


class Learning(BaseModel):
    text: str
    validated_action: Action | None = None
    status: Literal["pending_review", "rejected", "approved", "saving_private", "private_saved",
                    "promoting", "shared"] = "pending_review"
    reviewer: Reviewer | None = None
    reviewed_at: datetime | None = None
    private_memory_id: Identifier | None = None
    approval_id: Identifier | None = None
    publication_issue: str | None = None


class Drill(BaseModel):
    id: Identifier = Field(default_factory=new_id)
    workflow_id: str = WORKFLOW_ID
    created_at: datetime = Field(default_factory=now)
    parent_id: Identifier | None = None
    campaign_id: Identifier
    mode: Mode
    reasoning: ReasoningMode = "deterministic"
    scenario: Scenario
    source_document_id: Identifier | None = None
    source_document_ids: list[Identifier] = Field(default_factory=list)
    llm_provider: str | None = None
    llm_model: str | None = None
    datapack_id: Identifier | None = None
    expected_memory_id: Identifier | None = None
    expected_action: Action | None = None
    owner_absent: str = WORKFLOW_OWNER
    status: Literal["running", "interrupted", "passed", "blocked"] = "running"
    stage: Literal["discovery", "execution", "audit", "learning", "done"] = "discovery"
    issue: str | None = None
    discovery: Discovery | None = None
    discovery_decision_id: Identifier | None = None
    execution: Execution | None = None
    execution_decision_id: Identifier | None = None
    verdict: Verdict | None = None
    audit_decision_id: Identifier | None = None
    learning: Learning | None = None
    conversations: dict[Agent, Identifier] = Field(default_factory=dict)


class Decision(BaseModel):
    id: Identifier = Field(default_factory=new_id)
    drill_id: Identifier
    workflow_id: str = WORKFLOW_ID
    agent: Agent
    timestamp: datetime = Field(default_factory=now)
    input_task: str = TASK
    action: str
    outcome: str
    rationale: str
    result: dict = Field(default_factory=dict)
    evidence: list[Evidence] = Field(default_factory=list)
    related_decision_ids: list[Identifier] = Field(default_factory=list)
    latency_ms: float | None = None
    token_usage: int | None = None
    approval_id: Identifier | None = None
    accountability: AuditedDecision | None = None
