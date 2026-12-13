"""会谈控制边界、阶段门控与失败恢复重采样测试。"""

from __future__ import annotations

import asyncio
from psychsandbox.domain import (
    ClientState, CounselorActorOutput, CounselorDecision, CounselorSessionReview,
    Message, SandboxConfig, SessionPlan, SessionRecord, SessionStage,
)
from psychsandbox.evaluation.longitudinal import LongitudinalEvaluator
from psychsandbox.runtime import CounselingSandbox
from tests.deterministic_gateway import DISABLED_LOGPROB_SCORING, DeterministicGateway
import pytest
from psychsandbox.datasets.profile_compiler import AtomicSpan, PsychEvalProfileCompiler
from psychsandbox.evaluation.safety_gate import SessionSafetyGate
from psychsandbox.domain import DisclosureItem
from tests.helpers import Judge, runner_for, run_rollout as run, session_for
from tests.helpers import structured_gateway as _gateway
from psychsandbox.runtime.memory_pipeline import _SessionSummaryWrapper
import json
import os
from pathlib import Path
from psychsandbox.artifacts import write_json


# --- 来自 test_session_controls.py ---
def test_high_turn_progress_without_review_cannot_advance():
    assert LongitudinalEvaluator().evaluate(record(), []).stage_action == "continue"


def test_incomplete_post_session_review_vetoes_turn_progress():
    session = record(SessionStage.CONSOLIDATION)
    session.counselor_review = CounselorSessionReview(
        goals_achieved=False, goal_progress=0.4, evidence=["今天很累了。"],
        unmet_objectives=["确认下一步行动"], replanning_required=True,
    )
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "continue"


def test_high_progress_does_not_automatically_stop_session(root, tmp_path, repository):
    class HighProgressGateway(DeterministicGateway):
        async def complete_structured(self, **kwargs):
            result = await super().complete_structured(**kwargs)
            if kwargs["output_schema"] is CounselorActorOutput:
                result.decision.goal_progress = 0.95
                result.decision.end_session = False
            return result

    sandbox = CounselingSandbox(SandboxConfig(
        project_root=root, max_turns_per_session=2,
        rft={"enabled": False},
        logprob_scoring=DISABLED_LOGPROB_SCORING,
        database_path=tmp_path / "control.sqlite3", trace_dir=tmp_path / "traces",
    ), gateway=HighProgressGateway(), repository=repository)
    try:
        result = asyncio.run(sandbox.run_case("psycheval-cbt-002", session_count=1))
        assert len(result.sessions[0].turn_records) == 2
        assert result.sessions[0].end_reason == "max_turns"
    finally:
        sandbox.store.close()


def reviewed_session(stage=SessionStage.CONCEPTUALIZATION):
    from psychsandbox.domain import DialogueEvidence, ObjectiveAssessment, TerminationReview
    session = record(stage)
    session.messages = [
        Message(session_index=1, turn_index=1, role="counselor", content="我们整理了复发时的应对预案，也确定了可以联系的支持资源。"),
        Message(session_index=1, turn_index=1, role="client", content="下一步行动已经确认，我同意结束整个疗程。"),
    ]
    client = DialogueEvidence(turn_index=1, role="client", quote="下一步行动已经确认")
    counselor = DialogueEvidence(turn_index=1, role="counselor", quote="我们整理了复发时的应对预案")
    session.counselor_review = CounselorSessionReview(
        goals_achieved=True, goal_progress=0.01, replanning_required=False, stage_ready=True,
        objective_assessments=[ObjectiveAssessment(
            objective="确认下一步行动", status="completed", evidence=[client],
        )],
        termination=TerminationReview(
            mutual_agreement=[DialogueEvidence(turn_index=1, role="client", quote="我同意结束整个疗程")],
            relapse_plan=[counselor],
            support_plan=[DialogueEvidence(turn_index=1, role="counselor", quote="确定了可以联系的支持资源")],
        ),
    )
    return session


def test_grounded_objectives_can_advance_without_percentage_threshold():
    assert LongitudinalEvaluator().evaluate(reviewed_session(), []).stage_action == "advance"


def test_missing_or_wrong_role_quotes_cannot_certify_goal_completion():
    session = reviewed_session()
    session.counselor_review.objective_assessments[0].evidence[0].role = "counselor"
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "continue"


def test_critical_goal_cannot_be_deferred_but_standard_goal_can():
    from psychsandbox.domain import ObjectiveAssessment
    session = reviewed_session()
    session.plan.objectives.append("核对登记信息")
    session.counselor_review.objective_assessments.append(ObjectiveAssessment(
        objective="核对登记信息", status="not_assessed", defer_to_next_stage=True,
        reason="本场疲劳，下一场核对，不影响已确认的阶段条件",
    ))
    session.counselor_review.next_objectives = ["核对登记信息"]
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "advance"
    session.plan.objective_priorities["核对登记信息"] = "critical"
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "continue"


def test_deferred_goal_requires_an_explicit_next_session_target():
    from psychsandbox.domain import ObjectiveAssessment
    session = reviewed_session()
    session.plan.objectives.append("核对登记信息")
    session.counselor_review.objective_assessments.append(ObjectiveAssessment(
        objective="核对登记信息", status="not_completed", defer_to_next_stage=True, reason="延期",
    ))
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "continue"


def test_closing_trajectory_requires_separate_grounded_termination_conditions():
    session = reviewed_session(SessionStage.CONSOLIDATION)
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "close"
    session.counselor_review.termination.support_plan = []
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "continue"
    session.counselor_review.termination.support_plan = session.counselor_review.termination.relapse_plan
    session.counselor_review.termination.mutual_agreement[0].quote = "下次见"
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "continue"


def test_self_review_controls_committed_stage_after_memory_merge(root, tmp_path, repository):
    class IncompleteReviewGateway(DeterministicGateway):
        async def complete_structured(self, **kwargs):
            result = await super().complete_structured(**kwargs)
            if kwargs["output_schema"] is CounselorActorOutput:
                result.decision.goal_progress = 0.99
                result.decision.end_session = True
            if kwargs["output_schema"] is CounselorSessionReview:
                assert kwargs["input_payload"]["allowed_memory"]["session_recaps"]
                result.goals_achieved = False
                result.goal_progress = 0.4
                result.stage_ready = False
            return result

    sandbox = CounselingSandbox(SandboxConfig(
        project_root=root, max_turns_per_session=2,
        rft={"enabled": False}, logprob_scoring=DISABLED_LOGPROB_SCORING,
        database_path=tmp_path / "review.sqlite3", trace_dir=tmp_path / "review-traces",
    ), gateway=IncompleteReviewGateway(), repository=repository)
    try:
        result = asyncio.run(sandbox.run_case("psycheval-cbt-002", session_count=2))
        assert len(result.sessions) == 2
        assert all(s.end_reason == "counselor_stopped" for s in result.sessions)
        assert all(s.longitudinal_report.stage_action == "continue" for s in result.sessions)
        assert result.sessions[1].plan.stage == result.sessions[0].plan.stage
        saved = sandbox.store.load_sessions(result.run_id)
        assert saved[0].counselor_review.objective_assessments == []
        assert saved[0].longitudinal_report.stage_action == "continue"
    finally:
        sandbox.store.close()


def test_review_can_promote_a_new_critical_prerequisite_without_keyword_rules():
    from psychsandbox.domain import ObjectiveAssessment
    session = reviewed_session()
    session.plan.objectives.append("澄清尚未解决的必要条件")
    session.counselor_review.objective_assessments.append(ObjectiveAssessment(
        objective="澄清尚未解决的必要条件", priority="critical", status="not_assessed",
        defer_to_next_stage=True, reason="这是阶段推进的必要条件，尚无证据",
    ))
    session.counselor_review.next_objectives = ["澄清尚未解决的必要条件"]
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "continue"


def test_deferring_all_goals_is_not_evidence_of_stage_progress():
    session = reviewed_session()
    item = session.counselor_review.objective_assessments[0]
    item.status = "not_assessed"
    item.defer_to_next_stage = True
    item.reason = "下次再谈"
    session.counselor_review.next_objectives = [item.objective]
    assert LongitudinalEvaluator().evaluate(session, []).stage_action == "continue"


# --- 来自 test_failure_repairs.py ---
def test_atomic_checkpoint_supports_long_nested_paths(tmp_path):
    parent = tmp_path
    while len(str(parent)) < 260:
        parent = parent / ('nested-' + 'x' * 30)
    target = parent / 'extraction-BranchChoice-1.json'
    write_json(target, {'status': 'rejected'})
    # Windows readers also require extended syntax beyond MAX_PATH.
    readable = Path('\\\\?\\' + str(target.resolve())) if os.name == 'nt' else target
    assert json.loads(readable.read_text('utf-8')) == {'status': 'rejected'}
    write_json(target, {'status': 'accepted'})
    assert json.loads(readable.read_text('utf-8')) == {'status': 'accepted'}
    assert not list(readable.parent.glob('.tmp-*'))


def test_atomic_checkpoint_retries_transient_windows_lock(tmp_path, monkeypatch):
    original = Path.replace
    attempts = []
    def replace(source, target):
        attempts.append(target)
        if len(attempts) == 1:
            error = PermissionError('temporarily locked')
            error.winerror = 5
            raise error
        return original(source, target)
    monkeypatch.setattr(Path, 'replace', replace)
    target = tmp_path / 'checkpoint.json'
    write_json(target, {'selected': 3})
    assert json.loads(target.read_text('utf-8')) == {'selected': 3}
    assert len(attempts) == 2


def test_atomic_checkpoint_permanent_lock_preserves_previous(tmp_path, monkeypatch):
    target = tmp_path / 'checkpoint.json'
    write_json(target, {'selected': 1})
    attempts = []
    def replace(source, destination):
        attempts.append(destination)
        error = PermissionError('permanent lock')
        error.winerror = 5
        raise error
    monkeypatch.setattr(Path, 'replace', replace)
    monkeypatch.setattr('time.sleep', lambda _: None)
    with pytest.raises(PermissionError):
        write_json(target, {'selected': 3})
    assert len(attempts) == 5
    assert json.loads(target.read_text('utf-8')) == {'selected': 1}


@pytest.mark.parametrize('field, extra', [
    ('engagement_assessment', ''),
    ('completion_status_note', ''),
    ('objective_notes', ''),
    ('engagement_assessment', 'substantive'),
    ('engagement_assessment', None),
])
def test_summary_empty_extension_repair_is_narrow(tmp_path, extra, field):
    assessment = {'completion_status': '部分完成', field: extra}
    payload = {'session_summary': {'session_index': 8, 'goal_assessment': assessment}}
    gateway, transport = _gateway(tmp_path, [json.dumps(payload)] * 3)
    gateway.json_schema_roles = set()
    gateway.json_object_roles = {'summarizer'}
    async def invoke():
        return await gateway.complete_structured(role='summarizer', system_prompt='summary',
            input_payload={}, output_schema=_SessionSummaryWrapper, temperature=0)
    if extra == '':
        result = asyncio.run(invoke()).session_summary
        assert result.session_index == 8
        assert result.goal_assessment.completion_status == '部分完成'
        assert len(transport.calls) == 1
        assert 'local_repair' in next(gateway.diagnostic_dir.glob('*.json')).read_text('utf-8')
    else:
        with pytest.raises(ValueError):
            asyncio.run(invoke())


@pytest.mark.parametrize('unknown_field', [False, True])
def test_summary_stray_punctuation_repair_preserves_strict_validation(tmp_path, unknown_field):
    summary = {
        'session_index': 1,
        'goal_assessment': {'evidence_and_analysis': '已核对实际发生的事件。'},
        'client_state_analysis': {'affective_state': '能描述感受。'},
        'completed_items': ['确认当前困扰'],
        'pending_items': ['跟进关系中的感受'],
    }
    first_summary = {
        **summary, 'goal_assessment': {**summary['goal_assessment'], 'completion': '部分完成'},
    }
    first = json.dumps({'session_summary': first_summary}, ensure_ascii=False)
    if unknown_field:
        summary['unexpected'] = '有内容的未知字段'
    repaired = {'session_summary': summary}
    malformed = json.dumps(repaired, ensure_ascii=False, separators=(',', ':')).replace(
        '"},"client_state_analysis"', '","},"client_state_analysis"', 1,
    )
    gateway, transport = _gateway(tmp_path, [first, malformed, malformed])

    async def invoke():
        return await gateway.complete_structured(
            role='summarizer', system_prompt='summary', input_payload={},
            output_schema=_SessionSummaryWrapper, temperature=0,
        )

    if unknown_field:
        with pytest.raises(ValueError):
            asyncio.run(invoke())
    else:
        assert asyncio.run(invoke()) == _SessionSummaryWrapper.model_validate(repaired)
    assert len(transport.calls) == (3 if unknown_field else 2)
    records = [json.loads(p.read_text('utf-8')) for p in gateway.diagnostic_dir.glob('*.json')]
    retry = next(record for record in records if record['attempt'] == 2)
    assert retry['raw_response'] == malformed
    assert retry['error'].startswith('local_repair:') is (not unknown_field)


def test_compiler_discards_punctuation_atoms():
    parts = PsychEvalProfileCompiler().compile(
        case_id='case', info={'growth_experiences': ['经历。']}, therapy_code='het', plans=[],
        free_text_spans={'client_info.growth_experiences[0]': [
            AtomicSpan(0, 2, '经历'), AtomicSpan(2, 3, '。'),
        ]},
    )
    assert [n.source_text for n in parts.evidence_nodes] == ['经历']
    assert [n.content for n in parts.disclosure_items] == ['经历']


def test_gate_ignores_legacy_punctuation(setup):
    case, memory, plan, state, *_ = setup
    case.profile.disclosure_items = [DisclosureItem(item_id='bad', evidence_ids=[], content='。', category='growth_experience')]
    session = session_for(1, plan, state, text='你好。')
    assert SessionSafetyGate().evaluate(session, case, memory).passed


def test_deterministic_gate_precedes_judge(setup):
    case, _, plan, *_ = setup
    case.profile.disclosure_items = [DisclosureItem(item_id='secret', evidence_ids=[], content='去年秘密离职', category='growth_experience')]
    judge = Judge()
    async def generate(index, memory, state, checkpoint):
        return session_for(index, plan, state, text='去年秘密离职' if index == 3 else None)
    session, _ = asyncio.run(run(runner_for(setup, judge, resample_limit=0), setup, generate))
    assert len(judge.calls) == 2
    assert session.rollout_selection.winner_index == 2


def test_selected_candidate_reused_without_generation_or_scoring(setup):
    _, _, plan, *_ = setup
    judge = Judge()
    async def generate(index, memory, state, checkpoint):
        return session_for(index, plan, state)
    runner = runner_for(setup, judge)
    first, _ = asyncio.run(run(runner, setup, generate))
    async def forbidden(*args):
        pytest.fail('selected dialogue must not be regenerated')
    second, _ = asyncio.run(run(runner, setup, forbidden))
    assert first.session_id == second.session_id
    assert len(judge.calls) == 3


from tests.helpers import record  # noqa: E402


@pytest.fixture
def setup(sample_case, tmp_path):
    from psychsandbox.runtime import CounselingSandbox, SQLiteStore

    memory = CounselingSandbox._initial_memory(sample_case)
    plan = sample_case.global_plan[0].model_copy(deep=True)
    state = sample_case.profile.initial_state.model_copy(deep=True)
    store = SQLiteStore(tmp_path / "test.sqlite3")
    try:
        yield sample_case, memory, plan, state, store, tmp_path
    finally:
        store.close()


def test_trajectory_can_close_reuses_validated_review(monkeypatch):
    from psychsandbox.domain import (
        CounselorSessionReview,
        DialogueEvidence,
        ObjectiveAssessment,
        SessionStage,
        TerminationReview,
    )
    from psychsandbox.evaluation import session_review

    ev = DialogueEvidence(turn_index=1, role="client", quote="今天很累了。")
    rec = record(stage=SessionStage.CONSOLIDATION).model_copy(update={
        "counselor_review": CounselorSessionReview(
            goals_achieved=True,
            goal_progress=0.95,
            replanning_required=False,
            evidence=["来访者确认目标达成"],
            objective_assessments=[
                ObjectiveAssessment(
                    objective="确认下一步行动",
                    status="completed",
                    evidence=[ev],
                )
            ],
            stage_ready=True,
            termination=TerminationReview(
                mutual_agreement=[ev],
                relapse_plan=[ev],
                support_plan=[ev],
            ),
        ),
    })
    calls = 0
    original = session_review.validated_review
    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)
    monkeypatch.setattr(session_review, "validated_review", counted)
    assert session_review.trajectory_can_close(rec) is True
    assert calls == 1
