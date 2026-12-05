"""Anthropic API backend (pay-per-token).

Used when CLAUDE_GATEWAY_MODE=api. Targets the Claude 5.x family: adaptive
thinking, `output_config.effort` as the depth dial, JSON schema for
structured output, prompt caching on the stable system prefix, and
server-side refusal fallback.
"""

from __future__ import annotations

import logging
import time
from typing import Any, AsyncIterator

from ..config import effort_for, get_settings, model_for
from .base import (
    GatewayError,
    LLMRequest,
    LLMResult,
    Msg,
    StreamChunk,
)

log = logging.getLogger(__name__)

# Opus 5.5 / Sonnet 5.5 / Fable 5.x can decline on safety grounds. This beta
# re-runs the same request on a fallback model inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ApiBackend:
    mode = "api"

    def __init__(self) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise GatewayError(
                "the 'anthropic' package is required for CLAUDE_GATEWAY_MODE=api"
            ) from exc

        self._anthropic = anthropic
        settings = get_settings().gateway
        kwargs: dict[str, Any] = {"timeout": settings.request_timeout_s}
        if settings.api_key:
            kwargs["api_key"] = settings.api_key
        # With no key set the SDK still resolves ANTHROPIC_AUTH_TOKEN or an
        # `ant auth login` profile, so we do not force one here.
        self._client = anthropic.AsyncAnthropic(**kwargs)

    # --- request assembly ---------------------------------------------------

    def _params(self, req: LLMRequest) -> dict[str, Any]:
        settings = get_settings().gateway
        model = req.model or model_for(req.agent)

        system: list[dict[str, Any]] = []
        if req.system_stable:
            # Cache breakpoint sits on the stable prefix only.
            system.append(
                {
                    "type": "text",
                    "text": req.system_stable,
                    "cache_control": {"type": "ephemeral"},
                }
            )
        if req.system_volatile:
            system.append({"type": "text", "text": req.system_volatile})

        output_config: dict[str, Any] = {"effort": req.effort or effort_for(req.agent)}
        if req.json_schema:
            output_config["format"] = {
                "type": "json_schema",
                "schema": req.json_schema,
            }

        params: dict[str, Any] = {
            "model": model,
            "max_tokens": req.max_tokens or settings.max_tokens,
            "messages": [m.to_api() for m in _normalise(req.messages)],
            # Adaptive is the only thinking mode on the 5.x family; depth is
            # controlled by effort, never by a token budget.
            "thinking": {"type": "adaptive", "display": req.thinking_display},
            "output_config": output_config,
        }
        if system:
            params["system"] = system
        return params

    def _use_fallback(self) -> bool:
        return get_settings().gateway.enable_refusal_fallback

    # --- non-streaming ------------------------------------------------------

    async def complete(self, req: LLMRequest) -> LLMResult:
        params = self._params(req)
        started = time.monotonic()
        try:
            if self._use_fallback():
                response = await self._client.beta.messages.create(
                    betas=[FALLBACK_BETA], fallbacks="default", **params
                )
            else:
                response = await self._client.messages.create(**params)
        except self._anthropic.BadRequestError as exc:
            raise GatewayError(f"Claude rejected the request: {exc}") from exc
        except self._anthropic.AuthenticationError as exc:
            raise GatewayError(
                "Claude authentication failed. Check ANTHROPIC_API_KEY."
            ) from exc
        except self._anthropic.RateLimitError as exc:
            raise GatewayError("Claude is rate limited; try again shortly.") from exc
        except self._anthropic.APIStatusError as exc:
            raise GatewayError(f"Claude API error {exc.status_code}: {exc}") from exc
        except self._anthropic.APIConnectionError as exc:
            raise GatewayError(f"Could not reach Claude: {exc}") from exc

        duration_ms = int((time.monotonic() - started) * 1000)
        return _to_result(response, self.mode, duration_ms)

    # --- streaming ----------------------------------------------------------

    async def stream(self, req: LLMRequest) -> AsyncIterator[StreamChunk]:
        settings = get_settings().gateway
        params = self._params(req)
        params["max_tokens"] = req.max_tokens or settings.max_tokens_streaming
        started = time.monotonic()

        streamer = (
            self._client.beta.messages.stream(
                betas=[FALLBACK_BETA], fallbacks="default", **params
            )
            if self._use_fallback()
            else self._client.messages.stream(**params)
        )

        try:
            async with streamer as stream:
                async for event in stream:
                    if event.type != "content_block_delta":
                        continue
                    delta = event.delta
                    if getattr(delta, "type", "") == "text_delta":
                        yield StreamChunk(type="text", text=delta.text)
                    elif getattr(delta, "type", "") == "thinking_delta":
                        yield StreamChunk(type="thinking", text=delta.thinking)
                final = await stream.get_final_message()
        except self._anthropic.APIError as exc:
            raise GatewayError(f"Claude stream failed: {exc}") from exc

        duration_ms = int((time.monotonic() - started) * 1000)
        yield StreamChunk(type="done", result=_to_result(final, self.mode, duration_ms))

    async def healthcheck(self) -> tuple[bool, str]:
        try:
            await self._client.models.retrieve(get_settings().gateway.model)
        except Exception as exc:  # noqa: BLE001 - health probe reports anything
            return False, str(exc)[:300]
        return True, "ok"


# --- helpers ----------------------------------------------------------------


def _normalise(messages: list[Msg]) -> list[Msg]:
    """Make the message list legal for the Messages API.

    A mid-conversation `system` message is supported on the 5.x models we
    target, but it may not be first and must follow a user turn. Any system
    message that cannot sit where it is gets merged into the next user turn
    instead of being dropped.
    """
    out: list[Msg] = []
    pending_system: list[str] = []
    for msg in messages:
        if msg.role == "system":
            if out and out[-1].role in ("user", "assistant"):
                out.append(msg)
            else:
                pending_system.append(msg.content)
            continue
        content = msg.content
        if msg.role == "user" and pending_system:
            content = "\n\n".join([*pending_system, content])
            pending_system.clear()
        out.append(Msg(role=msg.role, content=content))

    if pending_system:
        out.append(Msg(role="user", content="\n\n".join(pending_system)))
    if not out:
        raise GatewayError("no messages to send")
    if out[0].role != "user":
        out.insert(0, Msg(role="user", content="(continue)"))
    return out


def _to_result(response: Any, mode: str, duration_ms: int) -> LLMResult:
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    for block in response.content or []:
        block_type = getattr(block, "type", "")
        if block_type == "text":
            text_parts.append(block.text)
        elif block_type == "thinking":
            thinking_parts.append(getattr(block, "thinking", "") or "")

    usage = getattr(response, "usage", None)
    stop_reason = getattr(response, "stop_reason", "") or ""
    refused = stop_reason == "refusal"
    category = ""
    if refused:
        details = getattr(response, "stop_details", None)
        category = getattr(details, "category", "") or ""

    return LLMResult(
        text="".join(text_parts).strip(),
        model=getattr(response, "model", "") or "",
        mode=mode,
        stop_reason=stop_reason,
        refused=refused,
        refusal_category=category,
        tokens_in=int(getattr(usage, "input_tokens", 0) or 0),
        tokens_out=int(getattr(usage, "output_tokens", 0) or 0),
        cache_read=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        cache_write=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
        duration_ms=duration_ms,
        thinking="\n".join(p for p in thinking_parts if p).strip(),
    )
