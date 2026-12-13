"""Explicit run deletion across SQLite and files, with a durable retry journal."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from ..artifacts import exclusive_run_dir, find_run_dir, windows_long_path, write_json
from ..domain import utc_now


_RUN_ID = re.compile(r"run-[0-9a-f]{12}\Z")
_RUN_TABLES = (
    "turns", "memories", "evaluations", "llm_evaluations",
    "trajectories", "holistic_evaluations",
    "sessions", "rollout_batches", "experiment_runs",
)
_JOB_RUN_ID = """coalesce(nullif(json_extract(payload_json, '$.resume_run_id'), ''),
    nullif(run_id, ''), json_extract(payload_json, '$.run_id'))"""
_RUN_JOBS = f"SELECT job_id FROM jobs WHERE kind = 'simulation' AND {_JOB_RUN_ID} = :run_id"
_GLOBAL_JOB_EVENTS = f"stream = 'jobs' AND json_extract(payload_json, '$.job_id') IN ({_RUN_JOBS})"
_WORKBENCH_FILTERS = {
    "jobs": f"job_id IN ({_RUN_JOBS})",
    "job_skill_snapshots": f"job_id IN ({_RUN_JOBS})",
    "run_skill_suggestions": "run_id = :run_id",
    "events": f"stream IN (SELECT 'job:' || job_id FROM ({_RUN_JOBS})) OR ({_GLOBAL_JOB_EVENTS})",
}


def _check_id(run_id: str) -> None:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("Expected a run ID such as run-0123456789ab")


def _check_links(path: Path) -> None:
    for part in (*path.parents, path):
        if part.is_symlink() or (
            part.exists()
            and getattr(part.lstat(), "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"Refusing linked/reparse path: {part}")


def _journal_path(base: Path, run_id: str) -> Path:
    _check_id(run_id)
    path = base / ".deletions" / run_id / "deletion.json"
    _check_links(path)
    return path


def run_deletion_started(base: Path, run_id: str) -> bool:
    return bool(_RUN_ID.fullmatch(run_id)) and _journal_path(base, run_id).exists()


@contextmanager
def available_run_dir(base: Path, run_id: str):
    """Serialize writers with deletion; never recreate a deleting run's files."""
    # Existing non-CLI callers also use descriptive IDs, so validate through find_run_dir.
    def check():
        if (base / ".deletions" / run_id / "deletion.json").exists():
            raise RuntimeError("Run deletion has started; this run cannot be resumed or rendered")

    directory = find_run_dir(base, run_id)
    check()
    _check_links(directory / ".run.lock")
    with exclusive_run_dir(directory):
        check()
        yield directory


class RunManager:
    def __init__(self, database: Path, artifacts: Path, *, workbench_database: Path | None = None):
        self.database = Path(database).resolve()
        self.artifacts = Path(artifacts).resolve()
        self.workbench_database = Path(workbench_database).resolve() if workbench_database else None
        _check_links(self.database)
        _check_links(self.artifacts)

    @contextmanager
    def _connection(self, *, write: bool = False, workbench: bool = False):
        path = self.workbench_database if workbench else self.database
        if path is not None:
            _check_links(path)
        if path is None or not path.exists():
            yield None
            return
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db

    @staticmethod
    def _tables(db) -> set[str]:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} if db else set()

    def _directory(self, run_id: str) -> Path | None:
        matches = list(self.artifacts.glob(f"*__{run_id}"))
        if len(matches) > 1:
            raise ValueError(f"Multiple artifact paths for {run_id}")
        if not matches:
            return None
        return matches[0]

    def _validate_directory(self, path: Path, run_id: str) -> dict:
        _check_links(path)
        resolved = path.resolve()
        if resolved.parent != self.artifacts.resolve() or not path.name.endswith(f"__{run_id}"):
            raise ValueError("Run directory must be a direct child of its artifact root")
        if not path.is_dir():
            raise ValueError("Run artifact path is not a directory")
        if self.database.resolve().is_relative_to(resolved) or (
            self.workbench_database and self.workbench_database.resolve().is_relative_to(resolved)
        ):
            raise ValueError("Run directory contains the shared database")
        for parent, directories, files in os.walk(path, followlinks=False):
            for name in directories + files:
                _check_links(Path(parent) / name)
        metadata = path / "run.json"
        if metadata.exists():
            payload = json.loads(metadata.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("run_id") != run_id:
                raise ValueError("Artifact metadata does not match the requested run")
            if payload.get("database") and Path(payload["database"]).resolve() != self.database.resolve():
                raise ValueError("Artifact metadata belongs to a different database; verify its original configuration")
            return payload
        return {}

    def _workbench_preview(self, run_id: str) -> tuple[dict, sqlite3.Row | None]:
        counts = dict.fromkeys(_WORKBENCH_FILTERS, 0)
        job = None
        with self._connection(workbench=True) as db:
            tables = self._tables(db)
            if "jobs" in tables:
                params = {"run_id": run_id}
                for table, where in _WORKBENCH_FILTERS.items():
                    if table in tables:
                        counts[table] = db.execute(
                            f"SELECT count(*) FROM {table} WHERE {where}", params,
                        ).fetchone()[0]
                job = db.execute(
                    f"""SELECT status, json_extract(payload_json, '$.case_id') AS case_id
                    FROM jobs WHERE job_id IN ({_RUN_JOBS})
                    ORDER BY status = 'running' DESC, created_at DESC LIMIT 1""", params,
                ).fetchone()
        return counts, job

    def preview_delete(self, run_id: str) -> dict:
        """Read-only: do not create a database, lock, journal or artifact directory."""
        _check_id(run_id)
        directory = self._directory(run_id)
        metadata = self._validate_directory(directory, run_id) if directory else {}
        journal_path = _journal_path(self.artifacts, run_id)
        journal = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else None
        if journal is not None and (not isinstance(journal, dict) or not journal):
            raise ValueError("Invalid deletion journal")
        if journal and (
            journal.get("run_id") != run_id
            or not isinstance(journal.get("database"), str)
            or os.path.normcase(str(Path(journal["database"]).resolve())) != os.path.normcase(str(self.database))
            or (directory and journal.get("directory") != directory.name)
        ):
            raise ValueError("Deletion journal does not match this run/database")
        counts = dict.fromkeys((*_RUN_TABLES, "rollout_candidates"), 0)
        status = metadata.get("status")
        case_id = metadata.get("case_id")
        with self._connection() as db:
            tables = self._tables(db)
            for table in _RUN_TABLES:
                if table in tables:
                    counts[table] = db.execute(f"SELECT count(*) FROM {table} WHERE run_id=?", (run_id,)).fetchone()[0]
            if {"rollout_candidates", "rollout_batches"} <= tables:
                counts["rollout_candidates"] = db.execute(
                    "SELECT count(*) FROM rollout_candidates WHERE batch_id IN "
                    "(SELECT batch_id FROM rollout_batches WHERE run_id=?)", (run_id,),
                ).fetchone()[0]
            if counts["experiment_runs"]:
                row = db.execute(
                    "SELECT status, case_id FROM experiment_runs WHERE run_id=?", (run_id,),
                ).fetchone()
                status, case_id = row["status"], row["case_id"]
        workbench_records, job = self._workbench_preview(run_id)
        if job:
            status = status or job["status"]
            case_id = case_id or job["case_id"]
        return {
            "run_id": run_id, "case_id": case_id or (journal or {}).get("case_id"),
            "status": status, "database": str(self.database),
            "directory": str(directory) if directory else None,
            "records": counts, "deletion_status": journal.get("status") if journal else None,
            "workbench_records": workbench_records,
            "workbench_job_running": bool(job and job["status"] == "running"),
            "found": bool(directory or any(counts.values()) or any(workbench_records.values()) or job or journal),
        }

    def list_runs(self) -> list[dict]:
        ids = set()
        with self._connection() as db:
            if "experiment_runs" in self._tables(db):
                ids.update(row[0] for row in db.execute("SELECT run_id FROM experiment_runs"))
        with self._connection(workbench=True) as db:
            if "jobs" in self._tables(db):
                ids.update(
                    row[0] for row in db.execute(f"SELECT DISTINCT {_JOB_RUN_ID} FROM jobs WHERE kind = 'simulation'")
                    if isinstance(row[0], str) and _RUN_ID.fullmatch(row[0])
                )
        for path in self.artifacts.glob("*__run-*"):
            ids.add(path.name.rsplit("__", 1)[-1])
        deletion_root = self.artifacts / ".deletions"
        _check_links(deletion_root)
        for path in deletion_root.glob("*/deletion.json"):
            ids.add(path.parent.name)
        items = []
        for run_id in sorted(ids):
            if not _RUN_ID.fullmatch(run_id):
                continue
            try:
                items.append(self.preview_delete(run_id))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                items.append({
                    "run_id": run_id, "case_id": None, "status": "corrupted",
                    "database": str(self.database), "directory": None,
                    "records": {}, "deletion_status": None,
                    "workbench_records": {}, "workbench_job_running": False,
                    "found": False, "error": str(exc),
                })
        return items

    def delete(self, run_id: str) -> dict:
        """Caller has explicitly confirmed this run; completed deletions are idempotent."""
        preview = self.preview_delete(run_id)
        if not preview["found"]:
            raise FileNotFoundError(f"No run records or artifacts for {run_id}")
        journal_path = _journal_path(self.artifacts, run_id)
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        _check_links(journal_path.parent / ".run.lock")
        with exclusive_run_dir(journal_path.parent):
            preview = self.preview_delete(run_id)
            if preview["deletion_status"] == "completed":
                if preview["directory"] or any(preview["records"].values()):
                    raise ValueError("A completed deletion unexpectedly has new records or files")
                if not any(preview["workbench_records"].values()):
                    return json.loads(journal_path.read_text(encoding="utf-8"))
            directory = Path(preview["directory"]) if preview["directory"] else None
            if preview["workbench_job_running"]:
                raise RuntimeError("Stop the running workbench job before deleting this run")
            if directory is None and preview["status"] == "running":
                raise RuntimeError("Cannot verify a running task without its artifact lock; stop it first")
            previous = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
            journal = {
                "run_id": run_id, "database": str(self.database),
                "case_id": preview["case_id"],
                "directory": directory.name if directory else previous.get("directory"),
                "records": previous.get("records", preview["records"]),
                "workbench_records": previous.get("workbench_records", preview["workbench_records"]),
                "status": "deleting", "updated_at": utc_now(), "error": None,
            }
            # Windows cannot remove an open lock file. Mark deletion durably while
            # holding the run lock, then release it; all writers honor the journal.
            started = False
            try:
                with exclusive_run_dir(directory) if directory else nullcontext():
                    if directory:
                        self._validate_directory(directory, run_id)
                    with self._connection(workbench=True, write=True) as wb:
                        with wb if wb is not None else nullcontext():
                            if wb is not None:
                                wb.execute("BEGIN IMMEDIATE")
                                self._delete_workbench_records(wb, run_id)
                            write_json(journal_path, journal)
                            started = True
                    with self._connection(write=True) as db:
                        if "experiment_runs" in self._tables(db):
                            with db:
                                db.execute("UPDATE experiment_runs SET status='deleting' WHERE run_id=?", (run_id,))
                if directory:
                    self._validate_directory(directory, run_id)
                    shutil.rmtree(windows_long_path(directory))
                self._delete_records(run_id)
                remaining = self.preview_delete(run_id)
                if (remaining["directory"] or any(remaining["records"].values())
                        or any(remaining["workbench_records"].values())):
                    raise RuntimeError("Run deletion did not remove all targeted records/files")
            except BaseException as exc:
                if started:
                    journal.update(status="failed", error=f"{type(exc).__name__}: {exc}", updated_at=utc_now())
                    try:
                        write_json(journal_path, journal)
                    except OSError:
                        pass  # The earlier 'deleting' journal still blocks writers and permits retry.
                raise
            journal.update(status="completed", updated_at=utc_now())
            write_json(journal_path, journal)
            return journal

    def _delete_workbench_records(self, db: sqlite3.Connection, run_id: str) -> None:
        tables = self._tables(db)
        if "jobs" not in tables:
            return
        params = {"run_id": run_id}
        if db.execute(f"SELECT 1 FROM jobs WHERE status = 'running' AND job_id IN ({_RUN_JOBS})", params).fetchone():
            raise RuntimeError("Stop the running workbench job before deleting this run")
        if "events" in tables:
            # Advance the shared stream before deleting events so SSE cursors keep working.
            db.execute(
                f"""INSERT INTO events (stream, seq, type, payload_json, created_at)
                SELECT 'jobs', max(seq) + 1, 'job_history_cleaned', '{{}}', :now
                FROM events WHERE stream = 'jobs'
                HAVING sum(CASE WHEN {_GLOBAL_JOB_EVENTS} THEN 1 ELSE 0 END) > 0""",
                {**params, "now": utc_now()},
            )
        for table in ("events", "job_skill_snapshots", "run_skill_suggestions", "jobs"):
            if table in tables:
                db.execute(f"DELETE FROM {table} WHERE {_WORKBENCH_FILTERS[table]}", params)

    def _delete_records(self, run_id: str) -> None:
        with self._connection(write=True) as db:
            if db is None:
                return
            tables = self._tables(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if {"rollout_candidates", "rollout_batches"} <= tables:
                    db.execute(
                        "DELETE FROM rollout_candidates WHERE batch_id IN "
                        "(SELECT batch_id FROM rollout_batches WHERE run_id=?)", (run_id,),
                    )
                for table in _RUN_TABLES:
                    if table in tables:
                        db.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
