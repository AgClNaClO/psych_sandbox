"""科研 Web 工作台人工多会谈状态与会话管理 (CourseManager)。"""
from __future__ import annotations

import json
import uuid
from contextlib import closing
from typing import Any, Literal

from .db import db_transaction, get_connection
from .events import append_event, get_event_hub
from .job_manager import JobManager
from .models import (
    CloseStepRecord,
    CourseMessageResponse,
    CourseResponse,
    CourseSessionDetailResponse,
    OperationResponse,
)
from ..domain import (
    ClinicalSummary,
    Message,
    SessionMemory,
    SessionPlan,
    SessionStage,
    UnlockedClientInfo,
    utc_now,
)
from ..therapies import get_therapy_profile, normalize_therapy_id


class VersionConflictError(Exception):
    """乐观锁版本冲突"""
    pass


class OperationBusyError(Exception):
    """当前会谈已有正在执行的操作"""
    pass


class SessionClosedError(Exception):
    """会谈已关闭，无法继续发送"""
    pass


class InteractiveSessionView:
    """供会后整理 (Consolidator 与 review_session) 使用的受控鸭子类型视图，避免伪造 ClientState"""
    def __init__(
        self,
        session_index: int,
        plan: SessionPlan,
        summary: str,
        clinical_summary: ClinicalSummary,
        messages: list[Message],
        end_reason: str = "participant_ended",
    ):
        self.session_index = session_index
        self.plan = plan
        self.summary = summary
        self.clinical_summary = clinical_summary
        self.messages = messages
        self.end_reason = end_reason
        self.interventions_used: list[str] = []
        self.risk_events: list[Any] = []
        self.safety_verdict = None
        self.turn_records: list[dict[str, Any]] = []
        self.decisions: list[Any] = []
        self.counselor_review = None


_COURSE_QUERY = """
SELECT c.*,
       (SELECT COUNT(*) FROM course_sessions s
        WHERE s.course_id=c.course_id AND s.status='closed') AS completed_sessions,
       COALESCE((SELECT MAX(s.session_index) FROM course_sessions s
                 WHERE s.course_id=c.course_id), 1) AS current_session
FROM courses c"""


def _operation_response(row) -> OperationResponse:
    return OperationResponse(
        **{key: row[key] for key in (
            "operation_id", "course_id", "session_index", "kind", "status",
            "expected_version", "error", "created_at", "updated_at",
        )},
        payload=json.loads(row["payload_json"] or "{}"),
        result=json.loads(row["result_json"]) if row["result_json"] else None,
    )


class CourseManager:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path
        self.events = get_event_hub(db_path)

    def _enqueue_operation(self, conn, course_id: str, operation_id: str, kind: str) -> None:
        JobManager(self.db_path).enqueue_job(
            kind=kind, lane="short", course_id=course_id,
            payload={"course_id": course_id, "operation_id": operation_id},
            connection=conn,
        )

    @staticmethod
    def _existing_operation(cur, course_id: str, session_index: int, operation_id: str, kind: str):
        cur.execute("SELECT * FROM course_operations WHERE operation_id = ?", (operation_id,))
        row = cur.fetchone()
        if row is None:
            return None
        if (row["course_id"], row["session_index"], row["kind"]) != (course_id, session_index, kind):
            raise VersionConflictError("Operation id is already bound to another request")
        return _operation_response(row)

    @staticmethod
    def _check_session(cur, course_id: str, session_index: int, *, closing: bool = False) -> None:
        cur.execute(
            "SELECT status FROM course_sessions WHERE course_id = ? AND session_index = ?",
            (course_id, session_index),
        )
        row = cur.fetchone()
        allowed = ("open", "close_failed") if closing else ("open",)
        if row is None or row["status"] not in allowed:
            raise SessionClosedError(f"Session {session_index} is not open")
        cur.execute(
            """SELECT 1 FROM course_operations WHERE course_id = ?
            AND session_index = ? AND status IN ('pending', 'running')""",
            (course_id, session_index),
        )
        if cur.fetchone():
            raise OperationBusyError("Another operation is currently active in this session")

    def create_course(
        self,
        therapy: str,
        title: str,
        input_mode: Literal["natural", "roleplay"] = "natural",
        roleplay_card: str | None = None,
        skill_release_id: str | None = None,
    ) -> CourseResponse:
        norm_therapy = normalize_therapy_id(therapy)
        course_id = f"course-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute(
                    """INSERT INTO courses
                    (course_id, therapy, title, input_mode, roleplay_card, status,
                     skill_release_id, version, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'active', ?, 1, ?, ?)""",
                    (course_id, norm_therapy, title, input_mode, roleplay_card, skill_release_id, now, now),
                )
            # 自动初始化第 1 次会谈
            self.create_session(course_id, session_index=1)
            return self.get_course(course_id)
        finally:
            conn.close()

    def get_course(self, course_id: str) -> CourseResponse | None:
        with closing(get_connection(self.db_path)) as conn:
            row = conn.execute(_COURSE_QUERY + " WHERE c.course_id=?", (course_id,)).fetchone()
            return CourseResponse.model_validate(dict(row)) if row else None

    def list_courses(self) -> list[CourseResponse]:
        with closing(get_connection(self.db_path)) as conn:
            rows = conn.execute(_COURSE_QUERY + " ORDER BY c.created_at DESC, c.rowid DESC")
            return [CourseResponse.model_validate(dict(row)) for row in rows]

    def create_session(self, course_id: str, session_index: int | None = None) -> CourseSessionDetailResponse:
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute("SELECT * FROM courses WHERE course_id = ?", (course_id,))
                c_row = cur.fetchone()
                if not c_row:
                    raise ValueError(f"Course {course_id} not found")
                if c_row["status"] != "active":
                    raise ValueError("Cannot create session in a closed course")

                cur.execute(
                    """SELECT session_index, status FROM course_sessions WHERE course_id = ?
                    ORDER BY session_index DESC LIMIT 1""", (course_id,),
                )
                last = cur.fetchone()
                if session_index is None:
                    session_index = last["session_index"] + 1 if last else 1

                cur.execute(
                    "SELECT 1 FROM course_sessions WHERE course_id = ? AND session_index = ?",
                    (course_id, session_index),
                )
                if cur.fetchone():
                    existing = True
                else:
                    existing = False
                    if last and last["status"] != "closed":
                        raise ValueError("Close the current session before starting the next one")
                    if session_index != (last["session_index"] + 1 if last else 1):
                        raise ValueError("Sessions must advance exactly one boundary")

                    therapy = c_row["therapy"]
                    profile = get_therapy_profile(therapy)
                    stages = list(profile.stage_goals.keys())
                    first_stage = stages[0] if stages else SessionStage.INITIAL

                    plan: SessionPlan
                    memory: SessionMemory
                    if session_index > 1:
                        cur.execute(
                            "SELECT next_plan_json, memory_after_json FROM course_sessions WHERE course_id = ? AND session_index = ?",
                            (course_id, session_index - 1),
                        )
                        prev = cur.fetchone()
                        if prev and prev["next_plan_json"] and prev["memory_after_json"]:
                            plan = SessionPlan.model_validate_json(prev["next_plan_json"])
                            memory = SessionMemory.model_validate_json(prev["memory_after_json"])
                        else:
                            plan = SessionPlan(
                                therapy=therapy,
                                stage=first_stage,
                                session_index=session_index,
                                objectives=list(profile.stage_goals.get(first_stage, []))[:2],
                            )
                            memory = SessionMemory(case_id=course_id, known_background=UnlockedClientInfo(client_id=course_id))
                    else:
                        plan = SessionPlan(
                            therapy=therapy,
                            stage=first_stage,
                            session_index=1,
                            objectives=list(profile.stage_goals.get(first_stage, []))[:2],
                        )
                        memory = SessionMemory(case_id=course_id, known_background=UnlockedClientInfo(client_id=course_id))

                    now = utc_now()
                    cur.execute(
                        """INSERT INTO course_sessions
                        (course_id, session_index, status, plan_json, memory_before_json, created_at)
                        VALUES (?, ?, 'open', ?, ?, ?)""",
                        (course_id, session_index, plan.model_dump_json(), memory.model_dump_json(), now),
                    )
                    if session_index > 1:
                        cur.execute(
                            "UPDATE courses SET version = version + 1, updated_at = ? WHERE course_id = ?",
                            (now, course_id),
                        )
                        append_event(cur, f"course:{course_id}", "session_started", {"session_index": session_index})
            return self.get_session_detail(course_id, session_index)
        finally:
            conn.close()

    def get_session_detail(self, course_id: str, session_index: int) -> CourseSessionDetailResponse | None:
        conn = get_connection(self.db_path)
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")
            event_seq = cur.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM events WHERE stream=?", (f"course:{course_id}",),
            ).fetchone()[0]
            cur.execute(
                "SELECT * FROM course_sessions WHERE course_id = ? AND session_index = ?",
                (course_id, session_index),
            )
            s_row = cur.fetchone()
            if not s_row:
                return None

            cur.execute("SELECT version FROM courses WHERE course_id = ?", (course_id,))
            c_row = cur.fetchone()
            course_version = c_row["version"] if c_row else 1

            # 消息
            cur.execute(
                "SELECT * FROM course_messages WHERE course_id = ? AND session_index = ? ORDER BY created_at ASC, rowid ASC",
                (course_id, session_index),
            )
            msgs = [
                CourseMessageResponse(
                    message_id=r["message_id"],
                    course_id=r["course_id"],
                    session_index=r["session_index"],
                    role=r["role"],
                    source=r["source"],
                    content=r["content"],
                    metadata=json.loads(r["metadata_json"]) if r["metadata_json"] else {},
                    created_at=r["created_at"],
                )
                for r in cur.fetchall()
            ]

            # 整理步骤
            cur.execute(
                "SELECT * FROM course_close_steps WHERE course_id = ? AND session_index = ? ORDER BY created_at ASC",
                (course_id, session_index),
            )
            steps = [
                CloseStepRecord(
                    step_name=r["step_name"],
                    status=r["status"],
                    input_summary=json.loads(r["input_summary_json"]),
                    output=json.loads(r["output_json"]) if r["output_json"] else None,
                    error=r["error"],
                    created_at=r["created_at"],
                )
                for r in cur.fetchall()
            ]

            # Avoid loading an entire session's historical operation payloads on every poll.
            query = "SELECT * FROM course_operations WHERE course_id=? AND session_index=? "
            order = " ORDER BY created_at DESC, rowid DESC LIMIT 1"
            keys = (course_id, session_index)
            last = cur.execute(query + order, keys).fetchone()
            active = cur.execute(query + "AND status IN ('pending','running')" + order, keys).fetchone()

            return CourseSessionDetailResponse(
                event_seq=event_seq,
                course_id=s_row["course_id"],
                course_version=course_version,
                session_index=s_row["session_index"],
                status=s_row["status"],
                plan=json.loads(s_row["plan_json"]),
                memory_before=json.loads(s_row["memory_before_json"]),
                memory_after=json.loads(s_row["memory_after_json"]) if s_row["memory_after_json"] else None,
                next_plan=json.loads(s_row["next_plan_json"]) if s_row["next_plan_json"] else None,
                review=json.loads(s_row["review_json"]) if s_row["review_json"] else None,
                close_reason=s_row["close_reason"],
                created_at=s_row["created_at"],
                closed_at=s_row["closed_at"],
                messages=msgs,
                close_steps=steps,
                active_operation=_operation_response(active) if active else None,
                last_operation=_operation_response(last) if last else None,
            )
        finally:
            conn.close()

    def reset_session_lock(self, course_id: str, session_index: int) -> int:
        """重置会话中卡死或残留的 pending/running 操作，恢复会话可交互状态"""
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute(
                    """UPDATE course_operations
                    SET status = 'cancelled', error = 'User reset operation lock', updated_at = ?
                    WHERE course_id = ? AND session_index = ? AND status IN ('pending', 'running')""",
                    (utc_now(), course_id, session_index),
                )
                affected = cur.rowcount
                cur.execute(
                    """UPDATE course_sessions SET status = 'close_failed'
                    WHERE course_id = ? AND session_index = ? AND status = 'closing'""",
                    (course_id, session_index),
                )
                cur.execute(
                    """UPDATE jobs SET cancel_requested = 1,
                    status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END,
                    updated_at = ? WHERE course_id = ? AND status IN ('queued', 'running')
                    AND json_extract(payload_json, '$.operation_id') IN (
                        SELECT operation_id FROM course_operations WHERE course_id = ?
                        AND session_index = ? AND status = 'cancelled')""",
                    (utc_now(), course_id, course_id, session_index),
                )
                if affected:
                    now = utc_now()
                    cur.execute(
                        "UPDATE courses SET version = version + 1, updated_at = ? WHERE course_id = ?",
                        (now, course_id),
                    )
                    append_event(
                        cur,
                        f"course:{course_id}",
                        "operation_failed",
                        {"course_id": course_id, "error": "操作锁已由用户手动重置解除"},
                    )
            return affected
        finally:
            conn.close()

    def submit_user_message(
        self,
        course_id: str,
        session_index: int,
        message_id: str,
        operation_id: str,
        expected_version: int,
        content: str,
        source: Literal["participant_natural", "participant_roleplay"] = "participant_natural",
    ) -> tuple[CourseMessageResponse, OperationResponse]:
        """幂等保存用户消息与待处理回复操作"""
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                # 优先检查幂等性
                cur.execute("SELECT * FROM course_messages WHERE message_id = ?", (message_id,))
                existing_msg = cur.fetchone()
                cur.execute("SELECT * FROM course_operations WHERE operation_id = ?", (operation_id,))
                existing_op = cur.fetchone()
                if existing_msg or existing_op:
                    if not (
                        existing_msg and existing_op
                        and (existing_msg["course_id"], existing_msg["session_index"], existing_msg["content"], existing_msg["source"])
                        == (course_id, session_index, content, source)
                        and (existing_op["course_id"], existing_op["session_index"], existing_op["kind"])
                        == (course_id, session_index, "message")
                        and json.loads(existing_op["payload_json"]).get("user_message_id") == message_id
                    ):
                        raise VersionConflictError("Message or operation id is already bound to another request")
                if existing_msg and existing_op:
                    return (
                        CourseMessageResponse(
                            message_id=existing_msg["message_id"],
                            course_id=existing_msg["course_id"],
                            session_index=existing_msg["session_index"],
                            role=existing_msg["role"],
                            source=existing_msg["source"],
                            content=existing_msg["content"],
                            metadata=json.loads(existing_msg["metadata_json"]),
                            created_at=existing_msg["created_at"],
                        ),
                        _operation_response(existing_op),
                    )

                # 检查会谈与版本
                cur.execute("SELECT version, status FROM courses WHERE course_id = ?", (course_id,))
                c_row = cur.fetchone()
                if not c_row:
                    raise SessionClosedError(f"Course {course_id} not found")
                if c_row["status"] == "closed":
                    raise SessionClosedError("Course is closed")
                if c_row["version"] != expected_version:
                    raise VersionConflictError(
                        f"Course version mismatch: current {c_row['version']} != expected {expected_version}"
                    )

                self._check_session(cur, course_id, session_index)
                now = utc_now()
                # 写入消息
                cur.execute(
                    """INSERT INTO course_messages
                    (message_id, course_id, session_index, role, source, content, metadata_json, created_at)
                    VALUES (?, ?, ?, 'participant', ?, ?, '{}', ?)""",
                    (message_id, course_id, session_index, source, content, now),
                )

                # 写入待处理操作
                op_payload = {"user_message_id": message_id}
                cur.execute(
                    """INSERT INTO course_operations
                    (operation_id, course_id, session_index, kind, status, expected_version, payload_json, created_at, updated_at)
                    VALUES (?, ?, ?, 'message', 'pending', ?, ?, ?, ?)""",
                    (operation_id, course_id, session_index, expected_version, json.dumps(op_payload), now, now),
                )

                # 递增 course version
                cur.execute(
                    "UPDATE courses SET version = version + 1, updated_at = ? WHERE course_id = ?",
                    (now, course_id),
                )
                self._enqueue_operation(conn, course_id, operation_id, "course_reply")

                msg_res = CourseMessageResponse(
                    message_id=message_id,
                    course_id=course_id,
                    session_index=session_index,
                    role="participant",
                    source=source,
                    content=content,
                    metadata={},
                    created_at=now,
                )
                op_res = OperationResponse(
                    operation_id=operation_id,
                    course_id=course_id,
                    session_index=session_index,
                    kind="message",
                    status="pending",
                    expected_version=expected_version,
                    payload=op_payload,
                    created_at=now,
                    updated_at=now,
                )
                append_event(
                    cur,
                    f"course:{course_id}",
                    "message_submitted",
                    {"message": msg_res.model_dump(), "operation_id": operation_id},
                )

            return msg_res, op_res
        finally:
            conn.close()

    def submit_opening(
        self,
        course_id: str,
        session_index: int,
        operation_id: str,
        expected_version: int,
    ) -> OperationResponse:
        """提交开场请求操作"""
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                existing = self._existing_operation(cur, course_id, session_index, operation_id, "opening")
                if existing:
                    return existing
                cur.execute("SELECT version, status FROM courses WHERE course_id = ?", (course_id,))
                c_row = cur.fetchone()
                if not c_row or c_row["status"] == "closed":
                    raise SessionClosedError("Course is closed")
                if c_row["version"] != expected_version:
                    raise VersionConflictError("Course version conflict")

                self._check_session(cur, course_id, session_index)
                cur.execute(
                    "SELECT 1 FROM course_messages WHERE course_id = ? AND session_index = ? LIMIT 1",
                    (course_id, session_index),
                )
                if cur.fetchone():
                    raise SessionClosedError("Opening is only allowed before the first message")

                now = utc_now()
                cur.execute(
                    """INSERT INTO course_operations
                    (operation_id, course_id, session_index, kind, status, expected_version, payload_json, created_at, updated_at)
                    VALUES (?, ?, ?, 'opening', 'pending', ?, '{}', ?, ?)""",
                    (operation_id, course_id, session_index, expected_version, now, now),
                )
                cur.execute(
                    "UPDATE courses SET version = version + 1, updated_at = ? WHERE course_id = ?",
                    (now, course_id),
                )
                self._enqueue_operation(conn, course_id, operation_id, "course_reply")

                op_res = OperationResponse(
                    operation_id=operation_id,
                    course_id=course_id,
                    session_index=session_index,
                    kind="opening",
                    status="pending",
                    expected_version=expected_version,
                    payload={},
                    created_at=now,
                    updated_at=now,
                )
                append_event(
                    cur,
                    f"course:{course_id}",
                    "opening_requested",
                    {"operation_id": operation_id, "session_index": session_index},
                )
            return op_res
        finally:
            conn.close()

    def submit_close_session(
        self,
        course_id: str,
        session_index: int,
        operation_id: str,
        expected_version: int,
    ) -> OperationResponse:
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                existing = self._existing_operation(cur, course_id, session_index, operation_id, "close_session")
                if existing:
                    return existing
                cur.execute("SELECT version, status FROM courses WHERE course_id = ?", (course_id,))
                c_row = cur.fetchone()
                if not c_row or c_row["status"] == "closed":
                    raise SessionClosedError("Course is closed")
                if c_row["version"] != expected_version:
                    raise VersionConflictError("Version conflict")
                self._check_session(cur, course_id, session_index, closing=True)

                cur.execute(
                    "UPDATE course_sessions SET status = 'closing' WHERE course_id = ? AND session_index = ?",
                    (course_id, session_index),
                )
                now = utc_now()
                cur.execute(
                    """INSERT INTO course_operations
                    (operation_id, course_id, session_index, kind, status, expected_version, payload_json, created_at, updated_at)
                    VALUES (?, ?, ?, 'close_session', 'pending', ?, '{}', ?, ?)""",
                    (operation_id, course_id, session_index, expected_version, now, now),
                )
                cur.execute(
                    "UPDATE courses SET version = version + 1, updated_at = ? WHERE course_id = ?",
                    (now, course_id),
                )
                self._enqueue_operation(conn, course_id, operation_id, "course_close")

                op_res = OperationResponse(
                    operation_id=operation_id,
                    course_id=course_id,
                    session_index=session_index,
                    kind="close_session",
                    status="pending",
                    expected_version=expected_version,
                    payload={},
                    created_at=now,
                    updated_at=now,
                )
                append_event(
                    cur,
                    f"course:{course_id}",
                    "close_requested",
                    {"operation_id": operation_id, "session_index": session_index},
                )
            return op_res
        finally:
            conn.close()

    def close_course(self, course_id: str, reason: str = "participant_closed_course") -> CourseResponse:
        now = utc_now()
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute("SELECT status FROM courses WHERE course_id = ?", (course_id,))
                row = cur.fetchone()
                if row is None:
                    raise SessionClosedError("Course not found")
                if row["status"] == "closed":
                    return self.get_course(course_id)
                cur.execute(
                    """SELECT 1 FROM course_operations WHERE course_id = ?
                    AND status IN ('pending', 'running') LIMIT 1""", (course_id,),
                )
                if cur.fetchone():
                    raise OperationBusyError("Wait for the active operation before closing the course")
                cur.execute(
                    """UPDATE courses
                    SET status = 'closed', close_reason = ?, version = version + 1, updated_at = ?
                    WHERE course_id = ?""",
                    (reason, now, course_id),
                )
                append_event(
                    cur,
                    f"course:{course_id}",
                    "course_closed",
                    {"course_id": course_id, "reason": reason},
                )
            return self.get_course(course_id)
        finally:
            conn.close()


