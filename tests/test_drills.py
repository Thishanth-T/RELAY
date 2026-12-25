from fastapi.testclient import TestClient

from relay.api import create_app
from relay.config import Settings
from relay.store import Store


def app_at(tmp_path):
    return create_app(Settings(_env_file=None, meko_api_key="", meko_datapack_id="", meko_mcp_url=""),
                      Store(sqlite_path=tmp_path / "drills.sqlite3"))


def test_failed_check_requires_review_then_fresh_verification(tmp_path):
    with TestClient(app_at(tmp_path), base_url="http://localhost") as client:
        assert client.get("/api/workflow").json()["owner"] == "Fixture release owner"
        assert client.get("/api/settings").json()["meko"] == "unconfigured"
        assert client.get("/api/settings/meko").json()["status"] == "unconfigured"
        assert client.get("/api/drills").json() == []
        assert client.get("/api/drills/missing").status_code == 404
        assert client.post("/api/meko/runbook-candidates").status_code == 503
        assert client.post("/api/drills", json={"mode": "meko", "source_document_id": "example"}).status_code == 503
        assert client.post("/api/drills", json={"command": "ignored"}).status_code == 422
        assert client.post("/api/drills", json={}, headers={"Origin": "https://example.com"}).status_code == 403

        created = client.post("/api/drills", json={})
        assert created.status_code == 201
        run = created.json()
        path = f"/api/drills/{run['id']}"
        assert run["status"] == "blocked"
        assert run["verdict"]["code"] == "missing_prerequisite"
        assert run["verdict"]["criteria"] == {"frontend": True, "backend": True, "database": False}
        observed_db = run["execution"]["observations"][-1]
        assert (observed_db["status_code"], observed_db["observed"]) == (503, "schema_missing")
        assert client.post(path + "/retest").status_code == 409
        assert client.post(path + "/review", json={"reviewer": "Demo reviewer", "decision": "approve"}).status_code == 422
        approved = client.post(path + "/review", json={
            "reviewer": "Demo reviewer", "decision": "approve", "approve_sharing": True,
        }).json()
        assert approved["learning"]["status"] == "shared"
        assert client.post(path + "/publication").status_code == 409
        retest = client.post(path + "/retest").json()
        assert retest["id"] != run["id"] and retest["parent_id"] == run["id"]
        assert retest["status"] == "passed"
        assert retest["execution"]["actions_applied"] == ["prepare-db-v2"]
        assert all(item["status_code"] == 200 for item in retest["execution"]["observations"])

        retest_path = f"/api/drills/{retest['id']}"
        report = client.get(retest_path + "/report").json()
        assert report["previous"]["verdict"]["outcome"] == "blocked"
        assert report["explanation"] == retest["verdict"]["reason"]
        assert client.get(path).json()["status"] == "blocked"
        assert client.get("/api/drills?limit=1").json()[0]["id"] == retest["id"]
        history = client.get(path + "/decisions").json() + client.get(retest_path + "/decisions").json()
        assert len({event["id"] for event in history}) >= 10
        assert {event["agent"] for event in history} == {"discovery", "execution", "audit", "learning"}
        assert all(event["token_usage"] is None for event in history)
        verdict = next(event for event in history if event["id"] == run["audit_decision_id"])
        assert verdict["related_decision_ids"] == [run["execution_decision_id"]]
        assert client.post(path + "/artifacts/report").status_code == 409


def test_conflicting_stale_and_unauthorized_context(tmp_path):
    with TestClient(app_at(tmp_path), base_url="http://localhost") as client:
        for scenario, code, checks_ran in [
            ("conflicting", "checks_not_run", False),
            ("unauthorized", "checks_not_run", False),
            ("stale", "stale_procedure", True),
        ]:
            run = client.post("/api/drills", json={"scenario": scenario}).json()
            assert run["status"] == "blocked"
            assert run["verdict"]["code"] == code
            assert bool(run["execution"]["observations"]) == checks_ran
            assert run["learning"] is None
        rejected = client.post("/api/drills", json={}).json()
        path = f"/api/drills/{rejected['id']}"
        assert client.post(path + "/review", json={"reviewer": "Reviewer", "decision": "reject"}).json()["learning"]["status"] == "rejected"
        assert client.post(path + "/retest").status_code == 409


def test_resume_after_restart_uses_saved_observations(tmp_path):
    with TestClient(app_at(tmp_path), base_url="http://localhost") as client:
        interrupted = client.post("/api/drills", json={"scenario": "interrupted"}).json()
    assert interrupted["status"] == "interrupted"
    assert interrupted["stage"] == "audit"
    path = f"/api/drills/{interrupted['id']}"
    with TestClient(app_at(tmp_path), base_url="http://localhost") as client:
        resumed = client.post(path + "/resume").json()
        assert resumed["status"] == "passed"
        assert resumed["execution"] == interrupted["execution"]
        events = client.get(path + "/decisions").json()
        assert [event["action"] for event in events].count("verify_fixture") == 1
        assert client.post(path + "/resume").status_code == 409
