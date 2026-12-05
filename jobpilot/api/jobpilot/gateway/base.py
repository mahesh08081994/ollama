"""Gateway contract shared by both Claude backends.

Agents depend on this interface only. Swapping the subscription-backed CLI
backend for the API backend (or back) is a config change.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Literal, Protocol

Role = Literal["user", "assistant", "system"]


@dataclass
class Msg:
    role: Role
    content: str

    def to_api(self) -> dict[str, Any]:
        return {"role": self.role, "content": self.content}


@dataclass
class LLMRequest:
    agent: str
    messages: list[Msg]
    # Split into a stable prefix (cached) and a volatile tail. Order matters:
    # the API renders tools -> system -> messages, and any byte change in the
    # prefix invalidates the cache after it.
    system_stable: str = ""
    system_volatile: str = ""
    json_schema: dict[str, Any] | None = None
    max_tokens: int | None = None
    effort: str | None = None
    model: str | None = None
    thinking_display: Literal["omitted", "summarized"] = "omitted"
    # Caller-supplied hint for the budget guard; purely advisory.
    estimated_tokens: int = 0


@dataclass
class LLMResult:
    text: str = ""
    data: dict[str, Any] | None = None
    model: str = ""
    mode: str = ""
    stop_reason: str = ""
    refused: bool = False
    refusal_category: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cache_write: int = 0
    duration_ms: int = 0
    thinking: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.refused and bool(self.text or self.data)


@dataclass
class StreamChunk:
    type: Literal["text", "thinking", "done"]
    text: str = ""
    result: LLMResult | None = None


class Backend(Protocol):
    """One way of reaching Claude."""

    mode: str

    async def complete(self, req: LLMRequest) -> LLMResult: ...

    def stream(self, req: LLMRequest) -> AsyncIterator[StreamChunk]: ...

    async def healthcheck(self) -> tuple[bool, str]: ...


class GatewayError(RuntimeError):
    """Raised when Claude could not be reached or produced nothing usable."""


class BudgetExceeded(GatewayError):
    """The rolling token budget for the current window is spent."""


class SlowFailure(GatewayError):
    """A call that failed only after spending minutes failing.

    Observed: the CLI answers an unusable request with "401; Authentication
    error · This may be a temporary network issue, please try again" — but
    takes about 185 seconds to say so, having already retried internally
    (`duration_ms` showed 123s of that spent on one API call). The wording
    invites a retry; the duration is the reason not to take the invitation.

    No claim is made here about *why* it was slow. The useful fact is
    narrower: a failure that took this long is not the transient blip its own
    message describes, and three attempts turn a 3-minute failure into a
    9-minute one. Something is wrong that another identical call will not fix.
    """

    def __init__(self, message: str, *, elapsed_s: float) -> None:
        super().__init__(message)
        self.elapsed_s = elapsed_s


class Refused(GatewayError):
    """Claude declined the request on safety grounds."""

    def __init__(self, category: str, explanation: str = "") -> None:
        super().__init__(f"Claude declined this request ({category or 'unspecified'})")
        self.category = category
        self.explanation = explanation


# --- JSON extraction --------------------------------------------------------
# The API backend constrains output with a JSON schema, so parsing is trivial
# there. The CLI backend returns prose, so we have to find the JSON in it.

_FENCE_RE = re.compile(r"```(?:json)?\s*(.+?)\s*```", re.DOTALL | re.IGNORECASE)


def extract_json(text: str) -> dict[str, Any] | None:
    """Best-effort: pull the first JSON object or array out of model output."""
    if not text:
        return None

    candidates: list[str] = []
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        candidates.append(stripped)
    candidates.extend(match.group(1) for match in _FENCE_RE.finditer(text))
    balanced = _first_balanced(text)
    if balanced:
        candidates.append(balanced)

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            return {"items": parsed}
    return None


def _first_balanced(text: str) -> str | None:
    """Scan for the first balanced {...} / [...] run, ignoring braces in strings."""
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        if start == -1:
            continue
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            char = text[index]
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
            elif char == opener:
                depth += 1
            elif char == closer:
                depth -= 1
                if depth == 0:
                    return text[start : index + 1]
    return None


def schema_instruction(schema: dict[str, Any]) -> str:
    """Prompt-level contract used by the CLI backend, which has no schema param."""
    return (
        "Reply with a single JSON object and nothing else: no prose before or "
        "after it, no markdown fence, no explanation. It must validate against "
        "this JSON Schema:\n"
        f"{json.dumps(schema, sort_keys=True, separators=(',', ':'))}"
    )
