"""科研 Web 工作台任务管理器 (JobManager)

职责：
- 区分 long lane（长仿真）与 short lane（人工交互）；
- 实现认领、租约、心跳和 attempt 栅栏隔离；
- 防止迟到的失效 worker 结果覆盖新 attempt；
- 支持会谈边界停止 (stop_requested) 与取消 (cancel_requested)；
- 短事务保证高并发安全。
"""
from __future__ import annotations

import json
import uuid
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import db_transaction, get_connection
from .events import append_event
from .models import JobKind, JobLane, JobResponse
from ..domain import utc_now
from ..runtime.run_management import run_deletion_started


_WITH_PROGRESS = """SELECT jobs.*, (
    SELECT payload_json FROM events
    WHERE stream = 'job:' || jobs.job_id AND type = 'simulation_status'
    ORDER BY seq DESC LIMIT 1
) AS progress_json, (
    SELECT COALESCE(MAX(seq), 0) FROM events WHERE stream = 'job:' || jobs.job_id
) AS event_seq FROM jobs"""


def _to_job_response(row: Any) -> JobResponse:
    event = json.loads(row["progress_json"]) if "progress_json" in row.keys() and row["progress_json"] else None
    progress = event.get("progress") if event and event.get("attempt") == row["attempt"] else None
    return JobResponse(
        event_seq=row["event_seq"] if "event_seq" in row.keys() else 0,
        job_id=row["job_id"],
        kind=row["kind"],
        lane=row["lane"],
        status=row["status"],
        payload=json.loads(row["payload_json"]),
        attempt=row["attempt"],
        max_attempts=row["max_attempts"],
        lease_owner=row["lease_owner"],
        lease_expires_at=row["lease_expires_at"],
        heartbeat_at=row["heartbeat_at"],
        stop_requested=bool(row["stop_requested"]),
        cancel_requested=bool(row["cancel_requested"]),
        result=json.loads(row["result_json"]) if row["result_json"] else None,
        progress=progress,
        error=row["error"],
        run_id=row["run_id"],
        course_id=row["course_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _release_course_operation(cur: sqlite3.Cursor, job_id: str) -> None:
    """Release only the operation bound to this terminal job, never a newer retry."""
    row = cur.execute(
        """SELECT o.course_id, o.session_index, o.operation_id, o.kind, j.status, j.error
           FROM jobs j JOIN course_operations o
             ON o.course_id = j.course_id AND o.operation_id = json_extract(j.payload_json, '$.operation_id')
           WHERE j.job_id = ? AND j.job_id = 'job-operation-' || o.operation_id
             AND j.kind IN ('course_reply', 'course_close') AND j.status IN ('failed', 'cancelled')
             AND o.status IN ('pending', 'running')""", (job_id,),
    ).fetchone()
    if not row:
        return
    now = utc_now()
    error = row["error"] or "Job cancelled"
    cur.execute(
        "UPDATE course_operations SET status=?, error=?, updated_at=? WHERE operation_id=?",
        (row["status"], error, now, row["operation_id"]),
    )
    if row["kind"] == "close_session":
        cur.execute(
            """UPDATE course_sessions SET status='close_failed'
               WHERE course_id=? AND session_index=? AND status='closing'""",
            (row["course_id"], row["session_index"]),
        )
    append_event(cur, f"course:{row['course_id']}", "operation_failed",
                 {"course_id": row["course_id"], "operation_id": row["operation_id"], "error": error})


class JobManager:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path

    def enqueue_job(
        self,
        kind: JobKind,
        lane: JobLane,
        payload: dict[str, Any],
        run_id: str | None = None,
        course_id: str | None = None,
        max_attempts: int = 3,
        job_id: str | None = None,
        *,
        connection: sqlite3.Connection | None = None,
        trace_dir: Path | None = None,
    ) -> JobResponse:
        operation_id = payload.get("operation_id") if kind in ("course_reply", "course_close") else None
        jid = job_id or (f"job-operation-{operation_id}" if operation_id else f"job-{uuid.uuid4().hex[:12]}")
        now = utc_now()
        conn = connection or get_connection(self.db_path)
        try:
            with (closing(conn.cursor()) if connection else db_transaction(conn)) as cur:
                if kind == "simulation" and trace_dir is not None:
                    target = payload.get("resume_run_id") or run_id or payload.get("run_id")
                    if isinstance(target, str) and run_deletion_started(trace_dir, target):
                        raise ValueError("Run deletion has started; this run cannot be queued")
                cur.execute(
                    """INSERT INTO jobs
                    (job_id, kind, lane, status, payload_json, attempt, max_attempts,
                     stop_requested, cancel_requested, run_id, course_id, created_at, updated_at)
                    VALUES (?, ?, ?, 'queued', ?, 0, ?, 0, 0, ?, ?, ?, ?)
                    ON CONFLICT(job_id) DO NOTHING""",
                    (
                        jid,
                        kind,
                        lane,
                        json.dumps(payload, ensure_ascii=False),
                        max_attempts,
                        run_id,
                        course_id,
                        now,
                        now,
                    ),
                )
            cur = conn.cursor()
            cur.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,))
            job = _to_job_response(cur.fetchone())
            if job.kind != kind or job.course_id != course_id or job.payload != payload:
                raise ValueError("Job id is already bound to another request")
            return job
        finally:
            if connection is None:
                conn.close()

    def claim_job(
        self, lane: JobLane, worker_id: str, lease_seconds: int = 60
    ) -> JobResponse | None:
        """从指定 lane 中原子认领一个处于 queued 状态的任务"""
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute(
                    """SELECT job_id, attempt FROM jobs
                    WHERE lane = ? AND status = 'queued'
                    ORDER BY created_at ASC LIMIT 1""",
                    (lane,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                jid = row["job_id"]
                now = datetime.now(timezone.utc)
                now_str = now.isoformat(timespec="microseconds")
                expires_str = (now + timedelta(seconds=lease_seconds)).isoformat(timespec="microseconds")

                cur.execute(
                    """UPDATE jobs
                    SET status = 'running',
                        attempt = attempt + 1, error = NULL,
                        lease_owner = ?,
                        lease_expires_at = ?,
                        heartbeat_at = ?,
                        updated_at = ?
                    WHERE job_id = ? AND status = 'queued'""",
                    (worker_id, expires_str, now_str, now_str, jid),
                )
                if cur.rowcount == 0:
                    return None

                cur.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,))
                return _to_job_response(cur.fetchone())
        finally:
            conn.close()

    def bind_run(self, job_id: str, attempt: int, worker_id: str, run_id: str) -> bool:
        """Persist run identity before execution so retries resume the same trajectory."""
        now = utc_now()
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute(
                    """UPDATE jobs SET run_id = ?, updated_at = ?
                    WHERE job_id = ? AND attempt = ? AND lease_owner = ? AND status = 'running'
                      AND lease_expires_at > ? AND cancel_requested = 0""",
                    (run_id, now, job_id, attempt, worker_id, now),
                )
                return cur.rowcount > 0
        finally:
            conn.close()

    def heartbeat(
        self, job_id: str, attempt: int, worker_id: str, lease_seconds: int = 60
    ) -> tuple[bool, bool, bool]:
        """更新租约心跳。返回 (lease_valid, stop_requested, cancel_requested)"""
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                now = datetime.now(timezone.utc)
                now_str = now.isoformat(timespec="microseconds")
                expires_str = (now + timedelta(seconds=lease_seconds)).isoformat(timespec="microseconds")
                cur.execute(
                    """UPDATE jobs
                    SET lease_expires_at = ?,
                        heartbeat_at = ?,
                        updated_at = ?
                    WHERE job_id = ? AND attempt = ? AND lease_owner = ? AND status = 'running'
                      AND lease_expires_at > ?""",
                    (expires_str, now_str, now_str, job_id, attempt, worker_id, now_str),
                )
                if cur.rowcount == 0:
                    return False, False, False

                cur.execute(
                    "SELECT stop_requested, cancel_requested FROM jobs WHERE job_id = ?",
                    (job_id,),
                )
                row = cur.fetchone()
                return (
                    True,
                    bool(row["stop_requested"]),
                    bool(row["cancel_requested"]),
                )
        finally:
            conn.close()

    def _finish(
        self, job_id: str, attempt: int, worker_id: str, status: str, result: dict[str, Any] | None,
    ) -> bool:
        with closing(get_connection(self.db_path)) as conn, db_transaction(conn) as cur:
            now = utc_now()
            # 仅当明确存在 cancel_requested=1 时才允许写入 cancelled，防止停机或心跳异常误标取消
            cur.execute(
                """UPDATE jobs SET status=?, result_json=?, error=NULL, updated_at=?
                   WHERE job_id=? AND attempt=? AND lease_owner=? AND status='running'
                     AND lease_expires_at > ?
                     AND ((? != 'cancelled' AND cancel_requested=0) OR (? = 'cancelled' AND cancel_requested=1))""",
                (status, json.dumps(result, ensure_ascii=False) if result is not None else None,
                 now, job_id, attempt, worker_id, now, status, status),
            )
            changed = cur.rowcount > 0
            if changed and status == "cancelled":
                _release_course_operation(cur, job_id)
            return changed

    def complete_job(
        self, job_id: str, attempt: int, worker_id: str, result: dict[str, Any]
    ) -> bool:
        return self._finish(job_id, attempt, worker_id, "succeeded", result)

    def mark_stopped_job(
        self, job_id: str, attempt: int, worker_id: str, result: dict[str, Any] | None = None
    ) -> bool:
        return self._finish(job_id, attempt, worker_id, "stopped", result)

    def fail_job(
        self,
        job_id: str,
        attempt: int,
        worker_id: str,
        error: str,
        retryable: bool = True,
    ) -> bool:
        """Retry only an unexpired, still-owned attempt with remaining budget."""
        with closing(get_connection(self.db_path)) as conn, db_transaction(conn) as cur:
            now = utc_now()
            cur.execute(
                """UPDATE jobs
                   SET status=CASE WHEN ? AND attempt < max_attempts THEN 'queued' ELSE 'failed' END,
                       error=?, updated_at=?
                   WHERE job_id=? AND attempt=? AND lease_owner=? AND status='running'
                     AND lease_expires_at > ? AND cancel_requested=0""",
                (retryable, error, now, job_id, attempt, worker_id, now),
            )
            changed = cur.rowcount > 0
            if changed:
                _release_course_operation(cur, job_id)
            return changed

    def request_stop(self, job_id: str) -> bool:
        """请求在会谈边界停止"""
        now = utc_now()
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute(
                    """UPDATE jobs
                    SET stop_requested = 1, updated_at = ?
                    WHERE job_id = ? AND status IN ('running', 'queued')""",
                    (now, job_id),
                )
                return cur.rowcount > 0
        finally:
            conn.close()

    def request_cancel(self, job_id: str) -> bool:
        """请求取消任务"""
        now = utc_now()
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                # 若还在 queued，直接变为 cancelled
                cur.execute(
                    """UPDATE jobs
                    SET status = 'cancelled', cancel_requested = 1, updated_at = ?
                    WHERE job_id = ? AND status = 'queued'""",
                    (now, job_id),
                )
                if cur.rowcount > 0:
                    _release_course_operation(cur, job_id)
                    return True
                # 若已经在 running，设置 cancel_requested 标志供 worker 退出
                cur.execute(
                    """UPDATE jobs
                    SET cancel_requested = 1, updated_at = ?
                    WHERE job_id = ? AND status = 'running'""",
                    (now, job_id),
                )
                return cur.rowcount > 0
        finally:
            conn.close()

    def mark_cancelled_job(self, job_id: str, attempt: int, worker_id: str) -> bool:
        return self._finish(job_id, attempt, worker_id, "cancelled", None)

    def reap_stale_jobs(self) -> int:
        """A cancelled job must never run again after its worker disappears."""
        with closing(get_connection(self.db_path)) as conn, db_transaction(conn) as cur:
            now = utc_now()
            expired_rows = cur.execute(
                """SELECT job_id, run_id, course_id, cancel_requested, attempt, max_attempts
                   FROM jobs WHERE status='running' AND lease_expires_at <= ?""", (now,),
            ).fetchall()
            if not expired_rows:
                return 0
            cur.execute(
                """UPDATE jobs
                   SET status=CASE WHEN cancel_requested THEN 'cancelled'
                                   WHEN attempt < max_attempts THEN 'queued' ELSE 'failed' END,
                       error=CASE WHEN NOT cancel_requested AND attempt >= max_attempts
                                  THEN 'Lease expired without heartbeat' ELSE NULL END,
                       updated_at=?
                   WHERE status='running' AND lease_expires_at <= ?""",
                (now, now),
            )
            affected = cur.rowcount
            for row in expired_rows:
                if row["course_id"] is not None and (row["cancel_requested"] or row["attempt"] >= row["max_attempts"]):
                    _release_course_operation(cur, row["job_id"])
                event_type = (
                    "job_cancelled" if row["cancel_requested"]
                    else "job_requeued" if row["attempt"] < row["max_attempts"]
                    else "job_failed"
                )
                payload = {"job_id": row["job_id"]}
                if row["run_id"]:
                    payload["run_id"] = row["run_id"]
                if event_type == "job_failed":
                    payload["error"] = "Lease expired without heartbeat"
                append_event(cur, f"job:{row['job_id']}", event_type, payload)
            return affected

    def get_job(self, job_id: str) -> JobResponse | None:
        conn = get_connection(self.db_path)
        try:
            cur = conn.cursor()
            cur.execute(_WITH_PROGRESS + " WHERE job_id = ?", (job_id,))
            row = cur.fetchone()
            return _to_job_response(row) if row else None
        finally:
            conn.close()

    def list_jobs(self, lane: JobLane | None = None, limit: int = 50) -> list[JobResponse]:
        conn = get_connection(self.db_path)
        try:
            cur = conn.cursor()
            if lane:
                cur.execute(
                    _WITH_PROGRESS + " WHERE lane = ? ORDER BY created_at DESC LIMIT ?",
                    (lane, limit),
                )
            else:
                cur.execute(
                    _WITH_PROGRESS + " ORDER BY created_at DESC LIMIT ?", (limit,)
                )
            return [_to_job_response(r) for r in cur.fetchall()]
        finally:
            conn.close()
