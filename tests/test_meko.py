import base64
import json
from hashlib import sha256
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

import relay.meko
import relay.drills
from relay.api import create_app
from relay.config import MEKO_CLOUD_URL, Settings
from relay.llm import ModelResult
from relay.meko import REQUIRED_TOOLS
from relay.reasoning import LearningDecision
from relay.store import Store

TOOL_ARGUMENTS = {
    "datapack_describe": ["conversation_id", "include_status"],
    "conversation_create": ["agent_id", "session_id", "title"],
    "conversation_add_message": ["agent_id", "conversation_id", "input", "output", "seed"],
    "knowledgebase_search": ["agent_id", "conversation_id", "query", "limit"],
    "memory_add": ["agent_id", "conversation_id", "text"],
    "memory_get_by_id": ["agent_id", "conversation_id", "memory_id"],
    "memory_promote": ["agent_id", "conversation_id", "memory_ids"],
    "artifact_put": ["agent_id", "conversation_id", "content_base64", "filename", "content_type"],
}
KEY = "mko_tkn_test_only"


class ContractServer:
    """Mock the published Meko surface at the HTTP boundary of the real MCP SDK."""

    def __init__(self):
        self.calls = []
        self.private = None
        self.shared = None
        self.return_learning = True
        self.fail_promotion = False
        self.fail_transport = False
        self.fixture_text = "# RELAY FIXTURE RUNBOOK V1"

    def respond(self, request):
        assert str(request.url) == MEKO_CLOUD_URL
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        assert request.headers["User-Agent"].startswith("RELAY/")
        if self.fail_transport:
            return httpx.Response(401, text=f"Sensitive provider error including {KEY}")
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        match message["method"]:
            case "initialize":
                result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}},
                          "serverInfo": {"name": "test-contract", "version": "1"}}
            case "tools/list":
                result = {"tools": [
                    {"name": name, "inputSchema": {
                        "type": "object", "additionalProperties": False, "required": ["datapack_id"],
                        "properties": dict.fromkeys(["datapack_id", *arguments], {}),
                    }}
                    for name, arguments in TOOL_ARGUMENTS.items()
                ]}
            case "tools/call":
                name, arguments = message["params"]["name"], message["params"]["arguments"]
                assert arguments["datapack_id"] == "test-pack"
                self.calls.append((name, arguments))
                payload = self.call(name, arguments)
                result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
            case _:
                raise AssertionError(message["method"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    def call(self, name, arguments):
        match name:
            case "datapack_describe":
                if arguments.get("conversation_id") != "relay-fixture-setup-v1":
                    return {"error": "conversation_id_required", "detail": "Pass the stored chat ID."}
                return {"datapack_id": "test-pack"}
            case "conversation_create":
                return {"id": arguments["session_id"]}
            case "conversation_add_message":
                return {"message_id": arguments["seed"], "status": "accepted"}
            case "knowledgebase_search":
                hits = [
                    {"id": "chunk-base", "document_id": "doc-fixture", "chunk_text": self.fixture_text},
                    {"id": "chunk-other", "document_id": "doc-external", "chunk_text": "# RELAY FIXTURE RUNBOOK V1"},
                ]
                if self.shared and self.return_learning:
                    hits.append({"id": "chunk-learned", "document_id": "learning-conversation",
                                 "chunk_text": self.shared, "metadata_filters": {"source": "memory", "memory_id": "memory-1"}})
                return {"results": hits}
            case "memory_add":
                self.private = arguments["text"]
                return {"results": [{"id": "memory-1", "memory": self.private}]}
            case "memory_get_by_id":
                assert self.private
                return {"id": "memory-1"}
            case "memory_promote":
                if self.fail_promotion:
                    return {"error": "unconfirmed"}
                assert arguments["memory_ids"] == ["memory-1"]
                self.shared, self.private = self.private, None
                return {"inserted_ids": ["memory-1"], "updated_ids": [], "not_found_ids": []}
            case "artifact_put":
                content = base64.b64decode(arguments["content_base64"], validate=True)
                return {"content_hash": sha256(content).hexdigest()}
            case _:
                raise AssertionError(name)


def create_live_test(monkeypatch, tmp_path, **settings_override):
    server = ContractServer()
    http = SimpleNamespace(AsyncClient=lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(server.respond), **kwargs,
    ), Timeout=httpx.Timeout, HTTPError=httpx.HTTPError)
    monkeypatch.setattr(relay.meko, "httpx", http)
    settings = Settings(_env_file=None, meko_mcp_url=MEKO_CLOUD_URL, meko_datapack_id="test-pack", meko_api_key=KEY,
                        **settings_override)
    app = create_app(settings, Store(sqlite_path=tmp_path / "drills.sqlite3"))
    return TestClient(app, base_url="http://localhost"), server


def test_live_contract_and_fresh_session_retrieval(monkeypatch, tmp_path):
    client, server = create_live_test(monkeypatch, tmp_path)
    with client:
        probe = client.get("/api/settings/meko").json()
        assert probe["status"] == "connected"
        assert probe["conversation_id"] == "relay-fixture-setup-v1"
        assert REQUIRED_TOOLS <= set(probe["tools"])
        candidates = client.post("/api/meko/runbook-candidates").json()
        assert "doc-fixture" in candidates["document_ids"]
        original = client.post("/api/drills", json={"mode": "meko", "source_document_id": "doc-fixture"}).json()
        path = f"/api/drills/{original['id']}"
        assert original["verdict"]["code"] == "missing_prerequisite"
        assert {item["document_id"] for item in original["discovery"]["evidence"]} == {"doc-fixture"}
        assert all(not method.startswith("memory_") for method, _ in server.calls)
        assert client.post(path + "/review", json={
            "reviewer": "Reviewer", "decision": "approve", "approve_sharing": True,
        }).json()["learning"]["status"] == "shared"
        assert server.private is None
        assert server.shared is not None
        checked = client.post(path + "/retest").json()
        assert checked["status"] == "passed"
        assert len(checked["conversations"]) == 3
        assert set(checked["conversations"].values()).isdisjoint(original["conversations"].values())
        assert any(evidence["memory_id"] == "memory-1" for evidence in checked["discovery"]["evidence"])
        for kind in ("checkpoint", "report"):
            response = client.post(f"/api/drills/{checked['id']}/artifacts/{kind}")
            assert response.status_code == 200
            assert response.json()["kind"] == "artifact"
        server.return_learning = False
        assert client.post(path + "/retest").json()["status"] == "blocked"


def test_unconfirmed_promotion_is_not_replayed(monkeypatch, tmp_path):
    client, server = create_live_test(monkeypatch, tmp_path)
    server.fail_promotion = True
    with client:
        original = client.post("/api/drills", json={"mode": "meko", "source_document_id": "doc-fixture"}).json()
        path = f"/api/drills/{original['id']}"
        learning = client.post(path + "/review", json={
            "reviewer": "Reviewer", "decision": "approve", "approve_sharing": True,
        }).json()["learning"]
        assert learning["status"] == "promoting"
        assert learning["publication_issue"]
        assert client.post(path + "/publication").status_code == 409
        assert client.post(path + "/retest").status_code == 409
        assert sum(name == "memory_promote" for name, _ in server.calls) == 1


def test_unavailable_meko_is_redacted(monkeypatch, tmp_path):
    client, server = create_live_test(monkeypatch, tmp_path)
    server.fail_transport = True
    with client:
        status = client.get("/api/settings/meko")
        assert status.json()["status"] == "unavailable"
        assert KEY not in status.text
        attempt = client.post("/api/drills", json={"mode": "meko", "source_document_id": "doc-fixture"})
        assert attempt.json()["status"] == "interrupted"
        assert KEY not in attempt.text


def test_compare_updated_meko_knowledge_preserves_audit(monkeypatch, tmp_path):
    client, server = create_live_test(monkeypatch, tmp_path)
    with client:
        original = client.post("/api/drills", json={"mode": "meko", "source_document_id": "doc-fixture"}).json()
        assert original["status"] == "blocked"
        path = f"/api/drills/{original['id']}"
        prior_history = client.get(path + "/decisions").json()
        server.fixture_text += "\nThe documented release window has changed."
        response = client.post(path + "/compare-knowledge", json={"source_document_ids": ["doc-fixture"]})
        assert response.status_code == 200
        result = response.json()
        assert result["changes_readiness_verdict"] is False
        assert result["changes"][0]["status"] == "content_changed"
        assert result["changes"][0]["before"]["content_version"] != result["changes"][0]["after"]["content_version"]
        assert client.get(path + "/decisions").json()[:-1] == prior_history
        assert client.get(path + "/audit-replay").json()["frozen_policy_replay"]["matches"]


def test_scoped_meko_passages_reach_model_and_fresh_retest_requires_memory(monkeypatch, tmp_path):
    """The HTTP Meko and model providers in this test are both explicit test doubles."""
    client, server = create_live_test(monkeypatch, tmp_path, llm_provider="gemini",
                                      llm_model="gemini-3.1-flash-lite", llm_api_key="fixture-key")
    server.fixture_text = "Run the release health checks for the current production candidate."
    model_inputs = []

    class ScriptedModel:
        name = "gemini"
        model = "gemini-3.1-flash-lite"

        async def decide(self, system, data, schema):
            model_inputs.append(data)
            sources = {item["id"]: item["text"] for item in data["sources"]}
            assert sources["chunk-base"] == server.fixture_text
            assert "chunk-other" not in sources
            if schema is LearningDecision:
                output = {"decision": "propose", "action": "prepare-db-v2", "failed_check": "database",
                          "reason": "The database observation reported schema_missing."}
            else:
                wants_correction = data["has_approved_prior_correction"]
                chosen = "chunk-learned" if "chunk-learned" in sources else "chunk-base"
                output = {"decision": "prepare" if wants_correction else "probe",
                          "action": "prepare-db-v2" if wants_correction else "none",
                          "citations": [{"evidence_id": chosen, "quote": sources[chosen]}],
                          "reason": "Consider the currently retrieved release procedure."}
            return ModelResult(schema.model_validate(output), {"test_double": True})

    monkeypatch.setattr(relay.drills, "provider_for", lambda _: ScriptedModel())
    with client:
        run = client.post("/api/drills", json={"mode": "meko", "reasoning": "model",
                                               "source_document_ids": ["doc-fixture"]}).json()
        assert run["status"] == "blocked" and run["learning"]["status"] == "pending_review"
        path = f"/api/drills/{run['id']}"
        assert client.post(path + "/review", json={"reviewer": "Fixture reviewer", "decision": "approve",
                                                  "approve_sharing": True}).json()["learning"]["status"] == "shared"
        retest = client.post(path + "/retest").json()
        assert retest["status"] == "passed" and retest["expected_memory_id"] == "memory-1"
        assert all(any(source["id"] == "chunk-learned" for source in data["sources"]) for data in model_inputs[-2:])
        server.return_learning = False
        blocked = client.post(path + "/retest").json()
        assert blocked["status"] == "blocked" and blocked["execution"]["observations"] == []
