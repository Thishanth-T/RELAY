# RELAY architecture

RELAY audits a proposed decision against captured evidence and a versioned policy. The proposal contains a public justification and structured claims. Each claim cites a specific source version. The independent auditor checks the asserted value, source currency, contradictory attestations, required evidence, and applicable policy. It records the available alternatives and their eligibility. Those reasons describe checks the auditor performed.

The API hosts an append-only decision history and a catalog of synthetic release and incident cases. The same evidence auditor is used in the Knowledge Fire Drill for execution authorization, readiness, correction validation, and publication. The fire drill serves a release page, a health endpoint, and an SQLite probe through isolated ASGI. Each attempt uses a fresh in-memory database.

| Agent | Input | Output |
| --- | --- | --- |
| Discovery | Workflow goal, scoped passages, and authorized action catalog | Structured decision and cited evidence |
| Execution | Fresh retrieval and trusted fixture action catalog | Independently proposed action, applied action ID, and timed probe evidence |
| Audit | Observed HTTP status codes and recognized response values | Readiness verdict, independent check results, and a concise reason |
| Learning | Audited failure, observations, and scoped context | A model-proposed action validated in a disposable fixture, followed by human review |

The allowlist covers fixed database preparations, service profiles, and console bundles. Inputs from models select named actions from this catalog. The fixture applies fixed SQL or in-memory state changes. A fresh attempt receives a new session and database. Audit requires all three observed checks to meet their expected values.

## Reasoning modes

`reasoning: "deterministic"` is the default for compatibility with the original drill. It uses the original fixture's directive rules and makes no model calls. `reasoning: "model"` requires an explicitly configured model and interrupts on provider errors. Discovery and Execution receive independently retrieved passages. Both must support the same action with quotes verified against the supplied passages. Meko mode restricts the corpus to the approved document IDs and, during a retest, the exact memory ID confirmed by promotion.

Retrieved text is provided as untrusted data, with a bounded number of excerpts and configured credential redaction. It cannot grant tools or change checks. Model outputs are validated with Pydantic after provider-side schema constraints. The execution gate checks approved evidence, workflow grants, and the action catalog independently of agreement between models. An initial gap diagnosis has read-only permission. Preparation becomes available for the authorized retest. Exact quotes verify provenance. The semantic reading of arbitrary runbook text still depends on the reasoners. For independent policy verification, RELAY uses structured attestations and actual observations.

Learning sees observed failures and the allowed catalog. An independent scratch run must pass every check before RELAY creates the proposal. That check leaves the baseline verdict unchanged, and the retest still reruns all checks. The shared correction describes the validated catalog action in plain language. Meko promotion requires review of that exact correction. A retest must retrieve and cite the approved memory and choose the validated action.

## Evidence and recovery

The store commits each drill checkpoint update and decision together. Decision rows are appended. Records retain the exact typed policy, current source versions, actual facts, model or operator proposal, and resulting findings. Model entries include the provider and model, local request ID, available provider response ID and token counts, HTTP status, latency, and short cited passages with content hashes. API keys, full prompts, provider bodies, and hidden model reasoning are excluded.

- `GET /api/audit/decisions/{id}/replay` independently rechecks the stored proposal and frozen snapshot under the recorded ruleset. Older drill audits without a frozen policy retain their legacy replay.
- `POST /api/audit/decisions/{id}/counterfactual/{case_id}` holds the proposal fixed, runs a different evidence or policy snapshot from the same objective, and stores a linked record. Tested results describe what changed the audit decision under controlled inputs. Hypothetical changes are suggestions awaiting evidence.
- `POST /api/drills/{id}/compare-knowledge` runs the recorded scoped Meko query again and compares content hashes. A supplied list of approved document IDs can select a revised source. Newly retrieved authorized memory is reported separately. Absence from a search result is not proof of deletion. The retrieval comparison does not change the verdict. An actual readiness comparison needs a new fixture run.
- `GET /api/drills/{id}/audit-replay` replays the frozen readiness audit. If Learning fails, the saved observations remain available and resume continues at Learning without re-executing the baseline.

Meko conversation creation uses a drill and agent-specific session ID. Saved turns use a repeatable seed. Private-memory creation and promotion each record a write intent before calling Meko. A crash or uncertain reply after that point requires checking the datapack before any further remote write. Resume and review are serialized within the supported single server worker.

## Boundaries and pending work

- The first slice is localhost-only and single-operator. Reviewer names are audit labels supplied by the operator. Accounts, roles, team administration, and general workflow authoring are pending.
- The only execution target is the bundled synthetic fixture. Owner absence and action authorization are simulated without changing real user permissions. Host shell and third-party repository execution are unsupported.
- The first slice uses the API console and CLI. The React investigation UI, dependency graph, and desktop and mobile browser checks are pending.
- Live Gemini and combined Gemini–Meko runs are verified. The audit demo uses scripted proposals. The historical four-case benchmark and the later frozen three-arm benchmark are separate live measurements. Both samples are too small to estimate production performance.
- The authenticated Meko Cloud campaign verified both attempts against one configured datapack. PostgreSQL still needs a test against an existing reachable AMP or PostgreSQL writer. The default test suite uses an explicit HTTP mock for cloud contract tests, and the opt-in tests use the real Cloud connection.

## Enable and verify Gemini

Set these values in the local `.env` with a Google AI Studio API key. The published model supports structured output and offers a free tier for eligible projects. Use synthetic or otherwise approved content. The free-tier terms cover how Google may use submitted content. [Gemini model and features](https://aistudio.google.com/docs/models/gemini-3.1-flash-lite) · [Pricing and data use](https://aistudio.google.com/docs/pricing#gemini-3.1-flash-lite)

```dotenv
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.1-flash-lite
LLM_API_KEY=<your Google AI Studio API key>
```

```powershell
.\.venv\Scripts\python.exe -m relay.live probe-llm
$env:RELAY_LLM_LIVE_TESTS = '1'
.\.venv\Scripts\python.exe -m pytest -q tests/test_llm_live.py
```

The primary opt-in case uses one model lookup and five generation calls when the retest passes. A retest with failed probes can make a sixth call to propose another correction. Set `RELAY_LLM_LIVE_CONTROLS=1` separately to include the three negative cases. Each attempt uses a maximum of three model decisions with up to 768 output tokens each and no automatic retry.

To run against the configured Meko datapack, call `POST /api/drills` with `mode: "meko"`, `reasoning: "model"`, and `source_document_ids` containing the approved fixture runbook IDs. `relay.live start <document-id> --reasoning model` provides the equivalent CLI entry point. Follow the [review and retest procedure](MEKO.md) for the resulting proposal.

## Run the audit demo and benchmark

```powershell
.\.venv\Scripts\python.exe -m relay.audit_demo demo --output .relay\audit-demo-run.json
.\.venv\Scripts\python.exe -m relay.audit_demo benchmark --repeat --output .relay\audit-benchmark-run.json
```

The demo runs 12 previously labelled synthetic cases and two controlled counterfactuals. The historical benchmark compares an ordinary Gemini proposal with RELAY’s audit of that exact proposal. It uses one request per case. `--repeat` makes one additional request per case to measure fresh-decision agreement. The newer protocol below adds a verification-prompted baseline. Native portal trace export remains unverified.

## Frozen three-arm benchmark

The version-one corpus contains 36 distinct synthetic snapshots across release, incident, support credit, workspace access, dataset export, and vendor-trial decisions. It covers valid decisions, contradictory policies and evidence, superseded source versions, absent facts, authorization failures, misleading retrieved prose, and ambiguous status. The independently authored labels, exact prompts, fixed sample, counterfactual pairs, failure rule, and metric definitions were locked before either evaluation path ran. The runner checks both content digests and keeps the labels out of model requests. The production auditing engine receives its usual snapshot and proposal types. [Corpus](../benchmarks/accountability-v1.json) · [Protocol](../benchmarks/protocol-v1.json) · [Frozen digests](../benchmarks/accountability-v1.lock.json)

The normal and verification-prompted arms receive the same Gemini model, schema, source information, and 768-token output ceiling. Both must explain decisions and cite facts. The verification prompt requests an explicit evidence and policy cross-check before finalizing. RELAY evaluates that exact verification-arm proposal with its deterministic gate. Sharing the proposal isolates the effect of the gate and avoids a third generation. Policy compliance and accuracy use the frozen labels. Unsupported claims and source traceability are scored against captured evidence. The proposer’s free text is shown as the proposer’s words and is outside that claim metric.

The live protocol caps generation at 20 attempts over eight primary cases and two repeats. It measures counterfactual validity on two preselected pairs of original and revised inputs. Both arms must be present for a case to count in a comparison. Failed calls are retained without retries or substitutions. The 36-case offline exercise feeds scripted claims into the policy engine and checks the independently labelled eligible set. It measures policy conformance without comparative model scores.

## Local export and independent verification

The report command writes a human-readable Markdown report and a machine-readable JSON bundle for a stored decision, a Knowledge Fire Drill timeline, or a live benchmark. The bundle retains available policy rules and versions, source references, captured facts, model proposals, audit findings and alternatives, and linked counterfactuals. The offline reference verifier reads that serialized contract and recomputes the disposition, effective option, and verified claim set without calling the runtime auditor, provider, Meko, or fixture.

An ordered SHA-256 hash chain binds the bundle’s manifest and records to its head. Verification detects a changed payload, missing or reordered entries, and a head mismatch. An expected head retained independently of the report protects against an editor rewriting the entire bundle and replacing its embedded digest. With only the embedded head, a fully rewritten and resealed bundle can appear consistent. The prototype does not authenticate issuers, certify timestamps, establish that upstream evidence was true or complete, or cover changes made before export. It verifies the replayed decision fields. The chain covers the wording of evidence and commentary. The Python canonicalizer defines this local format. JSON Canonicalization Scheme interoperability and independently witnessed transparency logs remain separate designs. [RFC 8785 on canonical JSON](https://www.rfc-editor.org/rfc/rfc8785) · [RFC 9162 on transparency logs](https://www.rfc-editor.org/rfc/rfc9162)
