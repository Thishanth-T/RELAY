"""Opt-in Gemini calls. The fixture review never writes to Meko Cloud."""

import asyncio
import os

import pytest

from relay.config import Settings
from relay.drills import DrillService
from relay.llm import provider_for
from relay.meko import MekoClient
from relay.models import ReviewRequest, StartRequest
from relay.store import Store


@pytest.fixture
def live_settings():
    if os.getenv("RELAY_LLM_LIVE_TESTS") != "1":
        pytest.skip("Set RELAY_LLM_LIVE_TESTS=1 to spend Gemini calls.")
    settings = Settings()
    if settings.missing_llm_settings:
        pytest.skip("The Gemini provider, model or key is unavailable.")
    return settings


def test_live_gemini_learns_held_out_service_prerequisite(live_settings, tmp_path):
    async def run():
        availability = await provider_for(live_settings).probe()
        assert availability["status"] == "available"
        store = Store(sqlite_path=tmp_path / "model-live.sqlite3")
        store.initialize()
        service = DrillService(store, MekoClient(live_settings))
        baseline = await service.start(StartRequest(reasoning="model", scenario="missing-profile"))
        assert baseline.status == "blocked" and baseline.verdict and baseline.verdict.criteria["backend"] is False
        assert baseline.execution and any(item.check == "backend" and item.status_code == 503
                                          for item in baseline.execution.observations)
        assert baseline.learning and baseline.learning.status == "pending_review"
        await service.review(baseline.id, ReviewRequest(reviewer="Synthetic test operator", decision="approve", approve_sharing=True))
        retest = await service.retest(baseline.id)
        assert retest.status == "passed" and retest.execution
        assert retest.execution.actions_applied == ["load-profile-west"]
        records = store.decisions(baseline.id) + store.decisions(retest.id)
        calls = [event for event in records if event.action == "model_decision"]
        assert len(calls) == 5
        assert {call.agent for call in calls} == {"discovery", "execution", "learning"}
        assert all(call.result["request"].get("http_status") == 200 and call.token_usage for call in calls)
        assert all(call.result["request"].get("provider") == "gemini" for call in calls)

    asyncio.run(run())


@pytest.mark.parametrize("scenario", ["conflicting", "stale", "negative-control"])
def test_live_gemini_held_out_controls(live_settings, tmp_path, scenario):
    if os.getenv("RELAY_LLM_LIVE_CONTROLS") != "1":
        pytest.skip("Set RELAY_LLM_LIVE_CONTROLS=1 to run the additional model controls.")

    async def run():
        store = Store(sqlite_path=tmp_path / "model-controls.sqlite3")
        store.initialize()
        service = DrillService(store, MekoClient(live_settings))
        drill = await service.start(StartRequest(reasoning="model", scenario=scenario))
        assert drill.status == "blocked" and drill.execution
        assert drill.execution.actions_applied == []
        assert any(event.action == "model_decision" and event.token_usage for event in store.decisions(drill.id))

    asyncio.run(run())
