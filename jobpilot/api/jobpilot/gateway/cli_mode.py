"""Claude Code CLI backend — the path that runs on a Claude subscription.

Drives `claude -p` in headless mode. The flags matter:

  --system-prompt   replaces Claude Code's own system prompt outright, which
                    cuts the per-call overhead from ~11k tokens to ~1k.
  --tools ""        no built-in tools; these are pure model calls.
  --strict-mcp-config / --setting-sources ""
                    ignore any MCP servers, user settings or project settings
                    on the host, so a run is reproducible and never picks up
                    something unexpected.
  --no-session-persistence
                    nothing is written to disk between calls.

Authentication comes from CLAUDE_CODE_OAUTH_TOKEN, generated once with
`claude setup-token`. Read jobpilot/docs/LIMITS.md before relying on this in
production: subscription terms are stricter about automated use than
interactive use, and usage limits roll every few hours.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, AsyncIterator

from ..config import effort_for, get_settings, model_for
from .base import (
    GatewayError,
    LLMRequest,
    LLMResult,
    Msg,
    StreamChunk,
    extract_json,
    schema_instruction,
)

log = logging.getLogger(__name__)

# Effort levels the CLI accepts.
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}

# Short model aliases the CLI understands, plus full ids pass through.
_ALIASES = {"opus", "sonnet", "haiku", "fable"}


class CliBackend:
    mode = "cli"

    def __init__(self) -> None:
        settings = get_settings().gateway
        self._binary = settings.cli_binary
        self._workdir = Path(settings.cli_workdir)
        self._workdir.mkdir(parents=True, exist_ok=True)
        # Last seen subscription rate-limit snapshot, surfaced on /health.
        self.last_rate_limit: dict[str, Any] | None = None

    # --- process plumbing ---------------------------------------------------

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        token = get_settings().gateway.cli_oauth_token
        if token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = token
            # A stray API key would shadow the subscription token.
            env.pop("ANTHROPIC_API_KEY", None)
        env["CLAUDE_CODE_NONINTERACTIVE"] = "1"
        return env

    def _model_arg(self, req: LLMRequest) -> str:
        model = req.model or model_for(req.agent)
        if model in _ALIASES:
            return model
        return model or get_settings().gateway.cli_model_alias

    def _argv(self, req: LLMRequest, *, streaming: bool) -> list[str]:
        settings = get_settings().gateway
        system = _build_system(req)
        effort = (req.effort or effort_for(req.agent)).lower()
        if effort not in _EFFORTS:
            effort = "high"

        argv = [
            self._binary,
            "-p",
            "--model",
            self._model_arg(req),
            "--effort",
            effort,
            "--max-turns",
            "1",
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--no-session-persistence",
        ]
        if system:
            argv += ["--system-prompt", system]
        if streaming:
            argv += [
                "--output-format",
                "stream-json",
                "--verbose",
                "--include-partial-messages",
            ]
        else:
            argv += ["--output-format", "json"]
        argv += settings.cli_extra_args
        return argv

    async def _spawn(self, argv: list[str], prompt: str, streaming: bool):
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._workdir),
                env=self._env(),
            )
        except FileNotFoundError as exc:
            raise GatewayError(
                f"Claude CLI not found at {self._binary!r}. Install Claude Code in "
                "the container, or set CLAUDE_GATEWAY_MODE=api."
            ) from exc

        assert proc.stdin is not None
        proc.stdin.write(prompt.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()
        return proc

    # --- non-streaming ------------------------------------------------------

    async def complete(self, req: LLMRequest) -> LLMResult:
        argv = self._argv(req, streaming=False)
        prompt = _build_prompt(req)
        timeout = get_settings().gateway.request_timeout_s
        started = time.monotonic()

        proc = await self._spawn(argv, prompt, streaming=False)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise GatewayError(f"Claude CLI timed out after {timeout:.0f}s") from exc

        duration_ms = int((time.monotonic() - started) * 1000)
        text = stdout.decode("utf-8", "replace").strip()
        err = stderr.decode("utf-8", "replace").strip()

        if proc.returncode != 0 and not text:
            raise GatewayError(_cli_error(proc.returncode, err))

        payload = _last_json_object(text)
        if payload is None:
            raise GatewayError(
                f"Claude CLI returned no parseable result. stderr: {err[:500]}"
            )
        return self._result_from_payload(req, payload, duration_ms)

    # --- streaming ----------------------------------------------------------

    async def stream(self, req: LLMRequest) -> AsyncIterator[StreamChunk]:
        argv = self._argv(req, streaming=True)
        prompt = _build_prompt(req)
        timeout = get_settings().gateway.request_timeout_s
        started = time.monotonic()

        proc = await self._spawn(argv, prompt, streaming=True)
        assert proc.stdout is not None
        final_payload: dict[str, Any] | None = None
        deadline = time.monotonic() + timeout

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GatewayError(f"Claude CLI timed out after {timeout:.0f}s")
                try:
                    raw = await asyncio.wait_for(
                        proc.stdout.readline(), timeout=remaining
                    )
                except asyncio.TimeoutError as exc:
                    raise GatewayError(
                        f"Claude CLI timed out after {timeout:.0f}s"
                    ) from exc
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                kind = event.get("type")
                if kind == "stream_event":
                    chunk = _chunk_from_stream_event(event.get("event") or {})
                    if chunk is not None:
                        yield chunk
                elif kind == "rate_limit_event":
                    self.last_rate_limit = event.get("rate_limit_info")
                elif kind == "result":
                    final_payload = event
        finally:
            if proc.returncode is None:
                proc.kill()
            stderr_bytes = b""
            if proc.stderr is not None:
                try:
                    stderr_bytes = await proc.stderr.read()
                except Exception:  # noqa: BLE001 - best effort on teardown
                    stderr_bytes = b""
            await proc.wait()

        if final_payload is None:
            err = stderr_bytes.decode("utf-8", "replace").strip()
            raise GatewayError(
                f"Claude CLI stream ended without a result. stderr: {err[:500]}"
            )

        duration_ms = int((time.monotonic() - started) * 1000)
        yield StreamChunk(
            type="done",
            result=self._result_from_payload(req, final_payload, duration_ms),
        )

    # --- shared -------------------------------------------------------------

    def _result_from_payload(
        self, req: LLMRequest, payload: dict[str, Any], duration_ms: int
    ) -> LLMResult:
        usage = payload.get("usage") or {}
        text = (payload.get("result") or "").strip()
        subtype = payload.get("subtype") or ""
        stop_reason = payload.get("stop_reason") or ""
        is_error = bool(payload.get("is_error"))

        model = ""
        model_usage = payload.get("modelUsage") or {}
        if isinstance(model_usage, dict) and model_usage:
            first = next(iter(model_usage.values()))
            model = (first or {}).get("canonicalModel") or next(iter(model_usage))

        result = LLMResult(
            text=text,
            model=model or self._model_arg(req),
            mode=self.mode,
            stop_reason=stop_reason,
            refused=stop_reason == "refusal",
            tokens_in=int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0),
            tokens_out=int(usage.get("output_tokens") or 0),
            cache_read=int(usage.get("cache_read_input_tokens") or 0),
            cache_write=int(usage.get("cache_creation_input_tokens") or 0),
            duration_ms=duration_ms or int(payload.get("duration_ms") or 0),
            raw={"subtype": subtype, "session_id": payload.get("session_id", "")},
        )

        if is_error or (subtype and subtype != "success"):
            detail = payload.get("api_error_status") or subtype or "unknown error"
            raise GatewayError(f"Claude CLI reported failure: {detail}; {text[:300]}")
        return result

    async def healthcheck(self) -> tuple[bool, str]:
        req = LLMRequest(
            agent="healthcheck",
            messages=[Msg(role="user", content="Reply with the single word: ok")],
            system_stable="Reply with exactly one word and nothing else.",
            effort="low",
            max_tokens=32,
        )
        try:
            result = await self.complete(req)
        except GatewayError as exc:
            return False, str(exc)[:300]
        return bool(result.text), result.text[:60] or "empty response"


# --- helpers ----------------------------------------------------------------


def _build_system(req: LLMRequest) -> str:
    parts = [part for part in (req.system_stable, req.system_volatile) if part]
    if req.json_schema:
        parts.append(schema_instruction(req.json_schema))
    return "\n\n".join(parts)


def _build_prompt(req: LLMRequest) -> str:
    """Flatten the conversation into one prompt.

    The CLI takes a single turn, so prior turns are rendered as a labelled
    transcript. Roles are spelled out so the model can tell them apart.
    """
    if len(req.messages) == 1 and req.messages[0].role == "user":
        return req.messages[0].content

    labels = {"user": "User", "assistant": "Assistant", "system": "Operator"}
    lines: list[str] = []
    for msg in req.messages[:-1]:
        lines.append(f"<{labels.get(msg.role, msg.role)}>\n{msg.content}\n</{labels.get(msg.role, msg.role)}>")
    last = req.messages[-1]
    if lines:
        return (
            "Conversation so far:\n\n"
            + "\n\n".join(lines)
            + f"\n\nRespond to this latest {labels.get(last.role, last.role)} turn:\n\n"
            + last.content
        )
    return last.content


def _chunk_from_stream_event(event: dict[str, Any]) -> StreamChunk | None:
    if event.get("type") != "content_block_delta":
        return None
    delta = event.get("delta") or {}
    delta_type = delta.get("type")
    if delta_type == "text_delta":
        return StreamChunk(type="text", text=delta.get("text") or "")
    if delta_type == "thinking_delta":
        return StreamChunk(type="thinking", text=delta.get("thinking") or "")
    return None


def _last_json_object(text: str) -> dict[str, Any] | None:
    """The CLI prints one JSON object per call, but be tolerant of banners."""
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and parsed.get("type") == "result":
            return parsed
    fallback = extract_json(text)
    return fallback


def _cli_error(code: int | None, stderr: str) -> str:
    hint = ""
    lowered = stderr.lower()
    if "oauth" in lowered or "login" in lowered or "unauthor" in lowered:
        hint = (
            " Set CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`, or switch to "
            "CLAUDE_GATEWAY_MODE=api."
        )
    elif "usage limit" in lowered or "rate limit" in lowered:
        hint = " The subscription usage window looks spent; it rolls every few hours."
    return f"Claude CLI exited with code {code}: {stderr[:500]}{hint}"
