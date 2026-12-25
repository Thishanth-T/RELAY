"""Opt-in Cloud checks. These tests reuse the setup conversation and never promote memory."""

import asyncio
import base64
import os
from hashlib import sha256

import pytest

from relay.agents import RUNBOOK_MARKER
from relay.config import Settings
from relay.meko import REQUIRED_TOOLS, MekoClient, as_id, rows
from relay.store import Store


@pytest.fixture(scope="module")
def live_evidence():
    if os.getenv("RELAY_LIVE_TESTS") != "1":
        pytest.skip("Set RELAY_LIVE_TESTS=1 to run against Meko Cloud.")
    settings = Settings()
    if settings.missing_meko_settings:
        pytest.skip("Meko Cloud credentials or datapack settings are unavailable.")

    async def collect():
        evidence = {}
        async with MekoClient(settings).connect() as session:
            setup_id = await session.setup_conversation()
            evidence["datapack_id"] = await session.verify_datapack(setup_id)
            evidence["tools"] = set(session.tools)
            if document_id := os.getenv("RELAY_LIVE_DOCUMENT_ID"):
                document_id = as_id(document_id, "fixture document ID")
                result = await session.call("knowledgebase_search", conversation_id=setup_id, agent_id="relay-setup",
                                            query=RUNBOOK_MARKER, limit=10)
                evidence["runbook_chunks"] = [
                    as_id(hit.get("id"), "fixture chunk ID")
                    for hit in rows(result, "results")
                    if hit.get("document_id") == document_id
                    and isinstance(hit.get("chunk_text"), str) and RUNBOOK_MARKER in hit["chunk_text"]
                ]
            if drill_id := os.getenv("RELAY_LIVE_DRILL_ID"):
                store = Store(settings.database_url.get_secret_value())
                drill = store.get(drill_id)
                assert drill and drill.mode == "meko" and drill.datapack_id == evidence["datapack_id"]
                decisions = store.decisions(drill_id)
                if drill.parent_id:
                    evidence["retest"] = (drill, store.get(drill.parent_id), decisions)
                audit_id = drill.conversations["audit"]
                conversation = await session.call("conversation_get", conversation_id=audit_id,
                                                  agent_id="relay-audit", include_messages=True, limit=5)
                evidence["audit_conversation"] = (audit_id, conversation)
                hashes = {
                    item.id for decision in decisions if decision.action == "artifact_put"
                    for item in decision.evidence
                }
                evidence["artifacts"] = []
                for expected in sorted(hashes):
                    artifact = await session.call("artifact_get", conversation_id=audit_id, agent_id="relay-audit",
                                                  content_hash=expected)
                    content = base64.b64decode(artifact["content_base64"], validate=True)
                    evidence["artifacts"].append((expected, sha256(content).hexdigest()))
        return evidence

    return asyncio.run(collect())


def test_live_datapack_identity_and_required_tools(live_evidence):
    assert live_evidence["datapack_id"] == Settings().meko_datapack_id
    assert REQUIRED_TOOLS <= live_evidence["tools"]


def test_live_fixture_runbook_is_searchable(live_evidence):
    if "runbook_chunks" not in live_evidence:
        pytest.skip("Set RELAY_LIVE_DOCUMENT_ID to the indexed fixture document.")
    assert live_evidence["runbook_chunks"], "Meko did not return the indexed RELAY runbook."


def test_live_saved_conversation_and_artifact_readback(live_evidence):
    if "audit_conversation" not in live_evidence:
        pytest.skip("Set RELAY_LIVE_DRILL_ID to a live drill with a stored artifact.")
    conversation_id, conversation = live_evidence["audit_conversation"]
    assert conversation.get("id") == conversation_id
    assert conversation.get("messages"), "Meko did not return the saved audit turn."
    assert live_evidence["artifacts"], "The live drill has no archived artifacts."
    assert all(expected == actual for expected, actual in live_evidence["artifacts"])


def test_live_retest_used_promoted_memory_and_reran_fixture(live_evidence):
    if "retest" not in live_evidence:
        pytest.skip("Set RELAY_LIVE_DRILL_ID to a completed live retest.")
    retest, baseline, decisions = live_evidence["retest"]
    assert baseline and baseline.status == "blocked" and baseline.mode == "meko"
    assert baseline.verdict and baseline.verdict.code == "missing_prerequisite"
    assert baseline.learning and baseline.learning.status == "shared"
    assert baseline.learning.approval_id and baseline.learning.private_memory_id == retest.expected_memory_id
    assert set(retest.conversations.values()).isdisjoint(baseline.conversations.values())
    retrieved_by = {
        event.agent for event in decisions if event.action == "knowledgebase_search" and event.outcome == "observed"
        and any(item.kind == "collective_memory" and item.memory_id == retest.expected_memory_id
                for item in event.evidence)
    }
    assert retrieved_by == {"discovery", "execution"}
    assert retest.status == "passed" and retest.verdict and all(retest.verdict.criteria.values())
    assert retest.execution and retest.execution.actions_applied == ["prepare-db-v2"]
    assert {item.check: item.status_code for item in retest.execution.observations} == {
        "frontend": 200, "backend": 200, "database": 200,
    }
