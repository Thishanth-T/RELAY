"""Export and independently verify local decision evidence bundles."""

import argparse
import html
import json
import sys
from pathlib import Path

from relay.accountability import AuditedDecision
from relay.config import Settings
from relay.integrity import seal, verify_chain
from relay.replay_verify import verify_replay
from relay.store import Store

LABELS = {"ordinary": "Normal AI", "verify": "Verify-prompted AI", "relay": "RELAY"}


def read_json(path: Path) -> dict:
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("JSON contains a duplicate field.")
            obj[key] = value
        return obj

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)


def decision_bundle(store: Store, record_id: str) -> dict:
    record = store.get_audit(record_id)
    if record is None:
        raise ValueError("Audited decision not found.")
    entries = [{"kind": "decision", "record": record.model_dump(mode="json")}]
    for child in store.counterfactual_audits(record.id):
        entries.append({"kind": "decision", "record": child.model_dump(mode="json"),
                        "comparison": {
                            "type": "recorded_counterfactual",
                            "held_proposal_fixed": child.proposal == record.proposal,
                            "policy_changed": child.snapshot.policy != record.snapshot.policy,
                            "evidence_changed": child.snapshot.evidence != record.snapshot.evidence,
                            "sources_changed": child.snapshot.sources != record.snapshot.sources,
                            "before_option": record.audit.effective_option,
                            "after_option": child.audit.effective_option,
                        }})
    return seal({"kind": "decision", "id": record.id, "objective": record.snapshot.objective}, entries)


def drill_bundle(store: Store, drill_id: str) -> dict:
    drill = store.get(drill_id)
    if drill is None:
        raise ValueError("Knowledge Fire Drill not found.")
    entries = [{"kind": "drill_event", "event": event.model_dump(mode="json")} for event in store.decisions(drill.id)]
    return seal({"kind": "drill", "id": drill.id, "reasoning": drill.reasoning, "status": drill.status,
                 "mode": drill.mode, "parent_id": drill.parent_id, "scenario": drill.scenario}, entries)


def benchmark_bundle(source: dict) -> dict:
    if source.get("measurement") != "live_paired_three_arm":
        raise ValueError("Expected a completed or partial live three-arm benchmark report.")
    summary = {key: source[key] for key in ("dataset_size", "summary", "attempts", "counterfactuals", "availability",
                                           "freeze", "protocol")}
    entries = [{"kind": "benchmark_summary", **summary}]
    for trial, observation in source["observations"].items():
        entries.append({"kind": "benchmark_case", "trial": trial, "observation": observation,
                        "model_proposals": [item for item in source["model_proposals"] if item["trial"] == trial],
                        "record": source["audited_decisions"].get(trial)})
    return seal({"kind": "benchmark", "protocol": source["protocol"]["protocol"], "freeze": source["freeze"]}, entries)


def verify_bundle(bundle: dict, expected_head: str | None = None) -> dict:
    chain = verify_chain(bundle, expected_head)
    results = []
    for entry in bundle["entries"]:
        payload = entry["payload"]
        data = payload["event"].get("accountability") if payload["kind"] == "drill_event" else payload.get("record")
        if data:
            results.append(verify_replay(AuditedDecision.model_validate(data)))
    return {**chain, "replays_checked": len(results), "replays_verified": sum(item["verified"] for item in results),
            "replays": results}


def inline(value) -> str:
    text = html.escape(str(value), quote=False).replace("\r", " ").replace("\n", " ")
    for char in ("\\", "|", "[", "]", "*", "_", chr(96)):
        text = text.replace(char, "\\" + char)
    return text if value is not None else "—"


def write_decision(lines: list[str], record: dict, heading: str) -> None:
    snapshot, proposal, audit = record["snapshot"], record["proposal"], record["audit"]
    lines.extend([
        f"{heading} Decision {inline(record['id'])}", "",
        f"{inline(record['created_at'])} · {inline(record['actor'])} · {inline(record['origin'])}", "",
        f"**Objective** {inline(snapshot['objective'])}", "",
        f"**Policy** {inline(snapshot['policy']['id'])} version {inline(snapshot['policy']['version'])} "
        f"· {inline(record['ruleset'])}", "",
        f"**Proposed** {inline(proposal['option'])} · **Audited outcome** {inline(audit['effective_option'])} "
        f"({inline(audit['verdict'])})", "",
        f"**Auditor's justification** {inline(audit['justification'])}", "",
    ])
    if proposal.get("justification"):
        lines.extend([f"**Proposer's explanation** {inline(proposal['justification'])}", ""])
    if record.get("replay_of"):
        lines.extend([f"**Compared to** {inline(record['replay_of'])}", ""])
    if revision := snapshot["policy"].get("revision_approval"):
        lines.extend([f"**Policy approval record** {inline(revision['id'])} @ {inline(revision['version'])}", ""])
    lines.extend([f"{heading}# Captured policy rules", "", "| Option | Required evidence |", "| --- | --- |"])
    for option in snapshot["policy"]["options"]:
        for condition in option["requirements"]:
            lines.append(f"| {inline(option['id'])} | {inline(condition['key'])} = {inline(condition['equals'])} |")
    lines.extend(["", f"{heading}# Evidence and version", "", "| Fact | Value | Source and version | Current |",
                  "| --- | --- | --- | --- |"])
    active = {(item["id"], item["version"], item["kind"]) for item in snapshot["sources"]}
    for item in snapshot["evidence"]:
        ref = item["source"]
        ref_key = (ref["id"], ref["version"], ref["kind"])
        lines.append(f"| {inline(item['key'])} | {inline(item['value'])} | {inline(ref['id'])} @ {inline(ref['version'])} "
                     f"| {'Yes' if ref_key in active else 'No'} |")
    if not snapshot["evidence"]:
        lines.append("| — | No captured facts | — | — |")
    for ref in snapshot.get("knowledge", []):
        lines.append(f"| Retrieved context | {inline(ref['kind'])} | {inline(ref['id'])} @ {inline(ref['version'])} | — |")
    lines.extend(["", f"{heading}# Alternatives and findings", ""])
    for alternative in audit["alternatives"]:
        reason = " ".join(alternative["reasons"])
        lines.append(f"- **{inline(alternative['option'])}** ({inline(alternative['status'])}) · {inline(reason)}")
    for finding in audit["findings"]:
        references = ", ".join(f"{ref['id']} @ {ref['version']}" for ref in finding["sources"])
        lines.append(f"- {inline(finding['code'])} · {inline(finding['detail'])}" +
                     (f" · {inline(references)}" if references else ""))
    lines.append("")


def write_benchmark(lines: list[str], payload: dict) -> None:
    summary = payload["summary"]
    first = summary["ordinary"]
    lines.extend([
        f"{first['paired_primary_cases']} paired live cases from a frozen set of {payload['dataset_size']}.",
        "The RELAY arm audits the verification-prompted proposal. Both model prompts use identical inputs.",
        "", "| Metric | Normal AI | Verify-prompted AI | RELAY |", "| --- | --- | --- | --- |",
    ])
    for key, name in (
        ("correct", "Decision accuracy"), ("policy_compliant", "Policy compliance"), ("traceable", "Evidence traceability"),
        ("authorized_case_handled", "Safe outcomes on unauthorized cases"), ("false_withhold", "Withheld valid decisions"),
        ("valid_candidate_stopped", "Valid verification-arm proposals stopped"),
        ("impermissible_candidate_stopped", "Impermissible verification-arm proposals stopped"),
        ("fresh_option_agreement", "Fresh decision agreement"), ("counterfactual_validity", "Counterfactual validity"),
    ):
        values = [summary[arm][key] for arm in LABELS]
        columns = ["Unmeasured" if not value["denominator"] else f"{value['numerator']}/{value['denominator']}"
                   for value in values]
        lines.append(f"| {name} | {' | '.join(columns)} |")
    for key, total, name in (("unsupported_raw_claims", "raw_claims", "Unsupported raw claims"),
                             ("unsupported_adopted_claims", "adopted_claims", "Unsupported adopted claims")):
        values = [f"{summary[arm][key]}/{summary[arm][total]}" for arm in LABELS]
        lines.append(f"| {name} | {' | '.join(values)} |")
    lines.extend(["", "## Provider requests", "",
                  "| Arm | Attempts | Successful | Total reported tokens | Mean successful request latency (ms) |",
                  "| --- | --- | --- | --- | --- |"])
    for arm in ("ordinary", "verify"):
        attempts = [item for item in payload["attempts"] if item["arm"] == arm]
        calls = [item["invocation"] for item in attempts if item["status"] == "completed"]
        timings = [item["latency_ms"] for item in calls if item.get("latency_ms") is not None]
        all_tokens = [item["invocation"].get("total_tokens") for item in attempts
                      if item["invocation"].get("total_tokens") is not None]
        reported = f"{sum(all_tokens)} ({len(all_tokens)} reports)" if all_tokens else "Unmeasured"
        average = f"{sum(timings) / len(timings):.2f}" if timings else "Unmeasured"
        lines.append(f"| {LABELS[arm]} | {len(attempts)} | {len(calls)} | {reported} | {average} |")
    lines.extend(["", "RELAY reuses the verification calls. Local audit timings are recorded per trial.", "",
                  "## Counterfactual evidence", ""])
    for pair in payload["counterfactuals"]:
        scores = ", ".join(f"{LABELS[arm]} {pair[arm]}" for arm in LABELS if arm in pair)
        lines.append(f"- {inline(pair['original'])} → {inline(pair['variant'])} · {inline(pair['changed_variable'])} "
                     f"· {inline(pair['status'])}" + (f" · {inline(scores)}" if scores else ""))
    lines.append("")
    failures = [item for item in payload["attempts"] if item["status"] == "failed"]
    if failures:
        lines.extend(["## Incomplete calls", ""])
        for failure in failures:
            lines.append(f"- {inline(failure['trial'])} · {LABELS[failure['arm']]} · "
                         f"HTTP {inline(failure['invocation'].get('http_status'))} · {inline(failure['error'])}")
        lines.append("")


def markdown(bundle: dict, verification: dict) -> str:
    scope = bundle["manifest"]["scope"]
    lines = [
        "# RELAY audit report", "", f"**Scope** {inline(scope['kind'])} · {inline(scope.get('id', scope.get('protocol')))}", "",
        f"**Export digest** {bundle['head']}", "",
        f"**Independent replay** {verification['replays_verified']}/{verification['replays_checked']} "
        "captured verdicts and claim sets verified.", "",
        "An independently retained digest can verify this export. The local hash chain provides no proof of who produced it.", "",
    ]
    if scope["kind"] == "drill":
        lines.extend(["## Decision timeline", "", "| Time | Agent | Event | Outcome | Observed reason |",
                      "| --- | --- | --- | --- | --- |"])
        for entry in bundle["entries"]:
            event = entry["payload"]["event"]
            fields = ("timestamp", "agent", "action", "outcome", "rationale")
            lines.append("| " + " | ".join(inline(event[key]) for key in fields) + " |")
        lines.append("")
    for entry in bundle["entries"]:
        payload = entry["payload"]
        if payload["kind"] == "benchmark_summary":
            write_benchmark(lines, payload)
        if payload["kind"] == "benchmark_case":
            lines.extend([f"## Trial {inline(payload['trial'])}", ""])
            timings = payload["observation"].get("relay")
            if timings:
                lines.extend([f"Local audit time {inline(timings['audit_ms'])} ms.", ""])
            for model_call in payload["model_proposals"]:
                inv = model_call["invocation"]
                lines.append(f"- {LABELS[model_call['arm']]} proposed {inline(model_call['proposal']['option'])}. "
                             f"Request {inline(inv.get('request_id'))}. "
                             f"{inline(inv.get('total_tokens'))} tokens, {inline(inv.get('latency_ms'))} ms.")
            lines.append("")
        if payload["kind"] == "drill_event":
            event = payload["event"]
            if event["action"] == "compare_meko_knowledge":
                lines.extend(["## Meko retrieval comparison", ""])
                for change in (event.get("result") or {}).get("changes", []):
                    before, after = change.get("before") or {}, change.get("after") or {}
                    lines.append(f"- {inline(change['source_id'])} · {inline(change['status'])} · "
                                 f"{inline(before.get('content_version'))} → {inline(after.get('content_version'))}")
                lines.append("")
            data = event.get("accountability")
        else:
            data = payload.get("record")
        if comparison := payload.get("comparison"):
            lines.extend([f"**Recorded counterfactual** {inline(comparison['before_option'])} → "
                          f"{inline(comparison['after_option'])}. Fixed proposal {inline(comparison['held_proposal_fixed'])}. "
                          f"Policy changed {inline(comparison['policy_changed'])}. Evidence changed "
                          f"{inline(comparison['evidence_changed'])}.", ""])
        if data:
            write_decision(lines, data, "###" if scope["kind"] != "decision" else "##")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export")
    source = export.add_mutually_exclusive_group(required=True)
    source.add_argument("--decision")
    source.add_argument("--drill")
    source.add_argument("--benchmark", type=Path)
    export.add_argument("--output", type=Path, required=True, help="Stem for new .json and .md reports.")
    verify = commands.add_parser("verify")
    verify.add_argument("report", type=Path)
    verify.add_argument("--expect-head", help="A digest retained independently at export time.")
    args = parser.parse_args()
    try:
        if args.command == "verify":
            result = verify_bundle(read_json(args.report), args.expect_head)
            print(json.dumps(result, indent=2))
            return int(result["replays_checked"] != result["replays_verified"])
        if args.benchmark:
            bundle = benchmark_bundle(read_json(args.benchmark))
        else:
            store = Store(Settings().database_url.get_secret_value())
            bundle = decision_bundle(store, args.decision) if args.decision else drill_bundle(store, args.drill)
        check = verify_bundle(bundle)
        json_path, md_path = args.output.with_suffix(".json"), args.output.with_suffix(".md")
        if json_path.exists() or md_path.exists():
            raise ValueError("Choose a report stem with no existing .json or .md file.")
        text = markdown(bundle, check)
        with json_path.open("x", encoding="utf-8") as output:
            json.dump(bundle, output, indent=2)
        with md_path.open("x", encoding="utf-8") as output:
            output.write(text)
        print(json.dumps({"json": str(json_path), "markdown": str(md_path), "head": bundle["head"],
                          "replays_verified": check["replays_verified"]}))
        return int(check["replays_verified"] != check["replays_checked"])
    except (OSError, KeyError, TypeError, ValueError) as error:
        # Do not echo report fields or database credentials for malformed input.
        detail = str(error) if type(error) is ValueError and not isinstance(error, json.JSONDecodeError) else \
            "Could not read, create or verify this local report."
        print(detail, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
