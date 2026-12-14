from __future__ import annotations

from contextvars import ContextVar

from app.providers.llm_provider import LLMProviderError
from app.services.role_model_router import ModelRole, RoleModelRouter

_INSTALLED = False
_PLANNER_CALL_BUDGET = 12
_PLANNER_CALL_STATE: ContextVar[dict[str, int] | None] = ContextVar(
    "pdm_planner_call_budget",
    default=None,
)


def install() -> None:
    """Bound the composed Planner control plane.

    Individual loops were already finite, but nested reviewer/adjudicator/profile/recovery loops
    could multiply into 30+ model requests and drift a good initial plan into a worse one. Twelve
    top-level planner calls is deliberately above the observed healthy path while making repair
    cascades impossible.

    K3 removed this module's prose readers (quoted-claim attribution, interaction-fact recovery,
    deterministic debt fallback): the typed outcome owns those writes now.
    """
    global _INSTALLED
    if _INSTALLED:
        return

    from app.services.turn_authority_planner import TurnAuthorityPlanner

    original_router_generate_json = RoleModelRouter.generate_json

    async def budgeted_generate_json(self, provider, selection, messages, **kwargs):
        state = _PLANNER_CALL_STATE.get()
        role = getattr(getattr(selection, "role", None), "value", None)
        if state is not None and role == ModelRole.PLANNER.value:
            if state["used"] >= state["limit"]:
                raise LLMProviderError(
                    f"planner control-call budget exceeded ({state['used']}/{state['limit']})"
                )
            state["used"] += 1
        return await original_router_generate_json(
            self,
            provider,
            selection,
            messages,
            **kwargs,
        )

    RoleModelRouter.generate_json = budgeted_generate_json

    original_plan = TurnAuthorityPlanner.plan

    async def budgeted_plan(self, *args, **kwargs):
        token = _PLANNER_CALL_STATE.set({"used": 0, "limit": _PLANNER_CALL_BUDGET})
        try:
            return await original_plan(self, *args, **kwargs)
        finally:
            _PLANNER_CALL_STATE.reset(token)

    TurnAuthorityPlanner.plan = budgeted_plan
    _INSTALLED = True


__all__ = ["_PLANNER_CALL_BUDGET", "install"]
