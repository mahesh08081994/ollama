"""Builders shared across the tests."""

from __future__ import annotations

from typing import Any


def evidence(
    source: str = "resume", reference: str = "experience/0/bullets/0"
) -> list[dict[str, Any]]:
    """The evidence shape every suggestion must carry to be applied."""
    return [{"source": source, "reference": reference, "quote": "cut reconciliation time"}]
