"""Run a reproducible fixture campaign against the local API."""

import argparse
import json
import sys
from pathlib import Path

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="Write the campaign report to a new JSON file.")
    arguments = parser.parse_args()
    try:
        with httpx.Client(base_url="http://127.0.0.1:8000/api/", timeout=10, trust_env=False) as client:
            original = client.post("drills", json={"mode": "fixture"}).raise_for_status().json()
            if not original.get("learning"):
                raise RuntimeError("The baseline did not produce a correction to review.")
            print(f"Baseline {original['id']} ({original['status']}). {original['verdict']['reason']}")
            print(original["learning"]["text"])
            if input("Approve sharing this correction inside the synthetic campaign? [y/N] ").strip().lower() != "y":
                print("The proposal is still awaiting review.")
                return 0
            client.post(f"drills/{original['id']}/review", json={
                "reviewer": "Local demo reviewer", "decision": "approve", "approve_sharing": True,
            }).raise_for_status()
            retest = client.post(f"drills/{original['id']}/retest").raise_for_status().json()
            ids = (original["id"], retest["id"])
            reports = [client.get(f"drills/{drill_id}/report").raise_for_status().json() for drill_id in ids]
            for report in reports:
                print(f"{report['drill_id']} ({report['status']}). {report['explanation']}")
            print(f"Recorded {sum(len(report['decisions']) for report in reports)} audit events across both sessions.")
            if arguments.report:
                with arguments.report.open("x", encoding="utf-8") as destination:
                    json.dump({"mode": "fixture", "reports": reports}, destination, indent=2)
            return 0 if retest["status"] == "passed" else 1
    except (httpx.HTTPError, RuntimeError, OSError, EOFError) as error:
        print(f"Fixture demo stopped. {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
