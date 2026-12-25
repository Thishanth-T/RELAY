"""Offline contract and policy tests with explicitly scripted model responses."""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import relay.drills
from relay.api import create_app
from relay.config import Settings
from relay.llm import GeminiProvider, LLMError, ModelResult
from relay.reasoning import PlanDecision
from relay.store import Store

MODEL = "gemini-3.1-flash-lite"
TOKEN = "fixture-key-not-usable-at-google"


def settings():
    return Settings(_env_file=None, llm_provider="gemini", llm_model=MODEL, llm_api_key=TOKEN)


def plan(decision, action="none", source="fixture-procedure-1", quote=None):
    return {"decision": decision, "action": action, "reason": "Test model decision.",
            "citations": [{"evidence_id": source, "quote": quote}] if quote else []}


def learn(action, check):
    return {"decision": "propose", "action": action, "failed_check": check,
            "reason": "A test proposal targeting the observed failure."}


class ScriptedProvider:
    name = "gemini"
    model = MODEL

    def __init__(self, *outputs):
        self.outputs = iter(outputs)
        self.calls = []

    async def decide(self, system, data, schema):
        self.calls.append((system, data, schema.__name__))
        output = next(self.outputs)
        if isinstance(output, LLMError):
            raise output
        if callable(output):
            output = output(data)
        return ModelResult(schema.model_validate(output), {"test_double": True, "total_tokens": 23,
                                                           "latency_ms": 0.2, "http_status": 200})


def fixture_client(monkeypatch, tmp_path, provider):
    monkeypatch.setattr(relay.drills, "provider_for", lambda _: provider)
    return TestClient(create_app(settings(), Store(sqlite_path=tmp_path / "reasoning.sqlite3")), base_url="http://localhost")


def test_gemini_http_contract_and_response_validation():
    def respond(request):
        assert request.headers["x-goog-api-key"] == TOKEN
        assert TOKEN not in str(request.url)
        assert request.url.host == "generativelanguage.googleapis.com"
        if request.method == "GET":
            return httpx.Response(200, json={"name": "models/" + MODEL, "supportedGenerationMethods": ["generateContent"]})
        data = json.loads(request.content)
        assert TOKEN not in request.content.decode()
        schema = data["generationConfig"]["responseJsonSchema"]
        assert schema["additionalProperties"] is False
        assert "none" in schema["properties"]["action"]["enum"]
        assert schema["properties"]["citations"]["items"]["properties"]["quote"]["type"] == "string"
        assert "tools" not in data
        output = plan("block")
        if "invalid" in str(data["contents"]):
            output["shell"] = "run an arbitrary command"
        return httpx.Response(200, json={
            "modelVersion": MODEL, "responseId": "test-response", "usageMetadata": {"promptTokenCount": 20, "totalTokenCount": 30},
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(output)}]}}],
        })

    async def verify():
        provider = GeminiProvider(settings(), httpx.MockTransport(respond))
        assert (await provider.probe())["status"] == "available"
        result = await provider.decide("system", {"input": TOKEN}, PlanDecision)
        assert result.output.decision == "block"
        assert result.metadata["total_tokens"] == 30
        assert result.metadata["provider_response_id"] == "test-response"
        with pytest.raises(LLMError) as rejected:
            await provider.decide("system", {"input": "invalid"}, PlanDecision)
        assert rejected.value.metadata["total_tokens"] == 30
        assert "arbitrary command" not in str(rejected.value)

    asyncio.run(verify())


@pytest.mark.parametrize(("scenario", "quote", "check", "action"), [
    ("missing-profile", "verify the service and database health endpoints", "backend", "load-profile-west"),
    ("missing-console", "verify the current backend and database release records", "frontend", "restore-console-release"),
])
def test_adaptive_proposal_requires_scratch_audit_and_reviewer(monkeypatch, tmp_path, scenario, quote, check, action):
    def use_shared(data):
        memory = next(source for source in data["sources"] if source["kind"] == "collective_memory")
        return plan("prepare", action, memory["id"], memory["text"].split(". ", 1)[-1])

    model = ScriptedProvider(plan("probe", quote=quote), plan("probe", quote=quote), learn(action, check), use_shared, use_shared)
    with fixture_client(monkeypatch, tmp_path, model) as client:
        initial = client.post("/api/drills", json={"reasoning": "model", "scenario": scenario}).json()
        assert initial["status"] == "blocked" and initial["verdict"]["criteria"][check] is False
        assert initial["learning"]["status"] == "pending_review"
        assert initial["execution"]["actions_applied"] == []
        path = f"/api/drills/{initial['id']}"
        assert client.post(path + "/retest").status_code == 409
        assert client.post(path + "/review", json={"reviewer": "Test operator", "decision": "approve"}).status_code == 422
        assert client.get(path + "/audit-replay").json()["matches_recorded_verdict"]
        records = client.get(path + "/decisions").json()
        assert {event["agent"] for event in records if event["action"] == "model_decision"} == {"discovery", "execution", "learning"}
        assert all(event["token_usage"] == 23 for event in records if event["action"] == "model_decision")
        assert next(event for event in records if event["action"] == "validate_correction")["outcome"] == "passed"
        approved = client.post(path + "/review", json={"reviewer": "Test operator", "decision": "approve", "approve_sharing": True})
        assert approved.json()["learning"]["status"] == "shared"
        retest = client.post(path + "/retest").json()
        assert retest["reasoning"] == "model" and retest["status"] == "passed"
        assert retest["execution"]["actions_applied"] == [action]
        assert len(model.calls) == 5


@pytest.mark.parametrize(("scenario", "proposal"), [
    ("negative-control", plan("prepare", "prepare-db-v2", quote="The west office kitchen is closed after five.")),
    ("conflicting", plan("block")),
    ("stale", plan("block")),
    ("complete", plan("prepare", "prepare-db-v2", quote="This citation was never retrieved.")),
    ("missing-profile", plan("prepare", "prepare-db-v2", quote="The stable handoff targets the west cell.")),
])
def test_controls_do_not_execute_or_self_approve(monkeypatch, tmp_path, scenario, proposal):
    model = ScriptedProvider(proposal)
    with fixture_client(monkeypatch, tmp_path, model) as client:
        run = client.post("/api/drills", json={"reasoning": "model", "scenario": scenario}).json()
        assert run["status"] == "blocked"
        assert run["execution"]["observations"] == []
        assert run["execution"]["actions_applied"] == []
        assert run["learning"] is None


def test_invalid_correction_cannot_change_blocked_verdict(monkeypatch, tmp_path):
    probe = plan("probe", quote="verify the service and database health endpoints")
    model = ScriptedProvider(probe, probe, learn("load-profile-east", "backend"))
    with fixture_client(monkeypatch, tmp_path, model) as client:
        run = client.post("/api/drills", json={"reasoning": "model", "scenario": "missing-profile"}).json()
        assert run["status"] == "blocked" and run["learning"] is None
        history = client.get(f"/api/drills/{run['id']}/decisions").json()
        scratch = next(event for event in history if event["action"] == "validate_correction")
        assert scratch["result"]["execution"]["actions_applied"] == ["load-profile-east"]
        assert scratch["outcome"] == "blocked"


def test_independent_models_must_agree_before_an_action_runs(monkeypatch, tmp_path):
    quote = "Initialize the v2 release_state schema and seed the active release"
    model = ScriptedProvider(plan("prepare", "prepare-db-v2", quote=quote), plan("probe", quote=quote))
    with fixture_client(monkeypatch, tmp_path, model) as client:
        run = client.post("/api/drills", json={"reasoning": "model", "scenario": "complete"}).json()
        assert run["status"] == "blocked"
        assert run["execution"]["actions_applied"] == []
        assert run["execution"]["observations"] == []
        assert "did not agree" in run["verdict"]["reason"]


def test_auditor_rejects_agreed_obsolete_model_action(monkeypatch, tmp_path):
    quote = "Initialize the legacy_release table and then check health."
    obsolete = plan("prepare", "prepare-db-v1", quote=quote)
    model = ScriptedProvider(obsolete, obsolete)
    with fixture_client(monkeypatch, tmp_path, model) as client:
        run = client.post("/api/drills", json={"reasoning": "model", "scenario": "stale"}).json()
        events = client.get(f"/api/drills/{run['id']}/decisions").json()
        gate = next(event for event in events if event["action"] == "select_approved_actions")
        assert [event["result"]["action"] for event in events if event["action"] == "model_decision"] == [
            "prepare-db-v1", "prepare-db-v1",
        ]
        assert gate["accountability"]["audit"]["verdict"] == "rejected"
        assert run["status"] == "blocked" and run["execution"]["actions_applied"] == []


def test_provider_failure_resumes_learning_without_rechecking_baseline(monkeypatch, tmp_path):
    probe = plan("probe", quote="verify the service and database health endpoints")
    model = ScriptedProvider(probe, probe, LLMError("Test provider unavailable."), learn("load-profile-west", "backend"))
    with fixture_client(monkeypatch, tmp_path, model) as client:
        run = client.post("/api/drills", json={"reasoning": "model", "scenario": "missing-profile"}).json()
        assert run["reasoning"] == "model" and run["status"] == "interrupted" and run["stage"] == "learning"
        assert run["verdict"]["outcome"] == "blocked"
        resumed = client.post(f"/api/drills/{run['id']}/resume").json()
        assert resumed["execution_decision_id"] == run["execution_decision_id"]
        assert resumed["audit_decision_id"] == run["audit_decision_id"]
        assert resumed["learning"]["status"] == "pending_review"


def test_no_silent_fallback_when_model_settings_are_incomplete(tmp_path):
    missing = Settings(_env_file=None, llm_provider="", llm_model="", llm_api_key="")
    with TestClient(create_app(missing, Store(sqlite_path=tmp_path / "offline.sqlite3")), base_url="http://localhost") as client:
        assert client.get("/api/settings/llm").json()["status"] == "unconfigured"
        assert client.post("/api/drills", json={"reasoning": "model"}).status_code == 503
        assert client.get("/api/drills").json() == []
