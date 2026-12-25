from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from demo_fixture.audit_cases import CASES
from relay.accountability import AuditedDecision, Proposal, counterfactual, replay
from relay.agents import EXPECTED, RUNBOOK_MARKER
from relay.config import Settings
from relay.drills import DrillError, DrillService
from relay.llm import LLMError, configuration_error as llm_configuration_error, provider_for
from relay.meko import MekoClient, MekoError, as_id, rows
from relay.models import (Decision, Drill, Evidence, Identifier, RequestModel, ReviewRequest, StartRequest, TASK,
                          WORKFLOW_ID, WORKFLOW_OWNER)
from relay.store import Store


class KnowledgeComparison(RequestModel):
    source_document_ids: list[Identifier] = Field(default_factory=list, max_length=4)


def create_app(settings: Settings | None = None, store: Store | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings()
    store = store if store is not None else Store(settings.database_url.get_secret_value())
    meko = MekoClient(settings)
    drills = DrillService(store, meko)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            store.initialize()
        except Exception:
            raise RuntimeError("Could not initialize RELAY storage. Check DATABASE_URL and database permissions.") from None
        yield

    app = FastAPI(title="RELAY", version="0.1.0", description="Evidence-backed decision accountability and Knowledge Fire Drills.",
                  lifespan=lifespan, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])

    @app.middleware("http")
    async def enforce_local_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
            if origin != f"{request.url.scheme}://{request.url.netloc}":
                return JSONResponse({"detail": "Cross-origin writes are disabled."}, status_code=403)
        return await call_next(request)

    @app.exception_handler(DrillError)
    async def handle_drill_error(_: Request, error: DrillError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=error.status)

    @app.get("/api/settings")
    async def settings_status() -> dict:
        configuration_error = meko.configuration_error()
        model_issue = llm_configuration_error(settings)
        return {
            "backend": "ready",
            "database": store.backend,
            "execution": "bounded_in_process_fixture",
            "host_execution": "unsupported",
            "meko": "unconfigured" if settings.missing_meko_settings else "unavailable" if configuration_error else "configured",
            "meko_configuration_issue": configuration_error,
            "model_adapter": "unconfigured" if settings.missing_llm_settings else "unavailable" if model_issue else "configured",
            "model_configuration_issue": model_issue,
        }

    @app.get("/api/settings/llm")
    async def probe_llm() -> dict:
        if error := llm_configuration_error(settings):
            return {"status": "unconfigured" if settings.missing_llm_settings else "unavailable", "detail": error}
        try:
            return await provider_for(settings).probe()
        except LLMError as error:
            return {"status": "unavailable", "detail": str(error), "request": error.metadata}

    @app.get("/api/settings/meko")
    async def probe_meko() -> dict:
        if error := meko.configuration_error():
            return {"status": "unconfigured" if settings.missing_meko_settings else "unavailable", "detail": error}
        try:
            async with meko.connect() as session:
                conversation_id = await session.setup_conversation()
                datapack_id = await session.verify_datapack(conversation_id)
                return {"status": "connected", "datapack_id": datapack_id,
                        "conversation_id": conversation_id, "tools": sorted(session.tools),
                        "amp_tools": session.amp_tools}
        except MekoError as error:
            return {"status": "unavailable", "detail": str(error)}

    @app.post("/api/meko/runbook-candidates")
    async def find_meko_runbook() -> dict:
        """List document IDs whose search hits contain the fixture runbook marker."""
        try:
            async with meko.connect() as session:
                conversation_id = await session.setup_conversation()
                result = await session.call("knowledgebase_search", conversation_id=conversation_id,
                                            query=RUNBOOK_MARKER, agent_id="relay-setup", limit=10)
                candidates = set()
                for hit in rows(result, "results"):
                    text = hit.get("chunk_text")
                    metadata = hit.get("metadata_filters")
                    if isinstance(metadata, dict) and metadata.get("source") == "memory":
                        continue
                    if isinstance(text, str) and RUNBOOK_MARKER in text:
                        candidates.add(as_id(hit.get("document_id"), "runbook document ID"))
        except MekoError as error:
            raise DrillError(str(error), 503) from None
        return {"document_ids": sorted(candidates), "conversation_id": conversation_id}

    @app.get("/api/workflow")
    async def workflow() -> dict:
        return {"id": WORKFLOW_ID, "task": TASK, "owner": WORKFLOW_OWNER, "fixture": True,
                "success_criteria": [{"check": check, "status_code": 200, "expected": value}
                                     for check, value in EXPECTED.items()]}

    @app.get("/api/audit/cases")
    async def audit_cases() -> dict:
        return {key: case.snapshot for key, case in CASES.items()}

    def audited_record(record_id: str) -> AuditedDecision:
        record = store.get_audit(record_id)
        if record is None:
            raise DrillError("Audited decision not found.", 404)
        return record

    @app.post("/api/audit/cases/{case_id}/decisions", status_code=201)
    async def submit_decision(case_id: Identifier, proposal: Proposal) -> AuditedDecision:
        if case_id not in CASES:
            raise DrillError("Audit case not found.", 404)
        record = drills.audit.adjudicate(CASES[case_id].snapshot, proposal, "local-operator", "operator", case_id=case_id)
        store.save_audit(record)
        return record

    @app.get("/api/audit/decisions")
    async def audit_history(limit: Annotated[int, Query(ge=1, le=100)] = 30) -> list[AuditedDecision]:
        return store.list_audits(limit)

    @app.get("/api/audit/decisions/{record_id}")
    async def read_audit(record_id: Identifier) -> AuditedDecision:
        return audited_record(record_id)

    @app.get("/api/audit/decisions/{record_id}/replay")
    async def replay_decision(record_id: Identifier) -> dict:
        record = audited_record(record_id)
        try:
            result = replay(record)
        except ValueError as error:
            raise DrillError(str(error)) from None
        return {"record_id": record_id, "policy_version": record.snapshot.policy.version, "ruleset": record.ruleset,
                "matches_recorded_verdict": record.audit == result, "audit": result}

    @app.post("/api/audit/decisions/{record_id}/counterfactual/{case_id}", status_code=201)
    async def compare_audit(record_id: Identifier, case_id: Identifier) -> dict:
        record = audited_record(record_id)
        if case_id not in CASES:
            raise DrillError("Counterfactual case not found.", 404)
        try:
            comparison = counterfactual(record, CASES[case_id].snapshot, case_id)
        except ValueError as error:
            raise DrillError(str(error), 422) from None
        store.save_audit(comparison["counterfactual"])
        return comparison

    @app.get("/api/drills")
    async def list_drills(limit: Annotated[int, Query(ge=1, le=100)] = 30) -> list[Drill]:
        return store.list(limit)

    @app.post("/api/drills", status_code=201)
    async def start_drill(request: StartRequest) -> Drill:
        return await drills.start(request)

    @app.get("/api/drills/{drill_id}")
    async def get_drill(drill_id: Identifier) -> Drill:
        return drills.get(drill_id)

    @app.get("/api/drills/{drill_id}/decisions")
    async def list_decisions(drill_id: Identifier) -> list[Decision]:
        drills.get(drill_id)
        return store.decisions(drill_id)

    @app.post("/api/drills/{drill_id}/resume")
    async def resume_drill(drill_id: Identifier) -> Drill:
        return await drills.resume(drill_id)

    @app.post("/api/drills/{drill_id}/review")
    async def review_learning(drill_id: Identifier, request: ReviewRequest) -> Drill:
        return await drills.review(drill_id, request)

    @app.post("/api/drills/{drill_id}/publication")
    async def retry_publication(drill_id: Identifier) -> Drill:
        return await drills.retry_publication(drill_id)

    @app.post("/api/drills/{drill_id}/retest", status_code=201)
    async def retest_drill(drill_id: Identifier) -> Drill:
        return await drills.retest(drill_id)

    @app.get("/api/drills/{drill_id}/report")
    async def report(drill_id: Identifier) -> dict:
        return drills.report(drill_id)

    @app.get("/api/drills/{drill_id}/audit-replay")
    async def replay_audit(drill_id: Identifier) -> dict:
        drill = drills.get(drill_id)
        if drill.execution is None or drill.verdict is None:
            raise DrillError("The drill has no recorded audit evidence to replay.")
        audit = next((item.accountability for item in store.decisions(drill_id) if item.id == drill.audit_decision_id), None)
        frozen = None
        if audit:
            try:
                result = replay(audit)
            except ValueError as error:
                raise DrillError(str(error)) from None
            frozen = {"recorded_policy_version": audit.snapshot.policy.version, "ruleset": audit.ruleset,
                      "matches": result == audit.audit, "audit": result}
            verdict = drill.verdict
            matches = frozen["matches"] and ((result.verdict == "approved") == (verdict.outcome == "passed"))
        else:
            verdict = drills.audit.evaluate(drill.execution)
            matches = verdict == drill.verdict
        return {"recorded_decision_id": drill.audit_decision_id, "execution_decision_id": drill.execution_decision_id,
                "matches_recorded_verdict": matches, "verdict": verdict.model_dump(), "frozen_policy_replay": frozen}

    @app.post("/api/drills/{drill_id}/compare-knowledge")
    async def compare_knowledge(drill_id: Identifier, query: KnowledgeComparison) -> dict:
        return await drills.compare_knowledge(drill_id, query.source_document_ids)

    @app.post("/api/drills/{drill_id}/artifacts/{kind}")
    async def upload_artifact(drill_id: Identifier, kind: Literal["checkpoint", "report"]) -> Evidence:
        return await drills.upload_artifact(drill_id, kind)

    return app
