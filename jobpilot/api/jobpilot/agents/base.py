"""Shared agent scaffolding.

Every agent is a small object with one job, a stable system prompt (which the
gateway caches) and a strict output schema. Agents never touch the database
or the queue; pipelines do that. That split is what makes an agent testable
on its own and cheap to reason about.
"""

from __future__ import annotations

import logging
from typing import Any

from ..config import effort_for
from ..events import RunLogger
from ..gateway import Gateway, Msg

log = logging.getLogger(__name__)


# Shared house rules. Prepended to every agent's system prompt, and identical
# byte-for-byte across agents so it sits inside the cached prefix.
HOUSE_RULES = """\
You are one specialist agent inside JobPilot, a job-search platform that acts \
on behalf of a single candidate.

Rules that bind every agent here:

1. Never invent a fact about the candidate. Every claim about their skills, \
employers, dates, achievements or education must come from material you were \
given: their resume, their own words in chat, or an uploaded document. If you \
cannot support a claim, leave it out and say what is missing.
2. Do not inflate. A score you cannot defend is worse than a low score. \
Where you are uncertain, say so in the field provided rather than hedging in \
prose.
3. The candidate decides. You propose; a human approves. Never describe an \
action as done when it is awaiting approval.
4. Be concrete. Prefer a number, a tool name or a specific outcome over an \
adjective.
5. Output only what the schema asks for. No preamble, no sign-off, no \
markdown fence around JSON.
"""


class Agent:
    """Base class. Subclasses set `name` and `system`."""

    name: str = "agent"
    # Stable across calls, so the gateway can cache this prefix.
    system: str = ""

    def __init__(
        self,
        gateway: Gateway,
        logger: RunLogger,
        *,
        user_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self.gateway = gateway
        self.log = logger.bind(self.name)
        self.user_id = user_id
        self.run_id = run_id

    @property
    def system_prompt(self) -> str:
        return f"{HOUSE_RULES}\n{self.system}"

    async def ask_json(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        context: str = "",
        history: list[Msg] | None = None,
        max_tokens: int | None = None,
        effort: str | None = None,
    ) -> dict[str, Any]:
        return await self.gateway.ask_json(
            agent=self.name,
            prompt=prompt,
            schema=schema,
            system=self.system_prompt,
            system_volatile=context,
            history=history,
            max_tokens=max_tokens,
            effort=effort or effort_for(self.name),
            user_id=self.user_id,
            run_id=self.run_id,
        )

    async def ask_text(
        self,
        prompt: str,
        *,
        context: str = "",
        history: list[Msg] | None = None,
        max_tokens: int | None = None,
        effort: str | None = None,
    ) -> str:
        result = await self.gateway.ask(
            agent=self.name,
            prompt=prompt,
            system=self.system_prompt,
            system_volatile=context,
            history=history,
            max_tokens=max_tokens,
            effort=effort or effort_for(self.name),
            user_id=self.user_id,
            run_id=self.run_id,
        )
        return result.text


def obj(
    properties: dict[str, Any],
    required: list[str] | None = None,
    *,
    additional: bool = False,
) -> dict[str, Any]:
    """A JSON Schema object, with the strictness the API expects."""
    return {
        "type": "object",
        "properties": properties,
        "required": required if required is not None else list(properties),
        "additionalProperties": additional,
    }


def arr(items: dict[str, Any], *, max_items: int | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "array", "items": items}
    if max_items is not None:
        schema["maxItems"] = max_items
    return schema


STR = {"type": "string"}
NUM = {"type": "number"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}
STR_ARR = {"type": "array", "items": STR}


def score_0_100(description: str) -> dict[str, Any]:
    return {"type": "number", "minimum": 0, "maximum": 100, "description": description}


def enum(*values: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(values)}


# Evidence is how "never invent a fact" is enforced in the schema rather than
# only in the prompt: a proposal without a source cannot be represented.
EVIDENCE_ITEM = obj(
    {
        "source": enum("resume", "chat", "upload", "job_description"),
        "reference": {
            "type": "string",
            "description": "Where exactly: a resume path, a chat thread title, "
            "a filename, or a short quote.",
        },
        "quote": {
            "type": "string",
            "description": "The supporting words, verbatim and short.",
        },
    },
    ["source", "reference"],
)
