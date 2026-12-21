"""Provider-neutral LLM Adapter Protocol and NullDeterministicAdapter (Increment 3.1).

Increments 3.1 and 3.2 run strictly with ``NullDeterministicAdapter`` (zero LLM
calls, zero external API credentials). Future Increment 3.5 may plug in an
approved provider (such as Gemini API via server-side credentials) without
changing tool authorization, scope injection, or deterministic validation.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from agent.contracts import Domain


@dataclass(frozen=True)
class PlannedToolCall:
    tool_id: str
    raw_args: dict[str, Any]
    domain: Domain


@dataclass(frozen=True)
class ToolPlan:
    domains: tuple[Domain, ...]
    calls: tuple[PlannedToolCall, ...]
    excluded_reasons: tuple[tuple[Domain, str], ...] = ()


class LLMAdapter(Protocol):
    """Provider-neutral interface for future optional LLM planning/synthesis."""

    provider_name: str
    llm_used: bool

    def plan_tools(
        self,
        question: str,
        available_tool_ids: Sequence[str],
    ) -> ToolPlan | None:
        """Return a structured ToolPlan or None to fall back to deterministic routing."""
        ...

    def synthesize_answer(
        self,
        question: str,
        deterministic_summary: str,
        evidence_pairs: Sequence[tuple[str, str]],
    ) -> str:
        """Optionally refine prose while preserving exact verified numbers."""
        ...


class NullDeterministicAdapter:
    """Zero-LLM adapter used throughout Increments 3.1 and 3.2."""

    provider_name: str = "none_deterministic"
    llm_used: bool = False

    def plan_tools(
        self,
        question: str,
        available_tool_ids: Sequence[str],
    ) -> ToolPlan | None:
        return None

    def synthesize_answer(
        self,
        question: str,
        deterministic_summary: str,
        evidence_pairs: Sequence[tuple[str, str]],
    ) -> str:
        return deterministic_summary
