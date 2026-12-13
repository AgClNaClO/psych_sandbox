"""工作台任务管理器、SQLite 锁容错、交互引擎与技能演化状态机测试。"""

from __future__ import annotations

import json
import pytest
from pathlib import Path
from psychsandbox.workbench.db import init_db
from psychsandbox.workbench.job_manager import JobManager
from psychsandbox.workbench.events import EventHub
from psychsandbox.workbench.interactive import (
    CourseManager,
    InteractiveRunner,
    VersionConflictError,
    OperationBusyError,
)
from psychsandbox.workbench.evolution import (
    SkillEvolutionLab,
    EvolutionValidationError,
)
from psychsandbox.workbench.export import DataExporter, _stable_case_split
from psychsandbox.agents.counselor import CounselorAgent
from psychsandbox.runtime.storage import SQLiteStore
from tests.deterministic_gateway import DeterministicGateway
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from psychsandbox.workbench import db


# --- 来自 test_workbench_backend.py ---
@pytest.fixture
def wb_env(tmp_path: Path):
    db_path = tmp_path / "test_workbench.sqlite3"
    sim_db_path = tmp_path / "test_sim.sqlite3"
    trace_dir = tmp_path / "runs"
    assets_dir = tmp_path / "assets" / "skills" / "sect"
    assets_dir.mkdir(parents=True, exist_ok=True)

    # 写入假技能树
    (assets_dir / "cbt.json").write_text(json.dumps({"therapy": "cbt", "nodes": []}), encoding="utf-8")

    init_db(str(db_path))
    sim_store = SQLiteStore(sim_db_path)

    return {
        "db_path": str(db_path),
        "sim_store": sim_store,
        "sim_db_path": sim_db_path,
        "trace_dir": trace_dir,
        "assets_dir": assets_dir,
    }


# ====================================================
# 1. JobManager 测试
# ====================================================

def test_job_lifecycle_and_lane_isolation(wb_env):
    jm = JobManager(wb_env["db_path"])

    # 分别向 long 和 short lane 入队任务
    job_long = jm.enqueue_job("simulation", "long", {"case_id": "c1"}, max_attempts=2)
    job_short = jm.enqueue_job("course_reply", "short", {"course_id": "cr1"}, max_attempts=2)

    assert job_long.status == "queued"
    assert job_short.status == "queued"

    # short lane worker 只能认领 short lane
    claimed_short = jm.claim_job("short", "worker-s1", lease_seconds=10)
    assert claimed_short is not None
    assert claimed_short.job_id == job_short.job_id
    assert claimed_short.status == "running"
    assert claimed_short.attempt == 1

    # long lane 此时仍然处于 queued
    assert jm.claim_job("short", "worker-s1") is None

    # long lane worker 认领 long lane
    claimed_long = jm.claim_job("long", "worker-l1", lease_seconds=10)
    assert claimed_long is not None
    assert claimed_long.job_id == job_long.job_id

    # 完成任务
    ok = jm.complete_job(job_short.job_id, attempt=1, worker_id="worker-s1", result={"done": True})
    assert ok is True
    assert jm.get_job(job_short.job_id).status == "succeeded"


def test_job_fencing_and_stale_reap(wb_env):
    jm = JobManager(wb_env["db_path"])
    job = jm.enqueue_job("simulation", "long", {"case_id": "c1"}, max_attempts=2)

    # worker 1 认领，但租约超时
    c1 = jm.claim_job("long", "worker-1", lease_seconds=-5)
    assert c1.attempt == 1

    # 回收过期任务
    reaped = jm.reap_stale_jobs()
    assert reaped == 1
    assert jm.get_job(job.job_id).status == "queued"

    # worker 2 认领，attempt 变为 2
    c2 = jm.claim_job("long", "worker-2", lease_seconds=60)
    assert c2.attempt == 2

    # worker 1 迟到的提交必须被拒绝（栅栏生效）
    stale_ok = jm.complete_job(job.job_id, attempt=1, worker_id="worker-1", result={"fraud": True})
    assert stale_ok is False

    # worker 2 提交成功
    valid_ok = jm.complete_job(job.job_id, attempt=2, worker_id="worker-2", result={"legit": True})
    assert valid_ok is True
    assert jm.get_job(job.job_id).status == "succeeded"


def test_job_stop_and_cancel_requests(wb_env):
    jm = JobManager(wb_env["db_path"])
    jm.enqueue_job("simulation", "long", {"case_id": "c1"})
    c1 = jm.claim_job("long", "w1", lease_seconds=60)

    # 请求停止
    assert jm.request_stop(c1.job_id) is True
    job_updated = jm.get_job(c1.job_id)
    assert job_updated.stop_requested is True

    # 请求取消
    assert jm.request_cancel(c1.job_id) is True
    job_updated2 = jm.get_job(c1.job_id)
    assert job_updated2.cancel_requested is True


# ====================================================
# 2. EventHub 测试
# ====================================================

@pytest.mark.asyncio
async def test_event_hub_persistence_and_replay(wb_env):
    eh = EventHub(wb_env["db_path"])

    # 发布事件
    e1 = eh.emit("test_stream", "event_a", {"val": 1})
    e2 = eh.emit("test_stream", "event_b", {"val": 2})

    assert e1.seq == 1
    assert e2.seq == 2

    # 断线重放：从 seq=1 之后拉取
    history = eh.get_events("test_stream", after_seq=1)
    assert len(history) == 1
    assert history[0].seq == 2
    assert history[0].type == "event_b"


# ====================================================
# 3. 人工多会谈聊天与幂等测试
# ====================================================

def test_course_interactive_lifecycle_and_idempotency(wb_env):
    cm = CourseManager(wb_env["db_path"])
    course = cm.create_course(
        therapy="cbt",
        title="Test Interactive CBT Course",
        input_mode="natural",
    )
    assert course.status == "active"
    assert course.version == 1

    # 初始会话已创建
    s1 = cm.get_session_detail(course.course_id, 1)
    assert s1 is not None
    assert s1.status == "open"

    # 1. 提交消息
    msg, op = cm.submit_user_message(
        course_id=course.course_id,
        session_index=1,
        message_id="msg-001",
        operation_id="op-001",
        expected_version=1,
        content="你好，我最近总是感到焦虑。",
    )
    assert msg.content == "你好，我最近总是感到焦虑。"
    assert op.status == "pending"

    # 2. 幂等重复提交同一消息
    msg_dup, op_dup = cm.submit_user_message(
        course_id=course.course_id,
        session_index=1,
        message_id="msg-001",
        operation_id="op-001",
        expected_version=2,  # 版本已递增
        content="你好，我最近总是感到焦虑。",
    )
    assert msg_dup.message_id == msg.message_id
    assert op_dup.operation_id == op.operation_id

    # 3. 双标签版本冲突校验 (VersionConflictError)
    with pytest.raises(VersionConflictError):
        cm.submit_user_message(
            course_id=course.course_id,
            session_index=1,
            message_id="msg-002",
            operation_id="op-002",
            expected_version=1,  # 错误旧版本
            content="双标签冲突测试",
        )

    # 4. 会谈已有活跃操作时禁止并发提交 (OperationBusyError)
    with pytest.raises(OperationBusyError):
        cm.submit_user_message(
            course_id=course.course_id,
            session_index=1,
            message_id="msg-003",
            operation_id="op-003",
            expected_version=2,
            content="并发提交应被阻止",
        )


@pytest.mark.asyncio
async def test_interactive_runner_reply_and_close(wb_env):
    cm = CourseManager(wb_env["db_path"])
    course = cm.create_course(therapy="cbt", title="CBT Course")

    # 触发开场
    op_open = cm.submit_opening(course.course_id, 1, "op-open", expected_version=1)

    gw = DeterministicGateway()
    counselor = CounselorAgent(gateway=gw)
    runner = InteractiveRunner(counselor=counselor, gateway=gw, db_path=wb_env["db_path"])

    # 执行开场操作
    await runner.execute_operation(course.course_id, op_open.operation_id)

    # 检查消息已生成
    s_detail = cm.get_session_detail(course.course_id, 1)
    assert len(s_detail.messages) == 1
    assert s_detail.messages[0].role == "counselor"

    # 用户发送回复
    msg, op_msg = cm.submit_user_message(
        course_id=course.course_id,
        session_index=1,
        message_id="msg-1",
        operation_id="op-reply",
        expected_version=3,
        content="我昨晚又失眠了。",
    )
    await runner.execute_operation(course.course_id, op_msg.operation_id)

    s_detail2 = cm.get_session_detail(course.course_id, 1)
    assert len(s_detail2.messages) == 3  # 开场 + 用户 + 咨询师

    # 申请关闭会谈并执行会后整理工作流
    op_close = cm.submit_close_session(course.course_id, 1, "op-close", expected_version=5)
    await runner.execute_operation(course.course_id, op_close.operation_id)

    # 验证会谈已关闭并记录了整理步骤
    s_closed = cm.get_session_detail(course.course_id, 1)
    assert s_closed.status == "closed"
    assert s_closed.memory_after is not None
    assert len(s_closed.close_steps) == 6  # extract, merge, summary, consolidate, review, plan


# ====================================================
# 4. 技能实验室与演化闭环测试
# ====================================================

def test_skill_evolution_lifecycle_and_expert_review_gate(wb_env):
    lab = SkillEvolutionLab(wb_env["db_path"], assets_dir=wb_env["assets_dir"])

    # 1. 创建初始发布
    rel1 = lab.create_release(
        therapy="cbt",
        name="CBT Initial Release",
        description="Base release",
        created_by="system",
        set_active=True,
    )
    assert rel1.is_active is True
    assert len(rel1.tree_hash) == 64

    # 2. 提交技能修改提案
    prop = lab.submit_proposal(
        therapy="cbt",
        base_release_id=rel1.release_id,
        title="自动思维识别深化",
        target_skill_id=None,
        parent_meta_id="meta-cbt-cog",
        stage="middle",
        content={
            "name": "多重自动思维识别",
            "description": "引导来访者识别连锁自动思维",
            "timing": "在来访者表达情绪困扰且具备初步自省时",
            "triggers": ["自动思维", "想法", "反刍"],
        },
        justification="基于近期会谈中来访者常出现复合负性自动思维的现象",
        author="researcher_alice",
    )
    assert prop.status == "draft"

    def approve(checklist=None):
        return lab.submit_expert_review(prop.proposal_id, "expert_bob", "Dr. Bob", "approve",
            "Independent expert review with substantive rationale",
            checklist or {"clinical_safety": True, "evidence_grounding": True})

    with pytest.raises(EvolutionValidationError, match="replay and independent simulation"):
        approve()

    # 3. 记录固定上下文回放验证结果
    val = lab.record_replay_validation(
        proposal_id=prop.proposal_id,
        replay_type="fixed_context",
        candidate_outputs={"response": "你刚才提到的这些想法..."},
        baseline_outputs={"response": "能多说说吗？"},
        diff_summary="候选技能更具针对性",
    )
    assert val.status == "completed"

    # 4. 专家审核 - 严格回避测试（作者不能审核自己的提案）
    with pytest.raises(EvolutionValidationError, match="conflict of interest"):
        lab.submit_expert_review(
            proposal_id=prop.proposal_id,
            reviewer_id="researcher_alice",  # 同一人
            reviewer_name="researcher_alice",
            verdict="approve",
            rationale="我自己觉得很完美，通过！",
            checklist={"clinical_safety": True},
        )

    with pytest.raises(EvolutionValidationError, match="replay and independent simulation"):
        approve()
    lab.record_replay_validation(prop.proposal_id, "simulation", {"run_id": "candidate"}, {"run_id": "baseline"}, "Independent simulation comparison")
    with pytest.raises(EvolutionValidationError, match="registered"):
        approve()
    lab.register_reviewer("expert_bob", "Dr. Bob", "admin")
    with pytest.raises(EvolutionValidationError, match="checklist"):
        approve({"clinical_safety": True})
    # 5. 专家审核 - 合格的独立第三方专家审核
    review = lab.submit_expert_review(
        proposal_id=prop.proposal_id,
        reviewer_id="expert_bob",
        reviewer_name="Dr. Bob",
        verdict="approve",
        rationale="该技能符合认知行为疗法规范，且触发时机准确，准予批准。",
        checklist={"clinical_safety": True, "evidence_grounding": True},
    )
    assert review.verdict == "approve"
    assert lab.get_proposal(prop.proposal_id).status == "approved"

    # 6. 发布批准的提案
    rel2 = lab.publish_approved_proposal(
        proposal_id=prop.proposal_id,
        published_by="admin",
        release_name="CBT Release v1.1",
    )
    assert rel2.is_active is True
    assert rel2.parent_release_id == rel1.release_id

    # 7. 回滚测试
    rel_rollback = lab.rollback_release("cbt", rel1.release_id)
    assert rel_rollback.release_id == rel1.release_id
    assert lab.get_active_release("cbt").release_id == rel1.release_id


# ====================================================
# 5. 数据导出与案例防泄漏测试
# ====================================================

def test_data_export_and_stable_splits(wb_env):
    exporter = DataExporter(wb_env["sim_store"], workbench_db_path=wb_env["db_path"])

    # 稳定划分校验
    s1 = _stable_case_split("psycheval-cbt-001")
    s2 = _stable_case_split("psycheval-cbt-001")
    assert s1 == s2  # 同案例始终相同划分

    # SFT 导出（空运行数据时返回空集合与合规审计）
    out_sft = Path(wb_env["trace_dir"]) / "exports" / "test_sft.jsonl"
    audit_sft = exporter.export_sft(out_sft)
    assert audit_sft.export_type == "sft"
    assert audit_sft.row_count == 0
    assert out_sft.exists()

    # DPO 导出
    out_dpo = Path(wb_env["trace_dir"]) / "exports" / "test_dpo.jsonl"
    audit_dpo = exporter.export_dpo(out_dpo)
    assert audit_dpo.export_type == "dpo"
    assert audit_dpo.row_count == 0
    assert out_dpo.exists()


# --- 来自 test_workbench_db.py ---
def _locked_database(path, *, wal=False):
    conn = sqlite3.connect(path, isolation_level=None)
    if wal:
        conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("CREATE TABLE retained (value TEXT);")
    conn.execute("INSERT INTO retained VALUES ('existing data');")
    conn.execute("BEGIN IMMEDIATE;")
    return conn


def _track_connections(monkeypatch, *, factory=sqlite3.Connection, statements=None):
    connect = sqlite3.connect
    opened = []

    def tracked_connect(*args, **kwargs):
        conn = connect(*args, **kwargs, factory=factory)
        if statements is not None:
            conn.set_trace_callback(statements.append)
        opened.append(conn)
        return conn

    monkeypatch.setattr(db.sqlite3, "connect", tracked_connect)
    return opened


def test_connection_recovers_when_wal_promotion_lock_is_released(tmp_path, monkeypatch):
    path = tmp_path / "workbench.sqlite3"
    locker = _locked_database(path)
    monkeypatch.setattr(db, "_BUSY_TIMEOUT_MS", 1)
    delays = []

    def release_lock(delay):
        delays.append(delay)
        locker.rollback()

    monkeypatch.setattr(db.time, "sleep", release_lock)
    try:
        conn = db.get_connection(path)
        try:
            assert conn.execute("PRAGMA journal_mode;").fetchone()[0] == "wal"
            assert conn.execute("SELECT value FROM retained;").fetchone()[0] == "existing data"
            assert len(delays) == 1
        finally:
            conn.close()
    finally:
        locker.close()


def test_persistent_wal_lock_is_bounded_and_failed_connection_is_closed(tmp_path, monkeypatch):
    path = tmp_path / "workbench.sqlite3"
    locker = _locked_database(path)
    monkeypatch.setattr(db, "_BUSY_TIMEOUT_MS", 1)
    delays = []
    monkeypatch.setattr(db.time, "sleep", delays.append)
    opened = _track_connections(monkeypatch)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            db.get_connection(path)
        assert len(delays) == 2
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            opened[0].execute("SELECT 1;")
        assert locker.in_transaction
    finally:
        locker.close()


def test_existing_wal_is_not_reset_during_an_active_write(tmp_path, monkeypatch):
    path = tmp_path / "workbench.sqlite3"
    locker = _locked_database(path, wal=True)
    statements = []
    _track_connections(monkeypatch, statements=statements)
    try:
        conn = db.get_connection(path)
        try:
            assert conn.execute("SELECT value FROM retained;").fetchone()[0] == "existing data"
            assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
            assert "PRAGMA journal_mode = WAL;" not in statements
            assert statements.index("PRAGMA busy_timeout = 5000;") < statements.index("PRAGMA journal_mode;")
            assert locker.in_transaction
        finally:
            conn.close()
    finally:
        locker.close()


def test_connection_closes_and_does_not_retry_non_lock_errors(tmp_path, monkeypatch):
    class BrokenConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "PRAGMA journal_mode;":
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *args)

    delays = []
    monkeypatch.setattr(db.time, "sleep", delays.append)
    opened = _track_connections(monkeypatch, factory=BrokenConnection)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        db.get_connection(tmp_path / "workbench.sqlite3")
    assert delays == []
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1;")


def test_schema_initialization_recovers_after_a_writer_releases_its_lock(tmp_path, monkeypatch):
    path = tmp_path / "workbench.sqlite3"
    locker = _locked_database(path, wal=True)
    monkeypatch.setattr(db, "_BUSY_TIMEOUT_MS", 1)
    delays = []

    def release_lock(delay):
        delays.append(delay)
        locker.rollback()

    monkeypatch.setattr(db.time, "sleep", release_lock)
    try:
        db.init_db(path)
        conn = db.get_connection(path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table';")}
            assert {"jobs", "events", "courses"} <= tables
            assert conn.execute("SELECT value FROM retained;").fetchone()[0] == "existing data"
            assert len(delays) == 1
        finally:
            conn.close()
    finally:
        locker.close()


def test_schema_errors_are_not_retried_and_connection_is_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "SCHEMA", "CREATE TABLE broken (")
    delays = []
    monkeypatch.setattr(db.time, "sleep", delays.append)
    opened = _track_connections(monkeypatch)
    with pytest.raises(sqlite3.OperationalError, match="incomplete input"):
        db.init_db(tmp_path / "workbench.sqlite3")
    assert delays == []
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1;")


def test_api_and_both_workers_can_initialize_the_same_new_database(tmp_path):
    path = tmp_path / "workbench.sqlite3"
    start = Barrier(3)

    def initialize(_):
        start.wait(timeout=10)
        db.init_db(path)

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(initialize, range(3)))
    conn = db.get_connection(path)
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0] == "wal"
        assert conn.execute("SELECT count(*) FROM jobs;").fetchone()[0] == 0
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
    finally:
        conn.close()

def test_single_suggestion_migration_preserves_review(tmp_path):
    path = tmp_path / "workbench.sqlite3"
    legacy = db.SUGGESTION_SCHEMA.replace(
        "  suggestion_index INTEGER NOT NULL DEFAULT 1 CHECK(suggestion_index >= 1),", ""
    ).replace("PRIMARY KEY(run_id, session_index, suggestion_index)", "PRIMARY KEY(run_id, session_index)")
    with sqlite3.connect(path) as conn:
        conn.execute(legacy)
        conn.execute("INSERT INTO run_skill_suggestions VALUES ('r',1,2,'b','cbt','h','{}','accepted','rel','time')")
    db.init_db(path)
    db.init_db(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT suggestion_index, status, release_id, decided_at FROM run_skill_suggestions").fetchall() == [
            (1, "accepted", "rel", "time")
        ]


def test_db_transaction_rolls_back_on_cancelled_error(tmp_path):
    import asyncio
    from contextlib import closing
    from psychsandbox.workbench.db import db_transaction, get_connection, init_db

    db_path = str(tmp_path / "cancel.sqlite3")
    init_db(db_path)
    with closing(get_connection(db_path)) as conn:
        with pytest.raises(asyncio.CancelledError):
            with db_transaction(conn) as cur:
                cur.execute(
                    "INSERT INTO courses (course_id, therapy, title, input_mode, status, version, created_at, updated_at) "
                    "VALUES ('c-cancel', 'cbt', 't', 'natural', 'active', 1, 't0', 't0')"
                )
                raise asyncio.CancelledError()
        assert conn.execute("SELECT COUNT(*) FROM courses WHERE course_id = 'c-cancel'").fetchone()[0] == 0


def test_job_finish_enforces_cancel_requested_consistency_and_evolution_merges(tmp_path):
    from psychsandbox.workbench.db import get_connection, init_db
    from psychsandbox.workbench.evolution import EvolutionValidationError, SkillEvolutionLab
    from psychsandbox.workbench.job_manager import JobManager

    db_path = str(tmp_path / "wb_reg.sqlite3")
    init_db(db_path)
    jm = JobManager(db_path)
    job = jm.enqueue_job("simulation", "long", {"case_id": "c1"})
    claimed = jm.claim_job("long", "w1")
    # 未请求 cancel 時强制结束为 cancelled 必须失败
    assert jm._finish(job.job_id, claimed.attempt, "w1", "cancelled", {}) is False

    # 技能演化：simulated 状态不能被 fixed_context 验证回退为 replayed，且并发发布叠加前一活跃发布
    lab = SkillEvolutionLab(db_path)
    lab.register_reviewer("rev1", "专家甲", "admin")
    p1 = lab.submit_proposal("cbt", "base_tree", "技能一", None, "285", "intervention", {"name": "S1", "description": "D1", "timing": "T1", "triggers": ["x"]}, "补充干预说明一至少五字", "AuthorA")
    p2 = lab.submit_proposal("cbt", "base_tree", "技能二", None, "285", "intervention", {"name": "S2", "description": "D2", "timing": "T2", "triggers": ["y"]}, "补充干预说明二至少五字", "AuthorB")
    for p in (p1, p2):
        lab.record_replay_validation(p.proposal_id, "fixed_context", {"a": 1}, {"a": 0}, "diff")
        lab.record_replay_validation(p.proposal_id, "simulation", {"s": 1}, {"s": 0}, "diff")
        # 再次补录 fixed_context 不可将 simulated 回退为 replayed
        lab.record_replay_validation(p.proposal_id, "fixed_context", {"a": 2}, {"a": 0}, "diff2")
        assert lab.get_proposal(p.proposal_id).status == "simulated"
        lab.submit_expert_review(p.proposal_id, "rev1", "专家甲", "approve", "该技能逻辑清晰且具备实证支撑", {"clinical_safety": True, "evidence_grounding": True})
    r1 = lab.publish_approved_proposal(p1.proposal_id, "admin", "R1")
    r2 = lab.publish_approved_proposal(p2.proposal_id, "admin", "R2")
    assert len(r2.overlay_skills) == 2
    assert r2.parent_release_id == r1.release_id
