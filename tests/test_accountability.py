from fastapi.testclient import TestClient

from demo_fixture.audit_cases import CASES
from relay.accountability import Requirement, adjudicate, replay
from relay.api import create_app
from relay.audit_demo import run_demo, summarize
from relay.config import Settings
from relay.store import Store


def test_demo_persists_twelve_cases_and_linked_counterfactuals(tmp_path):
    store = Store(sqlite_path=tmp_path / "accountability.sqlite3")
    store.initialize()
    result = run_demo(store)
    assert result["audited_decisions"] == result["expectations_matched"] == result["frozen_replays_matched"] == 12
    assert len(store.list_audits(30)) == 14

    decisions = result["decisions"]
    incorrect = decisions["release-persuasive-error"]
    assert incorrect.proposal.option == "release"
    assert incorrect.audit.verdict == "rejected"
    assert {item.code for item in incorrect.audit.findings} >= {"unsupported_claim", "policy_violation"}
    assert {"option": "investigate", "status": "eligible",
            "reasons": ["Policy conditions were met. The submitted proposal selected a different option."]} in [
        item.model_dump() for item in incorrect.audit.alternatives
    ]
    assert any(item.code == "obsolete_source" for item in decisions["release-obsolete"].audit.findings)
    assert any(item.code == "conflicting_evidence" for item in decisions["release-conflicting"].audit.findings)
    assert decisions["incident-missing-impact"].audit.verdict == "withheld"
    assert all(item["decision_changed"] for item in result["counterfactuals"])
    original = decisions["release-policy-before"]
    amended = result["counterfactuals"][0]["counterfactual"]
    assert amended.snapshot.policy.revision_approval
    assert amended.replay_of == original.id
    assert store.get_audit(original.id) == original
    assert replay(store.get_audit(amended.id)) == amended.audit


def test_api_replays_frozen_decision_and_records_policy_only_change(tmp_path):
    settings = Settings(_env_file=None)
    store = Store(sqlite_path=tmp_path / "audit-api.sqlite3")
    with TestClient(create_app(settings, store), base_url="http://localhost") as client:
        case = CASES["release-policy-before"]
        created = client.post(f"/api/audit/cases/{case.id}/decisions", json=case.scripted.model_dump())
        assert created.status_code == 201
        original = created.json()
        path = f"/api/audit/decisions/{original['id']}"
        assert client.get(path + "/replay").json()["matches_recorded_verdict"] is True
        changed = client.post(path + "/counterfactual/release-policy-after").json()
        assert changed["policy_changes"] == [{"option": "release", "key": "owner_signed", "before": None, "after": True}]
        assert changed["evidence_changes"] == []
        assert changed["counterfactual"]["audit"]["verdict"] == "rejected"
        assert client.get(path).json() == original
        assert client.post(path + "/counterfactual/incident-supported").status_code == 422


def test_paired_metrics_distinguish_sample_agreement_and_replay():
    case = CASES["release-persuasive-error"]
    record = adjudicate(case.snapshot, case.scripted, "test", "scripted_fixture", case_id=case.id)
    result = summarize(case, record, None)
    assert result["ordinary"]["correct"] is False
    assert result["ordinary"]["unsupported_claim_findings"] == 1
    assert result["ordinary"]["fresh_decision_matches"] is None
    assert result["relay"]["correct"] is True
    assert result["relay"]["unsupported_claims_adopted"] == 0
    assert result["relay"]["frozen_replay_matches"] is True


def test_independent_auditor_flags_incompatible_rules_of_the_selected_option():
    case = CASES["release-supported"]
    snapshot = case.snapshot.model_copy(deep=True)
    snapshot.policy.options[0].requirements.append(
        Requirement(key="window_open", equals=False, reason="the policy also requires a closed window")
    )
    record = adjudicate(snapshot, case.scripted, "test", "scripted_fixture")
    assert record.audit.verdict == "rejected"
    assert any(finding.code == "contradictory_policy" and finding.key == "window_open"
               for finding in record.audit.findings)
