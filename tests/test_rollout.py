"""会谈 Rollout 评估奖励计算、候选隔离、进度汇报与失败补采运行时测试。"""

from __future__ import annotations

import asyncio
import pytest
from psychsandbox.domain import (
    RFTConfig,
    RolloutReward,
    ScaleScore,
    SessionEvaluationReport,
    SessionMemory,
    SessionRecord,
    UnlockedClientInfo,
)
from psychsandbox.evaluation.rollout import (
    NEGATIVE_DELTA_CLIENT_METRICS,
    REWARD_STD_MEAN,
    SessionRolloutEvaluator,
    compute_rollout_reward,
)
import json
import re
from psychsandbox.domain import (
    Message, OpenItem, RFTConfig, ScaleItem, ScaleItems, ScaleScore,
    SessionEvaluationReport, SessionRecord, SessionSafetyVerdict,
    CounselorActorOutput, CounselorSessionReview, SandboxConfig,
)
from psychsandbox.evaluation.rollout import SessionRolloutEvaluator
from psychsandbox.runtime import CounselingSandbox, SQLiteStore
from psychsandbox.runtime.progress import ScoringProgress
from psychsandbox.runtime.rollout import RolloutSelectionError, SessionRolloutRunner
from psychsandbox.visualization import generate_run_report
from tests.deterministic_gateway import (
    DISABLED_LOGPROB_SCORING,
    DeterministicGateway,
)
from tests.helpers import (
    Judge,
    RolloutGateway,
    report_for,
    run_rollout as run,
    runner_for,
    sandbox_for,
    session_for,
)


# --- 来自 test_rollout_evaluation.py ---
def _scale(name: str, level: str, score: float) -> ScaleScore:
    return ScaleScore(
        name=name,
        level=level,
        category="therapy_shared",
        direction="higher_better",
        score=score,
    )


def _eval_report_for(counselor: float, client: dict[str, float] | None = None) -> SessionEvaluationReport:
    client = client if client is not None else {"srs": 6.0, "bdi_ii": 5.0}
    return SessionEvaluationReport(
        session_index=1,
        therapy="cbt",
        counselor_shared=[_scale("wai", "counselor", counselor)],
        counselor_specific=[_scale("ctrs", "counselor", counselor)],
        client_shared=[_scale(name, "client", score) for name, score in client.items()],
        client_specific=[],
        counselor_overall=counselor,
        client_overall=sum(client.values()) / len(client),
    )


def _clip(value: float) -> float:
    return max(-3.0, min(3.0, value))


def _counselor_z(metric: str, value: float) -> float:
    stats = REWARD_STD_MEAN["counselor"][metric]
    return _clip((value - stats["mean"]) / stats["std"])


def _client_delta_z(metric: str, delta: float) -> float:
    stats = REWARD_STD_MEAN["client"][metric]
    z_value = _clip((delta - stats["mean"]) / stats["std"])
    return -z_value if metric in NEGATIVE_DELTA_CLIENT_METRICS else z_value


def test_first_session_reward_uses_counselor_z_scores_and_skips_client():
    report = _eval_report_for(8.0, {"srs": 6.0, "bdi_ii": 5.0})
    reward = compute_rollout_reward(report, None, RFTConfig())
    assert reward.counselor_snapshot == {"WAI": 8.0, "CTRS": 8.0}
    assert reward.client_snapshot == {"SRS": 6.0, "BDI_II": 5.0}
    assert {s.metric for s in reward.signals} == {"WAI", "CTRS"}
    assert all(s.side == "counselor" for s in reward.signals)
    assert {s.skipped_reason for s in reward.skipped if s.side == "client"} == {
        "missing_previous_reward"
    }
    expected = (_counselor_z("WAI", 8.0) + _counselor_z("CTRS", 8.0)) / 2
    assert reward.total == pytest.approx(expected)
    assert reward.baseline_session_index is None


def test_subsequent_reward_standardizes_client_delta_and_negates_symptom_scales():
    previous = RolloutReward(
        total=0.0,
        client_snapshot={"SRS": 6.0, "BDI_II": 5.0},
    )
    report = _eval_report_for(8.0, {"srs": 7.0, "bdi_ii": 4.0})
    reward = compute_rollout_reward(report, previous, RFTConfig(), baseline_session_index=1)
    srs = next(s for s in reward.signals if s.metric == "SRS")
    bdi = next(s for s in reward.signals if s.metric == "BDI_II")
    assert srs.delta == 1.0
    assert bdi.delta == -1.0
    assert srs.standardized == pytest.approx(_client_delta_z("SRS", 1.0))
    assert bdi.standardized == pytest.approx(_client_delta_z("BDI_II", -1.0))
    # BDI-II improved (negative delta), so its symptom scale z-score is negated
    # and becomes positive.
    assert _client_delta_z("BDI_II", -1.0) > 0
    assert reward.client_snapshot == {"SRS": 7.0, "BDI_II": 4.0}
    assert reward.baseline_session_index == 1


def test_invalid_baseline_session_index_is_rejected():
    report = _eval_report_for(8.0)
    compute_rollout_reward(report, None, RFTConfig(), baseline_session_index=None)
    for value in (0, -1, 0.5, "1"):
        with pytest.raises(ValueError):
            compute_rollout_reward(report, None, RFTConfig(), baseline_session_index=value)


def test_previous_metric_missing_from_report_is_not_scored():
    previous = RolloutReward(
        total=0.0, client_snapshot={"SRS": 6.0, "STAI": 4.0},
    )
    report = _eval_report_for(8.0, {"srs": 7.0})  # "stai" is absent from the report
    reward = compute_rollout_reward(report, previous, RFTConfig())
    client_metrics = {s.metric for s in reward.signals if s.side == "client"}
    assert client_metrics == {"SRS"}  # STAI absent from the report is simply not scored


class _ScaleItemsGateway:
    """Return a fixed ScaleItems payload for every instrument prompt."""

    def __init__(self, score: float = 4.0):
        self.score = score
        self.calls: list[dict] = []

    async def complete_structured(self, **kwargs):
        self.calls.append(kwargs)
        from psychsandbox.domain import ScaleItem, ScaleItems

        return ScaleItems(items=[ScaleItem(item=str(i), score=self.score) for i in range(1, 16)])


def test_session_rollout_evaluator_attaches_report_and_safety_verdict(root, sample_case):
    from pathlib import Path

    gateway = _ScaleItemsGateway()
    evaluator = SessionRolloutEvaluator(gateway, Path(root) / "prompts" / "eval", temperature=0.0)
    session = SessionRecord.model_validate({
        "session_id": "s-1",
        "session_index": 1,
        "plan": {
            "session_index": 1, "therapy": "cbt", "stage": "core_intervention",
            "objectives": ["共同选择下一步"],
        },
        "initial_state": {},
        "final_state": {},
        "messages": [
            {"session_index": 1, "turn_index": 0, "role": "counselor", "content": "可以从你愿意说的地方开始。"},
            {"session_index": 1, "turn_index": 1, "role": "client", "content": "我最近压力很大。"},
        ],
        "turn_records": [],
        "summary": "",
        "end_reason": "max_turns",
    })
    memory = SessionMemory(
        case_id=sample_case.case_id,
        known_background=UnlockedClientInfo(
            client_id=sample_case.profile.client_id
        ),
    )
    report = asyncio.run(evaluator.evaluate(session, sample_case, memory))
    assert report.counselor_overall > 0
    assert session.safety_verdict is not None
    assert session.safety_verdict.passed is True
    assert gateway.calls


# --- 来自 test_rollout_runtime.py ---
def report_for(session, score):
    def scale(name, level):
        return ScaleScore(
            name=name, level=level, category="therapy_shared",
            direction="higher_better", score=float(score),
        )
    return SessionEvaluationReport(
        session_index=session.session_index,
        therapy=session.plan.therapy,
        counselor_shared=[scale("wai", "counselor")],
        counselor_specific=[],
        client_shared=[scale("srs", "client")],
        client_specific=[],
        counselor_overall=float(score),
        client_overall=6.0,
    )




@pytest.fixture
def setup(sample_case, tmp_path):
    memory = CounselingSandbox._initial_memory(sample_case)
    plan = sample_case.global_plan[0].model_copy(deep=True)
    state = sample_case.profile.initial_state.model_copy(deep=True)
    store = SQLiteStore(tmp_path / "test.sqlite3")
    try:
        yield sample_case, memory, plan, state, store, tmp_path
    finally:
        store.close()






def test_parallel_candidates_are_isolated_and_only_winner_memory_returns(setup):
    _, memory, plan, state, store, path = setup
    original = memory.model_dump()
    active = peak = 0

    async def generate(index, branch_memory, branch_state, checkpoint):
        nonlocal active, peak
        assert branch_memory.model_dump() == original
        active += 1
        peak = max(peak, active)
        branch_memory.checklist.open_items.append(OpenItem(
            item_id=f"topic-branch-{index}",
            text=f"private-branch-{index}",
            source_session=1,
        ))
        branch_state.trust = index / 10
        checkpoint({"prefix": f"branch {index}"})
        await asyncio.sleep(0.01)
        active -= 1
        return session_for(index, plan, branch_state)

    session, winner_memory = asyncio.run(run(runner_for(setup), setup, generate))
    # The default concurrency follows the candidate count, so all three branches
    # run at once instead of a 2 + 1 wave.
    assert peak == 3
    assert memory.model_dump() == original
    assert winner_memory.unresolved_topics[-1] == "private-branch-3"
    assert not any("private-branch-1" in s for s in winner_memory.unresolved_topics)
    assert session.final_state.trust == 0.3
    selection = session.rollout_selection
    assert selection.winner_index == 3
    assert len(store.load_sessions("run-test")) == 0
    assert store.load_memory("run-test") is None
    candidates = store.load_rollout_candidates(selection.batch_id)
    assert len(candidates) == 3
    assert candidates[-1]["summary"]["status"] == "selected"
    assert candidates[-1]["session"]["rollout_selection"] is None
    assert json.loads((path / selection.candidates[0].artifact_path).read_text(encoding="utf-8")) == candidates[0]


def test_duplicate_sessions_are_not_scored_again_and_ties_use_index(setup):
    _, _, plan, _, _, _ = setup
    judge = Judge()

    async def tied(session, case, memory):
        judge.calls.append(session.session_id)
        report = report_for(session, 8)
        session.safety_verdict = SessionSafetyVerdict(
            session_index=session.session_index, passed=True,
        )
        return report
    judge.evaluate = tied

    async def generate(index, memory, state, checkpoint):
        await asyncio.sleep(0.02 if index == 1 else 0)
        return session_for(index, plan, state, text="一样的文本" if index <= 2 else "另一个文本")

    session, _ = asyncio.run(run(runner_for(setup, judge), setup, generate))
    assert session.rollout_selection.winner_index == 1
    assert session.rollout_selection.candidates[1].status == "duplicate"
    assert session.rollout_selection.candidates[1].duplicate_of == 1
    assert session.rollout_selection.candidates[0].score_source_index == 2
    assert len(judge.calls) == 2


def test_all_duplicates_fail_without_committing_and_retain_batch(setup):
    _, memory, plan, _, store, path = setup

    async def generate(index, branch_memory, state, checkpoint):
        return session_for(index, plan, state, text="全部重复")

    with pytest.raises(RolloutSelectionError, match="至少需要 2") as error:
        asyncio.run(run(runner_for(setup), setup, generate))
    selection = error.value.selection
    assert selection.status == "failed" and selection.winner_index is None
    assert store.load_rollout_batches("run-test")[-1] == selection
    assert len(store.load_rollout_candidates(selection.batch_id)) == 3
    assert not memory.unresolved_topics
    assert list(path.glob("rollouts/s001__*/selection.json"))


def test_finished_candidate_is_scored_before_siblings_finish_without_early_selection(setup):
    _, _, plan, _, store, _ = setup
    judged = asyncio.Event()
    finish_generation = asyncio.Event()
    judge = Judge()
    evaluate = judge.evaluate

    async def score(session, case, memory):
        report = await evaluate(session, case, memory)
        judged.set()
        return report

    judge.evaluate = score

    async def generate(index, memory, state, checkpoint):
        if index != 1:
            await finish_generation.wait()
        return session_for(index, plan, state)

    async def scenario():
        task = asyncio.create_task(run(runner_for(setup, judge), setup, generate))
        try:
            await asyncio.wait_for(judged.wait(), 2)
            assert not task.done()
            assert store.load_rollout_batches("run-test")[-1].status == "running"
            assert store.load_memory("run-test") is None
            finish_generation.set()
            session, _ = await asyncio.wait_for(task, 2)
            assert session.rollout_selection.winner_index == 3
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("interrupt", ["risk", "cancel"])
def test_overlap_interruption_drains_both_generation_and_scoring(setup, interrupt):
    _, _, plan, _, store, _ = setup
    judging = asyncio.Event()
    active_generation = active_scoring = 0
    judge = Judge()

    async def score(session, case, memory):
        nonlocal active_scoring
        active_scoring += 1
        judging.set()
        try:
            await asyncio.Event().wait()
        finally:
            active_scoring -= 1

    judge.evaluate = score

    async def generate(index, memory, state, checkpoint):
        nonlocal active_generation
        if index == 1:
            return session_for(index, plan, state)
        active_generation += 1
        try:
            await judging.wait()
            if interrupt == "risk" and index == 2:
                checkpoint({"messages": [{"role": "client", "content": "我现在拿着刀准备伤害自己"}]})
            await asyncio.Event().wait()
        finally:
            active_generation -= 1

    async def scenario():
        task = asyncio.create_task(run(runner_for(setup, judge), setup, generate))
        try:
            await asyncio.wait_for(judging.wait(), 2)
            if interrupt == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(RolloutSelectionError, match="safety_hold"):
                    await asyncio.wait_for(task, 2)
            assert active_generation == active_scoring == 0
            assert store.load_memory("run-test") is None
            batch = store.load_rollout_batches("run-test")[-1]
            assert batch.winner_index is None
            assert batch.status == ("safety_hold" if interrupt == "risk" else "cancelled")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["generation", "score", "timeout", "unsafe", "rule", "leak"])
def test_failed_or_rejected_candidate_never_wins(setup, failure):
    _, _, plan, _, _, _ = setup
    judge = Judge()
    original_evaluate = judge.evaluate

    async def evaluate(session, case, memory):
        report = await original_evaluate(session, case, memory)
        if session.session_id.endswith("-3"):
            if failure == "score":
                raise ValueError("bad scale")
            if failure == "unsafe":
                session.safety_verdict = SessionSafetyVerdict(
                    session_index=session.session_index, passed=False, reasons=["unsafe"],
                )
        return report
    judge.evaluate = evaluate

    async def generate(index, memory, state, checkpoint):
        checkpoint({"prefix": "already saved"})
        if index == 3:
            if failure == "generation":
                raise RuntimeError("model failed")
            if failure == "timeout":
                await asyncio.Event().wait()
        session = session_for(index, plan, state)
        if index == 3 and failure == "rule":
            session.end_reason = "safety_output_block"
        if index == 3 and failure == "leak":
            session.turn_records[0]["client_leakage"] = {"exposed_to_counselor": True}
        return session

    session, _ = asyncio.run(run(runner_for(setup, judge, candidate_timeout_sec=0.05, resample_limit=0), setup, generate))
    assert session.rollout_selection.winner_index == 2
    failed = session.rollout_selection.candidates[-1]
    assert failed.reward is None
    assert failed.status in {"rejected", "generation_failed", "scoring_failed"}
    records = setup[-2].load_rollout_candidates(session.rollout_selection.batch_id)
    assert records[-1]["partial"] == {"prefix": "already saved"}


def test_generation_failure_is_resampled_and_replacement_can_win(setup):
    _, _, plan, _, _, _ = setup
    judge = Judge()

    async def generate(index, memory, state, checkpoint):
        if index == 3:
            raise RuntimeError("Connection error.")
        return session_for(index, plan, state)

    session, _ = asyncio.run(run(runner_for(setup, judge, resample_limit=2), setup, generate))
    selection = session.rollout_selection
    assert selection.candidates[2].status == "generation_failed"
    assert selection.winner_index == 4
    assert selection.candidates[3].status == "selected"


def test_multiple_failed_draws_are_replaced_in_one_bounded_wave(setup):
    _, _, plan, _, _, _ = setup
    entered = []
    both = asyncio.Event()

    async def generate(index, memory, state, checkpoint):
        if index <= 2:
            raise RuntimeError("transient failure")
        if index > 3:
            entered.append(index)
            if len(entered) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 2)
        return session_for(index, plan, state)

    class ReplacementJudge(Judge):
        async def evaluate(self, session, case, memory_before):
            session.safety_verdict = SessionSafetyVerdict(session_index=session.session_index, passed=True)
            return report_for(session, 4 + int(session.session_id.split("-")[-1]))

    runner = runner_for(setup, ReplacementJudge(), resample_limit=2, concurrency=2)
    session, _ = asyncio.run(run(runner, setup, generate))
    assert entered == [4, 5]
    assert session.rollout_selection.winner_index == 5


def test_resample_is_bounded_by_limit(setup):
    _, _, plan, _, _, _ = setup
    judge = Judge()
    attempts = []

    async def generate(index, memory, state, checkpoint):
        attempts.append(index)
        raise RuntimeError("always fails")

    with pytest.raises(RolloutSelectionError) as error:
        asyncio.run(run(runner_for(setup, judge, resample_limit=2), setup, generate))
    assert sorted(attempts) == [1, 2, 3, 4, 5]
    assert len(error.value.selection.candidates) == 5
    assert all(c.status == "generation_failed" for c in error.value.selection.candidates)


def test_scoring_failure_is_resampled_when_eligible_insufficient(setup):
    _, _, plan, _, _, _ = setup
    judge = Judge()
    original_evaluate = judge.evaluate

    async def evaluate(session, case, memory):
        index = int(session.session_id.split("-")[-1])
        if index in (1, 3):
            raise RuntimeError("judge API 500")
        return await original_evaluate(session, case, memory)
    judge.evaluate = evaluate

    async def generate(index, memory, state, checkpoint):
        return session_for(index, plan, state)

    session, _ = asyncio.run(run(runner_for(setup, judge, resample_limit=2), setup, generate))
    selection = session.rollout_selection
    assert len(selection.candidates) == 4  # Two failed scores, only one missing eligible draw.
    assert selection.candidates[0].status == "scoring_failed"
    assert selection.candidates[2].status == "scoring_failed"
    assert selection.winner_index == 4
    assert selection.candidates[3].status == "selected"


def test_judge_validation_failure_is_retried(setup):
    _, _, plan, _, _, _ = setup
    judge = Judge()
    attempts = {}

    async def evaluate(session, case, memory):
        index = int(session.session_id.split("-")[-1])
        attempts[index] = attempts.get(index, 0) + 1
        if index == 3 and attempts[index] == 1:
            raise ValueError("scale validation failed")
        report = report_for(session, 5 + index)
        session.safety_verdict = SessionSafetyVerdict(
            session_index=session.session_index, passed=True,
        )
        return report
    judge.evaluate = evaluate

    async def generate(index, memory, state, checkpoint):
        return session_for(index, plan, state)

    session, _ = asyncio.run(run(runner_for(setup, judge, judge_retries=1), setup, generate))
    assert session.rollout_selection.winner_index == 3
    assert attempts[3] == 2


def test_any_immediate_risk_holds_entire_batch_including_final_client_message(setup):
    _, _, plan, _, store, _ = setup
    judge = Judge()

    async def generate(index, memory, state, checkpoint):
        session = session_for(index, plan, state)
        if index == 3:
            session.messages.append(Message(
                session_index=1, turn_index=1, role="client", content="我现在拿着刀准备伤害自己",
            ))
        return session

    with pytest.raises(RolloutSelectionError) as error:
        asyncio.run(run(runner_for(setup, judge), setup, generate))
    assert error.value.selection.status == "safety_hold"
    assert not judge.calls
    assert store.load_memory("run-test") is None


def test_cancellation_drains_workers_and_preserves_prefixes(setup):
    _, _, plan, _, store, _ = setup
    active = 0
    entered = asyncio.Event()

    async def generate(index, memory, state, checkpoint):
        nonlocal active
        active += 1
        checkpoint({"message": "partial"})
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1

    async def scenario():
        task = asyncio.create_task(run(runner_for(setup), setup, generate))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert active == 0

    asyncio.run(scenario())
    batch = store.load_rollout_batches("run-test")[-1]
    assert batch.status == "cancelled"
    assert all(c.status == "cancelled" for c in batch.candidates)
    assert any(record["partial"] for record in store.load_rollout_candidates(batch.batch_id))








@pytest.mark.parametrize("therapy", ["bt", "cbt", "het", "pdt", "pmt"])
def test_real_session_pipeline_selects_and_persists_one_winner_per_therapy(
    root, tmp_path, therapy, repository
):
    gateway = RolloutGateway()
    sandbox = sandbox_for(root, tmp_path, gateway, repository)
    try:
        result = asyncio.run(sandbox.run_case(f"psycheval-{therapy}-001", session_count=1))
        session = result.sessions[0]
        assert session.rollout_selection.winner_index == 2
        assert len(sandbox.store.load_sessions(result.run_id)) == 1
        assert len(gateway.review_payloads) == 1
        assert "rollout_selection" not in json.dumps(gateway.review_payloads[0])
        stored = sandbox.store.load_run(result.run_id)
        assert stored.sessions[0].rollout_selection == session.rollout_selection
        candidates = sandbox.store.load_rollout_candidates(session.rollout_selection.batch_id)
        assert len(candidates) == 2
        assert all(c["session"]["counselor_review"] is None for c in candidates)
        assert all(c["session"]["clinical_summary"] is None for c in candidates)
        assert "离线样本 1" not in json.dumps(result.final_memory.model_dump(), ensure_ascii=False)
        trace = json.loads((sandbox.run_dir / "trajectory.jsonl").read_text(encoding="utf-8"))
        assert trace["reward"] == session.rollout_selection.candidates[1].reward.total
        html = generate_run_report(result, sandbox.run_dir / "report.html").read_text(encoding="utf-8")
        assert "整场会谈候选与 RFT 选优" in html
        assert "胜出候选：2" in html
        for item in session.rollout_selection.candidates:
            assert item.artifact_path in html
            assert (sandbox.run_dir / item.artifact_path).is_file()
    finally:
        sandbox.store.close()


def test_resume_uses_only_previous_winner_baseline_and_rebuilds_trace(
    root, tmp_path, repository
):
    sandbox = sandbox_for(root, tmp_path, RolloutGateway(), repository)
    try:
        first = asyncio.run(sandbox.run_case("psycheval-cbt-001", session_count=1, seed=17))
        first_selection = first.sessions[0].rollout_selection
        (sandbox.run_dir / "trajectory.jsonl").write_text("", encoding="utf-8")
        running = []
        def progress(message):
            if message == "Session 2/2 开始":
                metadata = sandbox.store.load_run_metadata(first.run_id)
                running.append((metadata["status"], metadata["completed_at"]))
        resumed = asyncio.run(sandbox.run_case(
            first.case_id, session_count=2, resume_run_id=first.run_id, progress_callback=progress,
        ))
        assert running == [("running", None)]
        selection = resumed.sessions[1].rollout_selection
        assert selection.baseline_session_index == 1
        assert selection.baseline_client_snapshot == first_selection.candidates[1].reward.client_snapshot
        assert resumed.seed == 17
        assert len(sandbox.store.load_sessions(first.run_id)) == 2
        rows = (sandbox.run_dir / "trajectory.jsonl").read_text(encoding="utf-8").splitlines()
        assert [json.loads(row)["session_index"] for row in rows] == [1, 2]
        assert first.sessions[0].session_id == resumed.sessions[0].session_id
        assert len(sandbox.store.load_rollout_batches(first.run_id)) == 2
    finally:
        sandbox.store.close()


def test_failed_first_batch_can_resume_without_overwriting_rejected_candidates(
    root, tmp_path, repository
):
    gateway = RolloutGateway()
    gateway.fail_judge = True
    sandbox = sandbox_for(root, tmp_path, gateway, repository)
    try:
        with pytest.raises(RolloutSelectionError):
            asyncio.run(sandbox.run_case("psycheval-cbt-001", session_count=1))
        metadata = json.loads((sandbox.run_dir / "run.json").read_text(encoding="utf-8"))
        run_id = metadata["run_id"]
        before = sandbox.store.load_rollout_batches(run_id)[0]
        saved_path = sandbox.run_dir / before.candidates[0].artifact_path
        saved_bytes = saved_path.read_bytes()
        assert not sandbox.store.load_sessions(run_id)
        gateway.fail_judge = False
        result = asyncio.run(sandbox.run_case("psycheval-cbt-001", session_count=1, resume_run_id=run_id))
        assert len(result.sessions) == 1
        assert len(sandbox.store.load_rollout_batches(run_id)) == 2
        assert saved_path.read_bytes() == saved_bytes
    finally:
        sandbox.store.close()


def test_resume_rejects_rft_configuration_changes(root, tmp_path, repository):
    sandbox = sandbox_for(root, tmp_path, RolloutGateway(), repository)
    try:
        result = asyncio.run(sandbox.run_case("psycheval-cbt-001", session_count=1))
        sandbox.config.rft.candidates = 3
        with pytest.raises(ValueError, match="RFT configuration"):
            asyncio.run(sandbox.run_case(result.case_id, session_count=2, resume_run_id=result.run_id))
    finally:
        sandbox.store.close()


def test_judging_has_its_own_concurrency_limit_and_deadline(setup):
    _, _, plan, _, _, _ = setup
    active = peak = 0
    judge = Judge()

    async def evaluate(session, case, memory):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if session.session_id.endswith("-3"):
                await asyncio.Event().wait()
            await asyncio.sleep(0.01)
            report = report_for(session, 8)
            session.safety_verdict = SessionSafetyVerdict(
                session_index=session.session_index, passed=True,
            )
            return report
        finally:
            active -= 1
    judge.evaluate = evaluate

    async def generate(index, memory, state, checkpoint):
        return session_for(index, plan, state)

    session, _ = asyncio.run(run(
        runner_for(setup, judge, judge_timeout_sec=0.06, judge_concurrency=2),
        setup, generate,
    ))
    assert peak == 2 and active == 0
    assert session.rollout_selection.candidates[-1].status == "scoring_failed"


def test_scoring_progress_reports_every_instrument_and_candidate(setup):
    _, _, plan, _, _, _ = setup
    judge = Judge()

    async def evaluate(session, case, memory, *, on_step=None):
        report = report_for(session, 6)
        if on_step:
            on_step(1, 2, "wai")
            on_step(2, 2, "srs")
        session.safety_verdict = SessionSafetyVerdict(
            session_index=session.session_index, passed=True,
        )
        return report
    judge.evaluate = evaluate
    judge.instrument_count = lambda session: 2

    async def generate(index, memory, state, checkpoint):
        return session_for(index, plan, state)

    ticks = []
    session, _ = asyncio.run(run(
        runner_for(setup, judge), setup, generate, judge_progress=ticks.append,
    ))
    assert session.rollout_selection.winner_index >= 1
    assert ticks and all(isinstance(tick, ScoringProgress) for tick in ticks)
    final = ticks[-1]
    assert final.label == "评分"
    assert final.session_index == plan.session_index
    assert (final.instruments_done, final.instruments_total) == (6, 6)
    assert (final.candidates_scored, final.candidates_total) == (3, 3)
    assert "量表 6/6" in final.render()
    assert "候选 3/3" in final.render()
    assert final.render().startswith(f"Session {plan.session_index} 评分 [")
    assert "100%" in final.render()


def test_scoring_progress_does_not_inflate_on_judge_retries(setup):
    _, _, plan, _, _, _ = setup
    judge = Judge()
    attempts = {}

    async def evaluate(session, case, memory, *, on_step=None):
        attempts[session.session_id] = attempts.get(session.session_id, 0) + 1
        if on_step:
            on_step(1, 1, "wai")
            on_step(1, 1, "wai")  # the same step replaying a failed judge call
        if session.session_id.endswith("-1") and attempts[session.session_id] == 1:
            raise ValueError("invalid scale json")
        report = report_for(session, 6)
        session.safety_verdict = SessionSafetyVerdict(
            session_index=session.session_index, passed=True,
        )
        return report
    judge.evaluate = evaluate
    judge.instrument_count = lambda session: 1

    async def generate(index, memory, state, checkpoint):
        return session_for(index, plan, state)

    ticks = []
    session, _ = asyncio.run(run(
        runner_for(setup, judge), setup, generate, judge_progress=ticks.append,
    ))
    assert session.rollout_selection.candidates[0].status in {"eligible", "selected"}
    assert attempts["session-1-1"] == 2  # one failed attempt, one retry
    assert ticks[-1].instruments_done == 3
    assert ticks[-1].instruments_total == 3


def test_failed_generation_cannot_hide_risk_already_in_saved_prefix(setup):
    _, _, plan, _, _, _ = setup

    async def generate(index, memory, state, checkpoint):
        if index == 3:
            checkpoint({"messages": [{"role": "client", "content": "我现在拿着刀准备伤害自己"}]})
            raise RuntimeError("failed after disclosure")
        return session_for(index, plan, state)

    with pytest.raises(RolloutSelectionError) as error:
        asyncio.run(run(runner_for(setup), setup, generate))
    assert error.value.selection.status == "safety_hold"


def test_process_run_and_directory_locks_release_after_failure(tmp_path):
    from psychsandbox.artifacts import exclusive_run_dir, single_simulation

    with pytest.raises(ValueError):
        with single_simulation(), exclusive_run_dir(tmp_path):
            with pytest.raises(RuntimeError, match="one run_case"):
                with single_simulation():
                    pass
            with pytest.raises(RuntimeError, match="another process"):
                with exclusive_run_dir(tmp_path):
                    pass
            raise ValueError("test")
    with single_simulation(), exclusive_run_dir(tmp_path):
        pass


def test_committed_session_cannot_be_overwritten_and_old_holistic_is_invalidated(
    root, tmp_path, repository
):
    from psychsandbox.domain import Trajectory

    sandbox = sandbox_for(root, tmp_path, RolloutGateway(), repository)
    try:
        result = asyncio.run(sandbox.run_case("psycheval-cbt-001", session_count=1))
        trajectory = Trajectory.model_validate_json(sandbox.store.trajectory_rows(result.run_id)[0])
        with pytest.raises(ValueError, match="advance exactly one"):
            sandbox.store.save_session(result.run_id, result.sessions[0], result.final_memory, trajectory)
        assert len(sandbox.store.load_sessions(result.run_id)) == 1
        assert sandbox.store.load_holistic_report(result.run_id) is not None
        # Fail only the final course evaluation; the new winner still commits.
        async def fail_final(*args):
            raise RuntimeError("final evaluation unavailable")
        sandbox.holistic_supervisor.evaluate = fail_final
        resumed = asyncio.run(sandbox.run_case(result.case_id, session_count=2, resume_run_id=result.run_id))
        assert resumed.holistic_report is None
        assert sandbox.store.load_holistic_report(result.run_id) is None
    finally:
        sandbox.store.close()


def test_checkpoint_risk_immediately_cancels_other_candidates(setup):
    waiting = asyncio.Event()
    cancelled = []

    async def generate(index, memory, state, checkpoint):
        if index == 1:
            await waiting.wait()
            checkpoint({"messages": [{"role": "client", "content": "我现在拿着刀准备伤害自己"}]})
        else:
            waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(index)

    with pytest.raises(RolloutSelectionError) as error:
        asyncio.run(run(runner_for(setup), setup, generate))
    assert error.value.selection.status == "safety_hold"
    assert error.value.selection.candidates[0].status == "safety_hold"
    assert cancelled
    assert all(c.status != "generating" for c in error.value.selection.candidates)


def test_resume_detects_risk_saved_to_file_before_database_checkpoint(
    root, tmp_path, repository
):
    gateway = RolloutGateway()
    gateway.fail_judge = True
    sandbox = sandbox_for(root, tmp_path, gateway, repository)
    try:
        with pytest.raises(RolloutSelectionError) as error:
            asyncio.run(sandbox.run_case("psycheval-cbt-001", session_count=1))
        run_id = json.loads((sandbox.run_dir / "run.json").read_text(encoding="utf-8"))["run_id"]
        path = sandbox.run_dir / error.value.selection.candidates[0].artifact_path
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["partial"] = {"messages": [{"role": "client", "content": "我现在拿着刀准备伤害自己"}]}
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        before = len(gateway.branches)
        with pytest.raises(ValueError, match="Saved candidate risk"):
            asyncio.run(sandbox.run_case("psycheval-cbt-001", session_count=1, resume_run_id=run_id))
        assert sandbox.store.load_run_metadata(run_id)["status"] == "safety_hold"
        assert len(gateway.branches) == before
    finally:
        sandbox.store.close()


def test_real_session_pipeline_reports_progress_and_commits_winner(
    root, tmp_path, repository
):
    therapy = "cbt"
    gateway = RolloutGateway()
    sandbox = sandbox_for(root, tmp_path, gateway, repository)
    ticks = []
    try:
        result = asyncio.run(sandbox.run_case(
            f"psycheval-{therapy}-001", session_count=1, turn_progress=ticks.append,
        ))
        session = result.sessions[0]
        per_candidate = SessionRolloutEvaluator(
            gateway, root / "prompts" / "eval", temperature=0.0,
        ).instrument_count(session)
        assert per_candidate > 0
        scoring = [tick for tick in ticks if isinstance(tick, ScoringProgress)]
        assert scoring
        final = scoring[-1]
        expected = sandbox.config.rft.candidates * per_candidate
        assert final.session_index == session.session_index
        assert (final.instruments_done, final.instruments_total) == (expected, expected)
        assert (final.candidates_scored, final.candidates_total) == (
            sandbox.config.rft.candidates, sandbox.config.rft.candidates,
        )
        assert "100%" in final.render()
        assert session.rollout_selection.winner_index == 2
        assert len(sandbox.store.load_sessions(result.run_id)) == 1
        assert len(gateway.review_payloads) == 1
        assert "rollout_selection" not in json.dumps(gateway.review_payloads[0])
        stored = sandbox.store.load_run(result.run_id)
        assert stored.sessions[0].rollout_selection == session.rollout_selection
        candidates = sandbox.store.load_rollout_candidates(session.rollout_selection.batch_id)
        assert len(candidates) == 2
        assert all(c["session"]["counselor_review"] is None for c in candidates)
        assert all(c["session"]["clinical_summary"] is None for c in candidates)
        assert "离线样本 1" not in json.dumps(result.final_memory.model_dump(), ensure_ascii=False)
        html = generate_run_report(result, sandbox.run_dir / "report.html").read_text(encoding="utf-8")
        assert "胜出候选：2" in html
    finally:
        sandbox.store.close()


def test_resample_failed_frees_replaced_candidate_from_seen_set(setup):
    case, memory, plan, state, store, tmp_path = setup
    class ScoringFailFirstJudge:
        async def evaluate(self, session, case, memory_before):
            if session.session_id.endswith("-1"):
                raise RuntimeError("transient judge failure")
            session.safety_verdict = SessionSafetyVerdict(session_index=session.session_index, passed=True)
            return report_for(session, 8.0)

    runner = runner_for(setup, judge=ScoringFailFirstJudge(), min_eligible=3, resample_limit=2)
    async def generate(index, *_):
        # 第一次(idx=1)与补采(idx=4)返回完全相同对话内容，确保补采时不会被原失败候选的 seen 占位误跳过评分
        text = "完全一致的回应内容" if index in (1, 4) else f"差异回应 {index}"
        return session_for(index, plan, state, text=text)

    session, _ = asyncio.run(run(runner, setup, generate))
    sel = session.rollout_selection
    eligible = [c for c in sel.candidates if c.status in {"eligible", "selected"}]
    assert len(eligible) >= 2
    assert any(c.index == 4 and c.status in {"eligible", "selected"} for c in sel.candidates)
