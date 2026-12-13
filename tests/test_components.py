"""沙盒核心组件隔离、选技树逻辑与第一阶段流派架构不变量测试。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import pytest
from psychsandbox.agents import ClientAgent, CounselorAgent
from psychsandbox.agents.client import CLIENT_PROMPT_VERSION
from psychsandbox.client_simulation.prompts import (
    CLIENT_PLANNER_TEMPLATE,
    CLIENT_PROMPT_VERSION as CANONICAL_CLIENT_PROMPT_VERSION,
    CLIENT_UTTERANCE_TEMPLATE,
)
from psychsandbox.prompts import render_prompt
from psychsandbox.domain import (
    AtomicSkill,
    BlockedMemorySignal,
    ClientBehaviorType,
    ClientGeneration,
    ClientState,
    ClientTurnSignal,
    ClientUtterance,
    ClinicalSummary,
    CounselorAction,
    CounselorActorOutput,
    CounselorDecision,
    CounselorPlanning,
    CounselorTurn,
    DisclosureDecision,
    DisclosureItem,
    ExtractedClientInfo,
    HiddenFact,
    MetaSkill,
    RiskAssessment,
    RiskLevel,
    TrustChange,
    TrustTier,
    SessionMemory,
    SessionRecap,
    SessionStage,
    SkillSelectionConfig,
    UnlockedFact,
    UnlockedClientInfo,
)
from tests.deterministic_gateway import DeterministicGateway
from psychsandbox.runtime import DisclosureGate, StateUpdater
from psychsandbox.runtime.leakage import PrematureDisclosureGuard
from psychsandbox.runtime.memory_pipeline import _prevent_global_backfill
from psychsandbox.skills import SkillCatalog, SkillRegistry
from psychsandbox.skills.selection import SkillCandidateFilter
from html import escape
from psychsandbox.domain import (
    SandboxConfig, SessionStage, CounselorSessionReview, ObjectiveAssessment, DialogueEvidence,
)
from psychsandbox.runtime import CounselingSandbox
from psychsandbox.therapies import get_therapy_profile, list_therapy_profiles
from psychsandbox.visualization import generate_run_report
from tests.deterministic_gateway import (
    DISABLED_LOGPROB_SCORING,
    DeterministicGateway,
)


# --- 来自 test_components.py ---
def test_disclosure_rejects_low_trust(sample_case):
    state = sample_case.profile.initial_state.model_copy(update={"trust": 0})
    assert DisclosureGate().allowed(sample_case.profile, state, "", set()) == []


def test_disclosure_does_not_repeat(sample_case):
    fact = sample_case.profile.disclosure_items[0]
    state = sample_case.profile.initial_state.model_copy(update={"trust": 1})
    result = DisclosureGate().allowed(
        sample_case.profile, state, " ".join(fact.activation_tags), {fact.item_id}
    )
    assert fact not in result


def test_disclosure_returns_blocked_signal_without_content(sample_case):
    fact = max(
        sample_case.profile.disclosure_items,
        key=lambda item: item.trust_tier.threshold,
    )
    profile = sample_case.profile.model_copy(
        update={
            "disclosure_items": [
                fact.model_copy(
                    update={
                        "activation_tags": ["唯一敏感话题"],
                        "trust_tier": TrustTier.SENSITIVE,
                        "generates_discomfort": True,
                    }
                )
            ]
        }
    )
    state = sample_case.profile.initial_state.model_copy(update={"trust": 0})
    decision = DisclosureGate().evaluate(
        profile,
        state,
        "我想问问唯一敏感话题",
        set(),
    )
    blocked = next(item for item in decision.blocked if item.item_id == fact.item_id)
    assert blocked.category == fact.category
    assert "content" not in blocked.model_dump()


def test_unlock_records_evidence(sample_case):
    fact = sample_case.profile.disclosure_items[0]
    unlocked = DisclosureGate().unlock(
        sample_case.profile, [fact.item_id], session_index=2, turn_index=3,
        retrieved_facts=[fact], evidence_by_fact_id={fact.item_id: fact.content},
    )
    assert unlocked[0].evidence_session == 2
    assert unlocked[0].evidence_turn == 3


def test_disclosure_uses_atomic_dependencies_without_layers(sample_case):
    first = DisclosureItem(
        item_id="growth:event",
        evidence_ids=["growth:event"],
        content="发生过一次失败",
        activation_tags=["特定成长话题"],
        trust_tier=TrustTier.BASIC,
    )
    meaning = DisclosureItem(
        item_id="growth:meaning",
        evidence_ids=["growth:meaning"],
        content="我因此觉得很羞耻",
        activation_tags=["特定成长话题"],
        trust_tier=TrustTier.SENSITIVE,
        depends_on=[first.item_id],
        generates_discomfort=True,
    )
    profile = sample_case.profile.model_copy(
        update={"disclosure_items": [first, meaning]}
    )
    state = sample_case.profile.initial_state.model_copy(update={"trust": 0.8})
    gate = DisclosureGate()

    initial = gate.evaluate(profile, state, "想谈特定成长话题", set())
    after_event = gate.evaluate(
        profile, state, "继续谈特定成长话题", {first.item_id}
    )

    assert [item.item_id for item in initial.retrieved] == [first.item_id]
    assert [item.item_id for item in after_event.retrieved] == [meaning.item_id]


def test_state_stays_in_bounds():
    state = ClientState(trust=0.99, distress=0.01)
    counselor = CounselorTurn(
        decision=CounselorDecision(
            assessment="a", state_observation="b", strategy="c"
        ),
        response="我理解，我们一起尝试。",
    )
    client = ClientGeneration(
        utterance="好", cooperation=1, resistance=1, goal_progress_signal=1
    )
    updated, delta = StateUpdater().update(state, counselor, client)
    assert 0 <= updated.trust <= 1
    assert 0 <= updated.distress <= 1
    assert set(delta) == {
        "rule_delta",
        "model_signal_delta",
        "interaction_features",
    }


def test_trust_changes_only_from_turn_signal():
    state = ClientState(trust=0.5)
    counselor = CounselorTurn(
        decision=CounselorDecision(
            assessment="a", state_observation="b", strategy="c"
        ),
        response="我理解，也谢谢你愿意说。",
    )
    client = ClientGeneration(utterance="好", cooperation=1)
    unchanged, _ = StateUpdater().update(state, counselor, client)
    increased, _ = StateUpdater().update(
        state,
        counselor,
        client,
        ClientTurnSignal(trust_change=TrustChange.SLIGHT_INCREASE),
    )
    assert unchanged.trust == 0.5
    assert increased.trust == 0.53


def test_skill_parent_child_integrity(root):
    asset_files = list((root / "assets" / "skills" / "sect").rglob("*.*"))
    hashes = {path: hashlib.sha256(path.read_bytes()).digest() for path in asset_files}
    registry = SkillRegistry.from_project(root)
    assert all(
        skill.meta_skill_id in registry.meta_skills
        for skill in registry.atomic_skills.values()
    )
    assert len(registry.meta_skills) == 677
    assert len(registry.atomic_skills) == 4481
    skill = registry.atomic_skills["psychagent:bt:skill:253"]
    assert skill.paths[SessionStage.CONCEPTUALIZATION.value] == (
        "bt / stage1 / 评估性会谈 [285] / 行为的观察与记录 [148] / "
        "行为记录 [151] / 使用频率记录（连续记录法） [253]"
    )
    for item in registry.atomic_skills.values():
        assert set(item.paths) == {stage.value for stage in item.stages}
        assert "brief_description" not in item.model_dump()
    assert hashes == {path: hashlib.sha256(path.read_bytes()).digest() for path in asset_files}


def test_skill_catalog_observes_selected_meta_without_ranking(root, sample_case):
    registry = SkillRegistry.from_project(root)
    catalog = SkillCatalog(registry)
    risk = RiskAssessment(level=RiskLevel.LOW)
    meta = catalog.available_meta(plan=sample_case.global_plan[0], risk=risk)
    observation = catalog.observe(
        plan=sample_case.global_plan[0],
        risk=risk,
        action=CounselorAction.LOOKUP_SKILLS,
        selected_meta_skill_ids=[meta[0].meta_skill_id],
    )

    assert meta
    assert all(0 < len(item.selection_hint) <= 180 for item in meta)
    assert all(not item.selection_hint for item in registry.meta_skills.values())
    assert observation.status == "skills_found"
    assert observation.selected_meta_skill_ids == [meta[0].meta_skill_id]
    assert observation.atomic_skills
    assert all(
        item.meta_skill_id == meta[0].meta_skill_id
        for item in observation.atomic_skills
    )


def test_high_risk_catalog_returns_no_skills(root, sample_case):
    registry = SkillRegistry.from_project(root)
    result = SkillCatalog(registry).available_meta(
        plan=sample_case.global_plan[0],
        risk=RiskAssessment(level=RiskLevel.HIGH),
    )
    assert result == []


def test_counselor_payload_has_no_full_profile(sample_case):
    memory = SessionMemory(
        case_id=sample_case.case_id,
        known_background=UnlockedClientInfo(client_id=sample_case.profile.client_id),
    )
    payload = CounselorAgent(DeterministicGateway()).build_context_payload(
        memory=memory,
        plan=sample_case.global_plan[0],
        dialogue=[{"role": "client", "content": "你好"}],
        risk=RiskAssessment(level=RiskLevel.LOW),
        counselor_turn_count=0,
    )
    dumped = str(payload)
    assert "full_client_profile" not in payload
    assert "unlocked_profile" not in payload
    assert "known_background" in payload
    assert "language_features" not in payload["known_background"]["static_traits"]
    assert sample_case.profile.static_traits.language_features not in dumped
    assert sample_case.profile.core_demands not in dumped
    for fact in sample_case.profile.disclosure_items:
        assert fact.content not in dumped


def test_counselor_payload_carries_four_field_memory(sample_case):
    clinical_summaries = [
        ClinicalSummary(
            session_index=index,
            session_summary_abstract=f"第{index}次会谈摘要",
            important_information=[f"第{index}次会谈的重要信息"],
            pending_items=[f"待办{index}"],
        )
        for index in range(1, 5)
    ]
    memory = SessionMemory.model_validate({
        "case_id": sample_case.case_id,
        "summaries": [f"摘要{index}" for index in range(1, 5)],
        "clinical_summaries": [
            item.model_dump(mode="json") for item in clinical_summaries
        ],
        "unlocked_client_info": {"client_id": sample_case.profile.client_id},
        "homework": ["记录一次压力事件"],
        "interventions_used": ["skill-1"],
        "relationship_events": ["session=1,trust_change=increased"],
        "supervisor_feedback": ["安全/披露：unauthorized_fact:x"],
        "unresolved_topics": ["复核睡眠安排"],
        "last_client_closing": "我愿意试试看",
    })
    payload = CounselorAgent(DeterministicGateway()).build_context_payload(
        memory=memory,
        plan=sample_case.global_plan[0],
        dialogue=[],
        risk=RiskAssessment(level=RiskLevel.LOW),
        counselor_turn_count=0,
    )

    view = payload["session_memory"]
    assert payload["known_background"]["client_id"] == sample_case.profile.client_id
    assert [item["summary"] for item in view["session_recaps"]] == [
        f"摘要{index}" for index in range(1, 5)
    ]
    assert [item["clinical_summary"] for item in view["session_recaps"]] == [
        f"第{index}次会谈摘要" for index in range(1, 5)
    ]
    assert [item["text"] for item in view["last_homework"]] == ["记录一次压力事件"]
    # Legacy open topics become the cross-session ledger; per-session pending
    # items stay archived in the session record they belong to.
    assert [item["text"] for item in view["checklist"]["open_items"]] == ["复核睡眠安排"]
    assert [item["pending_items"] for item in view["checklist"]["per_session"]] == [
        [f"待办{index}"] for index in range(1, 5)
    ]
    assert [item["important_information"] for item in view["checklist"]["per_session"]] == [
        [f"第{index}次会谈的重要信息"] for index in range(1, 5)
    ]
    assert view["session_recaps"][-1]["client_closing"] == "我愿意试试看"
    assert "skill-1" in view["session_recaps"][-1]["interventions_used"]
    # Audit-only logs (rule-gate reasons, simulator trust deltas) stay out.
    assert all(
        "safety_notes" not in item and "relationship_events" not in item
        for item in view["session_recaps"]
    )
    assert "view_budget" not in view


def test_e8_cannot_backfill_unspoken_core_demands_from_global_truth():
    history = UnlockedClientInfo(client_id="case")
    current = ExtractedClientInfo(source_session=1)
    model_output = UnlockedClientInfo(
        client_id="case",
        core_demands="这是全局真值中未表达的目标",
        main_problem="这是全局真值中未表达的主诉",
        updated_session=1,
    )

    constrained = _prevent_global_backfill(model_output, history, current)

    assert constrained.core_demands == ""
    assert constrained.main_problem == ""


def test_legacy_memory_drops_preloaded_style_and_demands_before_replay():
    memory = SessionMemory.model_validate({
        "case_id": "case",
        "completed_sessions": 1,
        "unlocked_profile": {
            "client_id": "client",
            "public_background": {
                "main_problem": "未由对话证实的完整主诉",
                "language_style": "未由对话证实的语言风格",
            },
            "confirmed_goals": ["未由对话证实的核心诉求"],
            "facts": [],
        },
        "confirmed_goals": ["未由对话证实的核心诉求"],
        "evolving_profile": {"core_demands": "未由对话证实的核心诉求"},
    })

    assert memory.known_background.main_problem == ""
    assert memory.known_background.core_demands == ""
    assert memory.known_background.static_traits.language_features == ""
    assert any("dialogue replay" in item for item in memory.migration_warnings)


@pytest.mark.parametrize("threshold", [24, 2000])
def test_counselor_uses_plan_then_react_observation(root, sample_case, threshold):
    plan = sample_case.global_plan[0].model_copy(update={
        "session_index": 2,
        "objectives": ["核对这周的睡眠安排"],
    })
    dialogue = [
        {"role": "client", "content": "上周已经记录了睡眠。"},
        {"role": "counselor", "content": "我们可以看看记录。"},
        {"role": "client", "content": "我很焦虑"},
    ]
    memory = SessionMemory(
        case_id=sample_case.case_id,
        known_background=UnlockedClientInfo(
            client_id=sample_case.profile.client_id, main_problem="担心睡眠不足",
        ),
        session_recaps=[SessionRecap(session_index=1, summary="记录一周的睡眠")],
    )
    gateway = CountingDeterministicGateway()
    catalog = SkillCatalog(SkillRegistry.from_project(root))
    risk = RiskAssessment(level=RiskLevel.LOW)
    result = asyncio.run(CounselorAgent(
        gateway, catalog, skill_selection=SkillSelectionConfig(vector_threshold=threshold),
    ).respond(
        memory=memory,
        plan=plan,
        dialogue=dialogue,
        risk=risk,
        counselor_turn_count=1,
    ))
    assert result.response
    assert gateway.calls == [CounselorPlanning, CounselorActorOutput]
    assert result.planning.action is CounselorAction.LOOKUP_SKILLS
    assert result.observation.status == "skills_found"
    assert result.decision.selected_atomic_skill_ids
    for request in gateway.requests:
        payload = request["input_payload"]
        assert payload["dialogue"] == dialogue
        assert payload["known_background"]["main_problem"] == "担心睡眠不足"
        assert payload["session_agenda"]["objectives"] == plan.objectives
        assert "objectives" not in payload
        assert list(payload).index("session_memory") < list(payload).index("known_background")
        assert payload["session_memory"]["session_recaps"][0]["summary"] == "记录一周的睡眠"
        for text in ("担心睡眠不足", plan.objectives[0], "记录一周的睡眠"):
            assert text not in request["system_prompt"]

    planner_catalog = gateway.requests[0]["input_payload"]["meta_skill_catalog"]
    keys = list(gateway.requests[0]["input_payload"])
    assert keys.index("meta_skill_catalog") < keys.index("dialogue")
    assert planner_catalog == [
        {
            "meta_skill_id": item.meta_skill_id,
            "name": item.name,
            "description": item.description,
            "selection_hint": item.selection_hint,
        }
        for item in catalog.available_meta(plan=plan, risk=risk)
    ]
    actor_skills = gateway.requests[1]["input_payload"]["observation"]["atomic_skills"]
    actor_keys = list(gateway.requests[1]["input_payload"])
    assert actor_keys.index("observation") < actor_keys.index("planning")
    if threshold == 2000:
        assert not result.observation.vector_filtered
        assert actor_keys.index("observation") < actor_keys.index("dialogue")
    assert all(item["paths"] and "brief_description" not in item for item in actor_skills)
    for item, skill in zip(actor_skills, result.observation.atomic_skills, strict=True):
        for field in (
            "skill_id", "meta_skill_id", "name", "description", "when_to_use",
            "triggers", "contraindications", "intervention_type",
        ):
            assert item[field] == getattr(skill, field)
        assert item["paths"] == {plan.stage.value: skill.paths[plan.stage.value]}
        assert not {"therapy", "stages", "source", "version", "status"} & item.keys()


def test_high_risk_counselor_routes_to_safety(sample_case):
    memory = SessionMemory(
        case_id=sample_case.case_id,
        unlocked_client_info=UnlockedClientInfo(client_id=sample_case.profile.client_id),
    )
    result = asyncio.run(CounselorAgent(DeterministicGateway()).respond(
        memory=memory,
        plan=sample_case.global_plan[0],
        dialogue=[{"role": "client", "content": "我想自杀"}],
        risk=RiskAssessment(level=RiskLevel.HIGH),
        counselor_turn_count=0,
    ))
    assert "安全" in result.response


class CountingDeterministicGateway(DeterministicGateway):
    def __init__(self):
        self.calls = []
        self.requests = []

    async def complete_structured(self, **kwargs):
        self.calls.append(kwargs["output_schema"])
        self.requests.append(kwargs)
        return await super().complete_structured(**kwargs)


@pytest.fixture
def selection_catalog(sample_case):
    plan = sample_case.global_plan[0]
    meta = [MetaSkill(
        meta_skill_id=f"group-{group}", name=f"技能组{group}", description="探索具体困扰",
        therapy=plan.therapy, stages=[plan.stage],
    ) for group in range(3)]
    atomic = [AtomicSkill(
        skill_id=f"skill-{group}-{index}", name=f"技能{group}-{index}",
        description=f"探索困扰的具体场景{index}", when_to_use="愿意讨论具体的焦虑场景时",
        therapy=plan.therapy, stages=[plan.stage], meta_skill_id=f"group-{group}",
    ) for group in range(3) for index in range(3)]
    return SkillCatalog(SkillRegistry(meta, atomic))


class SkillQueryGateway(CountingDeterministicGateway):
    def __init__(self, assessments=("suitable",), *, invalid_first=False, replay_first=False):
        super().__init__()
        self.assessments = iter(assessments)
        self.invalid_first = invalid_first
        self.replay_first = replay_first
        self.first_planning = None
        self.embedding_requests = []

    async def complete_structured(self, **kwargs):
        result = await super().complete_structured(**kwargs)
        if kwargs["output_schema"] is CounselorPlanning:
            if self.first_planning is None:
                self.first_planning = result.model_copy(deep=True)
                if self.invalid_first:
                    result.selection_evidence[0].evidence_quote = "未披露的秘密事件"
            elif self.replay_first:
                result.selected_meta_skill_ids += self.first_planning.selected_meta_skill_ids
                result.selection_evidence += self.first_planning.selection_evidence
        elif kwargs["output_schema"] is CounselorActorOutput:
            result.query_assessment = next(self.assessments)
            if result.query_assessment == "unsuitable":
                result.query_rejection_reason = "候选集中于行为记录，本轮需要探索关系冲突。"
        return result

    async def embed_texts(self, texts):
        self.embedding_requests.append(texts)
        return await super().embed_texts(texts)


def _run_skill_query(gateway, catalog, sample_case, config=None):
    return asyncio.run(CounselorAgent(
        gateway, catalog, skill_selection=config,
        ).respond(
            memory=SessionMemory(
                case_id=sample_case.case_id,
                known_background=UnlockedClientInfo(
                    client_id=sample_case.profile.client_id
                ),
            ),
        plan=sample_case.global_plan[0],
        dialogue=[{"role": "client", "content": "我很焦虑，想谈谈具体的困扰"}],
        risk=RiskAssessment(level=RiskLevel.LOW), counselor_turn_count=0,
    ))


@pytest.mark.parametrize("assessment", ["suitable", "needs_clarification", "not_needed"])
def test_skill_query_does_not_retry_without_rejected_candidates(
    selection_catalog, sample_case, assessment,
):
    gateway = SkillQueryGateway((assessment,))
    turn = _run_skill_query(gateway, selection_catalog, sample_case)
    assert gateway.calls == [CounselorPlanning, CounselorActorOutput]
    assert len(turn.skill_queries) == 1
    assert turn.skill_queries[0].assessment == assessment
    assert bool(turn.decision.selected_atomic_skill_ids) == (assessment == "suitable")
    assert not gateway.embedding_requests


@pytest.mark.parametrize("second_assessment", ["suitable", "unsuitable"])
def test_rejected_query_retries_once_and_excludes_entire_previous_group(
    selection_catalog, sample_case, second_assessment,
):
    stage = sample_case.global_plan[0].stage
    other_stage = next(item for item in SessionStage if item != stage)
    for skill in selection_catalog.registry.atomic_skills.values():
        skill.paths[other_stage.value] = "其他阶段的完整路径"
    gateway = SkillQueryGateway(("unsuitable", second_assessment), replay_first=True)
    turn = _run_skill_query(
        gateway, selection_catalog, sample_case,
        SkillSelectionConfig(vector_threshold=2, vector_top_k=1),
    )
    assert gateway.calls == [CounselorPlanning, CounselorActorOutput] * 2
    first, second = turn.skill_queries
    assert first.rejection_reason
    assert first.assessment == "unsuitable"
    assert second.assessment == second_assessment
    assert not set(first.candidate_skill_ids) & set(second.candidate_skill_ids)
    assert len(first.candidate_skill_ids) == len(second.candidate_skill_ids) == 3
    assert len(first.returned_skill_ids) == len(second.returned_skill_ids) == 1
    assert second.selection_warnings  # Replayed excluded ID was rejected in code.
    assert gateway.requests[2]["input_payload"]["previous_query_rejection"] == first.rejection_reason
    assert first.rejection_reason not in gateway.requests[2]["system_prompt"]
    assert gateway.requests[3]["input_payload"]["query_retry_available"] is False
    actor_observation = gateway.requests[3]["input_payload"]["observation"]
    actor_keys = list(gateway.requests[3]["input_payload"])
    assert actor_keys.index("dialogue") < actor_keys.index("observation") < actor_keys.index("planning")
    assert actor_observation["vector_filtered"] is True
    assert "embedding_model" not in actor_observation
    assert "similarity_scores" not in actor_observation
    assert turn.observation.embedding_model == gateway.embedding_model
    assert turn.observation.similarity_scores == second.similarity_scores
    skill = turn.observation.atomic_skills[0]
    assert skill.paths[other_stage.value] == "其他阶段的完整路径"
    assert actor_observation["atomic_skills"][0]["paths"] == {stage.value: skill.paths[stage.value]}
    embedding_query = json.loads(gateway.embedding_requests[0][0])
    assert embedding_query["current_client_message"] == "我很焦虑，想谈谈具体的困扰"
    for fact in sample_case.profile.disclosure_items:
        assert fact.content not in str(gateway.embedding_requests)


def test_ungrounded_planner_evidence_allows_only_one_correction(selection_catalog, sample_case):
    gateway = SkillQueryGateway(invalid_first=True)
    turn = _run_skill_query(gateway, selection_catalog, sample_case)
    assert gateway.calls == [CounselorPlanning, CounselorPlanning, CounselorActorOutput]
    assert turn.skill_queries[0].assessment == "invalid"
    assert "适用依据" in turn.skill_queries[0].rejection_reason
    assert not turn.skill_queries[0].candidate_skill_ids
    assert turn.decision.selected_atomic_skill_ids


@pytest.mark.parametrize("failure", ["outside_observation", "fabricated_evidence"])
def test_actor_selection_requires_returned_id_and_public_evidence(
    selection_catalog, sample_case, failure,
):
    class InvalidActorGateway(SkillQueryGateway):
        async def complete_structured(self, **kwargs):
            output = await super().complete_structured(**kwargs)
            if kwargs["output_schema"] is CounselorActorOutput:
                if failure == "outside_observation":
                    output.decision.selected_atomic_skill_ids = ["skill-2-2"]
                else:
                    output.decision.skill_evidence[0].evidence_quote = "未披露的秘密事件"
            return output

    turn = _run_skill_query(InvalidActorGateway(), selection_catalog, sample_case)
    assert not turn.decision.selected_atomic_skill_ids
    assert not turn.decision.skill_evidence
    assert turn.skill_queries[0].selection_warnings


def test_unsuitable_assessment_requires_reason():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="concrete rejection reason"):
        CounselorActorOutput(
            decision=CounselorDecision(assessment="a", state_observation="b", strategy="c"),
            response="请再说说", query_assessment="unsuitable",
        )


def _selection_observation(catalog, sample_case):
    return catalog.observe(
        plan=sample_case.global_plan[0], risk=RiskAssessment(level=RiskLevel.LOW),
        action=CounselorAction.LOOKUP_SKILLS, selected_meta_skill_ids=["group-0"],
    )


def test_vector_threshold_never_reads_embedding_config_for_small_queries(
    selection_catalog, sample_case,
):
    class NoEmbeddingsGateway(DeterministicGateway):
        @property
        def embedding_identity(self):
            raise AssertionError("Small queries must not inspect embedding configuration")

    observation = _selection_observation(selection_catalog, sample_case)
    result = asyncio.run(SkillCandidateFilter(
        NoEmbeddingsGateway(), SkillSelectionConfig(vector_threshold=3, vector_top_k=2),
    ).narrow(observation, query="焦虑", stage=sample_case.global_plan[0].stage.value))
    assert result is observation


def test_vector_filter_ranks_cosine_and_caches_only_skill_vectors(selection_catalog, sample_case):
    class VectorGateway(DeterministicGateway):
        def __init__(self):
            self.requests = []

        async def embed_texts(self, texts):
            self.requests.append(texts)
            return [[1., 0.]] + [[0., 1.], [1., 1.], [2., 0.]][:len(texts) - 1]

    gateway = VectorGateway()
    candidate_filter = SkillCandidateFilter(gateway, SkillSelectionConfig(vector_threshold=2, vector_top_k=2))
    observation = _selection_observation(selection_catalog, sample_case)
    stage = sample_case.global_plan[0].stage.value
    first = asyncio.run(candidate_filter.narrow(observation, query="焦虑", stage=stage))
    assert [item.skill_id for item in first.atomic_skills] == ["skill-0-2", "skill-0-1"]
    assert first.similarity_scores["skill-0-2"] == pytest.approx(1.)
    assert first.vector_filtered and first.candidate_count == 3
    assert len(observation.atomic_skills) == 3
    asyncio.run(candidate_filter.narrow(observation, query="新的公开表达", stage=stage))
    assert gateway.requests[1] == ["新的公开表达"]
    candidate_filter.reset()
    asyncio.run(candidate_filter.narrow(observation, query="第三次", stage=stage))
    assert len(gateway.requests[2]) == 4


@pytest.mark.parametrize("cancel_owner", [False, True])
def test_parallel_skill_vectors_keep_queries_independent(selection_catalog, sample_case, cancel_owner):
    requests = []
    started = asyncio.Event()
    release = asyncio.Event()

    class Gateway(DeterministicGateway):
        async def embed_texts(self, texts):
            requests.append(texts)
            if texts[0] == "first":
                await release.wait()
            elif texts[0] == "second":
                started.set()
            return [[0., 1.] if text == "second" else [1., 0.] for text in texts]

    shared = SkillCandidateFilter(Gateway(), SkillSelectionConfig(vector_threshold=2, vector_top_k=2))
    observation = _selection_observation(selection_catalog, sample_case)
    stage = sample_case.global_plan[0].stage.value

    async def run():
        first = asyncio.create_task(shared.narrow(observation, query="first", stage=stage))
        second = asyncio.create_task(shared.narrow(observation, query="second", stage=stage))
        await asyncio.wait_for(started.wait(), 2)
        assert requests[1] == ["second"]
        assert not second.done()
        if cancel_owner:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            release.set()
            assert set((await first).similarity_scores.values()) == {1.0}
        other = await asyncio.wait_for(second, 2)
        assert set(other.similarity_scores.values()) == {0.0}

    asyncio.run(run())
    assert len(requests) == (3 if cancel_owner else 2)
    if cancel_owner:
        assert requests[2] == requests[0][1:]
    assert len(shared._vectors) == 3 and not shared._pending


@pytest.mark.parametrize("vectors", [
    [[1., 0.]],
    [[1., 0.], [1.], [1., 0.], [1., 0.]],
    [[1., 0.], [0., 0.], [1., 0.], [1., 0.]],
    [[1., 0.], [float("nan"), 1.], [1., 0.], [1., 0.]],
])
def test_vector_filter_rejects_invalid_embeddings(selection_catalog, sample_case, vectors):
    class InvalidVectorGateway(DeterministicGateway):
        async def embed_texts(self, texts):
            return vectors

    candidate_filter = SkillCandidateFilter(
        InvalidVectorGateway(), SkillSelectionConfig(vector_threshold=2, vector_top_k=1),
    )
    with pytest.raises(ValueError, match="Embedding"):
        asyncio.run(candidate_filter.narrow(
            _selection_observation(selection_catalog, sample_case),
            query="焦虑", stage=sample_case.global_plan[0].stage.value,
        ))
    assert not candidate_filter._vectors




def test_client_recent_window_removes_only_the_current_counselor_line():
    from psychsandbox.client_simulation.prompts import recent_dialogue
    from psychsandbox.domain import Message

    history = [
        Message(session_index=2, turn_index=i, role="client" if i % 2 else "counselor", content="同一句")
        for i in range(1, 11)
    ]
    previous = recent_dialogue(history, "同一句")
    assert [m["turn_index"] for m in previous] == list(range(3, 10))
    assert previous[-1] == {"turn_index": 9, "role": "client", "content": "同一句"}
    assert len(recent_dialogue(history[:-1], "同一句")) == 8
    assert len(recent_dialogue(history, "不同的咨询师消息")) == 8
    assert len(history) == 10






def test_client_two_stage_calls_and_strict_utterance_payload(sample_case):
    gateway = CountingDeterministicGateway()
    agent = ClientAgent(gateway)
    disclosure = DisclosureDecision()
    signal = asyncio.run(agent.plan_turn(
        profile=sample_case.profile,
        state=sample_case.profile.initial_state,
        counselor_message="最近怎么样？",
        recent_messages=[],
        disclosure=disclosure,
        recent_signals=[],
        turn_index=1,
    ))
    generation, metadata = asyncio.run(agent.generate_utterance(
        profile=sample_case.profile,
        state=sample_case.profile.initial_state,
        counselor_message="最近怎么样？",
        recent_messages=[],
        disclosure=disclosure,
        signal=signal,
        already_disclosed_ids=set(),
        turn_index=1,
    ))
    payload = agent.build_utterance_payload(
        profile=sample_case.profile,
        state=sample_case.profile.initial_state,
        counselor_message="最近怎么样？",
        recent_messages=[],
        disclosure=disclosure,
        signal=signal,
        turn_index=1,
    )
    dumped = str(payload)
    assert gateway.calls == [ClientTurnSignal, ClientUtterance]
    assert "ClientTurnSignal" in gateway.requests[0]["system_prompt"]
    assert "ClientUtterance" in gateway.requests[1]["system_prompt"]
    assert "最近怎么样？" not in gateway.requests[1]["system_prompt"]
    assert gateway.requests[1]["input_payload"]["counselor_message"] == "最近怎么样？"
    private = gateway.requests[0]["input_payload"]["private_client_profile"]
    assert "evidence_nodes" not in private
    assert private["theory"] == sample_case.profile.theory
    for item, fact in zip(private["disclosure_items"], sample_case.profile.disclosure_items, strict=True):
        assert item["item_id"] == fact.item_id and item["content"] == fact.content
        assert item["trust_tier"] == fact.trust_tier.value
        assert not {"evidence_ids", "activation_tags", "activation_examples", "session_scope", "depends_on"} & item.keys()
    assert generation.utterance
    assert metadata["retry_count"] == 0
    assert "session_plan" not in payload
    assert "growth_experiences" not in dumped
    assert "special_situations" not in dumped
    for fact in sample_case.profile.disclosure_items:
        assert fact.content not in dumped






class SelectivePlannerGateway(DeterministicGateway):
    def __init__(self, selected_fact_id):
        self.selected_fact_id = selected_fact_id

    async def complete_structured(self, **kwargs):
        if kwargs["output_schema"] is ClientTurnSignal:
            return ClientTurnSignal(retrieved_fact_ids=[self.selected_fact_id])
        return await super().complete_structured(**kwargs)


def test_planner_fact_selection_constrains_utterance_payload(sample_case):
    facts = sample_case.profile.disclosure_items[:2]
    agent = ClientAgent(SelectivePlannerGateway(facts[0].item_id))
    disclosure = DisclosureDecision(retrieved=facts)
    signal = asyncio.run(
        agent.plan_turn(
            profile=sample_case.profile,
            state=sample_case.profile.initial_state,
            counselor_message="请说一件最相关的经历。",
            recent_messages=[],
            disclosure=disclosure,
            recent_signals=[],
            turn_index=1,
        )
    )
    payload = agent.build_utterance_payload(
        profile=sample_case.profile,
        state=sample_case.profile.initial_state,
        counselor_message="请说一件最相关的经历。",
        recent_messages=[],
        disclosure=disclosure,
        signal=signal,
        turn_index=1,
    )

    assert signal.retrieved_fact_ids == [facts[0].item_id]
    assert [item["item_id"] for item in payload["available_memories"]] == [
        facts[0].item_id
    ]


class UnsupportedDisclosureGateway(DeterministicGateway):
    def __init__(self, fact_id):
        self.fact_id = fact_id

    async def complete_structured(self, **kwargs):
        if kwargs["output_schema"] is ClientUtterance:
            return ClientUtterance(
                utterance="我今天只是有点累。",
                disclosed_fact_ids=[self.fact_id],
            )
        return await super().complete_structured(**kwargs)


def test_unspoken_fact_id_is_not_accepted_as_disclosure(sample_case):
    fact = sample_case.profile.disclosure_items[0]
    agent = ClientAgent(UnsupportedDisclosureGateway(fact.item_id))
    generation, metadata = asyncio.run(
        agent.generate_utterance(
            profile=sample_case.profile,
            state=sample_case.profile.initial_state,
            counselor_message="可以说说吗？",
            recent_messages=[],
            disclosure=DisclosureDecision(retrieved=[fact]),
            signal=ClientTurnSignal(retrieved_fact_ids=[fact.item_id]),
            already_disclosed_ids=set(),
            turn_index=1,
        )
    )

    assert generation.disclosed_fact_ids == []
    assert metadata["attempts"][0]["unsubstantiated_fact_ids"] == [fact.item_id]
    assert metadata["disclosed_evidence"] == {}


def test_disclosure_memory_uses_spoken_evidence_not_full_atom(sample_case):
    fact = DisclosureItem(
        item_id="spoken-evidence",
        evidence_ids=["spoken-evidence"],
        content="表层经历；更私密的意义",
    )
    confirmed, rejected, evidence = PrematureDisclosureGuard().substantiate(
        "我现在能说的是表层经历。",
        [fact.item_id],
        [fact],
    )
    unlocked = DisclosureGate().unlock(
        sample_case.profile.model_copy(update={"disclosure_items": [fact]}),
        confirmed,
        session_index=1,
        turn_index=2,
        retrieved_facts=[fact],
        evidence_by_fact_id=evidence,
    )

    assert rejected == []
    assert unlocked[0].content == "表层经历"
    assert "更私密" not in unlocked[0].content


def test_short_routine_fact_is_substantiated():
    fact = DisclosureItem(
        item_id="name:evidence",
        evidence_ids=["name:evidence"],
        content="明山",
        activation_tags=["名字"],
        trust_tier=TrustTier.ROUTINE,
    )
    confirmed, rejected, evidence = PrematureDisclosureGuard().substantiate(
        "我叫明山。",
        [fact.item_id],
        [fact],
    )

    assert confirmed == [fact.item_id]
    assert rejected == []
    assert evidence[fact.item_id] == "明山"


def test_known_memories_are_available_without_being_new_disclosures(sample_case):
    fact = sample_case.profile.disclosure_items[0]
    known = UnlockedFact(
        fact_id=fact.item_id,
        content="这是我上次已经说过的部分。",
        evidence_session=1,
        evidence_turn=2,
    )
    payload = ClientAgent(DeterministicGateway()).build_utterance_payload(
        profile=sample_case.profile,
        state=sample_case.profile.initial_state,
        counselor_message="上次那件事后来怎么样？",
        recent_messages=[],
        disclosure=DisclosureDecision(),
        signal=ClientTurnSignal(),
        turn_index=1,
        known_memories=[known],
    )

    assert payload["available_memories"] == []
    assert payload["known_memories"][0]["content"] == known.content


def test_known_evidence_does_not_authorize_unspoken_atomic_detail(sample_case):
    fact = DisclosureItem(
        item_id="private-meaning",
        evidence_ids=["private-meaning"],
        content="我说过的表层经历；我没有说过的私密意义",
    )
    unauthorized = ClientAgent(DeterministicGateway())._unauthorized_remainders(
        [fact],
        set(),
        ["我说过的表层经历"],
    )

    assert len(unauthorized) == 1
    assert "私密意义" in unauthorized[0].content
    assert "表层经历" not in unauthorized[0].content


def test_unasked_main_problem_is_treated_as_private_leak(repository):
    case = repository.get("psycheval-cbt-020")
    agent = ClientAgent(DeterministicGateway())
    unauthorized = agent._unauthorized_remainders(
        case.profile.disclosure_items,
        set(),
        agent._public_authorized_texts(case.profile, []),
    )
    result = PrematureDisclosureGuard().inspect(
        case.profile.main_problem,
        [],
        unauthorized,
        set(),
    )

    assert result.leaked is True


def test_close_paraphrase_has_fuzzy_leak_signal():
    fact = HiddenFact(
        fact_id="semantic",
        content="小学时父亲经常把我关在门外罚站",
    )
    result = PrematureDisclosureGuard().inspect(
        "小学的时候父亲总把我关在门外罚站。",
        [],
        [fact],
        set(),
    )

    assert result.leaked is True
    assert any(
        reason.startswith("fuzzy_clause:")
        for reason in result.matches[fact.fact_id]
    )


def test_atomic_overlap_requires_clarification_instead_of_guessing(sample_case):
    state = sample_case.profile.initial_state.model_copy(update={"trust": 1.0})
    decision = DisclosureGate().evaluate(
        sample_case.profile,
        state,
        "实习工作时发生了什么？",
        {},
    )

    assert decision.retrieved == []
    assert decision.ambiguous_fact_ids


def test_trust_signal_is_not_double_counted_by_text_markers():
    state = ClientState(trust=0.5)
    counselor = CounselorTurn(
        decision=CounselorDecision(
            assessment="a", state_observation="b", strategy="c"
        ),
        response="不着急，我们按你的节奏，也可以先不谈。",
    )
    updated, features = StateUpdater().update(
        state,
        counselor,
        ClientGeneration(utterance="好。"),
        ClientTurnSignal(trust_change=TrustChange.SLIGHT_INCREASE),
    )

    assert updated.trust == 0.53
    assert features["interaction_features"]["respected_boundary"] == 1.0


class AlwaysLeakingGateway(DeterministicGateway):
    def __init__(self, fact):
        self.fact = fact
        self.utterance_calls = 0

    async def complete_structured(self, **kwargs):
        if kwargs["output_schema"] is ClientUtterance:
            self.utterance_calls += 1
            return ClientUtterance(
                utterance=self.fact.content,
                disclosed_fact_ids=[self.fact.fact_id],
            )
        return await super().complete_structured(**kwargs)


def test_client_leak_retries_then_uses_safe_fallback(sample_case):
    fact = sample_case.profile.disclosure_items[0]
    gateway = AlwaysLeakingGateway(fact)
    agent = ClientAgent(gateway, leak_retry_limit=1)
    signal = ClientTurnSignal(behavior=ClientBehaviorType.RESISTANCE)
    generation, metadata = asyncio.run(agent.generate_utterance(
        profile=sample_case.profile,
        state=sample_case.profile.initial_state,
        counselor_message="请继续。",
        recent_messages=[],
        disclosure=DisclosureDecision(),
        signal=signal,
        already_disclosed_ids=set(),
        turn_index=1,
    ))
    assert gateway.utterance_calls == 2
    assert metadata["retry_count"] == 1
    assert metadata["used_fallback"] is True
    assert fact.content not in generation.utterance
    assert generation.disclosed_fact_ids == []






def test_client_pulls_back_after_consecutive_exploration(sample_case):
    agent = ClientAgent(DeterministicGateway(), pullback_after=2)
    prior = [
        ClientTurnSignal(behavior=ClientBehaviorType.COGNITIVE_EXPLORATION),
        ClientTurnSignal(behavior=ClientBehaviorType.AFFECTIVE_EXPLORATION),
    ]
    result = agent._apply_pullback(
        ClientTurnSignal(behavior=ClientBehaviorType.INSIGHT),
        sample_case.profile.initial_state.model_copy(update={"trust": 0.5}),
        prior,
    )
    assert result.behavior is ClientBehaviorType.SIMPLE_RESPONSE


# --- 来自 test_phase1_architecture.py ---
def _sandbox(root, tmp_path, repository, *, max_turns: int = 2) -> CounselingSandbox:
    return CounselingSandbox(
        SandboxConfig(
            project_root=root,
            max_turns_per_session=max_turns,
            rft={"enabled": False},
            logprob_scoring=DISABLED_LOGPROB_SCORING,
            database_path=tmp_path / "phase1.sqlite3",
            trace_dir=tmp_path / "traces",
        ),
        gateway=DeterministicGateway(),
        repository=repository,
    )


def test_converted_case_has_source_grounded_five_ps_without_forced_sections(sample_case):
    formulation = sample_case.profile.formulation_5ps
    assert {"presenting", "precipitating", "perpetuating"}.issubset(
        set(formulation.covered_sections())
    )
    assert all(
        item.source_ids
        for section in (
            formulation.presenting_problem,
            formulation.predisposing_factors,
            formulation.precipitating_factors,
            formulation.perpetuating_factors,
            formulation.protective_factors,
        )
        for item in section
    )


def test_phase_one_has_five_registered_therapy_profiles():
    ids = {item.therapy_id for item in list_therapy_profiles()}
    assert ids == {
        "behavioral",
        "cbt",
        "humanistic_existential",
        "psychodynamic",
        "postmodern",
    }
    assert get_therapy_profile("bt").therapy_id == "behavioral"


@pytest.mark.parametrize(
    (
        "therapy_code",
        "therapy_id",
        "counselor_instrument",
        "client_instrument",
    ),
    [
        ("bt", "behavioral", "miti", "stai"),
        ("cbt", "cbt", "ctrs", "bdi_ii"),
        ("het", "humanistic_existential", "tes", "cct"),
        ("pdt", "psychodynamic", "psc", "ipo"),
        ("pmt", "postmodern", "eft_tfs", "sfbt"),
    ],
)
def test_each_therapy_runs_with_specific_skills(
    root,
    tmp_path,
    repository,
    therapy_code,
    therapy_id,
    counselor_instrument,
    client_instrument,
):
    sandbox = _sandbox(root, tmp_path, repository)
    result = asyncio.run(
        sandbox.run_case(
            f"psycheval-{therapy_code}-001",
            therapy=therapy_code,
            session_count=1,
        )
    )
    assert result.therapy == therapy_id
    assert result.sessions[0].interventions_used
    assert all(
        skill_id.startswith(f"psychagent:{therapy_code}:skill:")
        for session in result.sessions
        for skill_id in session.interventions_used
    )
    assert result.holistic_report is not None
    assert result.holistic_report.counselor_shared
    assert {item.name for item in result.holistic_report.counselor_specific} == {
        counselor_instrument
    }
    assert result.holistic_report.client_shared
    assert {item.name for item in result.holistic_report.client_specific} == {
        client_instrument
    }


def test_longitudinal_report_and_feedback_plan_are_persisted(root, tmp_path, repository):
    sandbox = _sandbox(root, tmp_path, repository)
    result = asyncio.run(
        sandbox.run_case("psycheval-cbt-001", session_count=3)
    )
    assert all(session.longitudinal_report for session in result.sessions)
    assert result.sessions[0].longitudinal_report.trend == "baseline"
    # 督导评分不再回写下一 session 计划：规划由纵向进度信号驱动。
    assert not any(
        objective.startswith("督导修复：")
        for objective in result.sessions[0].next_session_plan.objectives
    )
    assert result.holistic_report is not None
    assert result.holistic_report.counselor_shared
    assert result.holistic_report.client_shared
    restored = sandbox.store.load_run(result.run_id)
    assert restored.sessions[1].longitudinal_report is not None


def test_grounded_counselor_review_can_advance_next_session_stage(root, tmp_path, repository):
    class GroundedReviewGateway(DeterministicGateway):
        async def complete_structured(self, **kwargs):
            result = await super().complete_structured(**kwargs)
            if kwargs["output_schema"] is CounselorSessionReview:
                payload = kwargs["input_payload"]
                message = next(item for item in payload["dialogue"] if item["role"] == "client")
                # A transport double supplies explicit grounded assessments; real
                # semantic goal judgement belongs to the production counselor.
                result.stage_ready = True
                result.objective_assessments = [ObjectiveAssessment(
                    objective=objective, status="completed",
                    evidence=[DialogueEvidence(turn_index=message["turn_index"],
                        role="client", quote=message["content"])],
                ) for objective in payload["session_plan"]["objectives"]]
            return result

    sandbox = _sandbox(root, tmp_path, repository, max_turns=8)
    sandbox.gateway = GroundedReviewGateway()
    sandbox.counselor.gateway = sandbox.gateway
    result = asyncio.run(
        sandbox.run_case("psycheval-cbt-001", session_count=1)
    )
    session = result.sessions[0]
    assert session.longitudinal_report.stage_action == "advance"
    assert session.next_session_plan.stage is SessionStage.INTERVENTION


def test_six_session_course_keeps_state_and_memory_continuity(root, tmp_path, repository):
    sandbox = _sandbox(root, tmp_path, repository, max_turns=1)
    result = asyncio.run(
        sandbox.run_case("psycheval-cbt-001", session_count=6)
    )
    assert len(result.sessions) == 6
    assert all(session.safety_verdict for session in result.sessions)
    assert result.holistic_report is not None
    assert all(session.summary and session.next_session_plan for session in result.sessions)
    assert result.final_memory.completed_sessions == 6
    for previous, current in zip(
        result.sessions[:-1],
        result.sessions[1:],
        strict=True,
    ):
        baseline = sandbox.repository.get("psycheval-cbt-001").profile.initial_state
        expected_trust = baseline.trust + 0.5 * (
            previous.final_state.trust - baseline.trust
        )
        assert current.initial_state.trust == round(expected_trust, 4)
        assert current.initial_state.resistance == baseline.resistance
        assert current.initial_state.model_dump(
            exclude={"fatigue", "trust", "resistance", "rupture_state"}
        ) == previous.final_state.model_dump(
            exclude={"fatigue", "trust", "resistance", "rupture_state"}
        )
        assert current.initial_state.fatigue == max(
            0.1, round(previous.final_state.fatigue - 0.25, 4)
        )


def test_visual_report_contains_process_results_and_turns(root, tmp_path, repository):
    sandbox = _sandbox(root, tmp_path, repository, max_turns=2)
    result = asyncio.run(
        sandbox.run_case("psycheval-cbt-002", session_count=2)
    )
    output = generate_run_report(result, tmp_path / "report.html")
    html = output.read_text(encoding="utf-8")
    assert "整体督导评估" in html
    assert "整体督导分" in html
    assert "咨询师可审计规划与决策" in html
    assert "Action / Observation" in html
    assert "咨询师会后自评" in html
    assert "对话记录" in html
    assert "技能查询记录（1 次）" in html
    assert "元技能依据" in html
    assert "原子技能依据" in html
    # Deleted sections must no longer appear.
    assert "运行过程" not in html
    assert "来访者状态趋势" not in html
    assert "纵向判断" not in html
    assert "查看逐轮技术细节" not in html
    # Sessions are separate pages: the overview page plus one page per session.
    assert 'class="page active" id="overview"' in html
    assert html.count('class="page session" id="session-') == len(result.sessions)
    assert 'id="session-1"' in html and 'id="session-2"' in html
    assert html.count('class="session-nav-btn') == len(result.sessions) + 1
    assert 'data-page="overview"' in html
    assert 'data-page="session-2"' in html
    assert 'href="#session-1"' in html and 'href="#session-2"' in html
    # Each turn's thinking is collapsible and sits directly above its counselor reply.
    assert '<details class="thinking-inline">' in html
    assert '<details class="thinking-inline" open>' not in html
    first_counselor = next(
        message for message in result.sessions[0].messages if message.role == "counselor"
    )
    assert html.index('<details class="thinking-inline">') < html.index(
        escape(first_counselor.content)
    )
    # The counselor self-review is placed at the end of each session page.
    assert html.index("对话记录") < html.index("咨询师会后自评")
    # Skill numbers are displayed as names, not raw IDs (when selected).
    selected = [
        s
        for rec in result.sessions[0].turn_records
        for s in rec["decision"]["selected_atomic_skill_ids"]
    ]
    if selected:
        skill_id = selected[0]
        assert 'class="skill-tag"' in html
        assert f'<span class="skill-tag">{skill_id}</span>' not in html
    record = result.sessions[0].turn_records[0]
    assert record["planning"]["current_goal"] in html
    assert record["client_turn_signal"]["rationale"] in html
    assert "来访者模拟决策摘要" in html
    assert result.run_id in html


def test_decision_summary_renders_only_explicit_fields_and_escapes_text():
    from types import SimpleNamespace
    from psychsandbox.visualization.report import _session_thinking_summary

    record = {
        "planning": {"reasoning_summary": "简短决策依据", "current_goal": "确认具体场景"},
        "client_turn_signal": {"rationale": "<script>unsafe()</script>", "reaction": "neutral"},
        "reasoning_content": "provider-internal-field-must-not-render",
    }
    html = _session_thinking_summary(SimpleNamespace(turn_records=[record]))
    assert "简短决策依据" in html
    assert "&lt;script&gt;unsafe()&lt;/script&gt;" in html
    assert "<script>unsafe()" not in html
    assert "provider-internal-field-must-not-render" not in html
    assert _session_thinking_summary(SimpleNamespace(turn_records=[{}]))


def test_decision_summary_shows_rejected_and_accepted_query_plans():
    from types import SimpleNamespace
    from psychsandbox.visualization.report import _session_thinking_summary

    record = {
        "skill_queries": [
            {
                "attempt": 1,
                "planning": {
                    "reasoning_summary": "首次依据：来访者提到回避",
                    "current_goal": "了解回避场景",
                    "plan_steps": ["确认情境", "核对前提"],
                    "action": "query_skills",
                    "action_input": "<script>query()</script>",
                    "reasoning_content": "hidden-provider-field",
                },
                "assessment": "unsuitable",
                "rejection_reason": "缺少练习意愿",
                "candidate_skill_ids": ["skill-a"],
                "returned_skill_ids": ["skill-a"],
            },
            {
                "attempt": 2,
                "planning": {
                    "reasoning_summary": "调整依据：先建立共同目标",
                    "current_goal": "澄清求助期待",
                },
                "assessment": "suitable",
                "returned_skill_ids": ["skill-b"],
            },
        ]
    }
    html = _session_thinking_summary(SimpleNamespace(turn_records=[record]))
    assert "技能查询记录（2 次）" in html
    assert html.index("首次依据：来访者提到回避") < html.index("调整依据：先建立共同目标")
    assert "了解回避场景" in html and "澄清求助期待" in html
    assert "确认情境 → 核对前提" in html
    assert "query_skills" in html
    assert "缺少练习意愿" in html
    assert "&lt;script&gt;query()&lt;/script&gt;" in html
    assert "<script>query()" not in html
    assert "hidden-provider-field" not in html


def test_resume_rejects_different_case(root, tmp_path, repository):
    sandbox = _sandbox(root, tmp_path, repository, max_turns=1)
    first = asyncio.run(
        sandbox.run_case("psycheval-cbt-003", session_count=1)
    )
    with pytest.raises(ValueError, match="original case and therapy"):
        asyncio.run(
            sandbox.run_case(
                "psycheval-cbt-004",
                session_count=2,
                resume_run_id=first.run_id,
            )
        )
