"""历史扁平化记忆格式向四字段 SessionMemory 的迁移逻辑。"""

from __future__ import annotations

from typing import Any


LEGACY_MEMORY_KEYS = frozenset({
    "unlocked_client_info",
    "unlocked_profile",
    "summaries",
    "clinical_summaries",
    "completed_sessions",
    "unresolved_topics",
    "homework",
    "interventions_used",
    "risk_history",
    "supervisor_feedback",
    "relationship_events",
    "between_session_context",
    "last_client_closing",
    "confirmed_goals",
    "evolving_profile",
})

_LEGACY_AUDIT_KEYS = (
    "homework",
    "unresolved_topics",
    "interventions_used",
    "risk_history",
    "supervisor_feedback",
    "relationship_events",
    "last_client_closing",
)

_RISK_ORDER = {
    "low": 0,
    "medium": 1,
    "high": 2,
    "imminent": 3,
}


def _legacy_session_number(value: dict[str, Any]) -> int:
    try:
        return max(1, int(value.get("completed_sessions") or 1))
    except (TypeError, ValueError):
        return 1


def _legacy_clinical_by_index(value: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Map each legacy E.9 summary to its session index (positional fallback)."""
    by_index: dict[int, dict[str, Any]] = {}
    for position, raw in enumerate(value.get("clinical_summaries") or [], start=1):
        if not isinstance(raw, dict):
            continue
        index = raw.get("session_index")
        by_index[int(index) if isinstance(index, int) and index >= 1 else position] = raw
    return by_index


def _legacy_session_recaps(
    value: dict[str, Any], clinical: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fold the flat ``summaries`` + ``clinical_summaries`` pair into recaps."""
    summaries = [str(item) for item in (value.get("summaries") or [])]
    count = max(len(summaries), max(clinical, default=0), _legacy_session_number(value))
    recaps: list[dict[str, Any]] = []
    for index in range(1, count + 1):
        payload = clinical.get(index)
        recap: dict[str, Any] = {
            "session_index": index,
            "summary": summaries[index - 1] if index - 1 < len(summaries) else "",
        }
        if isinstance(payload, dict):
            recap.update({
                "clinical_summary": str(payload.get("session_summary_abstract") or ""),
                "goal_assessment": payload.get("goal_assessment") or {},
                "client_state_analysis": payload.get("client_state_analysis") or {},
                "homework": [str(item) for item in (payload.get("homework") or [])],
            })
        recaps.append(recap)
    return recaps


def _legacy_homework(value: dict[str, Any]) -> list[dict[str, Any]]:
    session = _legacy_session_number(value)
    items: list[dict[str, Any]] = []
    for position, raw in enumerate(value.get("homework") or [], start=1):
        text = str(raw).strip()
        if not text:
            continue
        items.append({
            "item_id": f"homework-s{session}-{position}",
            "text": text,
            "source_session": session,
            "status": "open",
            "carried_sessions": 0,
        })
    return items


def _legacy_checklist(
    value: dict[str, Any], clinical: dict[int, dict[str, Any]]
) -> dict[str, Any]:
    """Archive legacy E.9 checklist fields and keep legacy topics as open items."""
    session = _legacy_session_number(value)
    fields = (
        "completed_items",
        "important_information",
        "important_methods",
        "important_results",
        "pending_items",
    )
    per_session = [
        {
            "session_index": index,
            **{
                field: [str(item) for item in (payload.get(field) or [])]
                for field in fields
            },
        }
        for index, payload in sorted(clinical.items())
    ]
    open_items = [
        {
            "item_id": f"topic-{position}",
            "kind": "topic",
            "text": str(raw),
            "source_session": session,
            "status": "open",
            "needs_verification": True,
        }
        for position, raw in enumerate(value.get("unresolved_topics") or [], start=1)
        if str(raw).strip()
    ]
    return {
        "per_session": per_session,
        "open_items": open_items,
        "pending_verification": [],
    }


def _legacy_risk_level(levels: list[str]) -> str:
    best = "low"
    for raw in levels:
        candidate = raw.value if hasattr(raw, "value") else str(raw)
        if candidate in _RISK_ORDER and _RISK_ORDER[candidate] > _RISK_ORDER[best]:
            best = candidate
    return best


def _fold_legacy_audit(
    value: dict[str, Any], recaps: list[dict[str, Any]]
) -> list[str]:
    """Attach unattributed legacy audit lists to the newest recap."""
    levels = [str(item) for item in (value.get("risk_history") or [])]
    feedback = [str(item) for item in (value.get("supervisor_feedback") or [])]
    events = [str(item) for item in (value.get("relationship_events") or [])]
    interventions = [str(item) for item in (value.get("interventions_used") or [])]
    closing = str(value.get("last_client_closing") or "")
    if not recaps:
        return []
    last = recaps[-1]
    if levels:
        last["risk"] = {
            "session_index": last["session_index"],
            "level": _legacy_risk_level(levels),
            "categories": [],
            "evidence": [f"legacy risk_history: {'、'.join(levels)}"],
        }
    if feedback:
        last["safety_notes"] = list(last.get("safety_notes") or []) + feedback
    if events:
        last["relationship_events"] = list(last.get("relationship_events") or []) + events
    if interventions:
        last["interventions_used"] = list(dict.fromkeys(
            list(last.get("interventions_used") or []) + interventions
        ))
    if closing:
        last["client_closing"] = closing
    if levels or feedback or events or interventions:
        return [
            "legacy flat lists (interventions_used/risk_history/supervisor_feedback/"
            "relationship_events) carried no session index; attached to session "
            f"{last['session_index']}"
        ]
    return []


def fold_legacy_memory(value: dict[str, Any]) -> dict[str, Any]:
    """Convert one legacy flat memory payload into the four-field structure."""
    value = dict(value)
    warnings = [str(item) for item in (value.get("migration_warnings") or [])]
    if "known_background" not in value:
        legacy_profile = value.get("unlocked_profile")
        if "unlocked_client_info" in value:
            value["known_background"] = value["unlocked_client_info"]
        elif isinstance(legacy_profile, dict):
            value["known_background"] = {
                "client_id": legacy_profile.get("client_id", ""),
                "facts": legacy_profile.get("facts", []),
                "updated_session": value.get("completed_sessions", 0),
            }
            warnings.append(
                "legacy unlocked_profile detected; preloaded background, language "
                "style and core demands were discarded and dialogue replay is required"
            )
    if {"session_recaps", "last_homework", "checklist"}.issubset(value):
        leftover = sorted(set(value) & set(_LEGACY_AUDIT_KEYS))
        if leftover:
            warnings.append(
                "legacy flat keys coexisted with the four-field layout and were "
                "dropped: " + ",".join(leftover)
            )
    else:
        clinical = _legacy_clinical_by_index(value)
        recaps = _legacy_session_recaps(value, clinical)
        warnings.extend(_fold_legacy_audit(value, recaps))
        value.setdefault("session_recaps", recaps)
        value.setdefault("last_homework", _legacy_homework(value))
        value.setdefault("checklist", _legacy_checklist(value, clinical))
    for key in LEGACY_MEMORY_KEYS | {"migration_warnings"}:
        value.pop(key, None)
    if warnings:
        value["migration_warnings"] = list(dict.fromkeys(warnings))
    return value
