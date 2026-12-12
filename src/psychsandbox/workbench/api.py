"""科研 Web 工作台 FastAPI 核心后端路由与服务

提供完整的 REST API 与 SSE 实时事件流，涵盖：
1. 实验台：流派/案例选择、任务调度、会谈边界续跑/停止、回放与报告下载；
2. 人工聊天：多会谈连续对话、开场触发、幂等发送、防双标签冲突、会后整理重试；
3. 技能实验室：不可变发布、提案、固定上下文对比、专家审核与防冒充、回滚；
4. 评测中心：实验指标多源横向对比、SFT/DPO 严格合规导出与审计留痕。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock
from typing import AsyncGenerator, Literal

from dotenv import load_dotenv

env_path = Path(__file__).resolve().parents[3] / ".env"
if env_path.exists():
    load_dotenv(env_path)

from fastapi import FastAPI, HTTPException, Header, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..artifacts import find_run_dir, create_artifact_dir
from ..config import default_config
from ..datasets import CaseRepository
from ..runtime.run_management import RunManager, available_run_dir, run_deletion_started
from ..runtime.storage import SQLiteStore
from ..therapies import normalize_therapy_id
from .db import get_db_path, init_db
from .events import get_event_hub
from .evolution import EvolutionValidationError, SkillEvolutionLab
from .export import DataExporter, ExperimentAnalytics
from .interactive import (
    CourseManager,
    OperationBusyError,
    SessionClosedError,
    VersionConflictError,
)
from .job_manager import JobManager
from .run_skill_suggestions import RunSkillSuggestion, RunSkillSuggestions, SkillReviewConflict, SkillReviewDecision
from .skill_experiment import readonly
from .models import (
    CourseCreateRequest,
    CourseResponse,
    CourseSessionDetailResponse,
    ExpertReviewCreateRequest,
    ExpertReviewerRegisterRequest,
    ReplayValidationCreateRequest,
    ExportAuditResponse,
    ExportDPORequest,
    ExportSFTRequest,
    JobCreateRequest,
    JobResponse,
    OperationResponse,
    SendMessageRequest,
    SkillProposalCreateRequest,
    SkillProposalResponse,
    SkillReleaseResponse,
)
from .projections import (
    get_run_detail,
    list_case_summaries,
    list_experiment_runs,
    list_therapy_definitions,
)


def create_app(
    db_path: str | None = None,
    sim_db_path: Path | None = None,
    trace_dir: Path | None = None,
    assets_dir: Path | None = None,
    frontend_dir: Path | None = None,
    export_dir: Path | None = None,
) -> FastAPI:
    db_path = str(get_db_path(db_path))
    init_db(db_path)
    config = default_config()
    sim_store_path = sim_db_path or config.database_path
    sim_store = SQLiteStore(sim_store_path)
    # All request handlers open their own short-lived connections via the path.
    sim_store.close()
    trace_directory = trace_dir or config.trace_dir
    run_manager = RunManager(sim_store_path, trace_directory, workbench_database=Path(db_path))
    assets_directory = assets_dir or (config.project_root / "assets" / "skills" / "sect")
    case_lock = Lock()
    case_summaries = None

    job_mgr = JobManager(db_path)
    event_hub = get_event_hub(db_path)
    course_mgr = CourseManager(db_path)
    evolution_lab = SkillEvolutionLab(db_path, assets_dir=assets_directory)
    skill_suggestions = RunSkillSuggestions(evolution_lab, config.project_root)
    exporter = DataExporter(sim_store, workbench_db_path=db_path)
    analytics = ExperimentAnalytics(sim_store, wb_db_path=db_path)

    app = FastAPI(title="PsychSandbox Scientific Workbench", version="1.0.0")

    @app.exception_handler(SessionClosedError)
    async def session_error_handler(request: Request, exc: SessionClosedError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(OperationBusyError)
    @app.exception_handler(VersionConflictError)
    async def conflict_error_handler(request: Request, exc: Exception):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def check_write_origin(request: Request, call_next):
        # CORS alone does not prevent cross-site POSTs from changing local data.
        origin = request.headers.get("origin")
        allowed = {str(request.base_url).rstrip("/"), "http://localhost:5173", "http://127.0.0.1:5173"}
        if (request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}
                and origin and origin not in allowed):
            return JSONResponse(status_code=403, content={"detail": "Untrusted request origin"})
        return await call_next(request)

    # ====================================================
    # 1. 实验台与仿真任务
    # ====================================================

    @app.get("/api/therapies")
    def get_therapies():
        return list_therapy_definitions()

    @app.get("/api/cases")
    def get_cases():
        nonlocal case_summaries
        # Retain only the public projection, and let concurrent cold requests
        # share the same validation pass. Failures remain retryable.
        try:
            with case_lock:
                if case_summaries is None:
                    case_summaries = list_case_summaries(CaseRepository(
                        config.processed_dataset_dir, raw_data_dir=config.project_root / "data",
                    ))
                return case_summaries
        except (ValueError, OSError, TypeError) as exc:
            raise HTTPException(
                status_code=503, detail="案例库无法读取，请检查原始数据和转换文件后重试。",
            ) from exc
        except RuntimeError as exc:
            # An invalid processed library is unavailable, not an empty library.
            # Keep the repository's strict checks and explicit repair guidance.
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/runs")
    def get_runs():
        return list_experiment_runs(sim_store, trace_directory)

    @app.get("/api/run-cleanup")
    def list_cleanup_runs():
        return [
            {
                "run_id": run["run_id"], "case_id": run["case_id"], "status": run["status"],
                "workbench_job_running": run["workbench_job_running"],
            }
            for run in run_manager.list_runs()
            if run["deletion_status"] != "completed" or any(run["workbench_records"].values())
        ]

    @app.delete("/api/runs/{run_id}")
    def delete_run(run_id: str):
        try:
            run_manager.delete(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(status_code=500, detail=f"删除未完成：{exc}") from exc
        return {"run_id": run_id}

    @app.get("/api/simulation-defaults")
    def get_simulation_defaults():
        return {
            "seed": config.seed,
            "session_count": config.session_count,
            "session_turn_limits": config.session_turn_limits,
            "max_turns_per_session": config.max_turns_per_session,
            "rft": {"enabled": config.rft.enabled, "candidates": config.rft.candidates},
        }

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, include_rollouts: bool = True):
        detail = get_run_detail(sim_store, trace_directory, run_id, include_rollouts=include_rollouts)
        if not detail:
            raise HTTPException(status_code=404, detail="Run not found")
        return detail

    def skill_review_ready(run_id: str) -> bool:
        with closing(readonly(Path(sim_store_path))) as conn:
            row = conn.execute("SELECT status FROM experiment_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="未找到该运行。")
        return row["status"] == "completed" and not run_deletion_started(trace_directory, run_id)

    @app.get("/api/runs/{run_id}/skill-suggestions", response_model=list[RunSkillSuggestion])
    def get_skill_suggestions(run_id: str):
        return skill_suggestions.list(run_id) if skill_review_ready(run_id) else []

    @app.post("/api/runs/{run_id}/skill-suggestions/{session_index}/decision", response_model=RunSkillSuggestion)
    def decide_skill_suggestion(run_id: str, session_index: int, request: SkillReviewDecision,
                                suggestion_index: int | None = Query(None, ge=1)):
        def require_completed():
            if not skill_review_ready(run_id):
                raise HTTPException(status_code=409, detail="疗程完整结束后才能审核技能变更。")

        require_completed()
        try:
            with available_run_dir(trace_directory, run_id):
                require_completed()
                return skill_suggestions.decide(run_id, session_index, request, suggestion_index)
        except (FileNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail="未找到该运行的技能建议。") from exc
        except (RuntimeError, SkillReviewConflict, EvolutionValidationError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/report", response_class=HTMLResponse)
    def get_run_html_report(run_id: str):
        try:
            r_dir = find_run_dir(trace_directory, run_id)
            html_file = r_dir / "report.html"
            if not html_file.exists():
                raise HTTPException(status_code=404, detail="HTML report not found")
            return html_file.read_text(encoding="utf-8")
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Failed to find run directory: {exc}")

    @app.post("/api/jobs", response_model=JobResponse)
    def create_job(req: JobCreateRequest):
        try:
            job = job_mgr.enqueue_job(
                kind=req.kind,
                lane=req.lane,
                payload=req.payload,
                run_id=req.run_id,
                course_id=req.course_id,
                max_attempts=req.max_attempts,
                trace_dir=trace_directory,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        event_hub.emit("jobs", "job_enqueued", {"job_id": job.job_id, "kind": job.kind, "lane": job.lane})
        return job

    @app.get("/api/jobs", response_model=list[JobResponse])
    def list_jobs(lane: Literal["long", "short"] | None = None, limit: int = Query(50, ge=1, le=500)):
        return job_mgr.list_jobs(lane=lane, limit=limit)

    @app.get("/api/jobs/{job_id}", response_model=JobResponse)
    def get_job(job_id: str):
        job = job_mgr.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @app.post("/api/jobs/{job_id}/stop")
    def stop_job(job_id: str):
        ok = job_mgr.request_stop(job_id)
        if not ok:
            raise HTTPException(status_code=400, detail="Cannot request stop for this job (not running)")
        event_hub.emit(f"job:{job_id}", "stop_requested", {"job_id": job_id})
        return {"status": "stop_requested", "job_id": job_id}

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str):
        ok = job_mgr.request_cancel(job_id)
        if not ok:
            raise HTTPException(status_code=400, detail="Cannot cancel this job")
        event_hub.emit(f"job:{job_id}", "cancel_requested", {"job_id": job_id})
        return {"status": "cancelled_or_cancel_requested", "job_id": job_id}

    # ====================================================
    # 2. 人工聊天交互
    # ====================================================

    @app.post("/api/courses", response_model=CourseResponse)
    def create_course(req: CourseCreateRequest):
        course = course_mgr.create_course(
            therapy=req.therapy,
            title=req.title,
            input_mode=req.input_mode,
            roleplay_card=req.roleplay_card,
            skill_release_id=req.skill_release_id,
        )
        return course

    @app.get("/api/courses", response_model=list[CourseResponse])
    def list_courses():
        return course_mgr.list_courses()

    @app.get("/api/courses/{course_id}", response_model=CourseResponse)
    def get_course(course_id: str):
        c = course_mgr.get_course(course_id)
        if not c:
            raise HTTPException(status_code=404, detail="Course not found")
        return c

    @app.post("/api/courses/{course_id}/sessions", response_model=CourseSessionDetailResponse)
    def start_next_session(course_id: str):
        try:
            return course_mgr.create_session(course_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/courses/{course_id}/sessions/{session_index}", response_model=CourseSessionDetailResponse)
    def get_session(course_id: str, session_index: int):
        s = course_mgr.get_session_detail(course_id, session_index)
        if not s:
            raise HTTPException(status_code=404, detail="Session not found")
        return s

    @app.post("/api/courses/{course_id}/sessions/{session_index}/opening", response_model=OperationResponse)
    def trigger_opening(
        course_id: str,
        session_index: int,
        operation_id: str = Query(...),
        expected_version: int = Query(...),
    ):
        try:
            op = course_mgr.submit_opening(course_id, session_index, operation_id, expected_version)
            return op
        except VersionConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
        except OperationBusyError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
        except SessionClosedError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    @app.post("/api/courses/{course_id}/sessions/{session_index}/messages")
    def send_user_message(course_id: str, session_index: int, req: SendMessageRequest):
        try:
            msg, op = course_mgr.submit_user_message(
                course_id=course_id,
                session_index=session_index,
                message_id=req.message_id,
                operation_id=req.operation_id,
                expected_version=req.expected_version,
                content=req.content,
                source=req.source,
            )
            return {"message": msg, "operation": op}
        except VersionConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
        except OperationBusyError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
        except SessionClosedError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    @app.post("/api/courses/{course_id}/sessions/{session_index}/close", response_model=OperationResponse)
    def close_current_session(
        course_id: str,
        session_index: int,
        operation_id: str = Query(...),
        expected_version: int = Query(...),
    ):
        try:
            op = course_mgr.submit_close_session(course_id, session_index, operation_id, expected_version)
            return op
        except VersionConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    @app.post("/api/courses/{course_id}/sessions/{session_index}/reset-lock")
    def reset_session_lock(course_id: str, session_index: int):
        affected = course_mgr.reset_session_lock(course_id, session_index)
        return {"status": "ok", "unlocked_operations": affected}

    @app.post("/api/courses/{course_id}/close", response_model=CourseResponse)
    def close_course(course_id: str, reason: str = "participant_closed_course"):
        return course_mgr.close_course(course_id, reason=reason)

    # ====================================================
    # 3. 技能实验室与演化
    # ====================================================

    @app.get("/api/skills/releases", response_model=list[SkillReleaseResponse])
    def list_releases(therapy: str | None = None):
        return evolution_lab.list_releases(therapy=therapy)

    @app.get("/api/skills/releases/{release_id}", response_model=SkillReleaseResponse)
    def get_release(release_id: str):
        rel = evolution_lab.get_release(release_id)
        if not rel:
            raise HTTPException(status_code=404, detail="Skill release not found")
        return rel

    @app.post("/api/skills/releases/{release_id}/rollback", response_model=SkillReleaseResponse)
    def rollback_release(release_id: str, therapy: str = Query(...)):
        try:
            return evolution_lab.rollback_release(therapy, release_id)
        except EvolutionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/skills/proposals", response_model=list[SkillProposalResponse])
    def list_proposals(therapy: str | None = None):
        return evolution_lab.list_proposals(therapy=therapy)

    @app.post("/api/skills/proposals", response_model=SkillProposalResponse)
    def submit_proposal(req: SkillProposalCreateRequest):
        base_id = req.base_release_id
        if not base_id:
            active_rel = evolution_lab.get_active_release(req.therapy)
            base_id = active_rel.release_id if active_rel else "base_tree"
        try:
            return evolution_lab.submit_proposal(
                therapy=req.therapy,
                base_release_id=base_id,
                title=req.title,
                target_skill_id=req.target_skill_id,
                parent_meta_id=req.parent_meta_id,
                stage=req.stage,
                content=req.content,
                justification=req.justification,
                author=req.author,
            )
        except EvolutionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/skills/proposals/{proposal_id}", response_model=SkillProposalResponse)
    def get_proposal(proposal_id: str):
        p = evolution_lab.get_proposal(proposal_id)
        if not p:
            raise HTTPException(status_code=404, detail="Proposal not found")
        return p

    @app.post("/api/skills/reviewers")
    def register_reviewer(req: ExpertReviewerRegisterRequest):
        try:
            evolution_lab.register_reviewer(req.reviewer_id, req.reviewer_name, req.registered_by)
            return {"registered": True}
        except EvolutionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/skills/proposals/{proposal_id}/validations")
    def record_validation(proposal_id: str, req: ReplayValidationCreateRequest):
        try:
            return evolution_lab.record_replay_validation(proposal_id, req.replay_type,
                req.candidate_outputs, req.baseline_outputs, req.diff_summary)
        except EvolutionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/skills/proposals/{proposal_id}/reviews")
    def review_proposal(proposal_id: str, req: ExpertReviewCreateRequest):
        try:
            return evolution_lab.submit_expert_review(
                proposal_id=proposal_id,
                reviewer_id=req.reviewer_id,
                reviewer_name=req.reviewer_name,
                verdict=req.verdict,
                rationale=req.rationale,
                checklist=req.checklist,
            )
        except EvolutionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/skills/proposals/{proposal_id}/publish", response_model=SkillReleaseResponse)
    def publish_proposal(
        proposal_id: str, published_by: str = Query(...), release_name: str = Query(...)
    ):
        try:
            return evolution_lab.publish_approved_proposal(
                proposal_id=proposal_id, published_by=published_by, release_name=release_name
            )
        except EvolutionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/skills/tree/{therapy}")
    def get_skill_tree(therapy: str):
        try:
            norm = normalize_therapy_id(therapy)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        raw_tree = evolution_lab.load_raw_skill_tree(norm)
        if not raw_tree:
            raise HTTPException(status_code=404, detail=f"Therapy skill tree not found for {norm}")
        active_rel = evolution_lab.get_active_release(norm)
        overlay = active_rel.overlay_skills if active_rel else {}
        return {
            "therapy": norm,
            "raw_tree": raw_tree,
            "overlay_skills": overlay,
            "active_release": active_rel,
        }

    # ====================================================
    # 4. 评测中心与数据导出
    # ====================================================

    @app.get("/api/analytics/comparisons")
    def get_comparisons():
        return analytics.get_comparison_rows()

    @app.post("/api/exports/sft", response_model=ExportAuditResponse)
    def export_sft(req: ExportSFTRequest):
        target = create_artifact_dir(export_dir or trace_directory, "export-sft") / req.output_filename
        return exporter.export_sft(
            output_path=target,
            run_ids=req.run_ids,
            protocol_version=req.protocol_version,
            include_interactive=req.include_interactive,
        )

    @app.post("/api/exports/dpo", response_model=ExportAuditResponse)
    def export_dpo(req: ExportDPORequest):
        target = create_artifact_dir(export_dir or trace_directory, "export-dpo") / req.output_filename
        return exporter.export_dpo(
            output_path=target,
            run_ids=req.run_ids,
            protocol_version=req.protocol_version,
        )

    @app.get("/api/exports/audits", response_model=list[ExportAuditResponse])
    def list_export_audits():
        return exporter.list_audits()

    # ====================================================
    # 5. SSE 事件流
    # ====================================================

    @app.get("/api/events")
    async def sse_events(
        stream: str = Query("jobs"),
        after_seq: int = Query(0, ge=0),
        last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    ):
        start_seq = after_seq
        if last_event_id and last_event_id.isdigit():
            start_seq = max(start_seq, int(last_event_id))

        async def event_generator() -> AsyncGenerator[str, None]:
            # 立即发送握手事件，通知客户端 SSE 通道已连通
            yield "event: connected\ndata: {\"status\": \"connected\"}\n\n"
            async for ev in event_hub.subscribe(stream, after_seq=start_seq):
                if ev.type == "ping":
                    yield ": ping\n\nevent: ping\ndata: {}\n\n"
                    continue
                data_str = json.dumps(ev.payload, ensure_ascii=False)
                yield f"id: {ev.seq}\nevent: {ev.type}\ndata: {data_str}\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ====================================================
    # 6. 前端静态资源托管（若已打包构建）
    # ====================================================
    # Opt-in experiment adapter owns its storage; existing workers/releases stay untouched.
    from .skill_experiment_api import experiment_router
    from ..artifacts import runtime_root
    app.include_router(experiment_router(config.project_root, runtime_root(config.project_root),
                                         Path(sim_store_path), assets_directory))

    f_dir = frontend_dir or (config.project_root / "src" / "psychsandbox" / "workbench" / "frontend_dist")
    if f_dir.exists():
        app.mount("/", StaticFiles(directory=str(f_dir), html=True), name="frontend")

    return app
