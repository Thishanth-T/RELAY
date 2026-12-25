import json
from copy import deepcopy

import pytest

from demo_fixture.audit_cases import CASES
from relay.accountability import adjudicate, counterfactual
from relay.audit_report import decision_bundle, markdown, read_json, verify_bundle
from relay.integrity import seal
from relay.store import Store


def test_exports_policy_versions_counterfactual_and_provenance(tmp_path):
    store = Store(sqlite_path=tmp_path / "reports.sqlite3")
    store.initialize()
    before, after = CASES["release-policy-before"], CASES["release-policy-after"]
    original = adjudicate(before.snapshot, before.scripted, "fixture", "scripted_fixture")
    record = counterfactual(original, after.snapshot, after.id)["counterfactual"]
    store.save_audit(original)
    store.save_audit(record)
    bundle = decision_bundle(store, original.id)
    verification = verify_bundle(bundle, bundle["head"])
    assert verification["external_head_checked"] and verification["replays_verified"] == 2
    text = markdown(bundle, verification)
    assert "release-handoff version 1" in text and "release-handoff version 2" in text
    assert "Recorded counterfactual" in text and r"owner\_signed" in text and "release-board-review" in text


def test_replay_and_pinned_head_detect_different_failure_modes(tmp_path):
    case = CASES["release-supported"]
    record = adjudicate(case.snapshot, case.scripted, "fixture", "scripted_fixture")
    scope = {"kind": "decision", "id": record.id}
    bundle = seal(scope, [{"kind": "decision", "record": record.model_dump(mode="json")}])
    edited = deepcopy(bundle)
    edited["entries"][0]["payload"]["record"]["audit"]["effective_option"] = "withhold"
    with pytest.raises(ValueError, match="chain mismatch"):
        verify_bundle(edited)
    resealed = seal(scope, [edited["entries"][0]["payload"]])
    assert verify_bundle(resealed)["replays_verified"] == 0
    with pytest.raises(ValueError, match="independently retained"):
        verify_bundle(resealed, bundle["head"])
    extra = deepcopy(bundle)
    extra["entries"][0]["note"] = "not hashed"
    with pytest.raises(ValueError, match="chain mismatch"):
        verify_bundle(extra)
    malformed = tmp_path / "duplicate.json"
    malformed.write_text('{"head":"first","head":"second"}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        read_json(malformed)
    assert verify_bundle(json.loads(json.dumps(bundle)))["replays_verified"] == 1
