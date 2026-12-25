"""Structured model calls. Credentials and provider bodies stay out of the audit log."""

import json
import re
from dataclasses import dataclass
from time import perf_counter
from typing import Protocol

import httpx
from pydantic import BaseModel

from relay.config import Settings
from relay.models import new_id

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/"
MODEL_PATTERN = re.compile(r"gemini-[a-z0-9][a-z0-9.-]{0,79}")
TOKEN_PATTERN = re.compile(r"(?i)(?:mko_tkn_[a-z0-9_-]+|AIza[a-z0-9_-]{20,}|(?:bearer|api[_ -]?key)\s*[:=]?\s+[a-z0-9_.-]{12,})")
SCHEMA_KEYS = {"type", "properties", "required", "additionalProperties", "items", "enum", "anyOf",
               "minItems", "maxItems"}


def sanitize(settings: Settings, text: str) -> str:
    for secret in (settings.llm_api_key, settings.meko_api_key, settings.database_url):
        if (value := secret.get_secret_value()).strip():
            text = text.replace(value, "[redacted]")
    return TOKEN_PATTERN.sub("[redacted]", text)


class LLMError(RuntimeError):
    def __init__(self, message: str, metadata: dict | None = None):
        super().__init__(message)
        self.metadata = metadata or {}


@dataclass
class ModelResult:
    output: BaseModel
    metadata: dict


class ModelProvider(Protocol):
    name: str
    model: str

    async def probe(self) -> dict: ...

    async def decide(self, system: str, data: dict, schema: type[BaseModel]) -> ModelResult: ...


def configuration_error(settings: Settings) -> str | None:
    if settings.missing_llm_settings:
        return "Set " + ", ".join(settings.missing_llm_settings) + " in the local server environment."
    if settings.llm_provider.strip().lower() != "gemini":
        return "LLM_PROVIDER must be gemini."
    if not MODEL_PATTERN.fullmatch(settings.llm_model):
        return "LLM_MODEL must be a Gemini model ID such as gemini-3.1-flash-lite."
    return None


def provider_for(settings: Settings) -> ModelProvider:
    if error := configuration_error(settings):
        raise LLMError(error)
    return GeminiProvider(settings)


def provider_schema(schema: dict) -> dict:
    definitions = schema.get("$defs", {})

    def project(field: dict) -> dict:
        if ref := field.get("$ref"):
            return project(definitions[ref.removeprefix("#/$defs/")])
        result = {key: value for key, value in field.items() if key in SCHEMA_KEYS}
        if "const" in field:
            result["enum"] = [field["const"]]
        if "properties" in result:
            result["properties"] = {name: project(value) for name, value in result["properties"].items()}
        if "items" in result:
            result["items"] = project(result["items"])
        if "anyOf" in result:
            choices = [project(choice) for choice in result.pop("anyOf")]
            if all(set(choice) == {"type", "enum"} and choice["type"] == "string" for choice in choices):
                return {"type": "string", "enum": [value for choice in choices for value in choice["enum"]]}
            result["anyOf"] = choices
        return result

    return project(schema)


def safe_count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


class GeminiProvider:
    name = "gemini"

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.model = settings.llm_model
        self.transport = transport

    async def request(self, method: str, path: str, metadata: dict, **kwargs) -> dict:
        started = perf_counter()
        try:
            async with httpx.AsyncClient(
                base_url=GEMINI_URL, headers={"x-goog-api-key": self.settings.llm_api_key.get_secret_value()},
                timeout=20, trust_env=False, follow_redirects=False, transport=self.transport,
            ) as http:
                response = await http.request(method, path, **kwargs)
            metadata["http_status"] = response.status_code
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            detail = {400: "Gemini rejected the request or its configuration.",
                      401: "Gemini rejected the API credentials.", 403: "Gemini denied access for this project.",
                      404: "Gemini did not find the configured model.",
                      429: "Gemini rate limit or quota was reached."}.get(status, "Gemini returned an HTTP error.")
            raise LLMError(detail, metadata) from None
        except (httpx.RequestError, ValueError):
            raise LLMError("Gemini transport was unavailable or returned invalid JSON.", metadata) from None
        finally:
            metadata["latency_ms"] = round((perf_counter() - started) * 1000, 2)
        if not isinstance(payload, dict):
            raise LLMError("Gemini returned an unexpected response.", metadata)
        return payload

    async def probe(self) -> dict:
        metadata = {"provider": self.name, "model": self.model, "request_id": new_id()}
        payload = await self.request("GET", f"models/{self.model}", metadata)
        methods = payload.get("supportedGenerationMethods")
        if payload.get("name") != f"models/{self.model}" or not isinstance(methods, list) or "generateContent" not in methods:
            raise LLMError("Gemini did not verify generation support for the configured model.", metadata)
        return {**metadata, "status": "available", "generation_method": "generateContent"}

    async def decide(self, system: str, data: dict, schema: type[BaseModel]) -> ModelResult:
        request_text = sanitize(self.settings, json.dumps(data, ensure_ascii=False))
        metadata = {"provider": self.name, "model": self.model, "request_id": new_id(),
                    "schema": schema.__name__, "input_characters": len(request_text), "max_output_tokens": 768}
        if len(request_text) > 18_000:
            raise LLMError("The reasoning input exceeded the configured size budget.", metadata)
        generation = {"responseMimeType": "application/json", "responseJsonSchema": provider_schema(schema.model_json_schema()),
                      "maxOutputTokens": 768}
        payload = await self.request("POST", f"models/{self.model}:generateContent", metadata, json={
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": request_text}]}],
            "generationConfig": generation,
        })
        for remote, local in (("responseId", "provider_response_id"), ("modelVersion", "model_version")):
            value = payload.get(remote)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._=-]{1,128}", value):
                metadata[local] = sanitize(self.settings, value)
        usage = payload.get("usageMetadata")
        if isinstance(usage, dict):
            for remote, local in (("promptTokenCount", "input_tokens"), ("candidatesTokenCount", "output_tokens"),
                                  ("thoughtsTokenCount", "reasoning_tokens"), ("totalTokenCount", "total_tokens")):
                if (count := safe_count(usage.get(remote))) is not None:
                    metadata[local] = count
        try:
            candidate, = payload["candidates"]
            if candidate["finishReason"] != "STOP":
                raise ValueError("generation incomplete")
            text = "".join(part["text"] for part in candidate["content"]["parts"] if not part.get("thought"))
            output = schema.model_validate_json(text)
        except (KeyError, TypeError, AttributeError, ValueError):
            raise LLMError("Gemini did not return a complete decision matching the required schema.", metadata) from None
        return ModelResult(output, metadata)
