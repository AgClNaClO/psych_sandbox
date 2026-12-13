"""科研 Web 工作台人工多会谈执行引擎 (InteractiveRunner)。"""
from __future__ import annotations

import json
import uuid
from contextlib import closing
from typing import Any

from ..concurrency import run_pair
from .db import db_transaction, get_connection
from .events import append_event, get_event_hub
from .interactive_manager import InteractiveSessionView, SessionClosedError
from ..agents.counselor import CounselorAgent
from ..domain import (
    ClinicalSummary,
    CounselorSessionReview,
    CounselorTurn,
    ExtractedClientInfo,
    LongitudinalReport,
    Message,
    RiskAssessment,
    SessionMemory,
    SessionPlan,
    UnlockedClientInfo,
    utc_now,
)
from ..evaluation.longitudinal import LongitudinalEvaluator
from ..runtime.memory import MemoryConsolidator
from ..runtime.memory_pipeline import (
    ClientMergeAgent,
    DialogueSummaryAgent,
    MemoryExtractionAgent,
    memory_item_ledger,
)
from ..runtime.planning import PlanBuilder
from ..runtime.safety import SafetyStateMachine


class InteractiveRunner:
    """执行人工交互中的模型生成与会后整理任务"""

    def __init__(
        self,
        counselor: CounselorAgent,
        gateway: Any,
        db_path: str | None = None,
    ):
        self.counselor = counselor
        self.gateway = gateway
        self.db_path = db_path
        self.events = get_event_hub(db_path)
        self.safety = SafetyStateMachine()
        self.extractor = MemoryExtractionAgent(gateway, getattr(counselor, "control_temperature", 0.0))
        self.merger = ClientMergeAgent(gateway, getattr(counselor, "control_temperature", 0.0))
        self.summarizer = DialogueSummaryAgent(gateway, getattr(counselor, "control_temperature", 0.0))
        self.consolidator = MemoryConsolidator()
        self.plan_builder = PlanBuilder()
        self._job_fence = None

    async def execute_operation(self, course_id: str, operation_id: str, *, job_fence=None) -> None:
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as t_cur:
                t_cur.execute(
                    "SELECT * FROM course_operations WHERE operation_id = ? AND course_id = ?",
                    (operation_id, course_id),
                )
                op = t_cur.fetchone()
                if not op or op["status"] not in ("pending", "running"):
                    return
                session_index = op["session_index"]
                kind = op["kind"]
                t_cur.execute("SELECT job_id, attempt, lease_owner, status FROM jobs WHERE job_id = ?",
                              (f"job-operation-{operation_id}",))
                job = t_cur.fetchone()
                self._job_fence = job_fence or ((job["job_id"], job["attempt"], job["lease_owner"]) if job and job["status"] == "running" else None)
                execution_token = utc_now()
                if self._job_fence:
                    self._check_job_lease(t_cur)
                t_cur.execute(
                    "UPDATE course_operations SET status = 'running', updated_at = ? WHERE operation_id = ?",
                    (execution_token, operation_id),
                )
        finally:
            conn.close()

        try:
            if kind in ("message", "opening"):
                await self._process_reply(course_id, session_index, operation_id, execution_token)
            elif kind == "close_session":
                await self._process_close(course_id, session_index, operation_id, execution_token)
        except Exception as exc:
            # 标记 operation failed
            conn = get_connection(self.db_path)
            try:
                with db_transaction(conn) as t_cur:
                    self._check_execution(t_cur, operation_id, execution_token)
                    t_cur.execute(
                        """UPDATE course_operations
                        SET status = 'failed', error = ?, updated_at = ?
                        WHERE operation_id = ? AND status = 'running' AND updated_at = ?""",
                        (str(exc), utc_now(), operation_id, execution_token),
                    )
                    if t_cur.rowcount:
                        if kind == "close_session":
                            t_cur.execute(
                                """UPDATE course_sessions SET status = 'close_failed'
                                WHERE course_id = ? AND session_index = ? AND status = 'closing'""",
                                (course_id, session_index),
                            )
                        append_event(
                            t_cur,
                            f"course:{course_id}",
                            "operation_failed",
                            {"operation_id": operation_id, "error": str(exc)},
                        )
            finally:
                conn.close()
            raise

    async def _process_reply(
        self, course_id: str, session_index: int, operation_id: str, execution_token: str
    ) -> None:
        with closing(get_connection(self.db_path)) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT plan_json, memory_before_json FROM course_sessions WHERE course_id = ? AND session_index = ?",
                (course_id, session_index),
            )
            s_row = cur.fetchone()
            plan = SessionPlan.model_validate_json(s_row["plan_json"])
            memory = SessionMemory.model_validate_json(s_row["memory_before_json"])

            cur.execute(
                "SELECT role, content, source FROM course_messages WHERE course_id = ? AND session_index = ? ORDER BY created_at ASC, rowid ASC",
                (course_id, session_index),
            )
            dialogue = [
                {
                    "role": "client" if row["role"] == "participant" else row["role"],
                    "content": row["content"],
                    "source": row["source"],
                }
                for row in cur.fetchall()
            ]
        counselor_turns_count = sum(1 for m in dialogue if m["role"] == "counselor")
        latest_text = dialogue[-1]["content"] if dialogue and dialogue[-1]["role"] == "client" else ""
        risk = self.safety.assess_input(latest_text)
        # 调用 CounselorAgent（不占用 SQLite 连接）
        turn: CounselorTurn = await self.counselor.respond(
            memory=memory,
            plan=plan,
            dialogue=dialogue,
            risk=risk,
            counselor_turn_count=counselor_turns_count,
        )

        # 输出安全校验
        assessment = self.safety.assess_output(turn.response, risk)
        if assessment.categories:
            raise ValueError("Counselor output failed safety checks: " + ", ".join(assessment.categories))
        metadata = {
            "planning": turn.planning.model_dump(mode="json"),
            "decision": turn.decision.model_dump() if turn.decision else {},
            "input_risk": risk.model_dump(mode="json"),
            "safety_assessment": assessment.model_dump() if assessment else {},
        }

        reply_msg_id = f"cmsg-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with closing(get_connection(self.db_path)) as conn, db_transaction(conn) as t_cur:
            self._check_execution(t_cur, operation_id, execution_token)
            # 写入咨询师消息
            t_cur.execute(
                """INSERT INTO course_messages
                (message_id, course_id, session_index, role, source, content, metadata_json, created_at)
                VALUES (?, ?, ?, 'counselor', 'counselor', ?, ?, ?)""",
                (reply_msg_id, course_id, session_index, turn.response, json.dumps(metadata), now),
            )
            # 更新操作状态成功
            res_payload = {"reply_message_id": reply_msg_id, "utterance": turn.response}
            t_cur.execute(
                """UPDATE course_operations
                SET status = 'succeeded', result_json = ?, updated_at = ?
                WHERE operation_id = ?""",
                (json.dumps(res_payload), now, operation_id),
            )
            # 递增版本并原子追加事件
            t_cur.execute(
                "UPDATE courses SET version = version + 1, updated_at = ? WHERE course_id = ?",
                (now, course_id),
            )
            append_event(
                t_cur,
                f"course:{course_id}",
                "counselor_replied",
                {
                    "message_id": reply_msg_id,
                    "session_index": session_index,
                    "content": turn.response,
                    "metadata": metadata,
                },
            )

    def _check_execution(self, cur, operation_id: str, execution_token: str) -> None:
        cur.execute(
            "SELECT status, updated_at FROM course_operations WHERE operation_id = ?",
            (operation_id,),
        )
        row = cur.fetchone()
        if not row or row["status"] != "running" or row["updated_at"] != execution_token:
            raise SessionClosedError("Operation was cancelled or replaced")
        self._check_job_lease(cur)

    def _check_job_lease(self, cur):
        if self._job_fence:
            cur.execute("""SELECT 1 FROM jobs WHERE job_id = ? AND attempt = ? AND lease_owner = ?
                        AND status = 'running' AND cancel_requested = 0 AND lease_expires_at > ?""",
                        (*self._job_fence, utc_now()))
            if cur.fetchone() is None:
                raise SessionClosedError("Operation job lease was cancelled or replaced")

    async def _process_close(self, course_id: str, session_index: int, operation_id: str, execution_token: str) -> None:
        """执行会后整理闭环工作流"""
        async def run_step(course_id, session_index, name, fn):
            return await self._run_step(course_id, session_index, name, fn, operation_id, execution_token)

        with closing(get_connection(self.db_path)) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT plan_json, memory_before_json FROM course_sessions WHERE course_id = ? AND session_index = ?",
                (course_id, session_index),
            )
            s_row = cur.fetchone()
            plan = SessionPlan.model_validate_json(s_row["plan_json"])
            memory = SessionMemory.model_validate_json(s_row["memory_before_json"])

            cur.execute(
                "SELECT role, content, metadata_json FROM course_messages WHERE course_id = ? AND session_index = ? ORDER BY created_at ASC, rowid ASC",
                (course_id, session_index),
            )
            message_rows = cur.fetchall()
        dialogue_msgs = [
            Message(
                session_index=session_index,
                turn_index=idx + 1,
                role="client" if r["role"] == "participant" else r["role"],
                content=r["content"],
            )
            for idx, r in enumerate(message_rows)
        ]

        risks = []
        for row in message_rows:
            metadata = json.loads(row["metadata_json"])
            if row["role"] == "counselor" and metadata.get("input_risk"):
                risks.append(RiskAssessment.model_validate(metadata["input_risk"]))
        ledger = memory_item_ledger(memory)

        async def update_background() -> UnlockedClientInfo:
            extracted = ExtractedClientInfo.model_validate(await run_step(
                course_id, session_index, "extract",
                lambda: self.extractor.extract(dialogue_msgs, [plan.therapy], session_index),
            ))
            return UnlockedClientInfo.model_validate(await run_step(
                course_id, session_index, "merge",
                lambda: self.merger.merge(memory.known_background, extracted, [plan.therapy]),
            ))

        async def summarize() -> ClinicalSummary:
            return ClinicalSummary.model_validate(await run_step(
                course_id, session_index, "summary",
                lambda: self.summarizer.summarize(
                    session_index, dialogue_msgs, plan, [plan.therapy], memory_items=ledger,
                ),
            ))

        memory.known_background, clinical_summary = await run_pair(update_background, summarize)

        # 构造鸭子类型的会谈视图供 Consolidator 与 review 使用，不伪造 ClientState
        dummy_session = InteractiveSessionView(
            session_index=session_index,
            plan=plan,
            summary=clinical_summary.session_summary_abstract,
            clinical_summary=clinical_summary,
            messages=dialogue_msgs,
            end_reason="participant_ended",
        )

        dummy_session.risk_events = risks

        # 步骤 4: 记忆整合 (Consolidate)
        def do_consolidate():
            warnings = []
            new_mem = self.consolidator.consolidate(
                memory, dummy_session, next_index=session_index + 1, warnings=warnings
            )
            return new_mem.model_dump(mode="json")

        step4_out = await run_step(course_id, session_index, "consolidate", do_consolidate)
        memory_after = SessionMemory.model_validate(step4_out)

        # 步骤 5: 咨询师自评 (Review)
        baseline_next = SessionPlan(
            therapy=plan.therapy,
            stage=plan.stage,
            session_index=session_index + 1,
            objectives=plan.objectives,
        )
        step5_out = await run_step(
            course_id, session_index, "review",
            lambda: self.counselor.review_session(
                session=dummy_session,
                memory=memory_after,
                baseline_next=baseline_next,
            ),
        )
        review_obj = step5_out if isinstance(step5_out, dict) else step5_out.model_dump()

        # 步骤 6: 下一计划 (Plan)
        def do_plan():
            dummy_session.counselor_review = CounselorSessionReview.model_validate(review_obj)
            report = LongitudinalReport(
                session_index=session_index,
                trend="baseline" if session_index == 1 else "stable",
                stage_action=LongitudinalEvaluator.stage_action(dummy_session, "baseline"),
                evidence=["基于公开对话自评和安全事件；人工模式无模拟状态趋势"],
            )
            rev = (
                CounselorSessionReview.model_validate(review_obj)
                if isinstance(review_obj, dict) else review_obj
            )
            next_p = self.plan_builder.build(
                plan, baseline_next, report, rev
            )
            return next_p.model_dump(mode="json")

        step6_out = await run_step(course_id, session_index, "plan", do_plan)

        now = utc_now()
        with closing(get_connection(self.db_path)) as conn, db_transaction(conn) as t_cur:
            self._check_execution(t_cur, operation_id, execution_token)
            # 关闭会谈
            t_cur.execute(
                """UPDATE course_sessions
                SET status = 'closed',
                    memory_after_json = ?,
                    next_plan_json = ?,
                    review_json = ?,
                    close_reason = 'participant_ended',
                    closed_at = ?
                WHERE course_id = ? AND session_index = ?""",
                (
                    memory_after.model_dump_json(),
                    json.dumps(step6_out),
                    json.dumps(review_obj),
                    now,
                    course_id,
                    session_index,
                ),
            )
            # 标记 operation 成功
            t_cur.execute(
                """UPDATE course_operations
                SET status = 'succeeded', result_json = ?, updated_at = ?
                WHERE operation_id = ?""",
                (json.dumps({"closed_session_index": session_index}), now, operation_id),
            )
            # 递增版本并原子追加事件
            t_cur.execute(
                "UPDATE courses SET version = version + 1, updated_at = ? WHERE course_id = ?",
                (now, course_id),
            )
            append_event(
                t_cur,
                f"course:{course_id}",
                "session_closed",
                {
                    "session_index": session_index,
                    "memory_after": memory_after.model_dump(mode="json"),
                    "next_plan": step6_out,
                },
            )

    async def _run_step(
        self, course_id: str, session_index: int, step_name: str, fn: Any,
        operation_id: str, execution_token: str,
    ) -> Any:
        conn = get_connection(self.db_path)
        try:
            cur = conn.cursor()
            self._check_execution(cur, operation_id, execution_token)
            cur.execute(
                """SELECT status, output_json FROM course_close_steps
                WHERE course_id = ? AND session_index = ? AND step_name = ?""",
                (course_id, session_index, step_name),
            )
            existing = cur.fetchone()
            if existing and existing["status"] == "succeeded" and existing["output_json"]:
                return json.loads(existing["output_json"])
        finally:
            conn.close()

        now = utc_now()
        try:
            res = fn()
            if hasattr(res, "__await__"):
                res = await res
            out_dict = res.model_dump(mode="json") if hasattr(res, "model_dump") else res

            conn = get_connection(self.db_path)
            try:
                with db_transaction(conn) as t_cur:
                    self._check_execution(t_cur, operation_id, execution_token)
                    t_cur.execute(
                        """INSERT OR REPLACE INTO course_close_steps
                        (course_id, session_index, step_name, status, input_summary_json, output_json, error, created_at)
                        VALUES (?, ?, ?, 'succeeded', '{}', ?, NULL, ?)""",
                        (course_id, session_index, step_name, json.dumps(out_dict, ensure_ascii=False), now),
                    )
            finally:
                conn.close()
            return out_dict
        except Exception as exc:
            conn = get_connection(self.db_path)
            try:
                with db_transaction(conn) as t_cur:
                    self._check_execution(t_cur, operation_id, execution_token)
                    t_cur.execute(
                        """INSERT OR REPLACE INTO course_close_steps
                        (course_id, session_index, step_name, status, input_summary_json, output_json, error, created_at)
                        VALUES (?, ?, ?, 'failed', '{}', NULL, ?, ?)""",
                        (course_id, session_index, step_name, str(exc), now),
                    )
            finally:
                conn.close()
            raise
