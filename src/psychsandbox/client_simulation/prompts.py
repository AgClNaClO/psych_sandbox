"""Template-based prompts for the two-stage simulated-client pipeline.

These are Jinja2 template paths under ``prompts/simclient/``.  The templates are
rendered at each call site with the validated, Pydantic-typed payload
(see ``agents/client.py`` and ``prompt_pipeline.py``).
"""

from __future__ import annotations

from ..domain import ClientProfile, ClientTurnSignal, Message

CLIENT_PROMPT_VERSION = "psycheval_patientact_v10"


def recent_dialogue(messages: list[Message], counselor_message: str) -> list[dict]:
    """Retain the same eight-message window, sending the current line once."""
    window = messages[-8:]
    if window and window[-1].role == "counselor" and window[-1].content == counselor_message:
        window = window[:-1]
    return [item.model_dump(mode="json", include={"role", "turn_index", "content"}) for item in window]


def signal_history(signals: list[ClientTurnSignal]) -> list[dict]:
    return [
        item.model_dump(mode="json", exclude={"policy", "planning_model_calls"})
        for item in signals[-3:]
    ]


def planning_profile(profile: ClientProfile) -> dict:
    """Keep the private formulation and facts, leaving the source index and
    retrieval machinery with the local disclosure gate.
    """
    return profile.model_dump(
        mode="json",
        exclude={
            "evidence_nodes": True,
            "disclosure_items": {"__all__": {
                "evidence_ids", "activation_tags", "activation_examples",
                "session_scope", "depends_on",
            }},
        },
    )


# Jinja2 template paths (rooted at the repo ``prompts/`` directory).
CLIENT_PLANNER_TEMPLATE = "simclient/planner_system.jinja2"
CLIENT_UTTERANCE_TEMPLATE = "simclient/utterance_system.jinja2"

__all__ = [
    "CLIENT_PLANNER_TEMPLATE",
    "CLIENT_PROMPT_VERSION",
    "CLIENT_UTTERANCE_TEMPLATE",
    "planning_profile",
    "recent_dialogue",
    "signal_history",
]
