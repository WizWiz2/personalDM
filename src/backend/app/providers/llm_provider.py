import asyncio
import hashlib
import json
import time
import weakref
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from copy import deepcopy
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ValidationError

from app.config import settings
from app.models.provider_config import ProviderConfigRead
from app.models.turn import ChatMessage
from app.providers.local_inference_queue import LocalInferenceQueueTimeout, local_inference_slot
from app.services.provider_request_timing import (
    TimedClient,
    local_span,
    measured_local,
    observe_event,
    validate_structured,
)

# One keep-alive client per event loop for model requests: a fresh client per call
# repaid the TLS handshake every time (~0.25 s against api.openai.com). Keyed by the
# client factory so a test that substitutes httpx.AsyncClient gets its own instance.
_MODEL_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Any, TimedClient]] = (
    weakref.WeakKeyDictionary()
)


@asynccontextmanager
async def model_client() -> AsyncIterator[TimedClient]:
    clients = _MODEL_CLIENTS.setdefault(asyncio.get_running_loop(), {})
    factory = httpx.AsyncClient
    client = clients.get(factory)
    if client is None:
        raw = factory(
            trust_env=False,
            timeout=httpx.Timeout(240.0, connect=10.0),
            limits=httpx.Limits(keepalive_expiry=30.0),
        )
        client = clients[factory] = TimedClient(await raw.__aenter__())
    yield client


async def close_model_clients() -> None:
    clients = _MODEL_CLIENTS.pop(asyncio.get_running_loop(), {})
    for client in clients.values():
        with suppress(Exception):
            await client._client.__aexit__(None, None, None)


_TYPED_SCHEMA_KEYS = {"type", "anyOf", "oneOf", "allOf", "$ref", "enum", "const"}


class LLMProviderError(RuntimeError):
    """Raised when a provider request cannot produce a usable model response."""


class LLMProviderSchemaError(LLMProviderError):
    """The provider rejected the schema before generation. Repeating it cannot help."""


class LLMProviderAuthenticationError(LLMProviderError):
    """Stored credentials require user repair before generation can resume."""


class LLMProviderTruncatedError(LLMProviderError):
    """Raised when a provider exhausts its output budget before finishing."""

    def __init__(self, message: str, partial_text: str = ""):
        super().__init__(message)
        self.partial_text = partial_text


class LLMProvider:
    """OpenAI-compatible client with a native Ollama fast path.

    Narrative requests stream. Explicit JSON requests use a non-streaming structured
    transport with adaptive output budgets. Ollama is called through ``/api/chat`` so
    ``think=false`` and ``format=json`` are applied by the native API instead of being
    silently ignored by an OpenAI compatibility shim.
    """

    PROMPT_CACHE_HEAD_CHARS = 2000
    COMPLETE_ENDINGS = (".", "!", "?", "…", ":", ";", "»", '"', "'", ")", "]", "}", "*")
    JSON_MARKERS = (
        "верни только json",
        "верни один json",
        "верни ровно один json",
        "return exactly one json",
        "return only json",
        "return one json",
    )
    TRUNCATION_REASONS = {"length", "max_tokens", "max_token", "limit"}

    def __init__(self):
        self.last_telemetry: dict[str, Any] = {}
        # Receives raw structured-answer deltas as (delta, stream number); each new stream (a JSON
        # repair attempt, a router fallback) gets the next number, so a consumer can stay on one.
        self.json_delta_sink: Callable[[str, int], None] | None = None
        self._json_streams = 0

    @staticmethod
    def _content_to_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    text = item.get("text") or item.get("content")
                    if isinstance(text, str):
                        parts.append(text)
            return "".join(parts)
        return ""

    @classmethod
    def _extract_content(cls, data: dict) -> str:
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            choice = choices[0] or {}
            delta = choice.get("delta") or {}
            text = cls._content_to_text(delta.get("content"))
            if text:
                return text
            message = choice.get("message") or {}
            text = cls._content_to_text(message.get("content"))
            if text:
                return text
            text = cls._content_to_text(choice.get("text"))
            if text:
                return text

        message = data.get("message")
        if isinstance(message, dict):
            text = cls._content_to_text(message.get("content"))
            if text:
                return text

        for key in ("response", "content", "text"):
            text = cls._content_to_text(data.get(key))
            if text:
                return text
        return ""

    @classmethod
    def _reasoning_characters(cls, data: dict) -> int:
        """Count hidden reasoning for diagnostics without exposing it."""
        total = 0
        candidates: list[Any] = [data.get("thinking"), data.get("reasoning")]
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            choice = choices[0] or {}
            delta = choice.get("delta") or {}
            message = choice.get("message") or {}
            candidates.extend(
                [
                    delta.get("reasoning_content"),
                    delta.get("thinking"),
                    message.get("reasoning_content"),
                    message.get("thinking"),
                ]
            )
        message = data.get("message")
        if isinstance(message, dict):
            candidates.extend(
                [
                    message.get("thinking"),
                    message.get("reasoning"),
                    message.get("reasoning_content"),
                ]
            )
        for value in candidates:
            total += len(cls._content_to_text(value))
        return total

    @staticmethod
    def _extract_finish_reason(data: dict) -> str | None:
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            reason = (choices[0] or {}).get("finish_reason")
            if reason:
                return str(reason)
        reason = data.get("done_reason")
        if reason:
            return str(reason)
        if data.get("done") is True:
            return "stop"
        return None

    @staticmethod
    def _extract_usage(data: dict) -> dict[str, Any]:
        usage = data.get("usage")
        if isinstance(usage, dict):
            result: dict[str, Any] = {}
            for key, value in usage.items():
                if isinstance(value, (int, float)):
                    result[key] = int(value)
                elif isinstance(value, dict):
                    details = {
                        detail_key: int(detail_value)
                        for detail_key, detail_value in value.items()
                        if isinstance(detail_value, (int, float))
                    }
                    if details:
                        result[key] = details
            return result
        result: dict[str, Any] = {}
        if isinstance(data.get("prompt_eval_count"), int):
            result["prompt_tokens"] = data["prompt_eval_count"]
        if isinstance(data.get("eval_count"), int):
            result["completion_tokens"] = data["eval_count"]
        if result:
            result["total_tokens"] = sum(
                value for value in result.values() if isinstance(value, int)
            )
        return result

    @staticmethod
    def _is_ollama(base_url: str) -> bool:
        parsed = urlparse(base_url)
        hostname = (parsed.hostname or "").casefold()
        return parsed.port == 11434 or "ollama" in hostname

    @staticmethod
    def _ollama_native_url(base_url: str) -> str:
        parsed = urlparse(base_url)
        scheme = parsed.scheme or "http"
        netloc = parsed.netloc or parsed.path.split("/", 1)[0]
        return f"{scheme}://{netloc}/api/chat"

    @staticmethod
    def _ollama_options(
        config: ProviderConfigRead,
        num_predict: int,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        """Keep Ollama's real context window aligned with the application budget."""
        options: dict[str, Any] = {
            "num_ctx": int(config.context_window),
            "num_predict": num_predict,
        }
        if temperature is not None:
            options["temperature"] = temperature
        return options

    @classmethod
    def _looks_complete(cls, text: str) -> bool:
        clean = text.rstrip()
        if len(clean) < 20:
            return False
        return clean.endswith(cls.COMPLETE_ENDINGS)

    @classmethod
    def _expects_json(cls, messages: list[ChatMessage]) -> bool:
        text = "\n".join(message.content for message in messages).casefold()
        return any(marker in text for marker in cls.JSON_MARKERS)

    @staticmethod
    @measured_local("response.json_decode")
    def _parse_json_object(text: str) -> dict[str, Any]:
        clean = text.strip()
        if clean.startswith("```"):
            lines = clean.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            clean = "\n".join(lines).strip()
        try:
            value = json.loads(clean)
            if isinstance(value, dict):
                return value
        except Exception:
            pass

        start = clean.find("{")
        if start < 0:
            raise LLMProviderError("structured response does not contain a JSON object")
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(clean)):
            char = clean[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(clean[start : index + 1])
                    except json.JSONDecodeError as exc:
                        raise LLMProviderError(
                            f"structured response contains invalid JSON: {exc}"
                        ) from exc
                    if not isinstance(value, dict):
                        raise LLMProviderError("structured response JSON is not an object")
                    return value
        raise LLMProviderError("structured response contains incomplete JSON")

    @staticmethod
    def _messages_payload(messages: list[ChatMessage]) -> list[dict[str, str]]:
        return [{"role": message.role, "content": message.content} for message in messages]

    @classmethod
    def _compact_schema(cls, schema: dict[str, Any]) -> dict[str, Any]:
        """Keep decoding constraints, omit presentation metadata and close model objects.

        Field names inside properties/$defs are data: a field named `title` or `default`
        must survive. Open dictionaries keep their explicit additionalProperties schema.
        """
        result = {}
        for key, value in schema.items():
            if key in {"title", "default", "examples"}:
                continue
            if key in {"properties", "$defs", "definitions"}:
                value = {name: cls._compact_schema(item) for name, item in value.items()}
            elif isinstance(value, dict):
                value = cls._compact_schema(value)
            elif isinstance(value, list):
                value = [cls._compact_schema(item) if isinstance(item, dict) else item
                         for item in value]
            result[key] = value
        if result.get("type") == "object" and "properties" in result:
            result.setdefault("additionalProperties", False)
            # A property with one possible value (null, []) is not a choice: never make the model
            # write it. Its model default fills it on validation.
            fixed = {name for name, item in result["properties"].items()
                     if item == {"type": "null"} or item.get("type") == "array" and item.get("maxItems") == 0}
            result["properties"] = {k: v for k, v in result["properties"].items() if k not in fixed}
            if "required" in result:
                result["required"] = [name for name in result["required"] if name not in fixed]
        # Fixed empty channels can leave large orphaned Pydantic definitions.
        # Follow references from the actual root, including recursive definitions.
        if "$defs" in result:
            definitions = result.pop("$defs")
            reachable = set()
            pending = [result]
            while pending:
                node = pending.pop()
                if isinstance(node, list):
                    pending.extend(node)
                elif isinstance(node, dict):
                    pending.extend(node.values())
                    ref = node.get("$ref")
                    if isinstance(ref, str) and ref.startswith("#/$defs/"):
                        name = ref.split("/")[2].replace("~1", "/").replace("~0", "~")
                        if name in definitions and name not in reachable:
                            reachable.add(name)
                            pending.append(definitions[name])
            if reachable:
                result["$defs"] = {k: v for k, v in definitions.items() if k in reachable}
        return result

    @classmethod
    def _strict_schema(cls, schema: Any) -> Any:
        """Strict decoding: closed objects with every property required (ValueError if open)."""
        if isinstance(schema, list):
            return [cls._strict_schema(item) for item in schema]
        if not isinstance(schema, dict):
            return schema
        result = {key: cls._strict_schema(value) for key, value in schema.items()}
        # A node that names no type is refused by the provider with HTTP 400 (QA-413 D-1).
        for node in [*result.get("properties", {}).values(), result.get("items")]:
            if isinstance(node, dict) and not _TYPED_SCHEMA_KEYS & node.keys():
                raise ValueError("strict decoding cannot express an untyped value")
        if result.get("type") == "object":
            if result.get("additionalProperties") is not False:
                raise ValueError("strict decoding cannot express an open object")
            result["required"] = list(result["properties"])
        return result

    @classmethod
    def _schema_outline(cls, schema: dict[str, Any]) -> dict[str, Any]:
        """Model-visible field shapes; the native decoder owns numeric bounds/closed objects."""
        constraints = {"description", "minLength", "maxLength", "minItems", "maxItems",
                       "minimum", "maximum", "additionalProperties", "format"}
        result = {}
        for key, value in schema.items():
            if key in constraints:
                continue
            if key in {"properties", "$defs", "definitions"}:
                value = {name: cls._schema_outline(item) for name, item in value.items()}
            elif isinstance(value, dict):
                value = cls._schema_outline(value)
            elif isinstance(value, list):
                value = [cls._schema_outline(item) if isinstance(item, dict) else item
                         for item in value]
            result[key] = value
        return result

    @staticmethod
    def _repair_instruction(
        error: Exception | str | None = None,
        previous_response: str = "",
    ) -> dict[str, str]:
        parts = [
            "Не рассуждай вслух. Верни только один короткий валидный JSON-объект "
            "строго по заданной схеме. Не используй markdown и пояснения."
        ]
        if error:
            error_text = str(error)
            parts.append(f"Ошибка предыдущего ответа: {error_text[:1800]}")
            if "completed inventory steps require item_id and inventory_operation" in error_text:
                parts.append(
                    "Для каждого action_sequence step выбери ровно один вариант: обычное действие "
                    "с item_id=null, inventory_operation=null, inventory_target_id=null; либо "
                    "action_type=inventory с item_id и inventory_operation. Частичный inventory "
                    "payload недопустим; для give также нужен inventory_target_id."
                )
            if "auto-success steps require a concrete observable_outcome" in error_text:
                parts.append(
                    "Для каждого action_sequence step с resolution=auto_success укажи короткий "
                    "фактический observable_outcome, описывающий именно результат этого шага. "
                    "Если это обычный вопрос/диалог, не создавай искусственный action step: "
                    "удали такой step и перенеси текущий обмен в typed response ownership и "
                    "observable_consequences/character_beats. Для структурного действия "
                    "сохрани сам шаг и заполни observable_outcome; не оставляй его null."
                )
        previous = previous_response.strip()
        if previous:
            parts.append(
                "Предыдущий ответ, который нужно исправить, а не расширять:\n"
                + previous[:4000]
            )
        return {"role": "user", "content": "\n\n".join(parts)}

    @staticmethod
    def _sanitize_partial_planner_inventory(payload: object, response_model) -> object:
        """Remove only impossible optional inventory metadata from a planner wire payload.

        Small local models occasionally attach a lone item reference to an ordinary interaction.
        The domain model intentionally rejects that partial representation. At the transport
        boundary it is safe to discard the incomplete optional metadata when no inventory operation
        or target was supplied; a real inventory action must still carry its complete typed fields.
        """
        if getattr(response_model, "__name__", "") != "CoordinatedTurnPlan":
            return payload

        def visit(value):
            if isinstance(value, list):
                return [visit(item) for item in value]
            if not isinstance(value, dict):
                return value
            result = {key: visit(item) for key, item in value.items()}
            if (
                result.get("action_type") == "interaction"
                and result.get("inventory_operation") is None
                and result.get("inventory_target_id") is None
                and result.get("item_id") is not None
            ):
                result["item_id"] = None
            return result

        return visit(payload)

    @staticmethod
    def _adaptive_budget(base: int, attempt: int) -> int:
        if attempt <= 1:
            return base
        ceiling = max(base, int(settings.LLM_CONTEXT_WINDOW * 0.5))
        return min(ceiling, max(base + 512, base * 2))

    @staticmethod
    def _completion_tokens(usage: dict[str, int]) -> int:
        return int(
            usage.get("completion_tokens")
            or usage.get("output_tokens")
            or usage.get("eval_count")
            or 0
        )

    @classmethod
    def _budget_exhausted(
        cls,
        finish_reason: str | None,
        usage: dict[str, int],
        budget: int,
    ) -> bool:
        """True only when generation actually hit the completion ceiling.

        Providers (especially Ollama) sometimes report finish_reason=length on a
        short, complete answer after context pressure. Trust usage near the
        requested budget; without usage, do not treat a bare length stop as
        exhausted — unfinished mid-sentence text is caught by _looks_complete.
        """
        completion_tokens = cls._completion_tokens(usage)
        near_budget = bool(
            completion_tokens and completion_tokens >= max(1, int(budget * 0.97))
        )
        reason = (finish_reason or "").casefold()
        if reason in cls.TRUNCATION_REASONS:
            if completion_tokens:
                return near_budget
            return False
        return near_budget

    @staticmethod
    def _openai_no_reasoning_payload(payload: dict[str, Any]) -> dict[str, Any]:
        result = deepcopy(payload)
        result["reasoning_effort"] = "none"
        result["chat_template_kwargs"] = {"enable_thinking": False}
        return result

    @staticmethod
    def _openai_compat_variants(payload: dict[str, Any]) -> list[dict[str, Any]]:
        variants = [deepcopy(payload)]
        for key in ("reasoning_effort", "chat_template_kwargs", "response_format"):
            previous = deepcopy(variants[-1])
            previous.pop(key, None)
            if previous not in variants:
                variants.append(previous)
        return variants

    async def _post_openai_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> tuple[httpx.Response, dict[str, Any]]:
        last_response: httpx.Response | None = None
        candidate = payload
        for candidate in self._openai_compat_variants(payload):
            response = await client.post(url, headers=headers, json=candidate)
            last_response = response
            if response.status_code != 400:
                return response, candidate
        assert last_response is not None
        return last_response, candidate

    @staticmethod
    def _responses_input(messages: list[dict[str, str]]) -> list[dict[str, str]]:
        """Translate chat-style history to stateless Responses API input.

        Token-sharing preview rejects explicit system items, while developer messages
        are supported. PersonalDM already owns conversation state, so every request
        carries the complete compiled context instead of relying on stored responses.
        """
        result: list[dict[str, str]] = []
        for message in messages:
            role = "developer" if message.get("role") == "system" else message.get("role", "user")
            result.append({"role": role, "content": message.get("content", "")})
        return result

    @staticmethod
    def _prompt_cache_key(config: ProviderConfigRead, messages: list[dict[str, str]]) -> str:
        """Route requests sharing a stable prompt head to the same prompt cache.

        Every prompt starts with its stable block (rules, master, catalogs); volatile scene
        state follows it. The head of the first message therefore identifies the prompt family.
        """
        head = messages[0].get("content", "")[: LLMProvider.PROMPT_CACHE_HEAD_CHARS] if messages else ""
        digest = hashlib.sha256(f"{config.model_name}\n{head}".encode()).hexdigest()
        return f"pdm-{digest[:32]}"

    @classmethod
    def _responses_payload(
        cls,
        config: ProviderConfigRead,
        messages: list[dict[str, str]],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": config.model_name,
            "input": cls._responses_input(messages),
            "stream": True,
            "store": False,
            "prompt_cache_key": cls._prompt_cache_key(config, messages),
        }
        if settings.LLM_REASONING_EFFORT:
            payload["reasoning"] = {"effort": settings.LLM_REASONING_EFFORT}
        return payload

    @staticmethod
    def _responses_usage(data: dict[str, Any]) -> dict[str, Any]:
        response = data.get("response")
        if not isinstance(response, dict):
            return {}
        usage = response.get("usage")
        if not isinstance(usage, dict):
            return {}
        result: dict[str, Any] = {}
        for key, value in usage.items():
            if isinstance(value, (int, float)):
                result[key] = int(value)
            elif isinstance(value, dict):
                details = {
                    detail_key: int(detail_value)
                    for detail_key, detail_value in value.items()
                    if isinstance(detail_value, (int, float))
                }
                if details:
                    result[key] = details
        return result

    @staticmethod
    def _responses_error(data: dict[str, Any]) -> str | None:
        event_type = str(data.get("type") or "")
        if event_type not in {"error", "response.failed", "response.incomplete"}:
            return None
        candidate = data.get("error")
        if candidate is None and isinstance(data.get("response"), dict):
            candidate = data["response"].get("error")
        if isinstance(candidate, dict):
            code = candidate.get("code")
            message = candidate.get("message") or candidate.get("type") or candidate
            return f"{code}: {message}" if code else str(message)
        return str(candidate or event_type)

    async def _collect_chatgpt_response(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> tuple[str, dict[str, int], int]:
        parts: list[str] = []
        usage: dict[str, int] = {}
        frames = 0
        completed = False
        self._json_streams += 1
        stream_number = self._json_streams
        async for data in self._stream_once(client, url, headers, payload):
            if data.get("_malformed"):
                continue
            frames += 1
            error = self._responses_error(data)
            if error:
                raise LLMProviderError(f"ChatGPT plan response failed: {error}")
            event_type = str(data.get("type") or "")
            if event_type == "response.output_text.delta":
                delta = data.get("delta")
                if isinstance(delta, str):
                    parts.append(delta)
                    if self.json_delta_sink is not None:
                        self.json_delta_sink(delta, stream_number)
            elif event_type == "response.completed":
                completed = True
                usage = self._responses_usage(data) or usage
        if not completed:
            raise LLMProviderError("ChatGPT plan stream ended before response.completed")
        return "".join(parts), usage, frames

    async def _generate_json_chatgpt(
        self,
        messages: list[ChatMessage],
        config: ProviderConfigRead,
        api_key: str | None,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        response_model: type[BaseModel] | None = None,
    ) -> dict[str, Any]:
        if not api_key:
            raise LLMProviderError("ChatGPT plan OAuth token is missing")
        url = f"{config.base_url.rstrip('/')}/responses"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        with local_span("request.prepare"):
            base_messages = self._messages_payload(messages)
            original_schema = response_model.model_json_schema() if response_model else None
            response_schema = self._compact_schema(original_schema) if original_schema else None
            text_format = None
            if response_schema:
                compact_text = json.dumps(response_schema, ensure_ascii=False, separators=(",", ":"))
                with suppress(ValueError):  # an open dictionary stays prompt-only
                    text_format = {"type": "json_schema", "name": response_model.__name__[:64],
                                   "schema": self._strict_schema(response_schema), "strict": True}
                    compact_text = "(the strict response format of this request)"  # sent once, not twice
                for message in base_messages:
                    for ascii_only in (False, True):
                        message["content"] = message["content"].replace(
                            json.dumps(original_schema, ensure_ascii=ascii_only), compact_text,
                        )

        started = time.monotonic()
        last_error: Exception | None = None
        last_raw_text = ""
        attempts: list[dict[str, Any]] = []
        async with model_client() as client:
            for attempt in range(1, 4):
                request_messages = list(base_messages)
                if attempt > 1:
                    request_messages.append(self._repair_instruction(last_error, last_raw_text))
                payload = self._responses_payload(config, request_messages)
                if text_format:
                    payload["text"] = {"format": text_format}
                attempt_started = time.monotonic()
                usage = None
                try:
                    raw_text, usage, frames = await self._collect_chatgpt_response(
                        client, url, headers, payload
                    )
                    if not raw_text.strip():
                        raise LLMProviderError("ChatGPT plan returned no structured text")
                    last_raw_text = raw_text
                    parsed = self._parse_json_object(raw_text)
                    if response_model is not None:
                        try:
                            try:
                                parsed = validate_structured(response_model, parsed)
                            except ValidationError:
                                sanitized = self._sanitize_partial_planner_inventory(
                                    parsed, response_model
                                )
                                if sanitized is parsed:
                                    raise
                                parsed = validate_structured(response_model, sanitized)
                        except ValidationError as exc:
                            raise LLMProviderError(
                                f"structured response failed {response_model.__name__} validation: {exc}"
                            ) from exc
                    metric = {
                        "attempt": attempt,
                        "status": "completed",
                        "usage": usage,
                        "parsed_frames": frames,
                        "response_characters": len(raw_text),
                        "duration_ms": round((time.monotonic() - attempt_started) * 1000),
                    }
                    attempts.append(metric)
                    self.last_telemetry = {
                        "model": config.model_name,
                        "url": url,
                        "status": "completed",
                        "control_plane": True,
                        "transport": "chatgpt_responses",
                        "attempt": attempt,
                        "attempts": attempts,
                        "usage": usage,
                        "response_characters": len(raw_text),
                        "requested_max_tokens": max_tokens,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    }
                    return parsed
                except (httpx.RequestError, LLMProviderError, json.JSONDecodeError) as exc:
                    last_error = exc
                    attempts.append(
                        {
                            "attempt": attempt,
                            **({"usage": usage} if usage else {}),
                            "status": "error",
                            "error": str(exc),
                            "duration_ms": round((time.monotonic() - attempt_started) * 1000),
                        }
                    )
                    if isinstance(exc, LLMProviderSchemaError):
                        break
                    lowered = str(exc).casefold()
                    if "usage_limit" in lowered or "rate_limit" in lowered or "429" in lowered:
                        break

        self.last_telemetry = {
            "model": config.model_name,
            "url": url,
            "status": "structured_error",
            "transport": "chatgpt_responses",
            "error": str(last_error or "unknown structured response error"),
            "attempts": attempts,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
        raise LLMProviderError(f"Failed to obtain valid JSON: {last_error}")

    async def _generate_stream_chatgpt(
        self,
        messages: list[ChatMessage],
        config: ProviderConfigRead,
        api_key: str | None,
    ) -> AsyncIterator[str]:
        if not api_key:
            raise LLMProviderError("ChatGPT plan OAuth token is missing")
        url = f"{config.base_url.rstrip('/')}/responses"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        with local_span("request.prepare"):
            payload = self._responses_payload(config, self._messages_payload(messages))
        started = time.monotonic()
        parts: list[str] = []
        usage: dict[str, int] = {}
        frames = 0
        completed = False
        try:
            async with model_client() as client:
                async for data in self._stream_once(client, url, headers, payload):
                    if data.get("_malformed"):
                        continue
                    frames += 1
                    error = self._responses_error(data)
                    if error:
                        raise LLMProviderError(f"ChatGPT plan response failed: {error}")
                    event_type = str(data.get("type") or "")
                    if event_type == "response.output_text.delta":
                        delta = data.get("delta")
                        if isinstance(delta, str):
                            parts.append(delta)
                            yield delta
                    elif event_type == "response.completed":
                        completed = True
                        usage = self._responses_usage(data) or usage
        except httpx.RequestError as exc:
            raise LLMProviderError(f"Failed to reach ChatGPT plan endpoint: {exc}") from exc
        finally:
            output = "".join(parts)
            self.last_telemetry = {
                "model": config.model_name,
                "url": url,
                "status": "completed" if completed else "provider_error",
                "transport": "chatgpt_responses",
                "usage": usage,
                "parsed_frames": frames,
                "response_characters": len(output),
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
        if not completed:
            raise LLMProviderError("ChatGPT plan stream ended before response.completed")
        if not parts:
            raise LLMProviderError("ChatGPT plan completed without usable text")

    async def generate_json(
        self,
        messages: list[ChatMessage],
        config: ProviderConfigRead,
        api_key: str | None = None,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        response_model: type[BaseModel] | None = None,
    ) -> dict[str, Any]:
        """Return one schema-validated JSON object with adaptive budget and repair."""
        if getattr(config, "provider_kind", "openai_compatible") == "chatgpt":
            return await self._generate_json_chatgpt(
                messages,
                config,
                api_key,
                max_tokens=max_tokens,
                temperature=temperature,
                response_model=response_model,
            )
        is_ollama = self._is_ollama(config.base_url)
        url = (
            self._ollama_native_url(config.base_url)
            if is_ollama
            else f"{config.base_url.rstrip('/')}/chat/completions"
        )
        headers = {"Content-Type": "application/json"}
        if api_key and not is_ollama:
            headers["Authorization"] = f"Bearer {api_key}"

        base_budget = max_tokens or settings.CONTROL_RESPONSE_RESERVE_TOKENS
        with local_span("request.prepare"):
            base_messages = self._messages_payload(messages)
            original_schema = response_model.model_json_schema() if response_model else None
            response_schema = self._compact_schema(original_schema) if original_schema else None
            if original_schema:
                # Callers expose the schema in text because native `format` is a decoder constraint,
                # not model-visible instructions. Replace that copy with the same compact contract.
                prompt_schema = self._schema_outline(response_schema) if is_ollama else response_schema
                compact_text = json.dumps(prompt_schema, ensure_ascii=False, separators=(",", ":"))
                for message in base_messages:
                    for ascii_only in (False, True):
                        message["content"] = message["content"].replace(
                            json.dumps(original_schema, ensure_ascii=ascii_only), compact_text,
                        )
        started = time.monotonic()
        last_error: Exception | None = None
        last_raw_text = ""
        attempt_telemetry: list[dict[str, Any]] = []
        needs_more_output = False
        from app.services.base_context_compiler import count_tokens

        async with model_client() as client:
            for attempt in range(1, 4):
                # More tokens help a truncated JSON object, not a semantically rejected one.
                # Doubling every validation retry used to extend inference while evicting the
                # very grounding instructions needed to repair the result from small contexts.
                budget = self._adaptive_budget(base_budget, attempt) if needs_more_output else base_budget
                request_messages = list(base_messages)
                if attempt > 1:
                    repair = self._repair_instruction(last_error, last_raw_text)
                    base_tokens = sum(count_tokens(item["content"]) + 4 for item in base_messages)
                    if base_tokens + count_tokens(repair["content"]) + budget > config.context_window:
                        # A rejected answer is disposable. Repeating its entire body must not
                        # push frozen actions and authoritative evidence out of the control window.
                        repair = self._repair_instruction(last_error)
                    request_messages.append(repair)

                prompt_estimate = sum(count_tokens(item["content"]) + 4
                                      for item in request_messages)
                # Native decoding still uses a finite prompt+completion window. Letting Ollama
                # silently truncate the start can remove system rules and the physical cast.
                # The configured window is the baseline; grow only this structured request to
                # fit its measured contract, evidence and output reserve, in 1K allocation units.
                required_context = prompt_estimate + budget + 64
                request_context = max(
                    config.context_window, ((required_context + 1023) // 1024) * 1024,
                ) if is_ollama else config.context_window
                attempt_metrics = {
                    "prompt_tokens_estimate": prompt_estimate,
                    "context_pressure": prompt_estimate + budget > config.context_window,
                    "configured_num_ctx": config.context_window if is_ollama else None,
                    "requested_num_ctx": request_context if is_ollama else None,
                }
                attempt_started = time.monotonic()

                if is_ollama:
                    payload: dict[str, Any] = {
                        "model": config.model_name,
                        "messages": request_messages,
                        "stream": False,
                        "format": response_schema or "json",
                        "think": False,
                        "options": self._ollama_options(
                            config,
                            budget,
                            temperature if attempt == 1 else 0.0,
                        ) | {"num_ctx": request_context},
                    }
                else:
                    payload = self._openai_no_reasoning_payload(
                        {
                            "model": config.model_name,
                            "messages": request_messages,
                            "stream": False,
                            "max_tokens": budget,
                            "response_format": {"type": "json_object"},
                        }
                    )
                    if temperature is not None:
                        payload["temperature"] = temperature if attempt == 1 else 0.0

                # Preserve in-flight diagnostics if the router cancels this attempt.
                self.last_telemetry = {
                    "model": config.model_name,
                    "status": "running",
                    "attempt": attempt,
                    "attempts": list(attempt_telemetry),
                    "requested_max_tokens": budget,
                    "requested_num_ctx": request_context if is_ollama else None,
                    "response_model": response_model.__name__ if response_model else None,
                    **attempt_metrics,
                }
                try:
                    if is_ollama:
                        response = await client.post(url, headers=headers, json=payload)
                        used_payload = payload
                    else:
                        response, used_payload = await self._post_openai_json(
                            client, url, headers, payload
                        )
                    if response.status_code != 200:
                        raise LLMProviderError(
                            f"LLM returned HTTP {response.status_code}: {response.text[:2000]}"
                        )
                    with local_span("response.envelope_decode"):
                        data = response.json()
                    if not isinstance(data, dict):
                        raise LLMProviderError("LLM returned a non-object response")
                    provider_error = data.get("error")
                    if provider_error:
                        raise LLMProviderError(f"LLM provider error: {provider_error}")

                    finish_reason = self._extract_finish_reason(data)
                    usage = self._extract_usage(data)
                    reasoning_chars = self._reasoning_characters(data)
                    raw_text = self._extract_content(data)
                    attempt_metrics.update({
                        "finish_reason": finish_reason,
                        "usage": usage,
                        "response_characters": len(raw_text),
                        "reasoning_characters": reasoning_chars,
                    })
                    if isinstance(data.get("response"), dict):
                        parsed = data["response"]
                        raw_text = json.dumps(parsed, ensure_ascii=False)
                    else:
                        if not raw_text:
                            raise LLMProviderError(
                                "LLM completed without structured content "
                                f"(reasoning_chars={reasoning_chars}, "
                                f"finish_reason={finish_reason!r}, budget={budget})"
                            )
                        last_raw_text = raw_text
                        parsed = self._parse_json_object(raw_text)

                    if response_model is not None:
                        try:
                            if (
                                isinstance(parsed, dict)
                                and len(parsed) == 1
                                and response_model.__name__ in parsed
                                and isinstance(
                                    parsed[response_model.__name__],
                                    dict,
                                )
                            ):
                                parsed = parsed[response_model.__name__]
                            try:
                                parsed = validate_structured(response_model, parsed)
                            except ValidationError:
                                sanitized = self._sanitize_partial_planner_inventory(
                                    parsed,
                                    response_model,
                                )
                                if sanitized is parsed:
                                    raise
                                parsed = validate_structured(response_model, sanitized)
                        except ValidationError as exc:
                            last_raw_text = raw_text or json.dumps(
                                parsed, ensure_ascii=False
                            )
                            raise LLMProviderError(
                                f"structured response failed {response_model.__name__} "
                                f"validation: {exc}"
                            ) from exc

                    telemetry = {
                        **attempt_metrics,
                        "duration_ms": round((time.monotonic() - attempt_started) * 1000),
                        "attempt": attempt,
                        "requested_max_tokens": budget,
                    "requested_num_ctx": request_context if is_ollama else None,
                        "finish_reason": finish_reason,
                        "usage": usage,
                        "reasoning_characters": reasoning_chars,
                        "response_characters": len(raw_text),
                        "http_status": response.status_code,
                        "native_ollama": is_ollama,
                        "response_model": (
                            response_model.__name__ if response_model else None
                        ),
                        "schema_enforced": bool(is_ollama and response_schema),
                        "thinking_disabled": bool(
                            used_payload.get("think") is False
                            or used_payload.get("reasoning_effort") == "none"
                            or (
                                used_payload.get("chat_template_kwargs") or {}
                            ).get("enable_thinking") is False
                        ),
                    }
                    attempt_telemetry.append(telemetry)
                    self.last_telemetry = {
                        "model": config.model_name,
                        "url": url,
                        "status": "completed",
                        "control_plane": True,
                        "transport": "ollama_native_json" if is_ollama else "http_json",
                        "attempt": attempt,
                        "attempts": attempt_telemetry,
                        **telemetry,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    }
                    return parsed
                except (httpx.RequestError, LLMProviderError, json.JSONDecodeError) as exc:
                    last_error = exc
                    needs_more_output = bool(
                        self._budget_exhausted(
                            attempt_metrics.get("finish_reason"),
                            attempt_metrics.get("usage") or {}, budget,
                        )
                        or "incomplete JSON" in str(exc)
                    )
                    attempt_telemetry.append(
                        {
                            **attempt_metrics,
                            "attempt": attempt,
                            "requested_max_tokens": budget,
                    "requested_num_ctx": request_context if is_ollama else None,
                            "status": "error",
                            "error": str(exc),
                            "duration_ms": round((time.monotonic() - attempt_started) * 1000),
                        }
                    )
                    if isinstance(exc, LLMProviderError) and (
                        "HTTP 429" in str(exc)
                        or "rate_limit" in str(exc).casefold()
                    ):
                        break

        self.last_telemetry = {
            "model": config.model_name,
            "url": url,
            "status": "structured_error",
            "error": str(last_error or "unknown structured response error"),
            "attempts": attempt_telemetry,
                    "requested_num_ctx": request_context if is_ollama else None,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
        raise LLMProviderError(f"Failed to obtain valid JSON: {last_error}")

    async def _stream_once(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> AsyncIterator[dict[str, Any]]:
        async with client.stream("POST", url, headers=headers, json=payload) as response:
            if response.status_code != 200:
                error_body = await response.aread()
                detail = error_body.decode(errors="replace")[:2000]
                message = f"LLM returned HTTP {response.status_code}: {detail}"
                if response.status_code == 400:
                    with suppress(ValueError):
                        body = json.loads(error_body)
                        error = body.get("error") if isinstance(body, dict) else None
                        if isinstance(error, dict) and error.get("code") == "invalid_json_schema":
                            raise LLMProviderSchemaError(message)
                raise LLMProviderError(message)
            async for raw_line in response.aiter_lines():
                if not raw_line:
                    continue
                line = raw_line.strip()
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line == "[DONE]":
                    yield {"done": True, "done_reason": "stop"}
                    break
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    yield {"_malformed": True}
                    continue
                if isinstance(data, dict):
                    event_type=str(data.get('type') or '')
                    if event_type.startswith('response.') or event_type=='error':
                        visible=data.get('delta') if event_type=='response.output_text.delta' else None
                    else:
                        visible=self._extract_content(data)
                    observe_event(data,visible)
                    yield data

    async def generate_stream(
        self,
        messages: list[ChatMessage],
        config: ProviderConfigRead,
        api_key: str | None = None,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        disable_thinking: bool = True,
    ) -> AsyncIterator[str]:
        self.last_telemetry = {}
        try:
            async with local_inference_slot(config.base_url) as queue_wait_ms:
                try:
                    async with aclosing(self._generate_stream(
                        messages, config, api_key, max_tokens=max_tokens,
                        temperature=temperature, disable_thinking=disable_thinking,
                    )) as stream:
                        async for chunk in stream:
                            yield chunk
                finally:
                    self.last_telemetry = {
                        **dict(self.last_telemetry or {}), "queue_wait_ms": queue_wait_ms,
                    }
        except LocalInferenceQueueTimeout as exc:
            self.last_telemetry = {"status": "local_queue_timeout", "model": config.model_name}
            raise LLMProviderError(str(exc)) from exc

    async def _generate_stream(
        self,
        messages: list[ChatMessage],
        config: ProviderConfigRead,
        api_key: str | None = None,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        disable_thinking: bool = True,
    ) -> AsyncIterator[str]:
        if getattr(config, "provider_kind", "openai_compatible") == "chatgpt":
            if self._expects_json(messages):
                payload = await self._generate_json_chatgpt(
                    messages,
                    config,
                    api_key,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                yield json.dumps(payload, ensure_ascii=False)
                return
            async for chunk in self._generate_stream_chatgpt(messages, config, api_key):
                yield chunk
            return
        if self._expects_json(messages):
            payload = await self.generate_json(
                messages,
                config,
                api_key,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            yield json.dumps(payload, ensure_ascii=False)
            return

        is_ollama = self._is_ollama(config.base_url)
        url = (
            self._ollama_native_url(config.base_url)
            if is_ollama
            else f"{config.base_url.rstrip('/')}/chat/completions"
        )
        headers = {"Content-Type": "application/json"}
        if api_key and not is_ollama:
            headers["Authorization"] = f"Bearer {api_key}"

        completion_budget = max_tokens or settings.RESPONSE_RESERVE_TOKENS
        if is_ollama:
            payload: dict[str, Any] = {
                "model": config.model_name,
                "messages": self._messages_payload(messages),
                "stream": True,
                "think": False if disable_thinking else True,
                "options": self._ollama_options(
                    config,
                    completion_budget,
                    temperature,
                ),
            }
            payload_variants = [payload]
        else:
            payload = {
                "model": config.model_name,
                "messages": self._messages_payload(messages),
                "stream": True,
                "max_tokens": completion_budget,
            }
            if temperature is not None:
                payload["temperature"] = temperature
            if disable_thinking:
                payload = self._openai_no_reasoning_payload(payload)
            payload_variants = self._openai_compat_variants(payload)

        started = time.monotonic()
        emitted_parts: list[str] = []
        parsed_frames = 0
        malformed_frames = 0
        reasoning_characters = 0
        finish_reason = None
        usage: dict[str, int] = {}
        frame_keys: Counter[str] = Counter()
        used_payload = payload_variants[-1]
        last_error: Exception | None = None

        try:
            async with model_client() as client:
                for candidate_index, candidate in enumerate(payload_variants):
                    used_payload = candidate
                    try:
                        async for data in self._stream_once(
                            client, url, headers, candidate
                        ):
                            if data.get("_malformed"):
                                malformed_frames += 1
                                continue
                            parsed_frames += 1
                            frame_keys.update(str(key) for key in data)
                            provider_error = data.get("error")
                            if provider_error:
                                raise LLMProviderError(
                                    f"LLM provider error: {provider_error}"
                                )
                            finish_reason = (
                                self._extract_finish_reason(data) or finish_reason
                            )
                            frame_usage = self._extract_usage(data)
                            if frame_usage:
                                usage = frame_usage
                            reasoning_characters += self._reasoning_characters(data)
                            content = self._extract_content(data)
                            if content:
                                emitted_parts.append(content)
                                yield content
                        last_error = None
                        break
                    except LLMProviderError as exc:
                        last_error = exc
                        if (
                            "HTTP 400" in str(exc)
                            and candidate_index + 1 < len(payload_variants)
                            and not emitted_parts
                        ):
                            continue
                        raise
        except httpx.RequestError as exc:
            self.last_telemetry = {
                "model": config.model_name,
                "url": url,
                "status": "transport_error",
                "error": str(exc),
                "duration_ms": round((time.monotonic() - started) * 1000),
                "requested_max_tokens": completion_budget,
                "requested_num_ctx": config.context_window if is_ollama else None,
            }
            raise LLMProviderError(f"Failed to reach LLM provider: {exc}") from exc
        except LLMProviderError as exc:
            partial_text = "".join(emitted_parts)
            self.last_telemetry = {
                "model": config.model_name,
                "url": url,
                "status": "provider_error",
                "error": str(exc),
                "parsed_frames": parsed_frames,
                "malformed_frames": malformed_frames,
                "reasoning_characters": reasoning_characters,
                "response_characters": len(partial_text),
                "frame_keys": dict(frame_keys),
                "duration_ms": round((time.monotonic() - started) * 1000),
                "requested_max_tokens": completion_budget,
                "requested_num_ctx": config.context_window if is_ollama else None,
                "native_ollama": is_ollama,
            }
            raise

        if last_error is not None:
            raise LLMProviderError(str(last_error))

        output = "".join(emitted_parts)
        budget_exhausted = self._budget_exhausted(
            finish_reason, usage, completion_budget
        )
        incomplete = bool(output.strip()) and not self._looks_complete(output)
        reasoning_only = bool(reasoning_characters and not output.strip())
        truncated = budget_exhausted or incomplete or reasoning_only
        status = "truncated" if truncated else ("completed" if output.strip() else "empty")
        thinking_disabled = bool(
            used_payload.get("think") is False
            or used_payload.get("reasoning_effort") == "none"
            or (
                used_payload.get("chat_template_kwargs") or {}
            ).get("enable_thinking") is False
        )
        self.last_telemetry = {
            "model": config.model_name,
            "url": url,
            "status": status,
            "finish_reason": finish_reason,
            "usage": usage,
            "parsed_frames": parsed_frames,
            "malformed_frames": malformed_frames,
            "reasoning_characters": reasoning_characters,
            "response_characters": len(output),
            "frame_keys": dict(frame_keys),
            "thinking_disabled": thinking_disabled,
            "requested_max_tokens": completion_budget,
            "requested_num_ctx": config.context_window if is_ollama else None,
            "native_ollama": is_ollama,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }

        if truncated:
            reason = "reasoning-only output" if reasoning_only else (
                "completion budget exhausted" if budget_exhausted else "unfinished response"
            )
            raise LLMProviderTruncatedError(
                f"LLM produced {reason} "
                f"(content_chars={len(output)}, reasoning_chars={reasoning_characters}, "
                f"finish_reason={finish_reason!r})",
                partial_text=output,
            )
        if not output.strip():
            raise LLMProviderError(
                "LLM completed without usable text "
                f"(parsed_frames={parsed_frames}, malformed_frames={malformed_frames}, "
                f"reasoning_chars={reasoning_characters}, finish_reason={finish_reason!r})"
            )

    async def check_connection(
        self,
        base_url: str,
        model_name: str,
        api_key: str | None = None,
        provider_kind: str = "openai_compatible",
    ) -> bool:
        if provider_kind == "chatgpt":
            if not api_key:
                return False
            config = ProviderConfigRead.model_construct(
                id=None,
                campaign_id=None,
                base_url=base_url,
                model_name=model_name,
                has_api_key=True,
                context_window=128000,
                provider_kind="chatgpt",
                created_at=None,
            )
            try:
                async for _ in self._generate_stream_chatgpt(
                    [ChatMessage(role="user", content="Reply with OK.")], config, api_key
                ):
                    pass
                return True
            except Exception:
                return False
        is_ollama = self._is_ollama(base_url)
        url = (
            self._ollama_native_url(base_url)
            if is_ollama
            else f"{base_url.rstrip('/')}/chat/completions"
        )
        headers = {"Content-Type": "application/json"}
        if api_key and not is_ollama:
            headers["Authorization"] = f"Bearer {api_key}"
        if is_ollama:
            payload: dict[str, Any] = {
                "model": model_name,
                "messages": [{"role": "user", "content": "ping"}],
                "stream": False,
                "think": False,
                "options": {"num_predict": 8},
            }
        else:
            payload = {
                "model": model_name,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 8,
                "stream": False,
            }
        try:
            async with httpx.AsyncClient(
                trust_env=False,
                timeout=httpx.Timeout(15.0, connect=5.0),
            ) as client:
                response = await client.post(url, headers=headers, json=payload)
                if response.status_code != 200:
                    return False
                data = response.json()
                return isinstance(data, dict) and (
                    bool(self._extract_content(data))
                    or bool(data.get("choices"))
                    or data.get("done") is True
                )
        except Exception:
            return False
