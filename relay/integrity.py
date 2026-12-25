"""Deterministic local JSON digests and sequence verification."""

import json
from hashlib import sha256
from hmac import compare_digest

SCHEME = "relay-json-sha256-v1"


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value) -> str:
    return sha256(canonical(value)).hexdigest()


def seal(scope: dict, payloads: list[dict]) -> dict:
    manifest = {"scope": scope, "record_count": len(payloads)}
    previous = digest({"scheme": SCHEME, "manifest": manifest})
    entries = []
    for sequence, payload in enumerate(payloads, start=1):
        entry = {"sequence": sequence, "previous": previous, "payload": payload}
        previous = digest(entry)
        entries.append({**entry, "digest": previous})
    return {"scheme": SCHEME, "manifest": manifest, "entries": entries, "head": previous}


def verify_chain(report: dict, expected_head: str | None = None) -> dict:
    if set(report) != {"scheme", "manifest", "entries", "head"} or report.get("scheme") != SCHEME:
        raise ValueError("Unsupported report digest scheme.")
    manifest, entries = report["manifest"], report["entries"]
    if set(manifest) != {"scope", "record_count"} or type(manifest["record_count"]) is not int or manifest["record_count"] != len(entries):
        raise ValueError("The report record count does not match its manifest.")
    previous = digest({"scheme": SCHEME, "manifest": manifest})
    for sequence, entry in enumerate(entries, start=1):
        check = {"sequence": sequence, "previous": previous, "payload": entry["payload"]}
        if (set(entry) != {*check, "digest"} or type(entry["sequence"]) is not int or entry["sequence"] != sequence
                or entry["previous"] != previous or digest(check) != entry["digest"]):
            raise ValueError(f"Report chain mismatch at record {sequence}.")
        previous = entry["digest"]
    if previous != report["head"]:
        raise ValueError("Report head does not match its records.")
    if expected_head is not None and not compare_digest(previous, expected_head):
        raise ValueError("Report head does not match the independently retained digest.")
    return {"integrity_verified": True, "external_head_checked": expected_head is not None,
            "record_count": len(entries), "head": previous}
