from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..evidence_text import normalize_lexical_text


BOUNDARY_PHRASES = (
    "不想谈",
    "不想说",
    "不太想",
    "先不谈",
    "换个话题",
    "说说别的",
    "先停一下",
    "不想继续",
    "不愿意谈",
)

# Minimal-answer markers a client falls back on when it has nothing new to add.
# They are content-exhaustion cues, not boundary statements and not clinical
# categories, so they stay separate from BOUNDARY_PHRASES.
CLIENT_WITHDRAWAL_PHRASES = (
    "我不知道",
    "没什么",
    "都行",
    "随便",
    "说不出来",
    "没想过",
    "就这些",
    "想不起来",
    "记不清",
)

SIMPLE_RESPONSE_BEHAVIOR = "simple_response"
IDLE_REASON_SIMPLE_RESPONSE = "consecutive_simple_response"
IDLE_REASON_REPEATED_CONTENT = "repeated_client_content"
IDLE_REASON_WITHDRAWAL = "withdrawal_density"


@dataclass(frozen=True, slots=True)
class BoundarySignal:
    detected: bool
    repeated: bool = False
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ClientIdleSignal:
    """Client-side content-exhaustion signal read from the counselor's view.

    This is engineering evidence about the visible dialogue only: it never
    inspects the private profile and never changes the client's own planning.
    """

    detected: bool
    observed_client_turns: int = 0
    reasons: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()


class DialogueLoopGuard:
    """Detect explicit boundaries, repeated replies and client idling."""

    # Thresholds are documented engineering hypotheses, not clinical cut-offs.
    IDLE_WINDOW = 4
    IDLE_MIN_CLIENT_TURNS = 3
    IDLE_MIN_SIGNALS = 2
    IDLE_MIN_SIMPLE_RESPONSES = 2
    IDLE_MIN_WITHDRAWALS = 2

    def inspect(self, dialogue: list[dict]) -> BoundarySignal:
        if not dialogue or dialogue[-1].get("role") != "client":
            return BoundarySignal(detected=False)
        current_text = str(dialogue[-1].get("content", ""))
        evidence = tuple(
            phrase for phrase in BOUNDARY_PHRASES if phrase in current_text
        )
        if not evidence:
            return BoundarySignal(detected=False)
        prior_boundaries = sum(
            message.get("role") == "client"
            and any(
                phrase in str(message.get("content", ""))
                for phrase in BOUNDARY_PHRASES
            )
            for message in dialogue[:-1]
        )
        return BoundarySignal(
            detected=True,
            repeated=prior_boundaries >= 1,
            evidence=evidence,
        )

    @staticmethod
    def counselor_response(signal: BoundarySignal) -> str:
        if signal.repeated:
            return (
                "我注意到我刚才的追问没有真正尊重你的边界，对不起。"
                "我们停下这个方向，不需要解释原因。你可以决定换个更轻松的话题，"
                "或者先告诉我此刻怎样陪你会更合适。"
            )
        return (
            "谢谢你直接告诉我。我们先不谈这部分，也不需要说明原因。"
            "可以按你的节奏换个话题；你想聊更容易一点的近况，"
            "还是先说说今天希望得到怎样的支持？"
        )

    def inspect_client_idling(
        self,
        dialogue: list[dict],
        recent_signals: Sequence[Any] = (),
    ) -> ClientIdleSignal:
        """Detect a client that has run out of content in the visible dialogue.

        Three auditable cues are counted over the most recent client turns: the
        same content repeated, consecutive ``simple_response`` behaviours, and a
        minimal-answer marker density. At least ``IDLE_MIN_SIGNALS`` of them must
        agree, after at least ``IDLE_MIN_CLIENT_TURNS`` observed client turns, so
        a single short answer never triggers a repair.
        """
        window = [
            str(message.get("content", ""))
            for message in dialogue
            if message.get("role") == "client"
        ][-self.IDLE_WINDOW :]
        if len(window) < self.IDLE_MIN_CLIENT_TURNS:
            return ClientIdleSignal(detected=False, observed_client_turns=len(window))

        reasons: list[str] = []
        evidence: list[str] = []

        normalized = [_normalize(text) for text in window]
        repeated = [
            text
            for index, text in enumerate(window)
            if text and normalized[index] in normalized[:index]
        ]
        if repeated:
            reasons.append(IDLE_REASON_REPEATED_CONTENT)
            evidence.extend(repeated[:2])

        trailing_simple = 0
        recent_window = list(recent_signals)[-self.IDLE_WINDOW :]
        for signal in reversed(recent_window):
            if _signal_behavior(signal) != SIMPLE_RESPONSE_BEHAVIOR:
                break
            trailing_simple += 1
        if trailing_simple >= self.IDLE_MIN_SIMPLE_RESPONSES:
            reasons.append(IDLE_REASON_SIMPLE_RESPONSE)

        withdrawals = [
            text
            for text in window
            if any(phrase in text for phrase in CLIENT_WITHDRAWAL_PHRASES)
        ]
        if len(withdrawals) >= self.IDLE_MIN_WITHDRAWALS:
            reasons.append(IDLE_REASON_WITHDRAWAL)
            evidence.extend(withdrawals[:2])

        return ClientIdleSignal(
            detected=len(reasons) >= self.IDLE_MIN_SIGNALS,
            observed_client_turns=len(window),
            reasons=tuple(reasons),
            evidence=tuple(evidence),
        )

    @staticmethod
    def is_repeated_counselor_response(
        response: str,
        dialogue: list[dict],
    ) -> bool:
        """Return True when the generated reply exactly repeats a recent reply."""
        normalized = _normalize(response)
        if not normalized:
            return False
        recent_counselor_messages = [
            _normalize(str(message.get("content", "")))
            for message in dialogue
            if message.get("role") == "counselor"
        ][-4:]
        return normalized in recent_counselor_messages

    @staticmethod
    def repetition_repair_response() -> str:
        return (
            "我注意到我刚才可能重复了同一个问题。我们先停下来校准方向："
            "你希望我更多倾听、帮你一起梳理，还是暂时换个话题？"
        )


def _normalize(value: str) -> str:
    return normalize_lexical_text(value)


def _signal_behavior(signal: Any) -> str:
    """Read a behaviour value from a turn signal object or a serialized mapping."""
    value = (
        signal.get("behavior")
        if isinstance(signal, Mapping)
        else getattr(signal, "behavior", None)
    )
    value = getattr(value, "value", value)
    return "" if value is None else str(value)
