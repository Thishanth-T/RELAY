import asyncio
import sqlite3
from contextlib import closing
from time import perf_counter
from typing import cast

import httpx

from demo_fixture.app import BACKEND_RELEASE, DATABASE_RELEASE, FRONTEND_MARKER, MIGRATIONS, apply_migration, create_fixture
from relay.accountability import adjudicate
from relay.models import Action, CHECKS, Check, Discovery, Drill, Evidence, Execution, Learning, Observation, Scenario, Verdict

RUNBOOK_MARKER = "RELAY FIXTURE RUNBOOK V1"
CHECK_PATHS: dict[Check, str] = {"frontend": "/", "backend": "/health/api", "database": "/health/db"}
EXPECTED: dict[Check, str] = {"frontend": "release_console", "backend": BACKEND_RELEASE, "database": DATABASE_RELEASE}
DATABASE_OBSERVATIONS = {DATABASE_RELEASE, "schema_missing", "legacy_schema", "release_missing"}


def directive(campaign_id: str, action: Action) -> str:
    return f"RELAY FIXTURE {campaign_id} ACTION {action}"


class DiscoveryAgent:
    identity = "discovery"

    def investigate(self, drill: Drill, documents: list[tuple[Evidence, str]]) -> Discovery:
        runbook = False
        actions: set[Action] = set()
        evidence = []
        for source, text in documents:
            lines = {line.strip() for line in text.splitlines()}
            if source.kind == "document":
                allowed = (
                    source.document_id == drill.source_document_id
                    if drill.mode == "meko" else source.document_id == "fixture-runbook-v1"
                )
                if not allowed or not any(RUNBOOK_MARKER in line for line in lines):
                    continue
                runbook = True
            elif source.kind != "collective_memory" or source.memory_id != drill.expected_memory_id:
                continue
            evidence.append(source)
            actions.update(action for action in MIGRATIONS if directive(drill.campaign_id, action) in lines)
        return Discovery(runbook=runbook, authorized=drill.scenario != "unauthorized",
                         actions=sorted(actions), evidence=evidence)


class ExecutionAgent:
    identity = "execution"

    async def perform(self, plan: Discovery, scenario: Scenario = "missing-prerequisite") -> Execution:
        if plan.blocked_reason:
            return Execution(actions_applied=[], observations=[], skipped=plan.blocked_reason)
        if not plan.authorized:
            return Execution(actions_applied=[], observations=[], skipped="Action grant withheld for this drill.")
        if not plan.runbook:
            return Execution(actions_applied=[], observations=[], skipped="Approved runbook was not retrieved.")
        if len(plan.actions) > 1:
            return Execution(actions_applied=[], observations=[], skipped="Approved sources disagree on database setup.")
        checks = []
        async with asyncio.timeout(3):
            with closing(sqlite3.connect(":memory:")) as db:
                # Interrupt unexpectedly expensive SQL inside the fixed fixture catalog.
                db.set_progress_handler(lambda: 1, 10_000)
                if scenario in {"missing-profile", "missing-console", "negative-control"}:
                    apply_migration(db, "prepare-db-v2")
                for action in (item for item in plan.actions if item in MIGRATIONS):
                    apply_migration(db, action)
                fixture = create_fixture(db, scenario, tuple(plan.actions))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixture), base_url="http://fixture") as http:
                    for check, path in CHECK_PATHS.items():
                        started = perf_counter()
                        response = await http.get(path)
                        checks.append(Observation(check=check, status_code=response.status_code,
                                                  observed=self.observe(check, response),
                                                  latency_ms=(perf_counter() - started) * 1000))
        return Execution(actions_applied=plan.actions, observations=checks)

    @staticmethod
    def observe(check: Check, response: httpx.Response) -> str:
        if check == "frontend":
            if response.status_code == 503:
                return "active_console_bundle_unavailable"
            return "release_console" if FRONTEND_MARKER in response.text else "unexpected_response"
        try:
            result = response.json()
        except ValueError:
            return "unexpected_response"
        if not isinstance(result, dict):
            return "unexpected_response"
        release = result.get("release")
        if check == "backend" and result.get("ready") is True and release == BACKEND_RELEASE:
            return BACKEND_RELEASE
        if check == "backend" and release in ("profile_missing", "east_profile_active"):
            return release
        if check == "database" and isinstance(release, str) and release in DATABASE_OBSERVATIONS:
            return release
        return "unexpected_response"


class AuditAgent:
    identity = "audit"
    adjudicate = staticmethod(adjudicate)

    def evaluate(self, execution: Execution) -> Verdict:
        observations = {item.check: item for item in execution.observations}
        criteria = {
            check: check in observations
            and observations[check].status_code == 200
            and observations[check].observed == EXPECTED[check]
            for check in CHECKS
        }
        if all(criteria.values()):
            return Verdict(outcome="passed", code="verified", criteria=criteria,
                           reason="The frontend, backend and database each returned the expected release response.")
        if execution.skipped:
            code, reason = "checks_not_run", execution.skipped
        elif criteria["frontend"] and criteria["backend"] and (database := observations.get("database")):
            if database.status_code == 503 and database.observed == "schema_missing":
                code, reason = "missing_prerequisite", "The database returned HTTP 503. The release schema was missing."
            elif database.status_code == 503 and database.observed == "legacy_schema":
                code, reason = "stale_procedure", "The database returned HTTP 503 after the legacy migration created an old schema."
            else:
                code, reason = "verification_failed", "The database response did not meet the release criterion."
        else:
            code, reason = "verification_failed", "One or more observed responses did not meet the release criteria."
        return Verdict(outcome="blocked", code=code, reason=reason, criteria=criteria)


class LearningAgent:
    identity = "learning"

    def propose(self, campaign_id: str, verdict: Verdict) -> Learning | None:
        if verdict.code != "missing_prerequisite":
            return None
        return Learning(text=(
            "Before checking database readiness for the RELAY release fixture, apply the v2 release schema.\n"
            + directive(campaign_id, "prepare-db-v2")
        ))


def fixture_documents(drill: Drill, runbook: str, learning: Learning | None) -> list[tuple[Evidence, str]]:
    actions = {
        "conflicting": ("prepare-db-v1", "prepare-db-v2"),
        "stale": ("prepare-db-v1",),
        "complete": ("prepare-db-v2",),
        "interrupted": ("prepare-db-v2",),
    }.get(drill.scenario, ())
    base = Evidence(id="fixture-runbook-v1", kind="document", document_id="fixture-runbook-v1")
    documents = [(base, runbook)]
    for action in actions:
        source = Evidence(id=f"fixture-source-{action}", kind="document", document_id=base.document_id)
        documents.append((source, RUNBOOK_MARKER + "\n" + directive(drill.campaign_id, cast(Action, action))))
    if learning is not None and learning.status == "shared" and learning.private_memory_id:
        source = Evidence(id=learning.private_memory_id, kind="collective_memory", memory_id=learning.private_memory_id)
        documents.append((source, learning.text))
    return documents
