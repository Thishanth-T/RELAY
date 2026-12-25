import asyncio
import base64
import json
import sqlite3
from collections.abc import Callable
from hashlib import sha256
from time import perf_counter
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel

from demo_fixture.app import fixture_actions
from relay.agents import EXPECTED, AuditAgent, DiscoveryAgent, ExecutionAgent, LearningAgent, fixture_documents
from relay.decision_evidence import attested_decision, preflight, readiness
from relay.llm import LLMError, configuration_error, provider_for, sanitize
from relay.meko import MekoClient, MekoError, MekoSession, as_id, rows
from relay.models import (
    Agent, Decision, Discovery, Drill, Evidence, Learning, ReviewRequest, StartRequest, Verdict, new_id, now,
)
from relay.reasoning import (MODEL_ONLY_SCENARIOS, POLICY_VERSION, PROMPTS, LearningDecision, PlanDecision,
                             bounded_context, fixture_model_documents, model_input, reviewed_learning,
                             task_for, validate_plan)
from relay.store import ROOT, Store

RUNBOOK = ROOT / "demo_fixture" / "release-runbook.md"


def versioned_documents(documents: list[tuple[Evidence, str]]) -> list[tuple[Evidence, str]]:
    return [(source.model_copy(update={"content_version": sha256(text.encode()).hexdigest()}), text)
            for source, text in documents]


def scoped_documents(hits: list[dict], document_ids: set[str], expected_memory_id: str | None) -> list[tuple[Evidence, str]]:
    documents = []
    for hit in hits:
        metadata = hit.get("metadata_filters")
        is_memory = isinstance(metadata, dict) and metadata.get("source") == "memory"
        memory_id = metadata.get("memory_id") if is_memory else None
        text, document_id = hit.get("chunk_text"), hit.get("document_id")
        if not isinstance(text, str):
            continue
        if memory_id and memory_id == expected_memory_id:
            source = Evidence(id=as_id(hit.get("id"), "knowledge chunk ID"), kind="collective_memory",
                              memory_id=memory_id)
        elif not is_memory and document_id in document_ids:
            source = Evidence(id=as_id(hit.get("id"), "knowledge chunk ID"), kind="document", document_id=document_id)
        else:
            continue
        documents.append((source, text))
    return versioned_documents(documents)


class DrillError(RuntimeError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


class DrillService:
    def __init__(self, store: Store, meko: MekoClient):
        self.store = store
        self.meko = meko
        self.mutations = asyncio.Lock()
        self.discovery = DiscoveryAgent()
        self.execution = ExecutionAgent()
        self.audit = AuditAgent()
        self.learning = LearningAgent()

    def get(self, drill_id: str) -> Drill:
        drill = self.store.get(drill_id)
        if drill is None:
            raise DrillError("Drill not found.", 404)
        return drill

    def record(self, drill: Drill, agent: Agent, action: str, outcome: str, rationale: str, **details) -> None:
        if drill.reasoning == "model":
            details.setdefault("input_task", task_for(drill))
        self.store.save(drill, Decision(drill_id=drill.id, agent=agent, action=action,
                                        outcome=outcome, rationale=rationale, **details))

    async def start(self, request: StartRequest) -> Drill:
        campaign_id = new_id()
        datapack_id = None
        settings = self.meko.settings
        source_ids = list(request.source_document_ids)
        if request.source_document_id:
            source_ids.append(request.source_document_id)
        source_ids = list(dict.fromkeys(source_ids))
        if len(source_ids) > 4:
            raise DrillError("Select at most four approved Meko document IDs.", 422)
        if request.mode == "meko":
            if error := self.meko.configuration_error():
                raise DrillError(error, 503)
            if request.reasoning == "model" and not source_ids:
                raise DrillError("Supply the approved Meko document IDs for model reasoning.", 422)
            if request.reasoning == "deterministic" and (request.scenario != "missing-prerequisite"
                                                       or request.source_document_id is None or request.source_document_ids):
                raise DrillError("Select the missing-prerequisite drill and supply the approved Meko document ID.", 422)
            datapack_id = settings.meko_datapack_id
        elif source_ids:
            raise DrillError("A Meko document ID requires Meko mode.", 422)
        model_settings = {}
        if request.reasoning == "model":
            if error := configuration_error(settings):
                raise DrillError(error, 503)
            model_settings = {"llm_provider": settings.llm_provider.strip().lower(), "llm_model": settings.llm_model}
        elif request.scenario in MODEL_ONLY_SCENARIOS:
            raise DrillError("This held-out scenario requires explicit model reasoning.", 422)
        drill = Drill(campaign_id=campaign_id, datapack_id=datapack_id, source_document_ids=source_ids,
                      **request.model_dump(exclude={"source_document_ids"}), **model_settings)
        async with self.mutations:
            self.record(drill, "discovery", "simulate_owner_absence", "started",
                        "The release owner is excluded from the fixture handoff.",
                        result={"mode": drill.mode, "reasoning": drill.reasoning,
                                "owner": drill.owner_absent, "scenario": drill.scenario})
            await self.advance(drill)
        return drill

    def ensure_datapack(self, drill: Drill) -> None:
        if drill.datapack_id != self.meko.settings.meko_datapack_id:
            raise MekoError("Restore the Meko datapack configured when this drill started.")

    async def advance(self, drill: Drill, prior_learning: Learning | None = None) -> None:
        try:
            if drill.mode == "fixture":
                await self.run_stages(drill, None, prior_learning)
            else:
                self.ensure_datapack(drill)
                async with self.meko.connect() as session:
                    await self.run_stages(drill, session, None)
        except MekoError as error:
            if drill.stage == "done":
                self.record(drill, "audit", "meko_session", "unavailable", str(error))
            else:
                self.interrupt(drill, str(error))

    def interrupt(self, drill: Drill, reason: str) -> None:
        drill.status, drill.issue = "interrupted", reason
        agent: Agent = "discovery" if drill.stage == "done" else drill.stage
        self.record(drill, agent, "interrupt", "interrupted", reason, result={"resume_at": drill.stage})

    async def run_stages(self, drill: Drill, session: MekoSession | None, prior_learning: Learning | None) -> None:
        try:
            await self.run_attempt(drill, session, prior_learning)
        except LLMError as error:
            self.interrupt(drill, str(error))

    async def run_attempt(self, drill: Drill, session: MekoSession | None, prior_learning: Learning | None) -> None:
        model_mode = drill.reasoning == "model"
        execution_documents = None
        if drill.stage == "discovery":
            documents = await self.retrieve(drill, "discovery", session, prior_learning)
            if model_mode:
                drill.discovery = await self.model_plan(drill, "discovery", documents)
            else:
                drill.discovery = self.discovery.investigate(drill, documents)
            drill.stage = "execution"
            drill.discovery_decision_id = new_id()
            reason = drill.discovery.blocked_reason or (
                "The approved release procedure was located."
                if drill.discovery.runbook else "The approved release procedure was absent from search results."
            )
            snapshot, proposal = attested_decision(
                drill, "Determine whether the workflow has an approved procedure to investigate.", "procedure-discovery",
                "accept-procedure",
                [("procedure_cited", drill.discovery.runbook and bool(drill.discovery.evidence),
                  "a scoped procedure has been retrieved"),
                 ("no_procedure_block", not drill.discovery.blocked_reason, "the plan has no unresolved evidence issue")],
                drill.discovery.evidence,
            )
            self.record(drill, "discovery", "map_dependencies", "blocked" if drill.discovery.blocked_reason else "observed", reason,
                        id=drill.discovery_decision_id,
                        evidence=drill.discovery.evidence,
                        accountability=self.audit.adjudicate(snapshot, proposal, "discovery", "agent"),
                        result={"owner": drill.owner_absent, **drill.discovery.model_dump(exclude={"evidence"})})
            await self.capture(drill, "discovery", session, reason)

        if drill.stage == "execution":
            if model_mode:
                assert drill.discovery is not None
                if drill.discovery.blocked_reason:
                    plan = drill.discovery
                else:
                    execution_documents = await self.retrieve(drill, "execution", session, prior_learning)
                    plan = await self.model_plan(drill, "execution", execution_documents)
                    if not plan.blocked_reason and plan.actions != drill.discovery.actions:
                        plan = Discovery(runbook=False, authorized=False, actions=[], evidence=plan.evidence,
                                         blocked_reason="Discovery and Execution did not agree on the supported action.")
            else:
                documents = await self.retrieve(drill, "execution", session, prior_learning)
                plan = self.discovery.investigate(drill, documents)
            snapshot, proposal = preflight(drill, plan)
            authorization = self.audit.adjudicate(snapshot, proposal, "execution", "agent")
            if authorization.audit.verdict != "approved" and not plan.blocked_reason and len(plan.actions) <= 1:
                plan.blocked_reason = authorization.audit.justification
            elif authorization.audit.verdict != "approved" and len(plan.actions) > 1:
                plan.blocked_reason = "Approved sources disagree on database setup."
            self.record(drill, "execution", "select_approved_actions", "blocked" if plan.blocked_reason else "observed",
                        plan.blocked_reason or "Only scoped evidence and approved capabilities can select an action.",
                        evidence=plan.evidence, result=plan.model_dump(exclude={"evidence"}), accountability=authorization,
                        related_decision_ids=[drill.discovery_decision_id] if drill.discovery_decision_id else [])
            began = perf_counter()
            try:
                drill.execution = await self.execution.perform(plan, drill.scenario)
            except (TimeoutError, sqlite3.Error):
                self.interrupt(drill, "The bounded fixture operation stopped before all checks could be recorded.")
                return
            drill.stage = "audit"
            drill.execution_decision_id = new_id()
            reason = drill.execution.skipped or "The in-process fixture returned results for the three release checks."
            self.record(drill, "execution", "verify_fixture", "skipped" if drill.execution.skipped else "observed",
                        reason, id=drill.execution_decision_id, evidence=plan.evidence, result=drill.execution.model_dump(),
                        latency_ms=(perf_counter() - began) * 1000)
            await self.capture(drill, "execution", session, reason)
            if drill.scenario == "interrupted":
                self.interrupt(drill, "The fixture stopped after recording execution evidence. Audit can resume from this checkpoint.")
                return

        if drill.stage == "audit":
            assert drill.execution is not None
            began = perf_counter()
            checkpoint = next((event for event in reversed(self.store.decisions(drill.id))
                               if event.id == drill.execution_decision_id), None)
            snapshot, proposal = readiness(drill, drill.execution, EXPECTED, checkpoint.evidence if checkpoint else [])
            verification = self.audit.adjudicate(snapshot, proposal, "audit", "agent")
            drill.verdict = self.audit.evaluate(drill.execution)
            if drill.verdict.outcome == "passed" and verification.audit.verdict != "approved":
                drill.verdict = Verdict(outcome="blocked", code="evidence_gate",
                                        reason=verification.audit.justification, criteria=drill.verdict.criteria)
            drill.status = drill.verdict.outcome
            if not model_mode:
                drill.learning = self.learning.propose(drill.campaign_id, drill.verdict)
            drill.stage = "learning" if model_mode and drill.status == "blocked" and drill.execution.observations else "done"
            drill.audit_decision_id = new_id()
            execution_refs = [drill.execution_decision_id] if drill.execution_decision_id else []
            self.record(drill, "audit", "evaluate_release_criteria", drill.status, drill.verdict.reason,
                        id=drill.audit_decision_id, related_decision_ids=execution_refs,
                        result=drill.verdict.model_dump(), latency_ms=(perf_counter() - began) * 1000,
                        accountability=verification)
            await self.capture(drill, "audit", session, drill.verdict.reason)
            if drill.learning and not model_mode:
                await self.capture_proposal(drill, session)

        if drill.stage == "learning":
            if execution_documents is None:
                execution_documents = await self.retrieve(drill, "learning", session, prior_learning)
            drill.learning = await self.model_learning(drill, execution_documents)
            drill.status, drill.stage = "blocked", "done"
            if drill.learning:
                await self.capture_proposal(drill, session)
            else:
                self.store.save(drill)

    async def capture_proposal(self, drill: Drill, session: MekoSession | None) -> None:
        assert drill.learning is not None
        reason = "The failed checks support a setup correction. A human must review it before sharing."
        self.record(drill, "learning", "propose_correction", "pending_review", reason,
                    related_decision_ids=[drill.audit_decision_id] if drill.audit_decision_id else [],
                    result={"proposal": drill.learning.text, "validated_action": drill.learning.validated_action})
        await self.capture(drill, "learning", session, reason)

    async def ask_model(self, drill: Drill, agent: Agent, data: dict, schema: type[BaseModel]):
        try:
            provider = provider_for(self.meko.settings)
            if (provider.name, provider.model) != (drill.llm_provider, drill.llm_model):
                raise LLMError("Restore the model provider and model configured when this drill started.")
            return await provider.decide(PROMPTS[agent], data, schema)
        except LLMError as error:
            self.record(drill, agent, "model_decision", "unavailable", str(error),
                        result={"request": error.metadata, "policy_version": POLICY_VERSION},
                        latency_ms=error.metadata.get("latency_ms"), token_usage=error.metadata.get("total_tokens"))
            raise

    async def model_plan(self, drill: Drill, agent: Agent, documents: list[tuple[Evidence, str]]) -> Discovery:
        context = bounded_context(documents, self.meko.settings)
        if not context:
            return Discovery(runbook=False, authorized=False, actions=[], evidence=[],
                             blocked_reason="No approved procedure text was retrieved for model reasoning.")
        response = await self.ask_model(drill, agent, model_input(drill, context), PlanDecision)
        decision = response.output
        assert isinstance(decision, PlanDecision)
        plan, citation_digests = validate_plan(drill, decision, context)
        snapshot, proposal = attested_decision(
            drill, "Accept the model's proposed plan as eligible for independent authorization.", "model-plan-evidence", "accept-plan",
            [("grounding_verified", not plan.blocked_reason, "the plan's evidence and grants are valid")],
            [source for source, _ in context.values()],
        )
        proposal.justification = sanitize(self.meko.settings, decision.reason)
        assessment = self.audit.adjudicate(snapshot, proposal, agent, "model", invocation=response.metadata)
        self.record(drill, agent, "model_decision", "blocked" if plan.blocked_reason else "validated",
                    sanitize(self.meko.settings, decision.reason), evidence=[source for source, _ in context.values()],
                    result={"decision": decision.decision, "action": decision.action, "citations": citation_digests,
                            "policy_issue": plan.blocked_reason, "request": response.metadata, "policy_version": POLICY_VERSION},
                    latency_ms=response.metadata.get("latency_ms"), token_usage=response.metadata.get("total_tokens"),
                    accountability=assessment)
        return plan

    async def model_learning(self, drill: Drill, documents: list[tuple[Evidence, str]]) -> Learning | None:
        assert drill.execution is not None and drill.verdict is not None
        context = bounded_context(documents, self.meko.settings)
        data = {**model_input(drill, context), "independent_audit": drill.verdict.model_dump(),
                "observations": [item.model_dump() for item in drill.execution.observations],
                "previous_actions": drill.execution.actions_applied}
        response = await self.ask_model(drill, "learning", data, LearningDecision)
        decision = response.output
        assert isinstance(decision, LearningDecision)
        supported = (decision.decision == "propose" and decision.action in fixture_actions(drill.scenario)
                     and decision.action not in drill.execution.actions_applied and decision.failed_check in drill.verdict.criteria
                     and not drill.verdict.criteria[decision.failed_check])
        refs = [drill.audit_decision_id] if drill.audit_decision_id else []
        sources = [source for source, _ in context.values()]
        snapshot, proposal = attested_decision(
            drill, "Determine whether the proposed correction can be safely tested.", "correction-eligibility", "test-correction",
            [("candidate_matches_observations", supported, "the candidate is allowlisted and targets an observed failed criterion")],
            sources,
        )
        proposal.justification = sanitize(self.meko.settings, decision.reason)
        assessment = self.audit.adjudicate(snapshot, proposal, "learning", "model", invocation=response.metadata)
        self.record(drill, "learning", "model_decision", "candidate" if supported else "blocked",
                    sanitize(self.meko.settings, decision.reason), evidence=sources, accountability=assessment,
                    related_decision_ids=refs, latency_ms=response.metadata.get("latency_ms"),
                    token_usage=response.metadata.get("total_tokens"),
                    result={"decision": decision.decision, "action": decision.action, "failed_check": decision.failed_check,
                            "request": response.metadata, "policy_version": POLICY_VERSION})
        if assessment.audit.verdict != "approved":
            return None
        candidate = Discovery(runbook=True, authorized=True, actions=[decision.action], evidence=[])
        try:
            experiment = await self.execution.perform(candidate, drill.scenario)
        except (TimeoutError, sqlite3.Error):
            raise LLMError("The disposable correction validation could not complete.") from None
        audit = self.audit.evaluate(experiment)
        snapshot, proposal = readiness(drill, experiment, EXPECTED, sources, scratch=True)
        verification = self.audit.adjudicate(snapshot, proposal, "audit", "agent")
        self.record(drill, "audit", "validate_correction", audit.outcome, audit.reason, related_decision_ids=refs,
                    result={"purpose": "scratch validation only", "execution": experiment.model_dump(),
                            "verdict": audit.model_dump()}, accountability=verification)
        return reviewed_learning(decision.action) if audit.outcome == "passed" and verification.audit.verdict == "approved" else None

    async def retrieve(self, drill: Drill, agent: Agent, session: MekoSession | None, learning: Learning | None):
        if session is None:
            documents = (fixture_model_documents(drill, learning) if drill.reasoning == "model"
                         else fixture_documents(drill, RUNBOOK.read_text(encoding="utf-8"), learning))
            documents = versioned_documents(documents)
            self.record(drill, agent, "read_fixture_context", "observed",
                        "Loaded synthetic context for this fixture campaign.",
                        evidence=[item[0] for item in documents], result={"record_count": len(documents)})
            return documents

        conversation_id = await self.conversation(drill, agent, session)
        if drill.reasoning == "model":
            query = task_for(drill) + " Release handoff readiness runbook setup prerequisites and approved preparation correction."
        else:
            query = "RELAY FIXTURE RUNBOOK V1 deployment frontend backend database release readiness"
            if drill.expected_memory_id:
                query += f" {drill.campaign_id} prepare-db-v2 approved setup"
        document_ids = set(drill.source_document_ids or ([drill.source_document_id] if drill.source_document_id else []))
        documents = []

        def extract(payload: dict):
            hits = rows(payload, "results")
            documents.extend(scoped_documents(hits, document_ids, drill.expected_memory_id))
            return {"query": query, "returned": len(hits), "authorized": len(documents),
                    "conversation_id": conversation_id}, [item[0] for item in documents]

        await self.tool(drill, agent, session, "knowledgebase_search", extract,
                        query=query, conversation_id=conversation_id, agent_id=f"relay-{agent}", limit=10)
        return sorted(documents, key=lambda item: item[0].kind != "collective_memory") if drill.reasoning == "model" else documents

    async def compare_knowledge(self, drill_id: str, updated_ids: list[str]) -> dict:
        async with self.mutations:
            drill = self.get(drill_id)
            if drill.mode != "meko":
                raise DrillError("Meko knowledge comparison requires a live drill.")
            original = next((event for event in reversed(self.store.decisions(drill_id))
                             if event.action == "knowledgebase_search" and event.outcome == "observed"
                             and isinstance(event.result.get("query"), str)), None)
            if original is None:
                raise DrillError("This drill lacks a recorded knowledge query.")
            document_ids = set(updated_ids or drill.source_document_ids or
                               ([drill.source_document_id] if drill.source_document_id else []))
            expected_memory_id = drill.expected_memory_id
            if drill.learning and drill.learning.status == "shared":
                expected_memory_id = drill.learning.private_memory_id
            began = perf_counter()
            try:
                self.ensure_datapack(drill)
                async with self.meko.connect() as session:
                    conversation_id = await session.setup_conversation()
                    payload = await session.call("knowledgebase_search", query=original.result["query"],
                                                 conversation_id=conversation_id, agent_id="relay-setup", limit=10)
                    current = [item[0] for item in scoped_documents(rows(payload, "results"), document_ids,
                                                                    expected_memory_id)]
            except MekoError as error:
                raise DrillError(str(error), 503) from None
            before = {ref.id: ref for ref in original.evidence}
            after = {ref.id: ref for ref in current}
            changes = []
            for source_id in sorted(before.keys() | after.keys()):
                old, new = before.get(source_id), after.get(source_id)
                if old is None:
                    status = "newly_retrieved"
                elif new is None:
                    status = "not_retrieved"
                elif old.content_version is None:
                    status = "original_version_unavailable"
                else:
                    status = "same_content" if old.content_version == new.content_version else "content_changed"
                changes.append({"source_id": source_id, "status": status,
                                "before": old.model_dump() if old else None, "after": new.model_dump() if new else None})
            result = {"status": "tested_retrieval_comparison", "basis_decision_id": original.id,
                      "conversation_id": conversation_id, "changes": changes, "changes_readiness_verdict": False,
                      "selected_document_ids": sorted(document_ids), "selected_memory_id": expected_memory_id}
            self.record(drill, "audit", "compare_meko_knowledge", "observed",
                        "Compared a new scoped retrieval to the saved decision evidence.",
                        related_decision_ids=[original.id], evidence=current, result=result,
                        latency_ms=(perf_counter() - began) * 1000)
            return result

    async def tool(self, drill: Drill, agent: Agent, session: MekoSession, name: str,
                   project: Callable[[dict], tuple[dict, list[Evidence]]], **arguments) -> None:
        began = perf_counter()
        try:
            raw = await session.call(name, **arguments)
            result, evidence = project(raw)
        except MekoError as error:
            self.record(drill, agent, name, "unavailable", str(error),
                        latency_ms=(perf_counter() - began) * 1000)
            raise
        self.record(drill, agent, name, "observed", "Meko returned a usable response.",
                    result=result, evidence=evidence, latency_ms=(perf_counter() - began) * 1000,
                    approval_id=drill.learning.approval_id if drill.learning and name.startswith("memory_") else None)

    async def conversation(self, drill: Drill, agent: Agent, session: MekoSession) -> str:
        if existing := drill.conversations.get(agent):
            return existing

        def extract(payload: dict):
            conversation_id = as_id(payload.get("id"), "conversation ID")
            drill.conversations[agent] = conversation_id
            return {"conversation_id": conversation_id}, [Evidence(id=conversation_id, kind="conversation")]

        await self.tool(drill, agent, session, "conversation_create", extract,
                        agent_id=f"relay-{agent}", session_id=f"{drill.id}-{agent}",
                        title=f"RELAY fixture {agent} {drill.id[:8]}")
        return drill.conversations[agent]

    async def capture(self, drill: Drill, agent: Agent, session: MekoSession | None, summary: str) -> None:
        if session is None:
            return
        try:
            conversation_id = await self.conversation(drill, agent, session)

            def extract(payload: dict):
                message_id = as_id(payload.get("message_id"), "message ID")
                return {"conversation_id": conversation_id, "message_id": message_id}, [
                    Evidence(id=message_id, kind="message")
                ]

            await self.tool(drill, agent, session, "conversation_add_message", extract,
                            agent_id=f"relay-{agent}", conversation_id=conversation_id,
                            input="Evaluate the synthetic RELAY fixture release handoff.", output=summary,
                            seed=uuid5(NAMESPACE_URL, f"{drill.id}/{agent}/{summary}").hex)
        except MekoError:
            # The failed capture is already a decision. Local audit evidence is still available.
            pass

    def prior_learning(self, drill: Drill) -> Learning | None:
        return self.get(drill.parent_id).learning if drill.parent_id and drill.mode == "fixture" else None

    async def resume(self, drill_id: str) -> Drill:
        async with self.mutations:
            drill = self.get(drill_id)
            if drill.stage == "done":
                raise DrillError("This drill has no unfinished checks.")
            drill.status, drill.issue = "running", None
            self.record(drill, drill.stage, "resume_checkpoint", "started",
                        f"Resuming at the recorded {drill.stage} stage.")
            await self.advance(drill, self.prior_learning(drill))
            return drill

    async def review(self, drill_id: str, request: ReviewRequest) -> Drill:
        async with self.mutations:
            drill = self.get(drill_id)
            learning = drill.learning
            if learning is None or learning.status != "pending_review":
                raise DrillError("There is no learning awaiting review.")
            if request.decision == "approve" and not request.approve_sharing:
                raise DrillError("Confirm sharing the exact proposed correction before approving.", 422)
            learning.status = "approved" if request.decision == "approve" else "rejected"
            learning.reviewer, learning.reviewed_at, learning.approval_id = request.reviewer, now(), new_id()
            self.record(drill, "learning", "human_review", learning.status,
                        "A human reviewed the exact correction.", approval_id=learning.approval_id,
                        result={"reviewer": request.reviewer, "proposal": learning.text,
                                "sharing_approved": request.decision == "approve"})
            if learning.status == "approved":
                await self.publish(drill, learning)
            return drill

    async def retry_publication(self, drill_id: str) -> Drill:
        async with self.mutations:
            drill = self.get(drill_id)
            learning = drill.learning
            if learning is None or learning.status not in ("approved", "private_saved"):
                raise DrillError("No safely retryable publication. An unconfirmed write requires datapack review.")
            await self.publish(drill, learning)
            return drill

    async def publish(self, drill: Drill, learning: Learning) -> None:
        history = self.store.decisions(drill.id)
        human = next((event for event in history if event.action == "human_review"
                      and event.approval_id == learning.approval_id), None)
        validation = next((event for event in history if event.action == "validate_correction"
                           and event.outcome == "passed"), None)
        observed_approval = bool(human and human.outcome == "approved" and human.result.get("sharing_approved")
                                 and human.result.get("proposal") == learning.text)
        validated = drill.reasoning == "deterministic" or bool(validation and learning.validated_action
                         and learning.validated_action in validation.result.get("execution", {}).get("actions_applied", []))
        snapshot, proposal = attested_decision(
            drill, "Authorize sharing only the reviewed correction.", "learning-publication", "publish-correction",
            [("human_approved_exact_text", observed_approval, "a human explicitly approved this exact correction"),
             ("correction_validated", validated, "the correction has the required validation for its reasoning mode")], [],
        )
        authorization = self.audit.adjudicate(snapshot, proposal, "learning", "agent")
        self.record(drill, "learning", "authorize_publication", authorization.audit.verdict,
                    authorization.audit.justification, approval_id=learning.approval_id,
                    related_decision_ids=[event.id for event in (human, validation) if event],
                    accountability=authorization)
        if authorization.audit.verdict != "approved":
            learning.publication_issue = authorization.audit.justification
            self.store.save(drill)
            return
        if drill.mode == "fixture":
            learning.status, learning.private_memory_id = "shared", f"fixture-learning-{drill.id}"
            self.record(drill, "learning", "publish_fixture_learning", "shared",
                        "The approved correction is available to a fresh session in this fixture campaign.",
                        approval_id=learning.approval_id,
                        evidence=[Evidence(id=learning.private_memory_id, kind="collective_memory")])
            return
        try:
            self.ensure_datapack(drill)
            async with self.meko.connect() as session:
                await self.publish_to_meko(drill, learning, session)
        except MekoError as error:
            learning.publication_issue = str(error)
            self.record(drill, "learning", "publication_interrupted", "unavailable", str(error),
                        approval_id=learning.approval_id, result={"publication_stage": learning.status})

    async def publish_to_meko(self, drill: Drill, learning: Learning, session: MekoSession) -> None:
        conversation_id = await self.conversation(drill, "learning", session)
        actor = {"agent_id": "relay-learning", "conversation_id": conversation_id}
        learning.publication_issue = None
        if learning.status == "approved":
            learning.status = "saving_private"
            self.record(drill, "learning", "begin_private_write", "started",
                        "Saving the approved correction as a private Meko memory.",
                        approval_id=learning.approval_id)

            def saved(payload: dict):
                matches = rows(payload, "results")
                if len(matches) != 1:
                    raise MekoError("Meko did not confirm a single private memory.")
                memory_id = as_id(matches[0].get("id"), "memory ID")
                learning.status, learning.private_memory_id = "private_saved", memory_id
                return {"memory_id": memory_id}, [Evidence(id=memory_id, kind="private_memory", memory_id=memory_id)]

            await self.tool(drill, "learning", session, "memory_add", saved, text=learning.text, **actor)
        memory_id = learning.private_memory_id
        assert memory_id is not None

        def verified(payload: dict):
            if as_id(payload.get("id"), "private memory ID") != memory_id:
                raise MekoError("Meko returned a different private memory ID.")
            return {"memory_id": memory_id}, [Evidence(id=memory_id, kind="private_memory", memory_id=memory_id)]

        await self.tool(drill, "learning", session, "memory_get_by_id", verified, memory_id=memory_id, **actor)
        learning.status = "promoting"
        self.record(drill, "learning", "begin_promotion", "started",
                    "The reviewer authorized moving this memory into the datapack's shared knowledge.",
                    approval_id=learning.approval_id, result={"memory_id": memory_id})

        def promoted(payload: dict):
            inserted, updated = payload.get("inserted_ids"), payload.get("updated_ids")
            if not isinstance(inserted, list) or not isinstance(updated, list) or memory_id not in inserted + updated:
                raise MekoError("Meko did not confirm promotion of the selected memory.")
            learning.status = "shared"
            return {"memory_id": memory_id, "shared": True}, [
                Evidence(id=memory_id, kind="collective_memory", memory_id=memory_id)
            ]

        await self.tool(drill, "learning", session, "memory_promote", promoted, memory_ids=[memory_id], **actor)

    async def retest(self, drill_id: str) -> Drill:
        async with self.mutations:
            parent = self.get(drill_id)
            if parent.learning is None or parent.learning.status != "shared" or not parent.learning.private_memory_id:
                raise DrillError("A retest requires a confirmed shared correction.")
            drill = Drill(parent_id=parent.id, campaign_id=parent.campaign_id, mode=parent.mode,
                          scenario=parent.scenario, source_document_id=parent.source_document_id,
                          reasoning=parent.reasoning, source_document_ids=parent.source_document_ids,
                          llm_provider=parent.llm_provider, llm_model=parent.llm_model,
                          datapack_id=parent.datapack_id, expected_memory_id=parent.learning.private_memory_id,
                          expected_action=parent.learning.validated_action)
            self.record(drill, "discovery", "start_fresh_session", "started",
                        "A fresh session will retrieve new context and rerun every release check.",
                        result={"previous_drill_id": parent.id, "mode": drill.mode})
            await self.advance(drill, parent.learning if parent.mode == "fixture" else None)
            return drill

    def report(self, drill_id: str) -> dict:
        drill = self.get(drill_id)
        previous = self.get(drill.parent_id) if drill.parent_id else None
        return {
            "drill_id": drill.id, "workflow_id": drill.workflow_id, "mode": drill.mode,
            "reasoning": drill.reasoning, "llm_provider": drill.llm_provider, "llm_model": drill.llm_model,
            "scenario": drill.scenario, "owner_absent": drill.owner_absent, "status": drill.status,
            "explanation": drill.verdict.reason if drill.verdict else drill.issue,
            "criteria": drill.verdict.criteria if drill.verdict else None,
            "previous": {
                "drill_id": previous.id, "verdict": previous.verdict.model_dump() if previous.verdict else None,
            } if previous else None,
            "learning": drill.learning.model_dump(mode="json") if drill.learning else None,
            "decisions": [decision.model_dump(mode="json") for decision in self.store.decisions(drill.id)],
        }

    async def upload_artifact(self, drill_id: str, kind: Literal["checkpoint", "report"]) -> Evidence:
        async with self.mutations:
            drill = self.get(drill_id)
            if drill.mode != "meko" or drill.execution is None:
                raise DrillError("Meko artifacts require a live drill with an execution checkpoint.")
            content = self.report(drill_id) if kind == "report" else {
                "drill_id": drill.id, "stage": drill.stage, "execution": drill.execution.model_dump(),
                "verdict": drill.verdict.model_dump() if drill.verdict else None,
            }
            if kind == "report":
                # The datapack copy excludes local review details and prior artifact upload events.
                content.pop("learning")
                content["decisions"] = [
                    event for event in content["decisions"]
                    if event["action"] not in ("artifact_put", "propose_correction", "human_review")
                ]
            content_bytes = json.dumps(content, sort_keys=True).encode()
            content_base64 = base64.b64encode(content_bytes).decode()
            artifacts = []
            try:
                self.ensure_datapack(drill)
                async with self.meko.connect() as session:
                    conversation_id = await self.conversation(drill, "audit", session)

                    def extract(payload: dict):
                        digest = as_id(payload.get("content_hash"), "artifact content hash")
                        if digest != sha256(content_bytes).hexdigest():
                            raise MekoError("Meko returned a content hash different from the submitted artifact.")
                        artifact = Evidence(id=digest, kind="artifact")
                        artifacts.append(artifact)
                        return {"artifact_kind": kind, "content_hash": digest}, [artifact]

                    await self.tool(drill, "audit", session, "artifact_put", extract, agent_id="relay-audit",
                                    filename=f"relay-{drill.id}-{kind}.json", content_type="application/json",
                                    content_base64=content_base64, conversation_id=conversation_id)
            except MekoError as error:
                raise DrillError(str(error), 503) from None
            return artifacts[0]
