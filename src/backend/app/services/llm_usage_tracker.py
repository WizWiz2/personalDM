from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.repositories.llm_usage_repo import LLMUsageRepository
from app.services.llm_pricing import estimate_openai_text_cost_usd
from app.services.turn_performance import PerformanceTrace

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMUsageContext:
    campaign_id: UUID
    user_turn_id: UUID
    generation_run_id: UUID | None = None
    assistant_turn_id: UUID | None = None
    bind: Any | None = None
    performance: PerformanceTrace = field(default_factory=PerformanceTrace, compare=False)
    # Events are persisted when the context closes, outside the caller's transaction. Writing
    # them mid-turn from a second SQLite session blocked for busy_timeout behind the caller's own
    # uncommitted flush (e.g. the director selection during planning) and then lost the event.
    pending: list[dict[str, Any]] = field(default_factory=list, compare=False, repr=False)
    # Pipeline decisions (validator verdicts, repairs, final reason) ride the same buffer so a
    # failed or cancelled turn still explains itself after its own transaction rolls back.
    decisions: list[dict[str, Any]] = field(default_factory=list, compare=False, repr=False)


_current_usage_context: ContextVar[LLMUsageContext | None] = ContextVar(
    "personaldm_llm_usage_context",
    default=None,
)


def set_usage_context(
    *,
    campaign_id: UUID,
    user_turn_id: UUID,
    generation_run_id: UUID | None = None,
    assistant_turn_id: UUID | None = None,
    bind: Any | None = None,
    performance_started: float | None = None,
) -> Token:
    return _current_usage_context.set(
        LLMUsageContext(
            campaign_id=campaign_id,
            user_turn_id=user_turn_id,
            generation_run_id=generation_run_id,
            assistant_turn_id=assistant_turn_id,
            bind=bind,
            performance=(PerformanceTrace(started=performance_started)
                         if performance_started is not None else PerformanceTrace()),
        )
    )


async def close_usage_context(token: Token) -> None:
    from time import perf_counter

    from app.services.performance_telemetry_guard import _append_record
    from app.services.turn_performance import correlation
    ids=correlation()
    context = _current_usage_context.get()
    if context is not None and context.assistant_turn_id is None:
        from app.services.performance_telemetry_guard import _append_record
        from app.services.turn_performance import correlation, finish_trace
        finish_trace()
        summary = context.performance.snapshot()
        _append_record({'kind': 'turn_summary', **correlation(), **summary})
        record_decision('performance', summary['status'], summary)
    _current_usage_context.reset(token)
    if context is None or context.bind is None:
        return
    factory = async_sessionmaker(
        bind=context.bind,
        expire_on_commit=False,
        autoflush=False,
    )
    flush_started=perf_counter()
    _append_record({'kind':'telemetry_flush_start',**ids,'boundary':'after_response_ready'})
    # Separate transactions: a missing decisions table must not cost the usage accounting.
    usage_saved=await _flush(factory, "LLM usage telemetry", context, context.pending, LLMUsageRepository.record)
    decisions_saved=await _flush(
        factory,
        "Generation decision trace",
        context,
        context.decisions,
        LLMUsageRepository.record_decision,
    )
    _append_record({'kind':'telemetry_flush',**ids,
                    'wall_ms':round((perf_counter()-flush_started)*1000,3),
                    'boundary':'after_response_ready','usage_saved':usage_saved,'decisions_saved':decisions_saved,
                    'resume_gap_ms':round(max(0,flush_started-(context.performance.finished or flush_started))*1000,3),
                    'server_observed_ms':round((perf_counter()-context.performance.started)*1000,3)})


async def _flush(factory, label: str, context: LLMUsageContext, rows: list, write) -> bool:
    if not rows:
        return True
    # F-38: small independent telemetry transactions contend with the
    # SQLite campaign writer. Retry only transient lock errors; every attempt
    # gets a fresh session so no failed SQLAlchemy transaction is reused.
    for attempt in range(4):
        try:
            async with factory() as session:
                repository = LLMUsageRepository(session)
                for row in rows:
                    await write(repository, context, row)
                await session.commit()
            return True
        except OperationalError as exc:
            if "database is locked" not in str(exc).casefold() or attempt == 3:
                logger.warning("%s write failed: %s", label, exc, exc_info=True)
                return False
            await asyncio.sleep(0.15 * (2 ** attempt))
        except Exception as exc:  # telemetry must never break gameplay
            logger.warning("%s write failed: %s", label, exc, exc_info=True)
            return False


def record_decision(
    step: str,
    outcome: str,
    payload: dict[str, Any] | None = None,
    *,
    role: str | None = None,
) -> None:
    """Buffer one pipeline decision of the current generation run (no-op outside a turn)."""
    context = current_usage_context()
    if context is None:
        return
    if step == 'final':
        context.performance.status = str(outcome)
    if context.bind is None:
        return
    context.decisions.append(
        {
            "step": step,
            "role": role,
            "outcome": str(outcome),
            "payload": payload or {},
            "created_at": datetime.utcnow(),
        }
    )


def current_usage_context() -> LLMUsageContext | None:
    return _current_usage_context.get()


def _int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    return 0


def _usage_parts(usage: dict[str, Any]) -> dict[str, int]:
    input_tokens = _int(
        usage.get("input_tokens")
        or usage.get("prompt_tokens")
        or usage.get("prompt_eval_count")
    )
    output_tokens = _int(
        usage.get("output_tokens")
        or usage.get("completion_tokens")
        or usage.get("eval_count")
    )

    input_details = usage.get("input_tokens_details")
    if not isinstance(input_details, dict):
        input_details = usage.get("prompt_tokens_details")
    if not isinstance(input_details, dict):
        input_details = {}

    output_details = usage.get("output_tokens_details")
    if not isinstance(output_details, dict):
        output_details = usage.get("completion_tokens_details")
    if not isinstance(output_details, dict):
        output_details = {}

    cached_input = _int(input_details.get("cached_tokens"))
    cache_write = _int(input_details.get("cache_write_tokens"))
    reasoning = _int(output_details.get("reasoning_tokens"))
    total = _int(usage.get("total_tokens")) or input_tokens + output_tokens

    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": min(cached_input, input_tokens),
        "cache_write_tokens": min(cache_write, input_tokens),
        "output_tokens": output_tokens,
        "reasoning_tokens": min(reasoning, output_tokens),
        "total_tokens": total,
    }


def _usage_samples(telemetry: dict[str, Any]) -> list[dict[str, Any]]:
    attempts = telemetry.get("attempts")
    attempt_usages: list[dict[str, Any]] = []
    if isinstance(attempts, list):
        for attempt in attempts:
            if isinstance(attempt, dict) and isinstance(attempt.get("usage"), dict):
                attempt_usages.append(attempt["usage"])
    if attempt_usages:
        return attempt_usages
    if isinstance(telemetry.get("usage"), dict):
        return [telemetry["usage"]]
    return []


def _aggregate_usage(telemetry: dict[str, Any]) -> tuple[dict[str, int], int]:
    attempts = telemetry.get("attempts")
    usages = _usage_samples(telemetry)
    totals = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    }
    for usage in usages:
        parts = _usage_parts(usage)
        for key in totals:
            totals[key] += parts[key]

    request_count = len(attempts) if isinstance(attempts, list) and attempts else 1
    return totals, max(1, request_count)


def _provider_kind(telemetry: dict[str, Any]) -> str:
    transport = str(telemetry.get("transport") or "")
    if transport == "chatgpt_responses":
        return "chatgpt"
    if telemetry.get("native_ollama"):
        return "local"
    url = str(telemetry.get("url") or "")
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold()
        if host in {"127.0.0.1", "localhost", "::1"}:
            return "local"
        if host == "api.openai.com":
            return "openai"
    except ValueError:
        pass
    return "openai_compatible"


async def record_provider_telemetry(telemetry: dict[str, Any] | None) -> None:
    context = current_usage_context()
    if context is None or context.bind is None or not telemetry:
        return

    usage, request_count = _aggregate_usage(telemetry)
    model_name = str(
        telemetry.get("model")
        or telemetry.get("resolved_model")
        or "unknown"
    )
    provider_kind = _provider_kind(telemetry)
    estimated_cost_usd = None
    pricing_basis = None
    if provider_kind in {"chatgpt", "openai"}:
        priced_samples: list[float] = []
        pricing_bases: set[str] = set()
        for sample in _usage_samples(telemetry):
            if not sample:
                continue
            parts = _usage_parts(sample)
            sample_cost, sample_basis = estimate_openai_text_cost_usd(
                model_name=model_name,
                input_tokens=parts["input_tokens"],
                cached_input_tokens=parts["cached_input_tokens"],
                cache_write_tokens=parts["cache_write_tokens"],
                output_tokens=parts["output_tokens"],
            )
            if sample_cost is not None:
                priced_samples.append(sample_cost)
            if sample_basis:
                pricing_bases.add(sample_basis)
        if len(priced_samples) == request_count:
            estimated_cost_usd = round(sum(priced_samples), 8)
        if estimated_cost_usd is not None and pricing_bases:
            pricing_basis = ",".join(sorted(pricing_bases))

    event = {
        **usage,
        "model_role": (
            str(telemetry.get("model_role"))
            if telemetry.get("model_role") is not None
            else None
        ),
        "model_name": model_name,
        "provider_kind": provider_kind,
        "transport": (
            str(telemetry.get("transport"))
            if telemetry.get("transport") is not None
            else None
        ),
        "status": str(telemetry.get("status") or "unknown"),
        "request_count": request_count,
        "duration_ms": (
            _int(telemetry.get("duration_ms"))
            if telemetry.get("duration_ms") is not None
            else None
        ),
        "estimated_cost_usd": estimated_cost_usd,
        "pricing_basis": pricing_basis,
        "created_at": datetime.utcnow(),
    }
    context.pending.append(event)
