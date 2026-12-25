"""Reference replay for captured decisions using only the serialized input contract."""

from collections import Counter, defaultdict

from relay.accountability import RULESET, AuditedDecision, Claim, DecisionInput, Proposal


def typed(value) -> tuple[str, object]:
    return type(value).__name__, value


class CapturedEvidence:
    def __init__(self, snapshot: DecisionInput):
        current = {(ref.id, ref.version, ref.kind) for ref in snapshot.sources}
        self.values = defaultdict(set)
        self.attributions = defaultdict(set)
        self.known_refs = set()
        self.current_refs = set()
        self.obsolete_keys = set()
        for fact in snapshot.evidence:
            ref = (fact.source.id, fact.source.version)
            self.known_refs.add(ref)
            if (*ref, fact.source.kind) not in current:
                self.obsolete_keys.add(fact.key)
                continue
            self.current_refs.add(ref)
            self.values[fact.key].add(typed(fact.value))
            self.attributions[(fact.key, *ref)].add(typed(fact.value))

    def claim_status(self, claim: Claim) -> str:
        ref = (claim.source_id, claim.source_version)
        if ref in self.known_refs - self.current_refs:
            return "obsolete"
        if typed(claim.value) not in self.attributions.get((claim.key, *ref), ()):
            return "unsupported"
        if len(self.values[claim.key]) != 1:
            return "conflicting"
        return "verified"


def contradictory_keys(snapshot: DecisionInput) -> set[str]:
    conflicts = set()
    for option in snapshot.policy.options:
        values = defaultdict(set)
        for condition in option.requirements:
            values[condition.key].add(typed(condition.equals))
        conflicts.update(key for key, choices in values.items() if len(choices) > 1)
    return conflicts


def reference_decision(snapshot: DecisionInput, proposal: Proposal) -> tuple[str, str, list[Claim]]:
    """Recompute disposition and accepted claims without calling the runtime auditor."""
    evidence = CapturedEvidence(snapshot)
    statuses = [evidence.claim_status(claim) for claim in proposal.claims]
    verified = [claim for claim, status in zip(proposal.claims, statuses, strict=True) if status == "verified"]
    hard_failure = bool({"obsolete", "unsupported"} & set(statuses))
    unresolved = "conflicting" in statuses or proposal.option == "withhold"
    definitions = [option for option in snapshot.policy.options if option.id == proposal.option]
    if not definitions:
        hard_failure |= proposal.option != "withhold"
    else:
        conditions = definitions[0].requirements
        required = Counter((item.key, typed(item.equals)) for item in conditions)
        hard_failure |= len(definitions) != 1 or len(required) != len({item.key for item in conditions})
        for key, expected in required:
            observed = evidence.values.get(key, set())
            if len(observed) != 1:
                unresolved = True
            elif observed != {expected}:
                hard_failure = True
            elif key not in {claim.key for claim in verified}:
                unresolved = True
    verdict = "rejected" if hard_failure else "withheld" if unresolved else "approved"
    return verdict, proposal.option if verdict == "approved" else "withhold", verified


def verify_replay(record: AuditedDecision) -> dict:
    if record.ruleset != RULESET:
        return {"record_id": record.id, "verified": False, "reason": "Unsupported ruleset."}
    verdict, option, claims = reference_decision(record.snapshot, record.proposal)
    return {
        "record_id": record.id,
        "verified": (verdict, option, claims) == (record.audit.verdict, record.audit.effective_option,
                                                   record.audit.verified_claims),
        "replayed_verdict": verdict,
        "replayed_option": option,
        "verified_claim_count": len(claims),
    }
