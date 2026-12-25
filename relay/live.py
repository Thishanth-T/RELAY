"""Operate the synthetic drill against the configured Meko Cloud datapack."""

import argparse
import asyncio
import base64
import json
import logging
import sys
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from relay.agents import RUNBOOK_MARKER
from relay.config import Settings
from relay.drills import RUNBOOK, DrillError, DrillService
from relay.llm import LLMError, provider_for
from relay.meko import MekoClient, MekoError, as_id, rows
from relay.models import Drill, ReviewRequest, StartRequest
from relay.store import Store


async def probe(meko: MekoClient) -> dict:
    async with meko.connect() as session:
        conversation_id = await session.setup_conversation()
        datapack_id = await session.verify_datapack(conversation_id)
        settings = meko.settings
        return {
            "datapack_id": datapack_id,
            "setup_conversation_id": conversation_id,
            "tools": sorted(session.tools),
            "amp_tools": session.amp_tools,
            "database_url_configured": bool(settings.database_url.get_secret_value()),
            "llm_settings_configured": {
                "LLM_PROVIDER": bool(settings.llm_provider),
                "LLM_MODEL": bool(settings.llm_model),
                "LLM_API_KEY": bool(settings.llm_api_key.get_secret_value()),
            },
        }


async def send_runbook(upload: dict, content: bytes) -> None:
    url, fields = upload.get("url"), upload.get("fields")
    if not isinstance(url, str) or not isinstance(fields, dict) or not fields:
        raise MekoError("Meko did not return a complete knowledge upload form.")
    target = urlsplit(url)
    if (target.scheme != "https" or not (target.hostname or "").endswith(".amazonaws.com")
            or target.username is not None or target.password is not None or target.netloc != target.hostname):
        raise MekoError("Meko did not return an expected HTTPS S3 upload target.")
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=20) as http:
            response = await http.post(url, data=fields, files={"file": (RUNBOOK.name, content, "text/markdown")})
            response.raise_for_status()
    except (httpx.HTTPError, TypeError):
        raise MekoError("Object storage did not confirm the runbook upload.") from None


async def prepare_runbook(meko: MekoClient) -> dict:
    content = RUNBOOK.read_bytes()
    async with meko.connect() as session:
        conversation_id = await session.setup_conversation()
        await session.verify_datapack(conversation_id)
        actor = {"agent_id": "relay-setup", "conversation_id": conversation_id}
        upload = await session.call(
            "knowledgebase_upload_document", **actor, filename=RUNBOOK.name, size=len(content),
            content_hash=sha256(content).hexdigest(), content_head_base64=base64.b64encode(content[:3072]).decode(),
        )
        key = upload.get("key")
        if not isinstance(key, str) or not key:
            raise MekoError("Meko did not return a knowledge document key.")
        reused = upload.get("already_uploaded") is True
        if not reused:
            await send_runbook(upload, content)
        for attempt in range(5):
            if attempt:
                await asyncio.sleep(10)
            status = await session.call("knowledgebase_document_status", **actor, document_key=key)
            state = status.get("state")
            if state == "completed":
                if status.get("document_id"):
                    document_id = as_id(status["document_id"], "runbook document ID")
                else:
                    result = await session.call("knowledgebase_search", **actor, query=RUNBOOK_MARKER, limit=10)
                    matches = {
                        as_id(hit.get("document_id"), "runbook document ID")
                        for hit in rows(result, "results")
                        if isinstance(hit.get("chunk_text"), str) and RUNBOOK_MARKER in hit["chunk_text"]
                    }
                    if len(matches) != 1:
                        raise MekoError("Meko did not identify a single indexed fixture runbook.")
                    document_id = matches.pop()
                return {"document_id": document_id, "index_state": state, "already_uploaded": reused,
                        "setup_conversation_id": conversation_id}
            if state not in ("awaiting_upload", "indexing"):
                raise MekoError("Meko did not finish indexing the fixture runbook.")
        raise MekoError("Meko is still indexing the fixture runbook. Check the knowledge tab before retrying.")


def print_result(value: dict) -> None:
    print(json.dumps(value, indent=2), flush=True)


def live_drill(service: DrillService, drill_id: str) -> Drill:
    drill = service.get(drill_id)
    if drill.mode != "meko":
        raise DrillError("Select a Meko-mode drill.")
    service.ensure_datapack(drill)
    return drill


async def execute(args: argparse.Namespace, settings: Settings) -> int:
    meko = MekoClient(settings)
    if args.command == "probe":
        print_result(await probe(meko))
        return 0
    if args.command == "probe-llm":
        print_result(await provider_for(settings).probe())
        return 0
    if args.command == "prepare-runbook":
        print_result(await prepare_runbook(meko))
        return 0

    store = Store(settings.database_url.get_secret_value())
    try:
        store.initialize()
    except Exception:
        raise DrillError("Could not initialize RELAY storage. Check DATABASE_URL and database permissions.") from None
    service = DrillService(store, meko)
    if args.command == "start":
        drill = await service.start(StartRequest(mode="meko", source_document_id=args.document_id,
                                                 source_document_ids=args.approved_document, reasoning=args.reasoning,
                                                 scenario=args.scenario))
    elif args.command == "resume":
        live_drill(service, args.drill_id)
        drill = await service.resume(args.drill_id)
    elif args.command == "review":
        drill = live_drill(service, args.drill_id)
        if not drill.learning or drill.learning.status != "pending_review":
            raise DrillError("There is no live correction awaiting review.")
        review = ReviewRequest(reviewer=args.reviewer, decision="approve", approve_sharing=True)
        print(drill.learning.text, flush=True)
        print("Promotion moves this private memory to shared knowledge visible to datapack members.", flush=True)
        if input("Type APPROVE to authorize this exact correction. ").strip() != "APPROVE":
            raise DrillError("Review is still pending.")
        drill = await service.review(args.drill_id, review)
    elif args.command == "retest":
        live_drill(service, args.drill_id)
        drill = await service.retest(args.drill_id)
    else:
        drill = live_drill(service, args.drill_id)
        if args.command == "compare-knowledge":
            print_result(await service.compare_knowledge(drill.id, args.approved_document))
            return 0
        if args.command == "inspect-tracing":
            conversation_id = drill.conversations.get("audit")
            if conversation_id is None:
                raise DrillError("The selected drill has no saved Meko audit conversation.")
            async with meko.connect() as session:
                await session.verify_datapack(await session.setup_conversation())
                conversation = await session.call("conversation_get", agent_id="relay-audit", conversation_id=conversation_id,
                                                  include_messages=True, limit=5)
                listing = await session.call("conversation_list", agent_id="relay-audit", conversation_id=conversation_id, limit=1)
                messages = rows(conversation, "messages")
                trace_fields = {"trace_id", "trace_url", "langfuse_trace_id", "langfuse_trace_url"}
                message_fields = set().union(*(message.keys() for message in messages))
                print_result({
                    "audit_conversation_id": as_id(conversation.get("id"), "audit conversation ID"),
                    "returned_requested_conversation": conversation.get("id") == conversation_id,
                    "saved_turns_read": len(messages), "native_trace_tools": sorted(name for name in session.tools if "trace" in name),
                    "native_trace_fields_present": sorted(trace_fields & (conversation.keys() | message_fields)),
                    "langfuse_project_reference_present": bool(listing.get("langfuse_project_id")),
                    "amp_tools": session.amp_tools, "database_url_configured": bool(settings.database_url.get_secret_value()),
                })
            return 0
        if args.command == "artifact":
            evidence = await service.upload_artifact(drill.id, args.kind)
            print_result(evidence.model_dump())
            return 0
        report = service.report(drill.id)
        if args.output:
            with args.output.open("x", encoding="utf-8") as file:
                json.dump(report, file, indent=2)
        else:
            print_result(report)
        return 0

    print_result(drill.model_dump(mode="json"))
    if args.command == "review":
        return 0 if drill.learning and drill.learning.status == "shared" else 1
    if args.command == "retest":
        return 0 if drill.status == "passed" else 1
    return 1 if drill.status == "interrupted" else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("probe")
    commands.add_parser("probe-llm")
    commands.add_parser("prepare-runbook")
    start = commands.add_parser("start")
    start.add_argument("document_id")
    start.add_argument("--approved-document", action="append", default=[])
    start.add_argument("--reasoning", choices=("deterministic", "model"), default="deterministic")
    start.add_argument("--scenario", default="missing-prerequisite")
    for name in ("resume", "review", "retest", "artifact", "report", "inspect-tracing", "compare-knowledge"):
        command = commands.add_parser(name)
        command.add_argument("drill_id")
        if name == "review":
            command.add_argument("--reviewer", required=True)
        if name == "artifact":
            command.add_argument("kind", choices=("checkpoint", "report"))
        if name == "report":
            command.add_argument("--output", type=Path)
        if name == "compare-knowledge":
            command.add_argument("--approved-document", action="append", default=[])
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        return asyncio.run(execute(args, Settings()))
    except (DrillError, MekoError, LLMError) as error:
        print(str(error), file=sys.stderr)
    except (ValidationError, ValueError, OSError, EOFError):
        print("The local live command could not complete. Check configuration, arguments and file access.",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
