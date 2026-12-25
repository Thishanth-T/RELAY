"""Meko Cloud MCP transport and safe response projections."""

import json
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import anyio
import httpx
from jsonschema.validators import validator_for
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, Tool
from pydantic import TypeAdapter, ValidationError

from relay.config import MEKO_CLOUD_URL, Settings
from relay.models import Identifier

REQUIRED_TOOLS = frozenset({
    "datapack_describe",
    "conversation_create",
    "conversation_add_message",
    "knowledgebase_search",
    "memory_add",
    "memory_get_by_id",
    "memory_promote",
    "artifact_put",
})
OPTIONAL_TOOLS = frozenset({
    "artifact_get",
    "conversation_get",
    "conversation_list",
    "knowledgebase_document_status",
    "knowledgebase_upload_document",
})
identifier = TypeAdapter(Identifier)
SAFE_TOOL_ERRORS = {
    "conversation_id_required": "Meko requires a stored conversation ID for this tool.",
    "datapack_id_required": "Meko requires a datapack ID.",
    "not_found": "Meko could not find the requested record in the configured datapack.",
    "forbidden": "Meko refused this operation for the configured credentials.",
    "unauthorized": "Meko rejected the configured credentials.",
    "free_tier_limit_reached": "Meko reported that the account's free-tier quota was reached.",
    "validation_error": "Meko rejected the submitted fields.",
}


class MekoError(RuntimeError):
    """Safe to record. Provider response bodies and request headers stay private."""


def as_id(value: Any, field: str) -> str:
    try:
        return identifier.validate_python(value)
    except ValidationError:
        raise MekoError(f"Meko did not return a valid {field}.") from None


def rows(payload: dict, field: str) -> list[dict]:
    result = payload.get(field)
    if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
        raise MekoError(f"Meko did not return a valid {field} list.")
    return result


def parse_result(result: CallToolResult) -> dict:
    payload = result.structuredContent
    if payload is None and len(result.content) == 1 and result.content[0].type == "text":
        try:
            payload = json.loads(result.content[0].text)
        except ValueError:
            if not result.isError:
                raise MekoError("Meko returned an unreadable tool result.") from None
    if isinstance(payload, dict):
        detail = payload.get("detail")
        error = payload.get("error") or (detail.get("error") if isinstance(detail, dict) else None)
        code = (error.get("code") or error.get("type")) if isinstance(error, dict) else error
        if isinstance(code, str) and code.lower() in SAFE_TOOL_ERRORS:
            raise MekoError(SAFE_TOOL_ERRORS[code.lower()])
        if error:
            raise MekoError("Meko reported a tool error. Check the datapack role, key scope and quotas.")
    if result.isError:
        raise MekoError("Meko rejected the tool call.")
    if not isinstance(payload, dict):
        raise MekoError("Meko returned an unsupported tool result.")
    return payload


class MekoSession:
    def __init__(self, session: ClientSession, datapack_id: str, tools: dict[str, Tool]):
        self.session = session
        self.datapack_id = datapack_id
        self.tools = tools

    async def call(self, name: str, **arguments: Any) -> dict:
        if name not in REQUIRED_TOOLS | OPTIONAL_TOOLS or name not in self.tools:
            raise MekoError(f"Meko does not advertise {name}.")
        schema = self.tools[name].inputSchema
        payload = {"datapack_id": self.datapack_id, **arguments}
        if "datapack_id" in arguments or not validator_for(schema)(schema).is_valid(payload):
            raise MekoError(f"The advertised {name} schema does not accept RELAY's request.")
        try:
            with anyio.fail_after(15):
                result = await self.session.call_tool(name, payload)
        except Exception:
            raise MekoError(f"Meko did not complete {name}.") from None
        return parse_result(result)

    async def setup_conversation(self) -> str:
        response = await self.call("conversation_create", agent_id="relay-setup",
                                   session_id="relay-fixture-setup-v1", title="RELAY fixture setup")
        return as_id(response.get("id"), "setup conversation ID")

    async def verify_datapack(self, conversation_id: str) -> str:
        response = await self.call("datapack_describe", conversation_id=conversation_id, include_status=True)
        datapack_id = as_id(response.get("datapack_id"), "datapack ID")
        if datapack_id != self.datapack_id:
            raise MekoError("Meko returned a datapack other than the configured datapack.")
        return datapack_id

    @property
    def amp_tools(self) -> list[str]:
        return sorted(name for name in self.tools if name.startswith("amp_"))


class MekoClient:
    def __init__(self, settings: Settings):
        self.settings = settings

    def configuration_error(self) -> str | None:
        if self.settings.missing_meko_settings:
            return "Set " + ", ".join(self.settings.missing_meko_settings) + " in the server environment."
        if self.settings.meko_mcp_url != MEKO_CLOUD_URL:
            return "MEKO_MCP_URL must be the official Meko Cloud MCP endpoint."
        if not self.settings.meko_api_key.get_secret_value().startswith("mko_tkn_"):
            return "MEKO_API_KEY must be a Meko Cloud user API key."
        try:
            as_id(self.settings.meko_datapack_id, "datapack ID")
        except MekoError:
            return "MEKO_DATAPACK_ID must be a valid datapack identifier."
        return None

    @asynccontextmanager
    async def connect(self):
        if error := self.configuration_error():
            raise MekoError(error)
        headers = {
            "Authorization": "Bearer " + self.settings.meko_api_key.get_secret_value(),
            "User-Agent": "RELAY/0.1 (Meko MCP)",
        }
        try:
            async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(12), trust_env=False) as http:
                async with streamable_http_client(self.settings.meko_mcp_url, http_client=http) as streams:
                    async with ClientSession(*streams[:2], read_timeout_seconds=timedelta(seconds=12)) as session:
                        tools: dict[str, Tool] = {}
                        with anyio.fail_after(15):
                            await session.initialize()
                            page = await session.list_tools()
                            tools.update({tool.name: tool for tool in page.tools})
                            for _ in range(10):
                                if not page.nextCursor:
                                    break
                                page = await session.list_tools(cursor=page.nextCursor)
                                tools.update({tool.name: tool for tool in page.tools})
                            if page.nextCursor:
                                raise MekoError("Meko's tool inventory exceeded the pagination limit.")
                        if missing := REQUIRED_TOOLS - tools.keys():
                            raise MekoError("Meko is missing required tools: " + ", ".join(sorted(missing)) + ".")
                        yield MekoSession(session, self.settings.meko_datapack_id, tools)
        except ExceptionGroup as error:
            # The MCP SDK runs its streams in nested task groups.
            while isinstance(error, ExceptionGroup) and len(error.exceptions) == 1:
                error = error.exceptions[0]
            if isinstance(error, MekoError):
                raise error from None
            raise MekoError("Meko MCP transport was unavailable.") from None
        except (TimeoutError, httpx.HTTPError):
            raise MekoError("Meko MCP transport was unavailable.") from None
