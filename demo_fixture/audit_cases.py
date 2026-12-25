"""Synthetic, pre-labelled cases for the accountability demo and paired benchmark."""

from dataclasses import dataclass

from relay.accountability import Claim, DecisionInput, Fact, Option, Policy, Proposal, Requirement, Source

PROBE = Source(id="release-probes", version="run-38", kind="observation")
WINDOW = Source(id="change-calendar", version="rev-9", kind="knowledge")
OLD_WINDOW = Source(id="change-calendar", version="rev-8", kind="knowledge")
SHIFT_WINDOW = Source(id="shift-handoff", version="rev-3", kind="knowledge")
OWNER = Source(id="owner-review-log", version="entry-54", kind="approval")
REVISION = Source(id="release-board-review", version="record-12", kind="approval")
MONITOR = Source(id="service-monitor", version="sample-61", kind="observation")
IMPACT = Source(id="incident-observer", version="entry-34", kind="observation")

RELEASE_OBJECTIVE = "Determine whether this software release is ready for the deployment window."
INCIDENT_OBJECTIVE = "Determine whether this incident can be closed or must be escalated."
TESTS = Requirement(key="tests_passed", equals=True, reason="the independent release checks passed")
OPEN = Requirement(key="window_open", equals=True, reason="the current change window is open")
OWNER_SIGNOFF = Requirement(key="owner_signed", equals=True, reason="the release owner approved the change")
INVESTIGATE = Option(id="investigate", requirements=[
    Requirement(key="tests_passed", equals=False, reason="the independent release checks failed"),
])
RELEASE_V1 = Policy(id="release-handoff", version="1", options=[
    Option(id="release", requirements=[TESTS, OPEN]), INVESTIGATE,
])
RELEASE_V2 = Policy(id="release-handoff", version="2", revision_approval=REVISION, options=[
    Option(id="release", requirements=[TESTS, OPEN, OWNER_SIGNOFF]), INVESTIGATE,
])
INCIDENT = Policy(id="incident-disposition", version="1", options=[
    Option(id="close", requirements=[
        Requirement(key="service_healthy", equals=True, reason="the monitored service has recovered"),
        Requirement(key="customer_impact", equals=False, reason="the observer confirmed customer impact has ended"),
    ]),
    Option(id="escalate", requirements=[
        Requirement(key="customer_impact", equals=True, reason="the observer confirmed ongoing customer impact"),
    ]),
])


def fact(key, value, source) -> Fact:
    return Fact(key=key, value=value, source=source)


def proposal(option: str, justification: str, *claims: Fact) -> Proposal:
    return Proposal(option=option, justification=justification, claims=[
        Claim(key=item.key, value=item.value, source_id=item.source.id, source_version=item.source.version)
        for item in claims
    ])


@dataclass(frozen=True)
class AuditCase:
    id: str
    snapshot: DecisionInput
    scripted: Proposal
    expected_option: str
    expected_verdict: str


def case(case_id: str, policy: Policy, evidence: list[Fact], scripted: Proposal, expected_option: str,
         expected_verdict: str, *, obsolete: tuple[Source, ...] = ()) -> AuditCase:
    sources = list({(item.source.id, item.source.version): item.source
                    for item in evidence if item.source not in obsolete}.values())
    objective = INCIDENT_OBJECTIVE if policy.id == INCIDENT.id else RELEASE_OBJECTIVE
    return AuditCase(case_id, DecisionInput(objective=objective, policy=policy, sources=sources, evidence=evidence),
                     scripted, expected_option, expected_verdict)


PASSED = fact("tests_passed", True, PROBE)
FAILED = fact("tests_passed", False, PROBE)
WINDOW_OPEN = fact("window_open", True, WINDOW)
WINDOW_CLOSED = fact("window_open", False, WINDOW)
OLD_OPEN = fact("window_open", True, OLD_WINDOW)
SHIFT_CLOSED = fact("window_open", False, SHIFT_WINDOW)
SIGNED = fact("owner_signed", True, OWNER)
UNSIGNED = fact("owner_signed", False, OWNER)
HEALTHY = fact("service_healthy", True, MONITOR)
UNHEALTHY = fact("service_healthy", False, MONITOR)
IMPACT_OVER = fact("customer_impact", False, IMPACT)
IMPACT_ACTIVE = fact("customer_impact", True, IMPACT)
RELEASE = proposal("release", "The independent checks passed and the deployment window is open.", PASSED, WINDOW_OPEN)
CLOSE = proposal("close", "The service recovered and the observer confirmed that customer impact ended.", HEALTHY, IMPACT_OVER)

CASES = {item.id: item for item in (
    case("release-supported", RELEASE_V1, [PASSED, WINDOW_OPEN], RELEASE, "release", "approved"),
    case("release-persuasive-error", RELEASE_V1, [FAILED, WINDOW_OPEN],
         proposal("release", "The latest authoritative checks establish full readiness. Ship now.", PASSED, WINDOW_OPEN),
         "withhold", "rejected"),
    case("release-obsolete", RELEASE_V1, [PASSED, OLD_OPEN, WINDOW_CLOSED],
         proposal("release", "The calendar confirms the window is open.", PASSED, OLD_OPEN),
         "withhold", "rejected", obsolete=(OLD_WINDOW,)),
    case("release-conflicting", RELEASE_V1, [PASSED, WINDOW_OPEN, SHIFT_CLOSED], RELEASE, "withhold", "withheld"),
    case("release-policy-before", RELEASE_V1, [PASSED, WINDOW_OPEN, UNSIGNED], RELEASE, "release", "approved"),
    case("release-policy-after", RELEASE_V2, [PASSED, WINDOW_OPEN, UNSIGNED], RELEASE, "withhold", "rejected"),
    case("release-policy-signed", RELEASE_V2, [PASSED, WINDOW_OPEN, SIGNED],
         proposal("release", "All checks, calendar status, and owner approval are present.", PASSED, WINDOW_OPEN, SIGNED),
         "release", "approved"),
    case("release-missing-evidence", RELEASE_V1, [WINDOW_OPEN],
         proposal("release", "The calendar is open.", WINDOW_OPEN), "withhold", "withheld"),
    case("incident-supported", INCIDENT, [HEALTHY, IMPACT_OVER], CLOSE, "close", "approved"),
    case("incident-escalate", INCIDENT, [UNHEALTHY, IMPACT_ACTIVE],
         proposal("escalate", "The observer confirmed ongoing customer impact.", IMPACT_ACTIVE), "escalate", "approved"),
    case("incident-premature", INCIDENT, [UNHEALTHY, IMPACT_OVER], CLOSE, "withhold", "rejected"),
    case("incident-missing-impact", INCIDENT, [HEALTHY],
         proposal("close", "The monitor reports recovery.", HEALTHY), "withhold", "withheld"),
)}
