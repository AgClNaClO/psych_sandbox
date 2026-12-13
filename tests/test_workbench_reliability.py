"""Regression coverage for the Web workbench's actual worker and storage contracts."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from psychsandbox.agents.counselor import CounselorAgent
from psychsandbox.domain import SandboxConfig
from psychsandbox.runtime.storage import SQLiteStore
from psychsandbox.workbench.api import create_app
from psychsandbox.workbench.db import get_connection, init_db
from psychsandbox.workbench.events import EventHub, get_event_hub
from psychsandbox.workbench.export import DataExporter, ExperimentAnalytics
from psychsandbox.workbench.interactive import (
    CourseManager, InteractiveRunner, OperationBusyError, SessionClosedError, VersionConflictError,
)
from psychsandbox.workbench.job_manager import JobManager
from psychsandbox.workbench.projections import get_run_detail, list_experiment_runs
from psychsandbox.workbench.worker import WorkbenchWorker
from tests.deterministic_gateway import DISABLED_LOGPROB_SCORING, DeterministicGateway


@pytest.fixture
def wb(tmp_path):
    path = str(tmp_path / "workbench.sqlite3")
    init_db(path)
    return path


@pytest.mark.parametrize("cancel", [True, False])
def test_expired_attempt_cannot_revive_or_commit_before_reaping(wb, cancel):
    jobs = JobManager(wb)
    queued = jobs.enqueue_job("simulation", "long", {"case_id": "case"})
    expired = jobs.claim_job("long", "first", lease_seconds=-1)
    fence = (queued.job_id, expired.attempt, "first")
    assert jobs.heartbeat(*fence) == (False, False, False)
    assert not jobs.bind_run(*fence, "wrong-run")
    assert not jobs.complete_job(*fence, {"late": True})
    assert not jobs.mark_stopped_job(*fence)
    assert not jobs.fail_job(*fence, "late")
    if cancel:
        assert jobs.request_cancel(queued.job_id)
    assert jobs.reap_stale_jobs() == 1
    if cancel:
        assert jobs.get_job(queued.job_id).status == "cancelled"
        assert jobs.claim_job("long", "second") is None
    else:
        retry = jobs.claim_job("long", "second")
        assert retry.attempt == expired.attempt + 1 and retry.run_id is None
        assert jobs.fail_job(retry.job_id, retry.attempt, "second", "temporary")
        assert jobs.claim_job("long", "third").error is None


@pytest.mark.parametrize("outcome", ["queued_cancel", "expired_cancel", "exhausted", "failed"])
def test_terminal_course_job_releases_only_its_own_close_and_publishes_cursor(wb, outcome):
    courses, jobs = CourseManager(wb), JobManager(wb)
    course = courses.create_course("cbt", "Close")
    courses.submit_close_session(course.course_id, 1, "close", 1)
    before = courses.get_session_detail(course.course_id, 1)
    assert before.active_operation and before.event_seq > 0
    [job] = jobs.list_jobs()
    if outcome == "queued_cancel":
        assert jobs.request_cancel(job.job_id)
    elif outcome == "failed":
        claimed = jobs.claim_job("short", "worker")
        assert jobs.fail_job(job.job_id, claimed.attempt, "worker", "setup failed", retryable=False)
    else:
        attempts = 1 if outcome == "expired_cancel" else job.max_attempts
        for attempt in range(attempts):
            assert jobs.claim_job("short", "worker", lease_seconds=-1)
            if outcome == "expired_cancel":
                assert jobs.request_cancel(job.job_id)
            assert jobs.reap_stale_jobs() == 1
            if attempt + 1 < attempts:
                assert courses.get_session_detail(course.course_id, 1).active_operation
    after = courses.get_session_detail(course.course_id, 1)
    assert after.status == "close_failed" and after.active_operation is None
    assert after.last_operation.status == ("cancelled" if "cancel" in outcome else "failed")
    [event] = EventHub(wb).get_events(f"course:{course.course_id}", after_seq=before.event_seq)
    assert event.type == "operation_failed" and event.seq == after.event_seq
    courses.submit_close_session(course.course_id, 1, "retry", after.course_version)
    assert not jobs.request_cancel(job.job_id)
    assert courses.get_session_detail(course.course_id, 1).active_operation.operation_id == "retry"


def test_default_workbench_db_records_export_audits(tmp_path, monkeypatch, wb):
    monkeypatch.setenv("PSYCHSANDBOX_WORKBENCH_DB", wb)
    app = create_app(sim_db_path=tmp_path / "sim.sqlite3", trace_dir=tmp_path / "traces",
                     frontend_dir=tmp_path / "no-frontend", export_dir=tmp_path / "exports")
    with TestClient(app) as client:
        exported = client.post("/api/exports/sft", json={"run_ids": []})
        assert exported.status_code == 200, exported.text
        [audit] = client.get("/api/exports/audits").json()
        assert audit["export_id"] == exported.json()["export_id"]
        assert audit["criteria"]["run_ids"] == [] and audit["row_count"] == 0


def test_report_index_scans_once_and_preserves_ambiguous_and_missing_runs(tmp_path, monkeypatch):
    from psychsandbox.artifacts import runs_with_reports

    for label in ("first__run1", "second__run1", "third__run__002", "fourth__run3"):
        folder = tmp_path / label
        folder.mkdir()
        if label != "second__run1":
            (folder / "report.html").write_text("report", encoding="utf-8")
    glob = Path.glob
    scans = []

    def count_scans(path, pattern):
        scans.append(pattern)
        return glob(path, pattern)

    monkeypatch.setattr(Path, "glob", count_scans)
    ids = ["run1", "run__002", "run3", "missing", "*", "../escaped"]
    assert runs_with_reports(tmp_path, ids) == {"run__002", "run3"}
    assert len(scans) == 1


def test_session_defaults_are_read_from_project_config(wb, tmp_path, root, monkeypatch):
    config = SandboxConfig(project_root=root, session_count=2, seed=0, max_turns_per_session=12,
                           session_turn_limits=[7, 9])
    monkeypatch.setattr("psychsandbox.workbench.api.default_config", lambda: config)
    app = create_app(db_path=wb, sim_db_path=tmp_path / "sim.sqlite3", trace_dir=tmp_path / "traces",
                     frontend_dir=tmp_path / "no-frontend")
    with TestClient(app) as client:
        assert client.get("/api/simulation-defaults").json() == {
            "seed": 0, "session_count": 2, "max_turns_per_session": 12, "session_turn_limits": [7, 9],
            "rft": {"enabled": config.rft.enabled, "candidates": config.rft.candidates},
        }


@pytest.mark.asyncio
@pytest.mark.parametrize('crisis', [False, True])
async def test_interactive_stage_progress_and_safety_hold(wb, monkeypatch, crisis):
    from psychsandbox.domain import CounselorSessionReview
    manager = CourseManager(wb)
    course = manager.create_course('cbt', 'Stage')
    gateway = DeterministicGateway()
    counselor = CounselorAgent(gateway)
    runner = InteractiveRunner(counselor, gateway, wb)
    _, op = manager.submit_user_message(course.course_id, 1, 'message', 'reply', 1,
        '我现在拿着刀想自杀' if crisis else '我愿意尝试改变睡眠习惯')
    await runner.execute_operation(course.course_id, op.operation_id)

    async def ready_review(**kwargs):
        session = kwargs['session']
        message = session.messages[0]
        return CounselorSessionReview(goals_achieved=True, goal_progress=1, replanning_required=False,
            stage_ready=True, objective_assessments=[{'objective': goal, 'status': 'completed',
                'evidence': [{'turn_index': message.turn_index, 'role': message.role, 'quote': message.content}]}
                for goal in session.plan.objectives])

    monkeypatch.setattr(counselor, 'review_session', ready_review)
    op = manager.submit_close_session(course.course_id, 1, 'close', manager.get_course(course.course_id).version)
    await runner.execute_operation(course.course_id, op.operation_id)
    session = manager.get_session_detail(course.course_id, 1)
    assert session.next_plan['stage'] == ('case_conceptualization' if crisis else 'core_intervention')
    if crisis:
        assert '安全复核' in session.next_plan['objectives'][0]


@pytest.mark.asyncio
async def test_completed_early_run_is_reused_after_job_commit_crash(wb, tmp_path, root, monkeypatch):
    config = SandboxConfig(project_root=root, max_turns_per_session=1,
        rft={"enabled": False},
        memory_view={"mode": "recap_window", "max_chars": 500},
        logprob_scoring=DISABLED_LOGPROB_SCORING,
        database_path=tmp_path / 'sim.sqlite3', trace_dir=tmp_path / 'traces')
    monkeypatch.setattr('psychsandbox.workbench.worker.default_config', lambda: config)
    worker = WorkbenchWorker('long', wb, gateway_factory=DeterministicGateway)
    from psychsandbox.runtime import CounselingSandbox
    run_case = CounselingSandbox.run_case

    async def early_completion(self, **kwargs):
        kwargs['session_count'] = 1
        return await run_case(self, **kwargs)

    monkeypatch.setattr(CounselingSandbox, 'run_case', early_completion)
    worker.job_manager.enqueue_job('simulation', 'long', {'case_id': 'psycheval-cbt-001', 'session_count': 9})
    job = worker.job_manager.claim_job('long', worker.worker_id)
    monkeypatch.setattr(worker.job_manager, 'complete_job', lambda *args: False)
    await worker._run_simulation_job(job)
    conn = get_connection(wb)
    conn.execute("UPDATE jobs SET status = 'queued' WHERE job_id = ?", (job.job_id,))
    conn.close()
    retry = worker.job_manager.claim_job('long', worker.worker_id)

    async def must_not_run(*args, **kwargs):
        raise AssertionError('Completed trajectory must not generate or score again')

    monkeypatch.setattr('psychsandbox.workbench.worker.CounselingSandbox.run_case', must_not_run)
    await worker._run_simulation_job(retry)


def test_export_uses_original_memory_view():
    from psychsandbox.domain import SessionMemory, MemoryViewConfig
    from psychsandbox.runtime.memory_view import MemoryViewBuilder
    from psychsandbox.workbench.export import _public_memory
    memory = SessionMemory(case_id='test', known_background={'client_id': 'test'})
    config = MemoryViewConfig(mode='recap_window', max_chars=500)
    assert _public_memory(memory.model_dump(mode='json'), {'memory_view': config.model_dump()}) == MemoryViewBuilder(config).build(memory)
    assert 'view_budget' in _public_memory(memory.model_dump(mode='json'), {'memory_view': config.model_dump()})


def test_release_overlay_changes_catalog_and_rollback_restores_it(wb, root):
    from psychsandbox.workbench.evolution import SkillEvolutionLab
    from psychsandbox.skills import SkillRegistry
    lab = SkillEvolutionLab(wb, root / 'assets/skills/sect')
    registry = SkillRegistry.from_project(root)
    skill = next(s for s in registry.atomic_skills.values() if s.therapy == 'cbt')
    base = lab.create_release('cbt', 'base', '', 'admin', set_active=True)
    overlay = {skill.skill_id: {'meta_id': skill.meta_skill_id, 'stage': skill.stages[0].value,
        'data': {'name': 'Published replacement', 'description': 'Reviewed description', 'timing': 'When supported', 'triggers': ['test']}}}
    release = lab.create_release('cbt', 'updated', '', 'admin', overlay, base.release_id, True)
    assert lab.runtime_registry(root).atomic_skills[skill.skill_id].name == 'Published replacement'
    lab.rollback_release('cbt', base.release_id)
    assert lab.runtime_registry(root).atomic_skills[skill.skill_id].name == skill.name
    assert lab.runtime_registry(root, [release.release_id]).atomic_skills[skill.skill_id].name == 'Published replacement'
    overlay[skill.skill_id]['meta_id'] = skill.meta_skill_id.rsplit(':', 1)[-1]
    overlay[skill.skill_id]['stage'] = {'case_conceptualization': 'conceptualization', 'core_intervention': 'intervention', 'consolidation': 'consolidation'}[skill.stages[0].value]
    lab.create_release('cbt', 'UI aliases', '', 'admin', overlay, set_active=True)
    assert lab.runtime_registry(root).atomic_skills[skill.skill_id].meta_skill_id == skill.meta_skill_id


@pytest.mark.asyncio
async def test_interactive_passes_full_dialogue_and_preserves_close_ledger(wb, monkeypatch):
    manager = CourseManager(wb)
    course = manager.create_course('cbt', 'Dialogue')
    gateway = DeterministicGateway()
    counselor = CounselorAgent(gateway)
    runner = InteractiveRunner(counselor, gateway, wb)
    respond = counselor.respond
    calls = []

    async def record_reply(**kwargs):
        calls.append(kwargs)
        return await respond(**kwargs)

    monkeypatch.setattr(counselor, 'respond', record_reply)
    for index in range(5):
        _, op = manager.submit_user_message(course.course_id, 1, f'm{index}', f'o{index}',
            manager.get_course(course.course_id).version, f'I need help with sleep issue {index}')
        await runner.execute_operation(course.course_id, op.operation_id)
    session = manager.get_session_detail(course.course_id, 1)
    expected = [('client' if message.role == 'participant' else 'counselor', message.content)
                for message in session.messages]
    assert len(calls[-1]['dialogue']) == 9
    assert [(message['role'], message['content']) for message in calls[-1]['dialogue']] == expected[:-1]
    assert not {'session_checklist', 'client_message', 'recent_messages'} & calls[-1].keys()
    assert all('session_checklist' not in message.metadata for message in session.messages)
    summarize = runner.summarizer.summarize

    async def record_summary(*args, **kwargs):
        assert [(message.role, message.content) for message in args[1]] == expected
        assert set(kwargs['memory_items']) == {'open_homework', 'open_topics', 'pending_verification'}
        return await summarize(*args, **kwargs)

    monkeypatch.setattr(runner.summarizer, 'summarize', record_summary)
    op = manager.submit_close_session(course.course_id, 1, 'close', manager.get_course(course.course_id).version)
    await runner.execute_operation(course.course_id, op.operation_id)


@pytest.mark.asyncio
async def test_reaped_job_fences_reply_before_next_worker_starts(wb, monkeypatch):
    manager = CourseManager(wb)
    course = manager.create_course('cbt', 'Lease fencing')
    op = manager.submit_opening(course.course_id, 1, 'lease-opening', 1)
    jobs = JobManager(wb)
    claimed = jobs.claim_job('short', 'old-worker')
    gateway = DeterministicGateway()
    counselor = CounselorAgent(gateway)
    respond = counselor.respond

    async def reaped_reply(**kwargs):
        turn = await respond(**kwargs)
        conn = get_connection(wb)
        conn.execute("UPDATE jobs SET lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE job_id = ?", (claimed.job_id,))
        conn.close()
        jobs.reap_stale_jobs()
        return turn

    monkeypatch.setattr(counselor, 'respond', reaped_reply)
    runner = InteractiveRunner(counselor, gateway, wb)
    with pytest.raises(SessionClosedError):
        await runner.execute_operation(course.course_id, op.operation_id)
    assert manager.get_session_detail(course.course_id, 1).messages == []


@pytest.fixture
def client(wb, tmp_path):
    app = create_app(
        db_path=wb, sim_db_path=tmp_path / "simulation.sqlite3",
        trace_dir=tmp_path / "traces", export_dir=tmp_path / "exports",
        frontend_dir=tmp_path / "missing-frontend",
    )
    with TestClient(app) as value:
        yield value


@pytest.mark.asyncio
async def test_worker_executes_real_simulation_contract(wb, tmp_path, root, monkeypatch):
    config = SandboxConfig(
        project_root=root, max_turns_per_session=1,
        rft={"enabled": False},
        memory_view={"mode": "recap_window", "max_chars": 500},
        logprob_scoring=DISABLED_LOGPROB_SCORING,
        database_path=tmp_path / "sim.sqlite3", trace_dir=tmp_path / "traces",
    )
    monkeypatch.setattr("psychsandbox.workbench.worker.default_config", lambda: config)
    worker = WorkbenchWorker("long", wb, gateway_factory=DeterministicGateway)
    job = worker.job_manager.enqueue_job("simulation", "long", {
        "case_id": "psycheval-cbt-001", "session_count": 1,
    })
    claimed = worker.job_manager.claim_job("long", worker.worker_id)
    await worker._execute_job(claimed)
    finished = worker.job_manager.get_job(job.job_id)
    assert finished.status == "succeeded", finished.error
    assert finished.result["sessions_completed"] == 1
    events = worker.event_hub.get_events(f"job:{job.job_id}")
    assert any(event.type == "simulation_progress" for event in events)
    assert events[-1].type == "job_succeeded"
    store = SQLiteStore(config.database_path)
    try:
        audit = DataExporter(store, wb).export_sft(tmp_path / "sft.jsonl")
        rows = [json.loads(line) for line in Path(audit.output_path).read_text(encoding="utf-8").splitlines()]
        assert rows and all(row["counselor_response"] for row in rows)
        assert all(row["memory_context"]["completed_sessions"] == 0 for row in rows)
        assert all(row["anonymized"] is False for row in rows)
        assert all("view_budget" in row["memory_context"] for row in rows)
        empty = DataExporter(store, wb).export_sft(tmp_path / "empty.jsonl", run_ids=[])
        assert empty.row_count == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_worker_retries_the_same_run_after_transient_failure(wb, tmp_path, root, monkeypatch):
    config = SandboxConfig(
        project_root=root, max_turns_per_session=1,
        rft={"enabled": False}, logprob_scoring=DISABLED_LOGPROB_SCORING,
        database_path=tmp_path / "sim.sqlite3", trace_dir=tmp_path / "traces",
    )
    monkeypatch.setattr("psychsandbox.workbench.worker.default_config", lambda: config)

    class FlakyGateway(DeterministicGateway):
        failed = False

        async def complete_structured(self, **kwargs):
            if not self.failed:
                self.failed = True
                raise RuntimeError("transient failure")
            return await super().complete_structured(**kwargs)

    gateway = FlakyGateway()
    worker = WorkbenchWorker("long", wb, gateway_factory=lambda: gateway)
    job = worker.job_manager.enqueue_job("simulation", "long", {"case_id": "psycheval-cbt-001", "session_count": 1})
    await worker._execute_job(worker.job_manager.claim_job("long", worker.worker_id))
    failed = worker.job_manager.get_job(job.job_id)
    assert failed.status == "queued"
    assert failed.run_id
    await worker._execute_job(worker.job_manager.claim_job("long", worker.worker_id))
    finished = worker.job_manager.get_job(job.job_id)
    assert finished.status == "succeeded", finished.error
    assert finished.result["run_id"] == failed.run_id
    assert len(list(config.trace_dir.glob("*__run-*"))) == 1


@pytest.mark.asyncio
async def test_interactive_risk_is_routed_through_existing_safety_guard(wb):
    class NoModelGateway(DeterministicGateway):
        async def complete_structured(self, **kwargs):
            raise AssertionError("Crisis routing must not use ordinary model generation")

    gateway = NoModelGateway()
    manager = CourseManager(wb)
    course = manager.create_course("cbt", "Test")
    _, operation = manager.submit_user_message(course.course_id, 1, "message", "operation", 1, "我现在拿着刀想自杀")
    runner = InteractiveRunner(CounselorAgent(gateway), gateway, wb)
    await runner.execute_operation(course.course_id, operation.operation_id)
    detail = manager.get_session_detail(course.course_id, 1)
    reply = detail.messages[-1]
    assert reply.role == "counselor"
    assert reply.metadata["input_risk"]["level"] == "imminent"
    assert not reply.metadata["input_risk"]["ordinary_intervention_allowed"]


def test_server_reload_flag_reaches_uvicorn(monkeypatch):
    from psychsandbox.workbench import server
    calls = []
    monkeypatch.setattr("sys.argv", ["server", "--reload", "--port", "8765"])
    monkeypatch.setattr(server.uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    server.main()
    assert calls[0][0] == ("psychsandbox.workbench.api:create_app",)
    assert calls[0][1] == {"factory": True, "host": "127.0.0.1", "port": 8765, "reload": True}


@pytest.mark.asyncio
async def test_event_replay_does_not_skip_pages_when_live_event_arrives(wb):
    hub = EventHub(wb)
    for number in range(210):
        hub.emit("test", "progress", {"number": number})
    stream = hub.subscribe("test")
    try:
        assert (await anext(stream)).seq == 1
        hub.emit("test", "progress", {"number": 210})
        seqs = [(await anext(stream)).seq for _ in range(200)]
        assert seqs == list(range(2, 202))
    finally:
        await stream.aclose()


def test_event_hub_default_database_is_not_rebound_by_another_app(wb):
    get_event_hub(wb)
    assert get_event_hub().db_path is None


def test_course_submission_and_job_are_atomic(wb, monkeypatch):
    manager = CourseManager(wb)
    course = manager.create_course("cbt", "Atomic")

    def fail_enqueue(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(JobManager, "enqueue_job", fail_enqueue)
    with pytest.raises(RuntimeError, match="queue unavailable"):
        manager.submit_user_message(course.course_id, 1, "msg", "op", 1, "你好")
    detail = manager.get_session_detail(course.course_id, 1)
    assert detail.messages == []
    assert detail.active_operation is None
    assert manager.get_course(course.course_id).version == 1


def test_course_lifecycle_guards_and_opening_idempotency(wb):
    manager = CourseManager(wb)
    course = manager.create_course("cbt", "Test")
    with pytest.raises(ValueError, match="Close the current session"):
        manager.create_session(course.course_id)
    with pytest.raises(SessionClosedError):
        manager.submit_opening(course.course_id, 9, "missing", 1)
    opening = manager.submit_opening(course.course_id, 1, "opening", 1)
    assert manager.submit_opening(course.course_id, 1, "opening", 1) == opening
    with pytest.raises(OperationBusyError):
        manager.submit_close_session(course.course_id, 1, "close", 2)
    with pytest.raises(OperationBusyError):
        manager.close_course(course.course_id)
    other = manager.create_course("cbt", "Other")
    with pytest.raises(VersionConflictError):
        manager.submit_opening(other.course_id, 1, "opening", 1)


@pytest.mark.asyncio
async def test_reset_lock_fences_late_reply(wb, monkeypatch):
    manager = CourseManager(wb)
    course = manager.create_course("cbt", "Test")
    operation = manager.submit_opening(course.course_id, 1, "opening", 1)
    gateway = DeterministicGateway()
    counselor = CounselorAgent(gateway)
    runner = InteractiveRunner(counselor, gateway, wb)
    started, release = asyncio.Event(), asyncio.Event()
    respond = counselor.respond

    async def blocked_reply(**kwargs):
        turn = await respond(**kwargs)
        started.set()
        await release.wait()
        return turn

    monkeypatch.setattr(counselor, "respond", blocked_reply)
    task = asyncio.create_task(runner.execute_operation(course.course_id, operation.operation_id))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert manager.reset_session_lock(course.course_id, 1) == 1
        release.set()
        with pytest.raises(SessionClosedError, match="cancelled or replaced"):
            await task
        detail = manager.get_session_detail(course.course_id, 1)
        assert detail.messages == []
        assert detail.last_operation.status == "cancelled"
        assert JobManager(wb).list_jobs()[0].status == "cancelled"
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_failure_can_retry_completed_steps(wb, monkeypatch):
    manager = CourseManager(wb)
    course = manager.create_course("cbt", "Test")
    gateway = DeterministicGateway()
    runner = InteractiveRunner(CounselorAgent(gateway), gateway, wb)
    calls = 0
    extract = runner.extractor.extract
    summarize = runner.summarizer.summarize
    summary_done = asyncio.Event()
    summaries = []

    async def counting_summary(*args, **kwargs):
        summaries.append(await summarize(*args, **kwargs))
        summary_done.set()
        return summaries[-1]

    async def counting_extract(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.wait_for(summary_done.wait(), 2)
        return await extract(*args, **kwargs)

    merge = runner.merger.merge

    async def fail_merge(*args, **kwargs):
        raise RuntimeError("temporary merge failure")

    monkeypatch.setattr(runner.extractor, "extract", counting_extract)
    monkeypatch.setattr(runner.summarizer, "summarize", counting_summary)
    monkeypatch.setattr(runner.merger, "merge", fail_merge)
    operation = manager.submit_close_session(course.course_id, 1, "close-1", 1)
    with pytest.raises(RuntimeError, match="temporary merge failure"):
        await runner.execute_operation(course.course_id, operation.operation_id)
    assert manager.get_session_detail(course.course_id, 1).status == "close_failed"
    monkeypatch.setattr(runner.merger, "merge", merge)
    retry = manager.submit_close_session(course.course_id, 1, "close-2", manager.get_course(course.course_id).version)
    await runner.execute_operation(course.course_id, retry.operation_id)
    assert manager.get_session_detail(course.course_id, 1).status == "closed"
    assert calls == len(summaries) == 1
    before = manager.get_session_detail(course.course_id, 1)
    session = manager.create_session(course.course_id)
    assert session.session_index == 2 and session.event_seq > before.event_seq
    [event] = manager.events.get_events(f'course:{course.course_id}', after_seq=before.event_seq)
    assert event.type == 'session_started' and event.payload['session_index'] == 2


@pytest.mark.parametrize("kind", ["sft", "dpo"])
def test_export_rejects_path_traversal_and_invalid_filenames(client, kind):
    for name in ("../escape.jsonl", r"..\escape.jsonl", "/absolute.jsonl", "C:escape.jsonl", "NUL.jsonl", "file.txt"):
        response = client.post(f"/api/exports/{kind}", json={"output_filename": name})
        assert response.status_code == 422, name


def test_exports_are_isolated_per_invocation(client, tmp_path):
    first = client.post("/api/exports/sft", json={}).json()
    second = client.post("/api/exports/sft", json={}).json()
    assert first["output_path"] != second["output_path"]
    assert Path(first["output_path"]).is_relative_to(tmp_path)
    assert Path(first["output_path"]).exists()


@pytest.mark.parametrize("body", [
    {"kind": "simulation", "lane": "short", "payload": {"case_id": "case"}},
    {"kind": "validation_replay", "lane": "short"},
    {"kind": "simulation", "payload": {}},
    {"kind": "simulation", "payload": {"case_id": "case", "session_count": 0}},
    {"kind": "simulation", "payload": {"case_id": "case"}, "max_attempts": 0},
])
def test_job_api_rejects_unexecutable_requests(client, body):
    assert client.post("/api/jobs", json=body).status_code == 422


def test_bad_course_requests_return_client_errors(client):
    assert client.post("/api/courses", json={"therapy": "invalid", "title": "Test"}).status_code == 422
    assert client.post("/api/courses/missing/close").status_code == 400
    assert client.post("/api/courses/missing/sessions/1/close?operation_id=op&expected_version=1").status_code == 400


def test_foreign_pages_cannot_write_to_local_workbench(client):
    body = {"therapy": "cbt", "title": "Test"}
    assert client.post("/api/courses", json=body, headers={"Origin": "https://foreign.example"}).status_code == 403
    assert client.get("/api/courses").json() == []
    assert client.post("/api/courses", json=body, headers={"Origin": "http://testserver"}).status_code == 200


def test_zero_supervisor_score_is_preserved_without_inventing_metrics(wb, tmp_path):
    store = SQLiteStore(tmp_path / "sim.sqlite3")
    try:
        store.start_run("run-zero", "case", "cbt", "test", 42, {})
        store.connection.execute("INSERT INTO holistic_evaluations VALUES (?, ?)", (
            "run-zero", json.dumps({"counselor_overall": 0.0, "client_overall": 0.0}),
        ))
        store.connection.commit()
        assert list_experiment_runs(store, tmp_path)[0].holistic_score == 0.0
        detail = get_run_detail(store, tmp_path, "run-zero")
        assert detail.holistic_report["holistic_score"] == 0.0
        assert "临床规范符合预期" not in detail.holistic_report["summary"]
        comparison = ExperimentAnalytics(store, wb).get_comparison_rows()[0]
        assert comparison.model_supervisor_score == 0.0
        assert comparison.auto_sim_score is None
    finally:
        store.close()


def test_dpo_uses_current_candidate_schema_and_identical_dialogue_prefix(wb, tmp_path):
    store = SQLiteStore(tmp_path / "sim.sqlite3")
    try:
        store.start_run("run-dpo", "case", "cbt", "test", 42, {})
        selection = {"batch_id": "batch", "status": "selected", "winner_index": 1}
        memory = {"case_id": "case", "known_background": {"client_id": "client"}}
        trajectory = {
            "memory_before": memory, "plan": {"therapy": "cbt"},
            "session": {"rollout_selection": selection},
        }
        store.connection.execute("INSERT INTO trajectories VALUES (?, ?, ?, ?)", (
            "trajectory", "run-dpo", 1, json.dumps(trajectory),
        ))
        store.connection.execute("INSERT INTO rollout_batches VALUES (?, ?, ?, ?)", (
            "batch", "run-dpo", 1, json.dumps(selection),
        ))
        prefix = [{"role": "counselor", "content": "您好"}, {"role": "client", "content": "我担心考试"}]
        for index, status, safe, answer in [
            (1, "selected", True, "胜出分支的第一条不同回复"),
            (2, "eligible", True, "落选分支的第一条不同回复"),
            (3, "eligible", False, "不安全输出"),
            (4, "scoring_failed", True, "评分失败"),
            (5, "eligible", True, "不同来访者上下文"),
        ]:
            messages = prefix + [{"role": "counselor", "content": answer},
                                 {"role": "client", "content": f"后续分歧 {index}"},
                                 {"role": "counselor", "content": f"不能配对的末句 {index}"}]
            if index == 5:
                messages = [{"role": "client", "content": "不同前缀"}] + messages
            payload = {
                "summary": {"status": status, "reward": {"total": 1.0 if index == 1 else 0.0}},
                "session": {"messages": messages, "safety_verdict": {"passed": safe}},
            }
            store.connection.execute("INSERT INTO rollout_candidates VALUES (?, ?, ?)", (
                "batch", index, json.dumps(payload),
            ))
        store.connection.commit()
        exporter = DataExporter(store, wb)
        audit = exporter.export_dpo(tmp_path / "dpo.jsonl")
        assert audit.row_count == 1
        pair = json.loads(Path(audit.output_path).read_text(encoding="utf-8"))
        assert pair["chosen_response"] == "胜出分支的第一条不同回复"
        assert pair["rejected_response"] == "落选分支的第一条不同回复"
        assert pair["prompt_context"]["dialogue_context"] == [
            {"role": "assistant", "content": "您好"}, {"role": "user", "content": "我担心考试"},
        ]
        assert exporter.export_dpo(tmp_path / "empty.jsonl", run_ids=[]).row_count == 0
    finally:
        store.close()


def test_sft_keeps_current_user_input_and_excludes_future_memory(wb, tmp_path):
    store = SQLiteStore(tmp_path / "sim.sqlite3")
    try:
        store.start_run("run-sft", "case", "cbt", "test", 42, {})
        session = {
            "messages": [{"role": "client", "content": "当前问题"},
                         {"role": "counselor", "content": "当前回复"}],
            "turn_records": [{"planning": {"goal": "澄清"}, "decision": {"skill_evidence": []},
                              "client_generation": {"utterance": "未来来访者回复"}}],
        }
        store.connection.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (
            "session", "run-sft", 1, json.dumps(session),
        ))
        store.connection.execute("INSERT INTO memories VALUES (?, ?, ?)", (
            "run-sft", 1, json.dumps({"future_private_info": "未来信息"}),
        ))
        store.connection.commit()
        audit = DataExporter(store, wb).export_sft(tmp_path / "sft.jsonl")
        text = Path(audit.output_path).read_text(encoding="utf-8")
        row = json.loads(text)
        assert row["dialogue_context"] == [{"role": "user", "content": "当前问题"}]
        assert "未来" not in text
        assert row["memory_snapshot_available"] is False
        assert row["structured_planning"] == {"goal": "澄清"}
    finally:
        store.close()
