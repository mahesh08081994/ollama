"""The Claude Gateway: the single place the platform talks to a model.

Everything agent-facing goes through here, which buys four things:

  * one switch between the subscription CLI backend and the API backend;
  * a concurrency cap and a rolling token budget, so one Start click cannot
    spend a whole usage window;
  * a token ledger per agent and per run;
  * uniform structured-output handling — the API backend constrains output
    with a JSON schema, the CLI backend is prompted and then validated, and
    both return a plain dict.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator

from ..config import effort_for, get_settings, model_for
from . import budget
from .base import (
    Backend,
    BudgetExceeded,
    CallTooLong,
    GatewayError,
    LLMRequest,
    LLMResult,
    Msg,
    Refused,
    StreamChunk,
    extract_json,
)

log = logging.getLogger(__name__)

_RETRYABLE_HINTS = (
    "rate limit",
    "overloaded",
    "timed out",
    "could not reach",
    "connection",
    "502",
    "503",
    "529",
    # The CLI emits this for two unrelated events: a genuine blip on the hop
    # to the API, and a request something downstream severed mid-flight. Only
    # the clock tells them apart, so complete() checks elapsed time before it
    # consults this list — see CallTooLong. Listing the phrase here is safe
    # because a late failure never reaches the check.
    "temporary network issue",
    "please try again",
)


class Gateway:
    def __init__(self, backend: Backend) -> None:
        self.backend = backend

    @property
    def mode(self) -> str:
        return self.backend.mode

    # --- core ---------------------------------------------------------------

    async def complete(
        self,
        req: LLMRequest,
        *,
        user_id: str | None = None,
        run_id: str | None = None,
        attempts: int = 3,
    ) -> LLMResult:
        await self._guard_budget(req)

        cutoff_after = get_settings().gateway.cutoff_after_s
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            async with budget.semaphore():
                started = time.monotonic()
                try:
                    result = await self.backend.complete(req)
                except GatewayError as exc:
                    elapsed = time.monotonic() - started
                    # A failure this late was cut off in flight. The CLI
                    # labels it an authentication error and advises trying
                    # again, which is wrong twice over: the token is fine,
                    # and the identical call will die at the identical second.
                    # Three attempts turned a 3-minute failure into a
                    # 9-minute one before this check existed.
                    if elapsed >= cutoff_after and not isinstance(exc, Refused):
                        last_error = CallTooLong(
                            f"Claude call for agent={req.agent} was cut off after "
                            f"{elapsed:.0f}s without answering. Something between "
                            f"this service and the model caps request duration; "
                            f"send less work per call. Underlying report: {exc}",
                            elapsed_s=elapsed,
                        )
                        await self._record(
                            req, None, user_id, run_id, ok=False, detail=str(last_error)
                        )
                        break
                    last_error = exc
                    await self._record(req, None, user_id, run_id, ok=False, detail=str(exc))
                    if attempt >= attempts or not _retryable(str(exc)):
                        break
                    delay = min(30.0, 2.0**attempt)
                    log.warning(
                        "claude call failed (attempt %s/%s), retrying in %.0fs: %s",
                        attempt,
                        attempts,
                        delay,
                        exc,
                    )
                    await asyncio.sleep(delay)
                    continue

            await self._record(req, result, user_id, run_id, ok=not result.refused)

            if result.refused:
                raise Refused(result.refusal_category)

            if req.json_schema is not None:
                parsed = extract_json(result.text)
                if parsed is None:
                    last_error = GatewayError(
                        "Claude did not return parseable JSON for "
                        f"agent={req.agent}"
                    )
                    if attempt >= attempts:
                        break
                    req = _nudge_for_json(req, result.text)
                    continue
                result.data = parsed
            return result

        raise last_error or GatewayError("Claude call failed for an unknown reason")

    async def stream(
        self,
        req: LLMRequest,
        *,
        user_id: str | None = None,
        run_id: str | None = None,
    ) -> AsyncIterator[StreamChunk]:
        await self._guard_budget(req)
        async with budget.semaphore():
            final: LLMResult | None = None
            try:
                async for chunk in self.backend.stream(req):
                    if chunk.type == "done" and chunk.result is not None:
                        final = chunk.result
                    yield chunk
            except GatewayError as exc:
                await self._record(req, None, user_id, run_id, ok=False, detail=str(exc))
                raise
        if final is not None:
            await self._record(req, final, user_id, run_id, ok=not final.refused)

    # --- convenience --------------------------------------------------------

    async def ask(
        self,
        *,
        agent: str,
        prompt: str,
        system: str = "",
        system_volatile: str = "",
        history: list[Msg] | None = None,
        max_tokens: int | None = None,
        effort: str | None = None,
        model: str | None = None,
        user_id: str | None = None,
        run_id: str | None = None,
    ) -> LLMResult:
        messages = list(history or [])
        messages.append(Msg(role="user", content=prompt))
        req = LLMRequest(
            agent=agent,
            messages=messages,
            system_stable=system,
            system_volatile=system_volatile,
            max_tokens=max_tokens,
            effort=effort,
            model=model,
        )
        return await self.complete(req, user_id=user_id, run_id=run_id)

    async def ask_json(
        self,
        *,
        agent: str,
        prompt: str,
        schema: dict[str, Any],
        system: str = "",
        system_volatile: str = "",
        history: list[Msg] | None = None,
        max_tokens: int | None = None,
        effort: str | None = None,
        model: str | None = None,
        user_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Structured call. Returns the validated object, never raw prose."""
        messages = list(history or [])
        messages.append(Msg(role="user", content=prompt))
        req = LLMRequest(
            agent=agent,
            messages=messages,
            system_stable=system,
            system_volatile=system_volatile,
            json_schema=schema,
            max_tokens=max_tokens,
            effort=effort,
            model=model,
        )
        result = await self.complete(req, user_id=user_id, run_id=run_id)
        if result.data is None:
            raise GatewayError(f"agent={agent} produced no structured output")
        return result.data

    # --- internals ----------------------------------------------------------

    async def _guard_budget(self, req: LLMRequest) -> None:
        state = await budget.status()
        if state.exhausted:
            raise BudgetExceeded(
                f"The Claude token budget for the last {state.window_hours}h is spent "
                f"({state.used_tokens:,}/{state.limit_tokens:,}). Runs will work again "
                "once the window rolls, or raise CLAUDE_BUDGET_TOKENS_PER_WINDOW."
            )

    async def _record(
        self,
        req: LLMRequest,
        result: LLMResult | None,
        user_id: str | None,
        run_id: str | None,
        *,
        ok: bool,
        detail: str = "",
    ) -> None:
        try:
            await budget.record(
                agent=req.agent,
                mode=self.mode,
                model=(result.model if result else (req.model or model_for(req.agent))),
                tokens_in=result.tokens_in if result else 0,
                tokens_out=result.tokens_out if result else 0,
                cache_read=result.cache_read if result else 0,
                cache_write=result.cache_write if result else 0,
                duration_ms=result.duration_ms if result else 0,
                ok=ok,
                detail=detail,
                user_id=user_id,
                run_id=run_id,
            )
        except Exception:  # noqa: BLE001 - never let accounting break a run
            log.exception("failed to record Claude usage")

    async def healthcheck(self) -> dict[str, Any]:
        ok, detail = await self.backend.healthcheck()
        state = await budget.status(use_cache=False)
        info: dict[str, Any] = {
            "mode": self.mode,
            "model": get_settings().gateway.model,
            "ok": ok,
            "detail": detail,
            "budget": {
                "window_hours": state.window_hours,
                "limit_tokens": state.limit_tokens,
                "used_tokens": state.used_tokens,
                "remaining_tokens": state.remaining,
                "fraction_used": round(state.fraction_used, 4),
            },
        }
        rate_limit = getattr(self.backend, "last_rate_limit", None)
        if rate_limit:
            info["subscription_rate_limit"] = rate_limit
        return info


def _retryable(message: str) -> bool:
    lowered = message.lower()
    return any(hint in lowered for hint in _RETRYABLE_HINTS)


def _nudge_for_json(req: LLMRequest, bad_output: str) -> LLMRequest:
    """Re-ask after unparseable output, showing the model what came back."""
    messages = list(req.messages)
    messages.append(Msg(role="assistant", content=bad_output[:2000] or "(empty)"))
    messages.append(
        Msg(
            role="user",
            content=(
                "That was not valid JSON matching the schema. Reply again with "
                "only the JSON object — no prose, no markdown fence."
            ),
        )
    )
    return LLMRequest(
        agent=req.agent,
        messages=messages,
        system_stable=req.system_stable,
        system_volatile=req.system_volatile,
        json_schema=req.json_schema,
        max_tokens=req.max_tokens,
        effort=req.effort,
        model=req.model,
        thinking_display=req.thinking_display,
    )


_gateway: Gateway | None = None


def get_gateway() -> Gateway:
    global _gateway
    if _gateway is None:
        mode = get_settings().gateway.mode
        if mode == "api":
            from .api_mode import ApiBackend

            backend: Backend = ApiBackend()
        else:
            from .cli_mode import CliBackend

            backend = CliBackend()
        log.info("claude gateway mode=%s", backend.mode)
        _gateway = Gateway(backend)
    return _gateway


def reset_gateway() -> None:
    """Test hook."""
    global _gateway
    _gateway = None


__all__ = [
    "BudgetExceeded",
    "CallTooLong",
    "Gateway",
    "GatewayError",
    "LLMRequest",
    "LLMResult",
    "Msg",
    "Refused",
    "StreamChunk",
    "effort_for",
    "get_gateway",
    "reset_gateway",
]
