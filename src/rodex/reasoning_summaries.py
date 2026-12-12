"""Public Codex reasoning summaries. Only the typed summary fields are displayable."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .agent_trace import _canonical_record_turn_id
from .agent_trace_privacy import contains_codex_encrypted_value
from .rollout_turn_lifecycle import RolloutTurnLifecycle

SUMMARY_DELTA = "item/reasoning/summaryTextDelta"


def public_summary_text(sections: object) -> str:
    """Read App Server string sections or Responses summary_text blocks, never content."""
    if not isinstance(sections, list):
        return ""
    parts = []
    for section in sections:
        if isinstance(section, Mapping):
            section = section.get("text") if section.get("type") == "summary_text" else None
        if isinstance(section, str) and section.strip() and not contains_codex_encrypted_value(section):
            parts.append(section)
    return "\n\n".join(parts)


@dataclass
class _TurnSummaries:
    applied: str | None = None
    items: dict[str | int, str] = field(default_factory=dict)


def summary_turns(records: Iterable[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Join the applied setting and the two native copies of each public summary."""
    lifecycle = RolloutTurnLifecycle()
    turns: dict[str, _TurnSummaries] = {}
    applied = None
    for ordinal, record in enumerate(records):
        kind = record.get("type")
        payload = record.get("payload")
        if not isinstance(payload, dict) or kind not in ("turn_context", "event_msg", "response_item"):
            continue
        try:
            explicit = _canonical_record_turn_id(kind, payload)
        except ValueError:
            # Internal compaction labels have no public turn identity.
            continue
        event = payload.get("type")
        turn_id = lifecycle.observe(kind, event, explicit).codex_turn_id
        if kind == "event_msg" and event == "thread_settings_applied":
            # The setting can arrive before task_started or during the turn.
            # Codex 0.177.3 writes a constant "none" to turn_context.summary.
            settings = payload.get("thread_settings")
            mode = settings.get("reasoning_summary") if isinstance(settings, dict) else None
            applied = mode if mode in ("none", "auto", "concise", "detailed") else None
            if turn_id in turns:
                turns[turn_id].applied = applied
            continue
        if turn_id is None:
            continue
        if turn_id not in turns:
            turns[turn_id] = _TurnSummaries(applied=applied)
        turn = turns[turn_id]
        if kind == "response_item" and event == "reasoning":
            item = payload
            sections = item.get("summary")
        elif kind == "event_msg" and event == "item_completed":
            item = payload.get("item")
            if not isinstance(item, dict) or item.get("type") != "Reasoning":
                continue
            sections = item.get("summary_text")
        else:
            continue
        item_id = item.get("id")
        key = item_id if isinstance(item_id, str) and item_id else ordinal
        turn.items[key] = public_summary_text(sections) or turn.items.get(key, "")
    return [
        {
            "codex_turn_id": turn_id,
            "applied_reasoning_summary": turn.applied,
            "reasoning_items": len(turn.items),
            "items_with_summary": sum(bool(text) for text in turn.items.values()),
            "summaries": [text for text in turn.items.values() if text],
        }
        for turn_id, turn in list(turns.items())[-limit:]
    ]
