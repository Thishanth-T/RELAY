# Meko Cloud setup

1. Copy `.env.example` to a local `.env`. Use a dedicated datapack for the fixture so its test runbook, conversations, and promoted corrections are isolated from unrelated data.
2. Set `MEKO_API_KEY` to the user API key from Meko settings. Run the full flow as the datapack owner or a maintainer with the permissions needed to read, write, and promote.
3. Set `MEKO_DATAPACK_ID` to the ID shown in the datapack's Connect view. Set `MEKO_MCP_URL` to `https://mcp.mekodata.ai/mcp`.
4. Start RELAY and call `GET /api/settings/meko`, or run `.\.venv\Scripts\python.exe -m relay.live probe` from the repository root. The probe authenticates, lists the advertised tools, and creates or reuses a setup conversation before calling `datapack_describe`. Cloud required that conversation ID during live verification, even though the tool schema marked it optional. Promotion permissions are checked when publishing.

RELAY sends the key in the bearer authorization header on the Streamable HTTP transport, with a user agent and an explicit datapack ID on each call. The running adapter checks submitted arguments against the tool schemas discovered from Meko. [Meko connection guide](https://docs.mekodata.ai/use-meko/connect/) · [Meko MCP tool reference](https://docs.mekodata.ai/reference/mcp-server/)

## Live walkthrough

Send these requests from [the local API console](http://127.0.0.1:8000/docs) or your HTTP client.

1. Upload [release-runbook.md](../demo_fixture/release-runbook.md) in the datapack's knowledge tab and wait for indexing. Use `POST /api/meko/runbook-candidates` to discover IDs in authenticated search results containing the fixture marker. The lookup creates or reuses a Meko setup conversation. Select the document ID for the fixture you uploaded.
2. Send `POST /api/drills` with `{"mode":"meko","scenario":"missing-prerequisite","source_document_id":"<document ID>"}`. The first audit should show a database HTTP 503 with `schema_missing` if Discovery and Execution both found the approved runbook. A failed retrieval or connection is visible in the decision history.
3. Inspect `GET /api/drills/{id}/decisions` and the exact learning text on the drill. Approval moves that correction from private Meko memory into shared datapack knowledge visible to datapack members. Send `POST /api/drills/{id}/review` with `{"reviewer":"Your name","decision":"approve","approve_sharing":true}` after reviewing the text and sharing effect. Use `"decision":"reject"` to close the proposal instead.
4. Verify the learning status is `shared`. Then call `POST /api/drills/{id}/retest`. Inspect the new drill ID, the distinct Meko conversation IDs, the retrieved knowledge chunk and memory IDs, and the three new probe results. If shared search cannot find the correction, the attempt stays blocked. A subsequent retest creates another fresh session.
5. Open `GET /api/drills/{retest_id}/report` for a comparison with the original verdict. To deliberately save an artifact in Meko, call `POST /api/drills/{id}/artifacts/checkpoint` or `POST /api/drills/{id}/artifacts/report`. RELAY records the returned content hash.

If publication is still `approved` or `private_saved` after a connection failure, `POST /api/drills/{id}/publication` retries from that point. An interrupted `saving_private` or `promoting` stage needs a human to inspect the datapack. RELAY keeps the write intent and blocks replay in these states because the remote write may already have completed.

### Windows CLI

The CLI uses the same drill service and audit store as the API. `prepare-runbook` uploads only the bundled synthetic file to the configured datapack and waits for indexing. It also handles Meko's identical-file response. The review command displays the exact correction and requires typing `APPROVE`.

```powershell
.\.venv\Scripts\python.exe -m relay.live probe
.\.venv\Scripts\python.exe -m relay.live prepare-runbook
.\.venv\Scripts\python.exe -m relay.live start <document-id>
.\.venv\Scripts\python.exe -m relay.live review <baseline-id> --reviewer "Your name"
.\.venv\Scripts\python.exe -m relay.live retest <baseline-id>
.\.venv\Scripts\python.exe -m relay.live artifact <retest-id> report
.\.venv\Scripts\python.exe -m relay.live report <retest-id> --output .relay\new-live-report.json
```

## Integration details

| Context capability | What the live campaign verified |
| --- | --- |
| Conversations | Meko returned four baseline and three retest conversation IDs and accepted a turn for each. `conversation_get` returned the stored audit turn. |
| Memory | `memory_add` returned the private correction ID. `memory_get_by_id` returned that same ID before promotion. |
| Knowledge | Two baseline searches returned the approved runbook. Two fresh-session searches returned that runbook and the promoted memory chunk. |
| Learnings | `memory_promote` confirmed the requested memory ID after the user approved sharing the exact directive. |
| Artifacts | `artifact_put` stored the baseline checkpoint and retest report. Read-back used `artifact_get` and compared SHA-256 to the returned content hashes. |
| Decision traces | RELAY recorded 37 events with real Meko references and fixture observations. The stored Meko audit turns were read back. The full Meko portal trace view was outside this verification. |

Public MCP docs describe the tools. The open-source Meko response reference and Cloud Datapack API also document response shapes. RELAY validates the fields it uses and stops the affected step when it cannot validate the result. [Meko response reference](https://github.com/yugabyte/meko/blob/main/src/meko/docs/api.md) · [Cloud Datapack API](https://docs.mekodata.ai/reference/datapack-api/) · [Observability](https://docs.mekodata.ai/use-meko/observability/)

## Repeat the live checks

The tests run offline by default. `RELAY_LIVE_TESTS=1` opts in and missing credentials still cause a safe skip. Provide the indexed fixture document ID and existing retest ID to exercise retrieval, the stored health checks, and Meko artifact and conversation read-back. These tests reuse the setup conversation and do not approve or promote a learning.

```powershell
$env:RELAY_LIVE_TESTS = '1'
$env:RELAY_LIVE_DOCUMENT_ID = '<document-id>'
$env:RELAY_LIVE_DRILL_ID = '<retest-id>'
.\.venv\Scripts\python.exe -m pytest -q
```

## AMP PostgreSQL and model configuration

The live Cloud connection advertised no `amp_` tools, and the local environment had no `DATABASE_URL`. No AMP database connection could be tested without an existing reachable writer. The CLI's probe reports whether AMP tools are advertised and whether a writer URL is configured without printing that URL. RELAY's SQLite fixture results do not verify AMP. [Meko AMP setup](https://docs.mekodata.ai/use-meko/amp/) · [Meko AMP rollout notes](https://docs.mekodata.ai/whats-new/meko/v0.9.5/)

With an existing authorized AMP writer, set `DATABASE_URL` to its PostgreSQL connection string. RELAY creates its two application tables using those credentials. A separately managed PostgreSQL instance uses the same schema.

The verified Meko campaign used deterministic decisions. RELAY also supports explicit model reasoning through Gemini, using separate `LLM_PROVIDER`, `LLM_MODEL`, and `LLM_API_KEY` settings. The Gemini path still needs a live campaign. A subsequent Meko conversation read confirmed the saved audit turn and a Langfuse project reference. It exposed no individual trace ID or URL. See [model setup and limits](ARCHITECTURE.md#enable-and-verify-gemini).
