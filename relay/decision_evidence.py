"""Translate fire-drill checkpoints into evidence for the shared Audit Agent."""

from demo_fixture.app import fixture_actions
from relay.accountability import (Claim, DecisionInput, Fact, Option, Policy, Proposal,
                                  Requirement, Source, Value)
from relay.models import Discovery, Drill, Evidence, Execution
from relay.reasoning import preparation_authorized


def knowledge_sources(evidence: list[Evidence]) -> list[Source]:
    return [Source(id=item.id, version=item.content_version or "unversioned", kind="knowledge")
            for item in evidence if item.kind in ("document", "collective_memory")]


def preflight(drill: Drill, plan: Discovery) -> tuple[DecisionInput, Proposal]:
    source = Source(id="workflow-grant", version="fixture-operations-v1", kind="operator")
    plan_source = Source(id="preflight-observation", version=drill.id, kind="observation")
    flags = [
        ("grant", plan.authorized and drill.scenario not in ("unauthorized", "negative-control"),
         source, "the fixture workflow grants this operation"),
        ("supported_runbook", plan.runbook and bool(plan.evidence) and not plan.blocked_reason,
         plan_source, "the chosen plan has approved procedure evidence and no unresolved block"),
        ("bounded_plan", len(plan.actions) <= 1, plan_source, "the fixture will receive at most one preparation"),
        ("action_allowlisted", all(action in fixture_actions(drill.scenario) for action in plan.actions),
         source, "each selected action is in the fixture allowlist"),
        ("current_preparation", drill.reasoning == "deterministic" or
         not any(action in ("prepare-db-v1", "restore-console-legacy") for action in plan.actions),
         source, "the model-selected preparation is current under the fixture action policy"),
    ]
    # Legacy deterministic drills can deliberately measure a stale migration in the sandbox.
    can_prepare = drill.reasoning == "deterministic" or preparation_authorized(drill)
    flags.append(("preparation_granted", can_prepare, source, "the workflow explicitly permits preparation"))
    requirements = [Requirement(key=key, equals=True, reason=description) for key, _, _, description in flags]
    option = "prepare-and-probe" if plan.actions else "probe"
    policy = Policy(id="fixture-execution", version="2", options=[
        Option(id="prepare-and-probe", requirements=requirements),
        Option(id="probe", requirements=[item for item in requirements if item.key != "preparation_granted"]),
    ])
    return make_input("Authorize the proposed bounded fixture operation.", policy, option, flags,
                      knowledge_sources(plan.evidence))


def readiness(drill: Drill, execution: Execution, expected: dict[str, str],
              evidence: list[Evidence], *, scratch: bool = False) -> tuple[DecisionInput, Proposal]:
    source = Source(id="scratch-http-observations" if scratch else "fixture-http-observations",
                    version=drill.execution_decision_id or drill.id, kind="observation")
    requirements = []
    facts = []
    for check, expected_value in expected.items():
        requirements.extend([
            Requirement(key=f"{check}.http_status", equals=200, reason=f"the {check} probe returned HTTP 200"),
            Requirement(key=f"{check}.response", equals=expected_value, reason=f"the {check} probe returned the required release value"),
        ])
    for observation in execution.observations:
        facts.extend([Fact(key=f"{observation.check}.http_status", value=observation.status_code, source=source),
                      Fact(key=f"{observation.check}.response", value=observation.observed, source=source)])
    policy = Policy(id="fixture-readiness", version="1", options=[Option(id="verify-release", requirements=requirements)])
    snapshot = DecisionInput(objective="Verify the proposed correction in a disposable fixture." if scratch else
                             "Decide whether the fixture release is ready from independent health observations.",
                             policy=policy, sources=[source], evidence=facts, knowledge=knowledge_sources(evidence))
    return snapshot, Proposal(option="verify-release", claims=claims_from(facts))


def attested_decision(drill: Drill, objective: str, policy_id: str, option: str,
                      conditions: list[tuple[str, bool, str]], knowledge: list[Evidence]) -> tuple[DecisionInput, Proposal]:
    source = Source(id=policy_id, version=drill.id, kind="observation")
    flags = [(key, value, source, description) for key, value, description in conditions]
    policy = Policy(id=policy_id, version="1", options=[
        Option(id=option, requirements=[Requirement(key=key, equals=True, reason=description)
                                        for key, _, description in conditions]),
    ])
    return make_input(objective, policy, option, flags, knowledge_sources(knowledge))


def make_input(objective: str, policy: Policy, option: str, flags: list[tuple[str, Value, Source, str]],
               knowledge: list[Source]) -> tuple[DecisionInput, Proposal]:
    facts = [Fact(key=key, value=value, source=source) for key, value, source, _ in flags]
    sources = list({(fact.source.id, fact.source.version): fact.source for fact in facts}.values())
    return (DecisionInput(objective=objective, policy=policy, sources=sources, evidence=facts, knowledge=knowledge),
            Proposal(option=option, claims=claims_from(facts)))


def claims_from(facts: list[Fact]) -> list[Claim]:
    return [Claim(key=fact.key, value=fact.value, source_id=fact.source.id, source_version=fact.source.version) for fact in facts]
