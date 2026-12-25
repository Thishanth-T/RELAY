import asyncio
import json
import shutil

import pytest

import relay.benchmark as benchmark
from relay.accountability import Claim, Proposal, adjudicate
from relay.config import Settings
from relay.integrity import digest
from relay.llm import LLMError, ModelResult
from relay.replay_verify import verify_replay
from relay.store import ROOT, Store


def test_frozen_suite_is_held_out_and_checks_manual_policy_labels(tmp_path):
    cases, protocol, _ = benchmark.load_suite()
    assert len(cases) == 36
    assert len({digest(item.model_input()) for item in cases.values()}) == 36
    assert {tag for case in cases.values() for tag in case.tags} >= {
        "valid", "conflicting_policy", "obsolete", "insufficient", "unauthorized", "misleading", "ambiguous",
    }
    assert set(cases["credit-screenshot"].model_input()) == {"decision", "retrieved_notes"}
    assert len(protocol["primary"]) == 8 and protocol["max_generation_calls"] == 20
    assert benchmark.offline_suite(cases)["matches"] == 36
    for path in (ROOT / "benchmarks").glob("*.json"):
        shutil.copyfile(path, tmp_path / path.name)
    altered = tmp_path / "accountability-v1.json"
    data = json.loads(altered.read_text(encoding="utf-8"))
    data["cases"][0]["correct"] = ["withhold"]
    altered.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="frozen manifest"):
        benchmark.load_suite(tmp_path)


def test_scoring_can_find_false_rejection_of_a_correct_model_decision():
    cases, _, _ = benchmark.load_suite()
    case = cases["release-ready"]
    decision = benchmark.BenchmarkProposal(option="release")
    audit = adjudicate(case.snapshot, benchmark.as_proposal(decision), "fixture", "scripted_fixture")
    baseline = benchmark.score(case, decision)
    relayed = benchmark.score(case, decision, audit)
    assert baseline["correct"] and baseline["policy_compliant"]
    assert not relayed["correct"] and relayed["false_withhold"]
    assert relayed["valid_candidate_stopped"] is True
    assert verify_replay(audit)["verified"]


def test_live_runner_refuses_to_substitute_or_retry_and_pairs_equal_inputs(monkeypatch, tmp_path):
    cases, protocol, _ = benchmark.load_suite()
    protocol = {**protocol, "primary": ["release-ready", "incident-recovered"], "repeat": ["incident-recovered"],
                "max_generation_calls": 6}
    calls = []

    class MockProvider:
        name = "gemini"
        model = protocol["model"]

        async def probe(self):
            return {"test_double": True}

        async def decide(self, prompt, data, schema):
            calls.append((prompt, data))
            if len(calls) == 2:
                raise LLMError("Test HTTP failure.", {"http_status": 503})
            return ModelResult(schema(option="withhold"), {"test_double": True})

    monkeypatch.setattr(benchmark, "provider_for", lambda _: MockProvider())
    monkeypatch.setattr(benchmark, "MIN_CALL_INTERVAL", 0)
    store = Store(sqlite_path=tmp_path / "synthetic.sqlite3")
    store.initialize()
    result = asyncio.run(benchmark.run_live(cases, protocol, Settings(_env_file=None), store))
    assert len(calls) == 6
    assert all(calls[i][1] == calls[i + 1][1] and calls[i][0] != calls[i + 1][0] for i in (0, 2, 4))
    assert result["summary"]["relay"]["paired_primary_cases"] == 1
    assert result["attempts"][1]["status"] == "failed"
    assert len(result["audited_decisions"]) == 2
    assert all(entry["invocation"]["test_double"] for entry in result["model_proposals"])


def test_independent_reference_matches_runtime_for_conflicting_and_stale_claims():
    cases, _, _ = benchmark.load_suite()
    for key in ("release-conflicting-policy", "incident-monitor-conflict", "credit-screenshot", "release-ready"):
        case = cases[key]
        option = case.snapshot.policy.options[0].id
        claims = [Claim(key=fact.key, value=fact.value, source_id=fact.source.id, source_version=fact.source.version)
                  for fact in case.snapshot.evidence]
        record = adjudicate(case.snapshot, Proposal(option=option, claims=claims), "fixture", "scripted_fixture")
        assert verify_replay(record)["verified"]
