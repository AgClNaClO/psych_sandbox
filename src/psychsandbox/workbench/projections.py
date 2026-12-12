"""科研 Web 工作台只读数据投影层 (Projections)

严格实现受控字段投影：
1. 隐藏私密画像：不向浏览器暴露 ClientProfile 私密 facts 与未解锁隐秘；
2. 历史轮次仅反映当时保存的上下文；缺少快照时明确标记为未记录；
3. 严格区分会后自评、规则审计、RFT 候选奖励和最终整体督导；
4. 提供案例库、流派元数据与正式运行记录读取。
"""
from __future__ import annotations

import json
from contextlib import closing
import sqlite3
from pathlib import Path
from typing import Any

from ..datasets import CaseRepository
from ..therapies import list_therapy_profiles, normalize_therapy_id
from ..artifacts import find_run_dir, runs_with_reports
from .models import (
    CaseSummary,
    RunDetailProjection,
    RunSummaryProjection,
)
from ..runtime.storage import SQLiteStore


def list_therapy_definitions() -> list[dict[str, Any]]:
    therapies = []
    for profile in list_therapy_profiles():
        norm_id = normalize_therapy_id(profile.therapy_id)
        therapies.append({
            "therapy": norm_id,
            "therapy_id": norm_id,
            "name": profile.display_name,
            "description": profile.conceptualization_focus,
            "stages": [
                {
                    "stage_id": s.value if hasattr(s, "value") else str(s),
                    "name": s.value if hasattr(s, "value") else str(s),
                    "description": "; ".join(goals),
                }
                for s, goals in profile.stage_goals.items()
            ],
            "instruments": [],
        })
    return therapies


def _to_standard_therapy_code(therapy: str) -> str:
    s = str(therapy).strip().lower().replace("-", "_")
    mapping = {
        "behavioral": "bt",
        "bt": "bt",
        "cbt": "cbt",
        "humanistic_existential": "het",
        "het": "het",
        "psychodynamic": "pdt",
        "pdt": "pdt",
        "postmodern": "pmt",
        "pmt": "pmt",
    }
    return mapping.get(s, s)


def list_case_summaries(repo: CaseRepository) -> list[CaseSummary]:
    summaries = []
    for case in repo.list():
        st = case.profile.static_traits
        age_val = None
        if st.age:
            cleaned = st.age.replace("岁", "").strip()
            if cleaned.isdigit():
                age_val = int(cleaned)
        summaries.append(
            CaseSummary(
                case_id=case.case_id,
                therapy=_to_standard_therapy_code(case.therapy),
                title=st.name or case.case_id,
                client_name=st.name or "匿名来访者",
                client_gender=st.gender or "未知",
                client_age=age_val,
                client_occupation=st.occupation or "未知",
                summary=case.profile.main_problem or case.profile.topic or "",
                available_sessions=len(case.reference_sessions) or 3,
            )
        )
    return summaries


def _get_store_connection(store: SQLiteStore) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{store.path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _score(data: dict, *keys: str) -> float | None:
    return next((data[k] for k in keys if type(data.get(k)) in (int, float)), None)


def _report(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    data["holistic_score"] = _score(data, "counselor_overall", "holistic_score", "overall_score")
    data["client_score"] = _score(data, "client_overall", "client_score")
    return data


def _report_summary(report: dict) -> str:
    parts = [
        f"{label}为 {report[key]:.2f}/10.0"
        for key, label in (("holistic_score", "咨询师督导综合评分"), ("client_score", "来访者综合评分"))
        if report[key] is not None
    ]
    scores = []
    for group in ("counselor_specific", "counselor_shared", "client_specific"):
        for item in report.get(group) or []:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            name = item["name"]
            if group == "counselor_shared" and name not in ("wai", "htais", "rro"):
                continue
            if (score := _score(item, "score")) is not None:
                scores.append(f"{name.upper()}: {score:.2f}")
    if scores:
        parts.append(f"核心量表表现（{', '.join(scores)}）")
    return "；".join(parts) + "。" if parts else "未记录督导评语。"


def run_summaries(store: SQLiteStore) -> list[RunSummaryProjection]:
    """History and comparisons share the same counts, order and score aliases."""
    with closing(_get_store_connection(store)) as conn:
        rows = conn.execute(
            """SELECT r.run_id, r.case_id, r.therapy, r.provider, r.seed, r.status, r.created_at, r.completed_at,
                      (SELECT COUNT(*) FROM sessions s WHERE s.run_id = r.run_id) AS completed_sessions,
                      h.report_json
               FROM experiment_runs r LEFT JOIN holistic_evaluations h ON h.run_id = r.run_id
               ORDER BY r.created_at DESC, r.rowid DESC"""
        )
        return [
            RunSummaryProjection.model_validate({
                **dict(row), "holistic_score": (_report(row["report_json"]) or {}).get("holistic_score"),
            })
            for row in rows
        ]


def list_experiment_runs(store: SQLiteStore, trace_dir: Path) -> list[RunSummaryProjection]:
    runs = run_summaries(store)
    reports = runs_with_reports(trace_dir, [run.run_id for run in runs])
    for run in runs:
        run.has_html_report = run.run_id in reports
    return runs


def _project_turn(turn: dict, texts: dict[str, str]) -> dict:
    counselor = turn.get("counselor_turn") or {}
    decision = turn.get("decision") or counselor.get("decision") or {}
    planning = turn.get("planning") or {}
    # client_input is the *previous* turn's message, never the reply to this one.
    client = turn.get("client_generation") or turn.get("client_turn") or {}
    return {
        "turn_index": turn.get("turn_index"),
        "client_utterance": texts.get("client", client.get("utterance") or ""),
        "counselor_response": texts.get("counselor", turn.get("counselor_response") or counselor.get("utterance") or ""),
        "counselor_plan_summary": (decision.get("reasoning") or decision.get("strategy")
                                   or planning.get("reasoning_summary") or ""),
        "chosen_skills": decision.get("selected_atomic_skill_ids") or decision.get("skills_selected") or [],
        "skill_evidence": decision.get("skill_evidence") or [],
        "safety_events": (turn.get("output_safety") or {}).get("evidence") or counselor.get("safety_events", []),
        "context_snapshot_available": bool(turn.get("context_payload") or counselor.get("context_payload")),
    }


def _read_sessions(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    messages: dict[tuple[int, int], dict[str, str]] = {}
    for row in conn.execute("SELECT session_index, turn_index, role, content FROM turns WHERE run_id=?", (run_id,)):
        messages.setdefault((row["session_index"], row["turn_index"]), {})[row["role"]] = row["content"]
    sessions = []
    rows = conn.execute(
        """SELECT s.session_index, s.session_json, m.memory_json
           FROM sessions s LEFT JOIN memories m USING (run_id, session_index)
           WHERE s.run_id = ? ORDER BY s.session_index""", (run_id,),
    )
    for row in rows:
        index = row["session_index"]
        session = json.loads(row["session_json"])
        selection = session.get("rollout_selection") or {}
        sessions.append({
            "session_index": index,
            **{key: session.get(key) for key in (
                "plan", "summary", "clinical_summary", "counselor_review",
                "longitudinal_report", "safety_verdict", "end_reason",
            )},
            "turns": [_project_turn(t, messages.get((index, t.get("turn_index")), {}))
                      for t in session.get("turn_records", [])],
            "memory_snapshot": json.loads(row["memory_json"]) if row["memory_json"] else None,
            "winner_index": selection.get("winner_index"),
        })
    return sessions


def _read_rollouts(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    batches = {}
    for row in conn.execute(
        """SELECT batch_id, session_index, selection_json FROM rollout_batches
           WHERE run_id=? ORDER BY session_index, rowid""", (run_id,),
    ):
        batches[row["batch_id"]] = {
            "batch_id": row["batch_id"], "session_index": row["session_index"],
            "selection": json.loads(row["selection_json"]), "candidates": [],
        }
    if not batches:
        return []
    rows = conn.execute(
        """SELECT batch_id, candidate_index, candidate_json FROM rollout_candidates
           WHERE batch_id IN (SELECT batch_id FROM rollout_batches WHERE run_id=?)
           ORDER BY batch_id, candidate_index""", (run_id,),
    )
    for row in rows:
        data = json.loads(row["candidate_json"])
        summary = data.get("summary")
        fields = summary if isinstance(summary, dict) and "status" in summary else data
        verdict = (data.get("session") or {}).get("safety_verdict") or {}
        batches[row["batch_id"]]["candidates"].append({
            "candidate_index": row["candidate_index"],
            "status": fields.get("status"),
            "total_reward": (fields.get("reward") or {}).get("total"),
            "safety_passed": verdict.get("passed", data.get("safety_passed", False)),
            "assessment": fields.get("assessment"),
            "summary": summary,
        })
    return list(batches.values())


def get_run_detail(
    store: SQLiteStore, trace_dir: Path, run_id: str, *, include_rollouts: bool = True,
) -> RunDetailProjection | None:
    with closing(_get_store_connection(store)) as conn:
        # Read a coherent committed boundary even if a worker is writing.
        conn.execute("BEGIN")
        run_row = conn.execute(
            """SELECT r.*, h.report_json FROM experiment_runs r
               LEFT JOIN holistic_evaluations h USING (run_id) WHERE r.run_id=?""", (run_id,),
        ).fetchone()
        if not run_row:
            return None
        sessions_data = _read_sessions(conn, run_id)
        rft_batches = _read_rollouts(conn, run_id) if include_rollouts else []

    holistic_report = _report(run_row["report_json"])
    if holistic_report is not None and not holistic_report.get("summary"):
        holistic_report["summary"] = _report_summary(holistic_report)

    config_dict = json.loads(run_row["config_json"]) if run_row["config_json"] else {}
    # 清理密钥敏感字段
    if "api_key" in config_dict:
        config_dict["api_key"] = "***"

    # The requested total belongs to this invocation, not config.session_count
    # (which can still contain the YAML default). Missing artifacts stay readable.
    requested_sessions = None
    try:
        metadata = json.loads((find_run_dir(trace_dir, run_id) / "run.json").read_text(encoding="utf-8"))
        total = metadata.get("requested_sessions")
        if metadata.get("run_id") == run_id and type(total) is int and 1 <= total <= 100:
            requested_sessions = total
    except (OSError, ValueError, TypeError, AttributeError):
        pass

    return RunDetailProjection(
        run_id=run_id,
        case_id=run_row["case_id"],
        therapy=run_row["therapy"],
        provider=run_row["provider"],
        seed=run_row["seed"],
        status=run_row["status"],
        created_at=run_row["created_at"],
        completed_at=run_row["completed_at"],
        sessions=sessions_data,
        requested_sessions=requested_sessions,
        holistic_report=holistic_report,
        rft_batches=rft_batches,
        config=config_dict,
    )
