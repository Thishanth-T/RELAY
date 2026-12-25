"""Versioned policy checks for an untrusted proposal and captured evidence."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, StringConstraints

RULESET = "relay-evidence-audit-v1"
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.-]{1,110}$")]
Value = StrictBool | StrictInt | StrictStr
Disposition = Literal["approved", "rejected", "withheld"]


class RecordModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(RecordModel):
    id: Key
    version: Key
    kind: Literal["observation", "knowledge", "approval", "operator", "fixture"]


class Fact(RecordModel):
    key: Key
    value: Value
    source: Source


class Requirement(RecordModel):
    key: Key
    equals: Value
    reason: str


class Option(RecordModel):
    id: Key
    requirements: list[Requirement] = Field(min_length=1)


class Policy(RecordModel):
    id: Key
    version: Key
    options: list[Option] = Field(min_length=1)
    revision_approval: Source | None = None


class DecisionInput(RecordModel):
    objective: str
    policy: Policy
    sources: list[Source]
    evidence: list[Fact]
    knowledge: list[Source] = Field(default_factory=list)


class Claim(RecordModel):
    key: Key
    value: Value
    source_id: Key
    source_version: Key


class Proposal(RecordModel):
    option: Key
    claims: list[Claim] = Field(default_factory=list, max_length=16)
    justification: str = Field(default="", max_length=600)


class Finding(RecordModel):
    code: Literal["unsupported_claim", "obsolete_source", "conflicting_evidence", "missing_evidence",
                  "policy_violation", "missing_citation", "invalid_option", "contradictory_policy"]
    key: Key
    detail: str
    sources: list[Source] = Field(default_factory=list)


class Alternative(RecordModel):
    option: Key
    status: Literal["eligible", "ineligible", "insufficient"]
    reasons: list[str]


class AuditResult(RecordModel):
    verdict: Disposition
    effective_option: Key
    justification: str
    findings: list[Finding]
    verified_claims: list[Claim]
    alternatives: list[Alternative]


class AuditedDecision(RecordModel):
    id: Key = Field(default_factory=lambda: uuid4().hex)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    ruleset: Key = RULESET
    actor: Key
    origin: Literal["agent", "model", "operator", "scripted_fixture", "controlled_test"]
    case_id: Key | None = None
    replay_of: Key | None = None
    snapshot: DecisionInput
    proposal: Proposal
    audit: AuditResult
    invocation: dict | None = None


def equal(first: Value, second: Value) -> bool:
    return type(first) is type(second) and first == second


class EvidenceAuditor:
    def __init__(self, snapshot: DecisionInput):
        self.snapshot = snapshot
        self.active = {(source.id, source.version, source.kind) for source in snapshot.sources}

    def facts(self, key: str) -> list[Fact]:
        return [fact for fact in self.snapshot.evidence if fact.key == key and
                (fact.source.id, fact.source.version, fact.source.kind) in self.active]

    @staticmethod
    def conflicting(facts: list[Fact]) -> bool:
        return bool(facts) and any(not equal(fact.value, facts[0].value) for fact in facts[1:])

    def requirement_finding(self, requirement: Requirement) -> Finding | None:
        facts = self.facts(requirement.key)
        refs = [fact.source for fact in facts]
        if self.conflicting(facts):
            return Finding(code="conflicting_evidence", key=requirement.key,
                           detail=f"Current sources disagree on {requirement.reason}.", sources=refs)
        if not facts:
            return Finding(code="missing_evidence", key=requirement.key,
                           detail=f"No current attestation establishes {requirement.reason}.")
        if not equal(facts[0].value, requirement.equals):
            return Finding(code="policy_violation", key=requirement.key,
                           detail=f"Observed {facts[0].value!r}. Policy requires {requirement.equals!r} for {requirement.reason}.",
                           sources=refs)
        return None

    def claim_finding(self, claim: Claim) -> Finding | None:
        cited = [fact.source for fact in self.snapshot.evidence
                 if fact.source.id == claim.source_id and fact.source.version == claim.source_version]
        matching = [fact for fact in self.facts(claim.key)
                    if fact.source.id == claim.source_id and fact.source.version == claim.source_version]
        if cited and all((source.id, source.version, source.kind) not in self.active for source in cited):
            return Finding(code="obsolete_source", key=claim.key, detail="The cited source version is no longer current.",
                           sources=cited)
        if not matching or not any(equal(fact.value, claim.value) for fact in matching):
            return Finding(code="unsupported_claim", key=claim.key,
                           detail="The cited source does not attest the asserted value.", sources=cited)
        facts = self.facts(claim.key)
        if self.conflicting(facts):
            return Finding(code="conflicting_evidence", key=claim.key, detail="Current attestations disagree on this claim.",
                           sources=[fact.source for fact in facts])
        return None

    def inspect(self, proposal: Proposal) -> AuditResult:
        evaluated: dict[str, list[Finding]] = {}
        for option in self.snapshot.policy.options:
            if option.id in evaluated:
                evaluated[option.id].append(Finding(code="contradictory_policy", key=option.id,
                                                    detail="The same option has multiple policy definitions."))
                continue
            expected: dict[str, Value] = {}
            barriers = []
            for req in option.requirements:
                if req.key in expected and not equal(expected[req.key], req.equals):
                    barriers.append(Finding(code="contradictory_policy", key=req.key,
                                            detail="The policy requires incompatible values for the same option."))
                expected[req.key] = req.equals
                if finding := self.requirement_finding(req):
                    barriers.append(finding)
            evaluated[option.id] = barriers
        findings = []
        verified = []
        for claim in proposal.claims:
            if finding := self.claim_finding(claim):
                findings.append(finding)
            else:
                verified.append(claim)
        selected = next((option for option in self.snapshot.policy.options if option.id == proposal.option), None)
        if selected:
            findings.extend(evaluated[selected.id])
            failed_keys = {finding.key for finding in evaluated[selected.id]}
            cited_keys = {claim.key for claim in verified}
            for requirement in selected.requirements:
                if requirement.key not in failed_keys | cited_keys:
                    findings.append(Finding(code="missing_citation", key=requirement.key,
                                            detail=f"The proposal gives no verified citation for {requirement.reason}."))
        elif proposal.option != "withhold":
            findings.append(Finding(code="invalid_option", key=proposal.option,
                                    detail="The proposed option is outside the captured policy."))

        unresolved = {"missing_evidence", "missing_citation", "conflicting_evidence"}
        verdict: Disposition = "approved"
        if any(item.code not in unresolved for item in findings):
            verdict = "rejected"
        elif findings or proposal.option == "withhold":
            verdict = "withheld"
        alternatives = []
        for option, barriers in evaluated.items():
            status = "eligible" if not barriers else "insufficient" if all(item.code in unresolved for item in barriers) else "ineligible"
            if barriers:
                reasons = [item.detail for item in barriers]
            elif option == proposal.option and verdict != "approved":
                reasons = ["The policy conditions were met. The submitted proposal failed the evidence checks."]
            elif option == proposal.option:
                reasons = ["All policy conditions and cited claims were verified."]
            else:
                reasons = ["Policy conditions were met. The submitted proposal selected a different option."]
            alternatives.append(Alternative(option=option, status=status, reasons=reasons))
        alternatives.append(Alternative(option="withhold", status="eligible",
                                        reasons=["Withhold until the finding is resolved."] if verdict != "approved" else
                                                ["The proposed decision met the policy and evidence checks."]))
        reason = ("All required conditions were supported by current evidence." if verdict == "approved" else
                  findings[0].detail if findings else "The proposal withheld action.")
        return AuditResult(verdict=verdict, effective_option=proposal.option if verdict == "approved" else "withhold",
                           justification=reason, findings=findings, verified_claims=verified, alternatives=alternatives)


def adjudicate(snapshot: DecisionInput, proposal: Proposal, actor: str,
               origin: Literal["agent", "model", "operator", "scripted_fixture", "controlled_test"],
               *, case_id: str | None = None, replay_of: str | None = None, invocation: dict | None = None) -> AuditedDecision:
    return AuditedDecision(actor=actor, origin=origin, case_id=case_id, replay_of=replay_of, snapshot=snapshot,
                           proposal=proposal, audit=EvidenceAuditor(snapshot).inspect(proposal), invocation=invocation)


def replay(record: AuditedDecision) -> AuditResult:
    if record.ruleset != RULESET:
        raise ValueError("The recorded ruleset is unavailable.")
    return EvidenceAuditor(record.snapshot).inspect(record.proposal)


def counterfactual(original: AuditedDecision, variant: DecisionInput, case_id: str) -> dict:
    if variant.objective != original.snapshot.objective or variant.policy.id != original.snapshot.policy.id:
        raise ValueError("Use a variation of the same decision objective and policy family.")
    if original.snapshot == variant:
        raise ValueError("A counterfactual requires an evidence or policy change.")
    amended = adjudicate(variant, original.proposal, original.actor, "controlled_test",
                         case_id=case_id, replay_of=original.id)
    original_facts = {(fact.key, fact.source.id, fact.source.version): fact.value for fact in original.snapshot.evidence}
    amended_facts = {(fact.key, fact.source.id, fact.source.version): fact.value for fact in variant.evidence}
    evidence_changes = [
        {"key": key[0], "source_id": key[1], "source_version": key[2],
         "before": original_facts.get(key), "after": amended_facts.get(key)}
        for key in sorted(original_facts.keys() | amended_facts.keys())
        if key not in original_facts or key not in amended_facts or not equal(original_facts[key], amended_facts[key])
    ]
    def constraints(policy: Policy):
        return {(option.id, req.key): req.equals for option in policy.options for req in option.requirements}

    before, after = constraints(original.snapshot.policy), constraints(variant.policy)
    changes = [{"option": key[0], "key": key[1], "before": before.get(key), "after": after.get(key)}
               for key in sorted(before.keys() | after.keys())
               if key not in before or key not in after or not equal(before[key], after[key])]
    return {
        "verification": "tested_snapshot_replay",
        "fixed_proposal": True,
        "decision_changed": (original.audit.verdict, original.audit.effective_option) !=
                            (amended.audit.verdict, amended.audit.effective_option),
        "policy_changes": changes, "evidence_changes": evidence_changes,
        "active_sources_changed": original.snapshot.sources != variant.sources,
        "original_id": original.id, "counterfactual": amended,
    }
