# RELAY

RELAY verifies AI decisions against captured evidence and versioned policy. It records what was proposed, what the evidence supported, why alternatives were rejected, and what would change the verdict. The Knowledge Fire Drill applies the same audit to release readiness. A reviewer can approve a validated correction and verify whether a fresh session can retrieve it and pass the checks.

## Start on Windows

From the repository root, use Python 3.12 or later. If you installed Python with uv and it is outside PATH, use the interpreter path printed by `uv python find` in place of `py -3`.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m relay
```

Open [the local API console](http://127.0.0.1:8000/docs). In a second terminal, run the synthetic campaign. It asks for a review before sharing the correction within that campaign.

```powershell
.\.venv\Scripts\python.exe -m relay.demo
```

The demo prints both drill IDs and the observed outcomes. Add `--report .relay\campaign.json` to export a new JSON file with the evidence from both sessions. The local application retains drill history under `.relay/` when using SQLite. Repository tests run with `.\.venv\Scripts\python.exe -m pytest`.

Run `.\.venv\Scripts\python.exe -m relay.audit_demo demo --output .relay\audit-demo-run.json` for 12 audited release and incident cases and two controlled counterfactuals. See the [audit and benchmark walkthrough](docs/ARCHITECTURE.md#run-the-audit-demo-and-benchmark).

## Benchmark and verify a local report

```powershell
.\.venv\Scripts\python.exe -m relay.benchmark offline --output .relay\accountability-offline-run.json
.\.venv\Scripts\python.exe -m relay.benchmark live --output .relay\accountability-live-run.json
.\.venv\Scripts\python.exe -m relay.audit_report export --benchmark .relay\accountability-live-run.json --output .relay\accountability-report
.\.venv\Scripts\python.exe -m relay.audit_report verify .relay\accountability-report.json
```

The offline command checks 36 frozen cases with scripted claims. The live command uses up to 20 Gemini calls and compares a normal prompt, a verification prompt, and RELAY auditing the verification proposal. The original four-case tie and the later three-arm results are documented separately. Export also accepts `--drill` or `--decision` with a stored ID. Use `--expect-head` with a digest saved independently of the report for stronger tamper detection. [Protocol and limits](docs/ARCHITECTURE.md#frozen-three-arm-benchmark) · [Measured results](docs/PROGRESS.md#frozen-benchmark-and-local-report-verification)

## Run with Meko Cloud

Copy `.env.example` to `.env`. Set `MEKO_API_KEY`, `MEKO_DATAPACK_ID`, and `MEKO_MCP_URL` only in the server environment. The first slice accepts the official Cloud MCP URL. See the [Meko setup and live walkthrough](docs/MEKO.md) for the required role, how to load the synthetic runbook, and the exact review and retest calls.

`DATABASE_URL` is optional. Use the connection string from an existing Meko AMP database or a PostgreSQL instance you manage. Leave it blank to use local SQLite. The original fixture walkthrough uses deterministic decisions. Explicit model reasoning uses the Gemini adapter and the three `LLM_*` settings. See [model setup](docs/ARCHITECTURE.md#enable-and-verify-gemini).

## Current scope

The application supports a local operator, synthetic audit cases, and the bounded release fixture. It includes frozen decision replay, evidence and policy counterfactuals, live Gemini and Meko operations, human review, and append-only reports. See [architecture and boundaries](docs/ARCHITECTURE.md), [rubric evidence](docs/RUBRIC.md), and [implementation progress](docs/PROGRESS.md).
