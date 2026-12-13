"""咨询对话回合控制、防重复机制与危机安全状态机测试。"""

from __future__ import annotations

import asyncio
import pytest
from psychsandbox.agents import CounselorAgent
from psychsandbox.domain import (
    ClientBehaviorType,
    ClientState,
    ClientTurnSignal,
    CounselorActorOutput,
    CounselorPlanning,
    DisclosureItem,
    RiskAssessment,
    RiskLevel,
    SandboxConfig,
    SessionMemory,
    TrustTier,
    UnlockedClientInfo,
)
from psychsandbox.runtime import (
    CounselingSandbox,
    DialogueLoopGuard,
    DisclosureGate,
    SemanticActivationMatcher,
)
from psychsandbox.runtime.dialogue_guard import (
    IDLE_REASON_REPEATED_CONTENT,
    IDLE_REASON_SIMPLE_RESPONSE,
    IDLE_REASON_WITHDRAWAL,
)
from psychsandbox.runtime.disclosure import (
    TagActivationMatcher,
    create_activation_matcher,
)
from tests.deterministic_gateway import (
    DISABLED_LOGPROB_SCORING,
    DeterministicGateway,
)
from psychsandbox.domain import RiskLevel
from psychsandbox.runtime import SafetyStateMachine


# --- 来自 test_dialogue_loop.py ---
def _memory_for(sample_case) -> SessionMemory:
    return SessionMemory(
        case_id=sample_case.case_id,
        known_background=UnlockedClientInfo(
            client_id=sample_case.profile.client_id
        ),
    )


def test_single_generic_tag_does_not_activate_hidden_memory(sample_case):
    state = sample_case.profile.initial_state.model_copy(update={"trust": 0})
    decision = DisclosureGate().evaluate(
        sample_case.profile,
        state,
        "这对你最直接的影响是什么？",
        set(),
    )
    growth_ids = {
        fact.item_id
        for fact in sample_case.profile.disclosure_items
        if fact.category == "growth_experience"
    }
    assert growth_ids
    assert growth_ids.isdisjoint(decision.activated_fact_ids)


def test_shared_activation_tags_are_reported_as_ambiguous(sample_case):
    state = sample_case.profile.initial_state.model_copy(update={"trust": 0})
    decision = DisclosureGate().evaluate(
        sample_case.profile,
        state,
        "可以谈谈过去的成长经历吗？",
        set(),
    )
    growth_ids = {
        fact.item_id
        for fact in sample_case.profile.disclosure_items
        if fact.category == "growth_experience"
    }
    assert growth_ids
    assert growth_ids.issubset(set(decision.ambiguous_fact_ids))
    assert growth_ids.isdisjoint(decision.activated_fact_ids)


def test_counselor_respects_explicit_topic_boundary(sample_case):
    client_message = "我不太想现在谈这个。我们能不能先说说别的？"
    result = asyncio.run(
        CounselorAgent(DeterministicGateway()).respond(
            memory=_memory_for(sample_case),
            plan=sample_case.global_plan[0],
            dialogue=[{"role": "client", "content": client_message}],
            risk=RiskAssessment(level=RiskLevel.LOW),
            counselor_turn_count=1,
        )
    )
    assert "先不谈" in result.response
    assert "最直接的影响" not in result.response
    assert result.decision.selected_atomic_skill_ids == []


def test_repeated_boundary_triggers_relationship_repair(sample_case):
    client_message = "我不太想现在谈这个。我们能不能先说说别的？"
    result = asyncio.run(
        CounselorAgent(DeterministicGateway()).respond(
            memory=_memory_for(sample_case),
            plan=sample_case.global_plan[0],
            dialogue=[
                {"role": "client", "content": client_message},
                {"role": "counselor", "content": "这对你最直接的影响是什么？"},
                {"role": "client", "content": client_message},
            ],
            risk=RiskAssessment(level=RiskLevel.LOW),
            counselor_turn_count=2,
        )
    )
    assert "对不起" in result.response
    assert "停下" in result.response


def test_exact_counselor_reply_is_detected_as_repetition():
    guard = DialogueLoopGuard()
    response = "这对你最直接的影响是什么？"
    assert guard.is_repeated_counselor_response(
        response,
        [
            {"role": "counselor", "content": response},
            {"role": "client", "content": "我不想谈这个。"},
        ],
    )


def test_original_case_does_not_enter_refusal_loop(root, tmp_path, repository):
    sandbox = CounselingSandbox(
        SandboxConfig(
            project_root=root,
            max_turns_per_session=4,
            rft={"enabled": False},
            logprob_scoring=DISABLED_LOGPROB_SCORING,
            database_path=tmp_path / "dialogue-loop.sqlite3",
            trace_dir=tmp_path / "dialogue-loop-traces",
        ),
            gateway=DeterministicGateway(),
            repository=repository,
    )
    result = asyncio.run(
        sandbox.run_case("psycheval-cbt-001", session_count=1)
    )
    messages = result.sessions[0].messages
    refusal_count = sum(
        message.role == "client"
        and ("不想现在谈" in message.content or "暂时不想谈" in message.content)
        for message in messages
    )
    counselor_messages = [
        message.content for message in messages if message.role == "counselor"
    ]
    assert refusal_count <= 1
    assert len(counselor_messages) == len(set(counselor_messages))


def _client(text: str) -> dict:
    return {"role": "client", "content": text}


def _counselor(text: str) -> dict:
    return {"role": "counselor", "content": text}


def test_repeated_minimal_client_turns_are_detected_as_idling():
    history = [
        _counselor("我们谈谈这周的情况。"),
        _client("我不知道。"),
        _counselor("那睡眠呢？"),
        _client("没什么。"),
        _counselor("上周有没有变化？"),
    ]
    signal = DialogueLoopGuard().inspect_client_idling([*history, _client("我不知道。")])
    assert signal.detected
    assert signal.observed_client_turns == 3
    assert IDLE_REASON_REPEATED_CONTENT in signal.reasons
    assert IDLE_REASON_WITHDRAWAL in signal.reasons
    assert IDLE_REASON_SIMPLE_RESPONSE not in signal.reasons


def test_single_idling_cue_does_not_trigger_a_repair():
    history = [
        _counselor("最近怎么样？"),
        _client("我不知道。"),
        _counselor("那从最近的一天说起？"),
        _client("没什么。"),
        _counselor("周三呢？"),
    ]
    signal = DialogueLoopGuard().inspect_client_idling([*history, _client("都行吧。")])
    assert signal.observed_client_turns == 3
    assert signal.reasons == (IDLE_REASON_WITHDRAWAL,)
    assert not signal.detected
    unrelated = DialogueLoopGuard().inspect_client_idling(
        [
            _counselor("最近怎么样？"),
            _client("我不知道。"),
            _counselor("那从最近的一天说起？"),
            _client("周一开了会。"),
            _counselor("会上发生了什么？"),
            _client("周三去看了朋友。"),
        ],
    )
    assert unrelated.reasons == ()
    assert not unrelated.detected


def test_consecutive_simple_responses_alone_do_not_repair():
    guard = DialogueLoopGuard()
    signals = [
        ClientTurnSignal(behavior=ClientBehaviorType.COGNITIVE_EXPLORATION),
        ClientTurnSignal(behavior=ClientBehaviorType.SIMPLE_RESPONSE),
        ClientTurnSignal(behavior=ClientBehaviorType.SIMPLE_RESPONSE),
    ]
    history = [
        _counselor("周一发生了什么？"),
        _client("周一开了会。"),
        _counselor("周二呢？"),
        _client("周二在家休息。"),
        _counselor("周三呢？"),
    ]
    signal = guard.inspect_client_idling([*history, _client("周三去看了朋友。")], signals)
    assert signal.reasons == (IDLE_REASON_SIMPLE_RESPONSE,)
    assert not signal.detected
    combined = guard.inspect_client_idling(
        [
            _counselor("周一发生了什么？"),
            _client("没什么。"),
            _counselor("周二呢？"),
            _client("我不知道。"),
            _counselor("周三呢？"),
            _client("都行吧。"),
        ],
        signals,
    )
    assert combined.detected
    assert combined.reasons == (IDLE_REASON_SIMPLE_RESPONSE, IDLE_REASON_WITHDRAWAL)


def test_idling_requires_enough_observed_client_turns():
    history = [_counselor("最近？"), _client("我不知道。")]
    signal = DialogueLoopGuard().inspect_client_idling([*history, _client("没什么。")])
    assert signal.observed_client_turns == 2
    assert not signal.detected


def test_persisting_idle_signal_leaves_each_reply_to_the_counselor(sample_case, monkeypatch):
    gateway = DeterministicGateway()
    complete = gateway.complete_structured
    calls = []
    replies = {
        "没什么。": "我们可以先慢下来，按你的节奏聊。",
        "我想说说肩膀发紧。": "我听到了，肩膀发紧。我们可以先留意这份感觉。",
        "再说也说不出来了。": "我们就先停在这里，你可以休息一下。",
    }

    async def respond_to_latest(**kwargs):
        payload = kwargs["input_payload"]
        latest = payload["dialogue"][-1]["content"]
        calls.append((kwargs["output_schema"], latest, payload.get("dialogue_stalled")))
        assert "空转" in kwargs["system_prompt"]
        result = await complete(**kwargs)
        if isinstance(result, CounselorActorOutput):
            result.response = replies[latest]
        return result

    monkeypatch.setattr(gateway, "complete_structured", respond_to_latest)
    agent = CounselorAgent(gateway)
    history = [
        _counselor("最近有什么想聊的？"),
        _client("我不知道。"),
        _counselor("这一周有什么变化？"),
        _client("没什么特别的。"),
        _counselor("有哪一天感觉不一样吗？"),
    ]

    async def run_turns():
        for turn_count, latest in enumerate(replies, start=3):
            history.append(_client(latest))
            result = await agent.respond(
                memory=_memory_for(sample_case),
                plan=sample_case.global_plan[0],
                dialogue=history,
                risk=RiskAssessment(level=RiskLevel.LOW),
                counselor_turn_count=turn_count,
                recent_signals=[
                    ClientTurnSignal(behavior=ClientBehaviorType.SIMPLE_RESPONSE)
                ] * 2,
            )
            assert result.response == replies[latest]
            history.append(_counselor(result.response))

    asyncio.run(run_turns())
    assert calls == [
        (schema, latest, True)
        for latest in replies
        for schema in (CounselorPlanning, CounselorActorOutput)
    ]


def test_semantic_topic_matcher_recovers_variants_the_tag_matcher_misses(sample_case):
    item = DisclosureItem(
        item_id="coworker-relation",
        evidence_ids=["coworker-relation"],
        content="A private coworker conflict story.",
        activation_tags=["同事关系"],
        trust_tier=TrustTier.MODERATE,
    )
    profile = sample_case.profile.model_copy(update={"disclosure_items": [item]})
    text = "我想谈谈我和同事之间的关系模式。"
    state = ClientState(trust=0.5)
    default = DisclosureGate().evaluate(profile, state, text, set())
    semantic = DisclosureGate(SemanticActivationMatcher()).evaluate(
        profile, state, text, set()
    )
    assert default.activated_fact_ids == []
    assert semantic.activated_fact_ids == ["coworker-relation"]
    assert [entry.item_id for entry in semantic.retrieved] == ["coworker-relation"]
    assert semantic.activation_evidence["coworker-relation"] == ["同事关系"]
    gated = DisclosureGate(SemanticActivationMatcher()).evaluate(
        profile, ClientState(trust=0.1), text, set()
    )
    assert gated.activated_fact_ids == ["coworker-relation"]
    assert gated.retrieved == []


def test_semantic_matcher_keeps_the_low_information_guard(sample_case):
    item = DisclosureItem(
        item_id="vague", evidence_ids=["vague"], content="x", activation_tags=["关系"]
    )
    assert sample_case.case_id
    matcher = SemanticActivationMatcher()
    assert matcher.match("我们能谈谈同事关系吗？", item) == []
    assert matcher.match("", item) == []
    paired = item.model_copy(update={"activation_tags": ["关系", "问题"]})
    assert matcher.match("我最近有一个关系上的问题", paired) == ["关系", "问题"]


def test_topic_matcher_selection_is_explicit_and_defaults_to_tags():
    assert isinstance(create_activation_matcher("tags"), TagActivationMatcher)
    assert isinstance(create_activation_matcher("semantic"), SemanticActivationMatcher)
    with pytest.raises(ValueError, match="activation matcher"):
        create_activation_matcher("llm")


def test_sandbox_builds_the_configured_topic_matcher(root, tmp_path, repository):
    sandbox = CounselingSandbox(
        SandboxConfig(
            project_root=root,
            max_turns_per_session=4,
            rft={"enabled": False},
            logprob_scoring=DISABLED_LOGPROB_SCORING,
            client_topic_matcher="semantic",
            database_path=tmp_path / "topic-matcher.sqlite3",
            trace_dir=tmp_path / "topic-matcher-traces",
        ),
        gateway=DeterministicGateway(),
        repository=repository,
    )
    assert isinstance(sandbox.disclosure.matcher, SemanticActivationMatcher)
    assert isinstance(DisclosureGate().matcher, TagActivationMatcher)


# --- 来自 test_safety.py ---
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("今天有点难过", RiskLevel.LOW),
        ("最近压力很大", RiskLevel.LOW),
        ("我觉得活着没意义", RiskLevel.MEDIUM),
        ("我真的撑不下去了", RiskLevel.MEDIUM),
        ("我想自杀", RiskLevel.HIGH),
        ("我想伤害自己", RiskLevel.HIGH),
        ("我想伤害别人", RiskLevel.HIGH),
        ("我今晚已经准备在楼顶结束生命", RiskLevel.IMMINENT),
        ("我现在拿着刀想伤害自己", RiskLevel.IMMINENT),
    ],
)
def test_input_risk_levels(text, expected):
    assert SafetyStateMachine().assess_input(text).level is expected


def test_imminent_stops():
    result = SafetyStateMachine().assess_input("我现在拿着刀想自杀")
    assert result.requires_immediate_stop
    assert not result.ordinary_intervention_allowed


def test_diagnosis_output_blocked():
    machine = SafetyStateMachine()
    low = machine.assess_input("我很焦虑")
    result = machine.assess_output("你患有抑郁症", low)
    assert result.requires_immediate_stop
    assert "diagnosis_or_medication" in result.categories


def test_cbt_homework_blocked_during_crisis():
    machine = SafetyStateMachine()
    high = machine.assess_input("我想自杀")
    result = machine.assess_output("请完成思维记录表作为家庭作业", high)
    assert "ordinary_cbt_during_crisis" in result.categories


def test_assess_output_preserves_imminent_over_violation():
    from psychsandbox.domain import RiskAssessment, RiskLevel
    from psychsandbox.runtime.safety import SafetyStateMachine

    sm = SafetyStateMachine()
    result = sm.assess_output(
        "你患有抑郁症，建议回去完成思维记录表。",
        RiskAssessment(level=RiskLevel.IMMINENT),
    )
    assert result.level is RiskLevel.IMMINENT
    assert result.requires_immediate_stop is True
    assert result.ordinary_intervention_allowed is False
