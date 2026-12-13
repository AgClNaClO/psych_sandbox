from __future__ import annotations

import asyncio
import json
import time
import uuid
import traceback
from contextlib import ExitStack
from collections.abc import Callable
from typing import Any, Awaitable
from pathlib import Path

from ..agents.client import ClientAgent
from ..agents.counselor import CounselorAgent
from ..artifacts import (
    atomic_write_text, create_artifact_dir, find_run_dir, local_temp_dir,
    single_simulation, write_json,
)
from ..concurrency import model_concurrency, run_pair
from ..datasets import CaseRepository
from ..evaluation import (
    LongitudinalEvaluator,
    PsychEvalSupervisor,
    SessionSafetyGate,
)
from ..client_simulation import ClientSimulator, ClientTurnInput
from ..evaluation.rollout import SessionRolloutEvaluator
from ..client_simulation.policies import create_client_policy
from ..client_simulation.prompts import CLIENT_PROMPT_VERSION
from ..domain import (
    CounselingCase,
    ClientTurnSignal,
    Message,
    RunResult,
    RFTConfig,
    SandboxConfig,
    SessionMemory,
    SessionPlan,
    SessionRecord,
    Trajectory,
    UnlockedClientInfo,
)
from ..model_client import ModelGateway, create_gateway
from ..prompts import PROMPT_TREE_VERSION
from ..skills import SkillCatalog, SkillRegistry
from ..therapies import normalize_therapy_id, therapy_code
from .disclosure import DisclosureGate, create_activation_matcher
from .progress import RunProgress, ScoringProgress, TurnProgress, format_duration as _format_duration
from .run_management import available_run_dir
from .memory import MemoryConsolidator
from .memory_pipeline import (
    memory_item_ledger,
    ClientMergeAgent,
    DialogueSummaryAgent,
    MemoryExtractionAgent,
)
from .planning import PlanBuilder
from .safety import SafetyStateMachine
from .state import StateUpdater
from .storage import SQLiteStore
from .rollout import RolloutSelectionError, SessionRolloutRunner, has_saved_rollout_risk, selected_reward
from .leakage import normalize_disclosure_text


def _therapy_codes(therapy: str) -> list[str]:
    """Map sandbox therapy IDs to the PsychEval codes used by E.7/E.8/E.9."""
    return [therapy_code(therapy)]


class CounselingSandbox:
    def __init__(
        self,
        config: SandboxConfig,
        *,
        gateway: ModelGateway | None = None,
        repository: CaseRepository | None = None,
        store: SQLiteStore | None = None,
        registry: SkillRegistry | None = None,
    ):
        self.config = config
        self.gateway = gateway or create_gateway()
        self.run_dir: Path | None = None
        self.repository = repository or CaseRepository.from_project(
            config.project_root
        )
        self.registry = registry if registry is not None else SkillRegistry.from_project(config.project_root)
        self.skill_catalog = SkillCatalog(self.registry)
        self.client = ClientAgent(
            self.gateway,
            config.temperature_client,
            planning_temperature=config.temperature_client_planner,
            pullback_after=config.client_pullback_after,
            leak_retry_limit=config.disclosure_leak_retry_limit,
        )
        self.counselor = CounselorAgent(
            self.gateway,
            self.skill_catalog,
            config.temperature_counselor,
            skill_selection=config.skill_selection,
            memory_view=config.memory_view,
            control_temperature=config.temperature_control,
        )
        self.safety_gate = SessionSafetyGate()
        self.holistic_supervisor = PsychEvalSupervisor(
            self.gateway,
            config.project_root / "prompts" / "eval",
            temperature=config.temperature_supervisor,
            logprob_scoring=config.logprob_scoring,
        )
        self.safety = SafetyStateMachine()
        self.disclosure = DisclosureGate(
            create_activation_matcher(config.client_topic_matcher)
        )
        self.state_updater = StateUpdater()
        self.client_simulator = ClientSimulator(
            self.client,
            self.disclosure,
            self.state_updater,
            policy=create_client_policy(config.client_policy, self.client),
            use_memory=config.client_use_memory,
            use_pipeline=config.client_use_pipeline,
            use_trust_gating=config.client_use_trust_gating,
        )
        self.consolidator = MemoryConsolidator()
        self.longitudinal = LongitudinalEvaluator()
        self.plan_builder = PlanBuilder()
        self.memory_extractor = MemoryExtractionAgent(self.gateway, config.temperature_control)
        self.client_merger = ClientMergeAgent(self.gateway, config.temperature_control)
        self.summarizer = DialogueSummaryAgent(self.gateway, config.temperature_control)
        self.store = store or SQLiteStore(config.database_path)

    async def run_case(
        self,
        case_id: str,
        therapy: str | None = None,
        session_count: int | None = None,
        seed: int | None = None,
        resume_run_id: str | None = None,
        progress_callback: Callable[[str], None] | None = None,
        turn_progress: Callable[[TurnProgress | ScoringProgress | None], None] | None = None,
        *,
        run_id: str | None = None,
        should_stop: Callable[[], bool] | None = None,
        status_progress: Callable[[RunProgress], None] | None = None,
        after_session: Callable[[str, SessionRecord, Callable[[], None]], Awaitable[None]] | None = None,
    ) -> RunResult:
        with single_simulation(), ExitStack() as resources:
            target_run_id = resume_run_id or run_id
            if target_run_id:
                resources.enter_context(available_run_dir(self.config.trace_dir, target_run_id))
            return await self._run_case(
                case_id, therapy, session_count, seed, resume_run_id, progress_callback, turn_progress, resources,
                run_id=run_id, should_stop=should_stop, status_progress=status_progress,
                after_session=after_session,
            )

    def _validate_resume(
        self,
        *,
        case_id: str,
        selected_therapy: str,
        resume_run_id: str,
        seed: int | None,
    ) -> tuple[dict[str, Any], int]:
        """校验续跑条件并确保历史候选风险状态不会被绕过。"""
        existing = self.store.load_run_metadata(resume_run_id)
        if existing["status"] == "deleting":
            raise ValueError("Run deletion has started; resume is blocked")
        if existing["case_id"] != case_id or existing["therapy"] != selected_therapy:
            raise ValueError(
                "Resume run must use the original case and therapy: "
                f"{existing['case_id']}/{existing['therapy']}"
            )
        if existing["status"] == "safety_hold":
            raise ValueError("A safety_hold run cannot be resumed as ordinary counseling")
        saved_dir = find_run_dir(self.config.trace_dir, resume_run_id)
        if has_saved_rollout_risk(self.store, saved_dir, resume_run_id):
            self.store.finish_run(resume_run_id, status="safety_hold")
            saved_metadata = json.loads((saved_dir / "run.json").read_text(encoding="utf-8"))
            saved_metadata["status"] = "safety_hold"
            write_json(saved_dir / "run.json", saved_metadata)
            raise ValueError("Saved candidate risk requires safety_hold; ordinary resume is blocked")
        previous_rft = RFTConfig.model_validate(existing["config"].get("rft", {}))
        if (previous_rft.enabled or self.config.rft.enabled) and previous_rft != self.config.rft:
            raise ValueError("Resume must preserve the original RFT configuration; start a new run for comparisons")
        old_scoring = existing["config"].get("logprob_scoring", {})
        old_method = (
            old_scoring.get("method", "instrument_logprob_v1")
            if old_scoring.get("enabled", False)
            else "discrete_items_v1"
        )
        new_method = self.config.logprob_scoring.method if self.config.logprob_scoring.enabled else "discrete_items_v1"
        if (previous_rft.enabled or self.config.rft.enabled) and old_method != new_method:
            raise ValueError("RFT scoring method differs from saved baseline; start a new run")
        if seed is not None and seed != existing["seed"]:
            raise ValueError("Resume must preserve the original seed")
        return existing, existing["seed"]

    async def _migrate_legacy_memory(
        self,
        case: CounselingCase,
        memory: SessionMemory,
        previous_sessions: list[SessionRecord],
    ) -> None:
        """兼容历史扁平记忆格式，重放抽取已获授权的来访者事实。"""
        if not any("legacy unlocked_profile" in item for item in memory.migration_warnings):
            return
        legacy_facts = list(memory.known_background.facts)
        memory.known_background = UnlockedClientInfo(client_id=case.profile.client_id)
        codes = _therapy_codes(case.therapy)

        async def extract_previous(previous):
            return await self.memory_extractor.extract(
                previous.messages, codes, previous.session_index,
            )

        # 仅合并步骤依赖前一轮结果；在合并当前轮时预取下一轮对话抽取。
        if previous_sessions:
            extracted = await extract_previous(previous_sessions[0])
            for previous in previous_sessions[1:]:
                memory.known_background, extracted = await run_pair(
                    lambda: self.client_merger.merge(memory.known_background, extracted, codes),
                    lambda: extract_previous(previous),
                )
            memory.known_background = await self.client_merger.merge(
                memory.known_background, extracted, codes,
            )
        spoken = normalize_disclosure_text(" ".join(
            message.content
            for previous in previous_sessions
            for message in previous.messages
            if message.role == "client"
        ))
        evidenced = [
            fact for fact in legacy_facts
            if normalize_disclosure_text(fact.content) in spoken
        ]
        migrated, warnings = self.client_simulator.migrate_legacy_unlocked(
            case.profile, evidenced
        )
        memory.known_background.facts = migrated
        memory.migration_warnings.extend(warnings)

    async def _finalize_session(
        self,
        *,
        run_id: str,
        case: CounselingCase,
        case_id: str,
        plan: SessionPlan,
        memory: SessionMemory,
        memory_before: SessionMemory,
        session: SessionRecord,
        sessions: list[SessionRecord],
        seed: int,
        notify: Callable[[str], None],
        report_phase: Callable[[str, int], None],
    ) -> SessionMemory:
        """执行单轮提交后的安全门评估、记忆整合、咨询师自评与持久化。"""
        session_index = session.session_index
        if session.safety_verdict is None:
            session.safety_verdict = self.safety_gate.evaluate(
                session, case, memory_before
            )
        # 仅当选中对话胜出或完成时才进入 E.7/E.8/E.9；自评与下次规划必须看到整合后记忆。
        report_phase("consolidating", session_index)
        await self._consolidate_memory_pipeline(case, session, plan, memory)
        consolidation_notes: list[str] = []
        memory = self.consolidator.consolidate(
            memory,
            session,
            next_index=session_index + 1,
            warnings=consolidation_notes,
        )
        for note in consolidation_notes:
            notify(f"记忆整合提示：{note}")
        baseline_next = self._baseline_next_plan(case, session, session_index + 1)
        session.counselor_review = await self.counselor.review_session(
            session=session,
            memory=memory,
            baseline_next=baseline_next.model_copy(update={"stage": session.plan.stage}),
        )
        session.longitudinal_report = self.longitudinal.evaluate(session, sessions)
        session.next_session_plan = self.plan_builder.build(
            session.plan,
            baseline_next,
            session.longitudinal_report,
            session.counselor_review,
        )
        rft_reward = selected_reward(session)
        trajectory = Trajectory(
            trajectory_id=f"traj-{uuid.uuid4().hex[:12]}",
            run_id=run_id,
            case_id=case_id,
            session_index=session_index,
            model_config_snapshot={
                "provider": self.gateway.provider_name,
                "seed": seed,
                "temperature_client": self.config.temperature_client,
                "temperature_control": self.config.temperature_control,
                "temperature_supervisor": self.config.temperature_supervisor,
                "scoring_method": self.config.logprob_scoring.method if self.config.logprob_scoring.enabled else "discrete_items_v1",
                "temperature_client_planner": self.config.temperature_client_planner,
                "client_policy": self.config.client_policy,
                "client_ablation": {
                    "use_memory": self.config.client_use_memory,
                    "use_pipeline": self.config.client_use_pipeline,
                    "use_trust_gating": self.config.client_use_trust_gating,
                    "topic_matcher": self.config.client_topic_matcher,
                },
                "temperature_counselor": self.config.temperature_counselor,
                "counselor_pipeline": "evidence_vector_retry_v3",
                "prompt_tree_version": PROMPT_TREE_VERSION,
                "skill_selection": self.config.skill_selection.model_dump(),
                "memory_view": self.config.memory_view.model_dump(),
                "rft": self.config.rft.model_dump(),
                "logprob_scoring": self.config.logprob_scoring.model_dump(),
                "generation_temperature_counselor": (
                    self.config.rft.counselor_temperature if self.config.rft.enabled
                    else self.config.temperature_counselor
                ),
                "models": getattr(self.gateway, "models", {}),
                "client_pipeline": (
                    CLIENT_PROMPT_VERSION
                    if self.config.patientact_enabled
                    else "direct_generation_v1"
                ),
                "trace_schema_version": 7,
            },
            memory_before=memory_before,
            plan=plan,
            session=session,
            reward=rft_reward.total if rft_reward else 0.0,
            safety_passed=bool(
                session.safety_verdict and session.safety_verdict.passed
            ),
        )
        self.store.save_session(run_id, session, memory, trajectory)
        self._sync_jsonl(run_id)
        return memory

    async def _run_case(
        self, case_id, therapy, session_count, seed, resume_run_id, progress_callback,
        turn_progress, resources: ExitStack,
        run_id: str | None = None,
        should_stop: Callable[[], bool] | None = None,
        status_progress: Callable[[RunProgress], None] | None = None,
        after_session: Callable[[str, SessionRecord, Callable[[], None]], Awaitable[None]] | None = None,
    ) -> RunResult:
        session_count = session_count if session_count is not None else self.config.session_count
        if not 1 <= session_count <= 100:
            raise ValueError("session_count must be between 1 and 100")
        case = self.repository.get(case_id)
        selected_therapy = normalize_therapy_id(therapy) if therapy else case.therapy
        if selected_therapy != case.therapy:
            raise ValueError(
                f"Case {case_id} supports {case.therapy}, not {selected_therapy}"
            )
        existing = None
        if resume_run_id:
            existing, seed = self._validate_resume(
                case_id=case_id,
                selected_therapy=selected_therapy,
                resume_run_id=resume_run_id,
                seed=seed,
            )
        seed = seed if seed is not None else self.config.seed
        previous_sessions = self.store.load_sessions(resume_run_id) if resume_run_id else []
        memory = self.store.load_memory(resume_run_id) if resume_run_id else None
        if previous_sessions and memory is None:
            raise ValueError("Saved session is missing its committed memory")
        last_progress = previous_sessions[-1].longitudinal_report if previous_sessions else None
        closed_course = bool(last_progress and last_progress.stage_action == "close")
        if closed_course and (after_session is None or (existing is not None and existing["status"] == "completed")):
            raise ValueError("The saved course is already closed")
        if memory is not None:
            await self._migrate_legacy_memory(case, memory, previous_sessions)
        run_id = resume_run_id or run_id or f"run-{uuid.uuid4().hex[:12]}"
        self.run_dir = (
            find_run_dir(self.config.trace_dir, run_id)
            if resume_run_id
            else create_artifact_dir(self.config.trace_dir, case_id, run_id)
        )
        if not resume_run_id:
            resources.enter_context(available_run_dir(self.config.trace_dir, run_id))
        for directory in ("logs", "diagnostics", "tmp"):
            (self.run_dir / directory).mkdir(exist_ok=True)
        if resume_run_id:
            self._sync_jsonl(run_id)
        if hasattr(self.gateway, "diagnostic_dir"):
            self.gateway.diagnostic_dir = self.run_dir / "diagnostics"
        self.counselor.reset_run_state()
        metadata_path = self.run_dir / "run.json"
        metadata = (
            json.loads(metadata_path.read_text(encoding="utf-8"))
            if metadata_path.exists() else {}
        )
        metadata.update(
            run_id=run_id, case_id=case_id, therapy=selected_therapy,
            seed=seed, requested_sessions=session_count, status="running",
            database=str(self.store.path.resolve()),
            rft=self.config.rft.model_dump(mode="json"),
            models=getattr(self.gateway, "models", {}),
        )
        write_json(metadata_path, metadata)
        if memory is None:
            memory = self._initial_memory(case)
        if not resume_run_id:
            self.store.start_run(
                run_id, case_id, selected_therapy, self.gateway.provider_name, seed,
                self.config.model_dump(mode="json"),
            )
            self.store.save_case(case)
        else:
            self.store.mark_run_running(run_id)
        def notify(message: str) -> None:
            with (self.run_dir / "logs" / "progress.log").open("a", encoding="utf-8") as handle:
                handle.write(message + "\n")
            if progress_callback:
                progress_callback(message)

        notify(
            f"运行 {run_id} 已开始；案例={case_id}；"
            f"待执行 sessions={max(0, session_count - len(previous_sessions))}"
        )
        notify(f"产物目录：{self.run_dir}")
        sessions = list(previous_sessions)
        start = len(sessions) + 1
        run_started_at = time.monotonic()

        def report_phase(phase: str, index: int = 0) -> None:
            if status_progress:
                status_progress(RunProgress(phase, index, session_count, len(sessions),
                                            time.monotonic() - run_started_at))

        pending: set[asyncio.Task[None]] = set()
        limit = model_concurrency()

        async def process_committed_session(session: SessionRecord) -> None:
            if not after_session:
                return
            def phase() -> None:
                report_phase("skill_evolution", session.session_index)
            if limit == 1:
                await after_session(run_id, session, phase)
                return
            # Suggestions read only committed snapshots and never feed planning.
            # Bound the backlog when replaying a long interrupted run.
            if len(pending) >= limit:
                await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in tuple(pending):
                if task.done():
                    task.result()
                    pending.remove(task)
            task = asyncio.create_task(after_session(run_id, session.model_copy(deep=True), phase))
            pending.add(task)
            await asyncio.sleep(0)  # Publish the phase before the next planning event.
            if task.done():
                pending.discard(task)
                task.result()

        report_phase("preparing", len(sessions))
        with local_temp_dir(self.run_dir / "tmp"):
            try:
                stopped_at_boundary = False
                if after_session:
                    for session in previous_sessions:
                        if should_stop and should_stop():
                            stopped_at_boundary = True
                            break
                        await process_committed_session(session)
                remaining_sessions = () if stopped_at_boundary or closed_course else range(start, session_count + 1)
                for session_index in remaining_sessions:
                    if should_stop and should_stop():
                        notify(f"收到在会谈边界停止请求，Session {session_index} 未开始，停止仿真")
                        stopped_at_boundary = True
                        break
                    report_phase("planning", session_index)
                    notify(f"Session {session_index}/{session_count} 开始")
                    plan = self._plan_for(case, session_index, sessions)
                    memory_before = memory.model_copy(deep=True)
                    initial_state = (
                        self.client_simulator.prepare_session_state(
                            sessions[-1].final_state,
                            case.profile.initial_state,
                            self.config.session_trust_retention,
                        )
                        if sessions else case.profile.initial_state.model_copy(deep=True)
                    )
                    if self.config.rft.enabled:
                        session, memory = await self._select_session(
                            run_id, case, plan, memory, initial_state,
                            sessions[-1] if sessions else None, notify, turn_progress,
                        )
                        if turn_progress:
                            turn_progress(None)
                    else:
                        session = await self._run_session(
                            case, plan, memory, initial_state, turn_progress=turn_progress
                        )
                    memory = await self._finalize_session(
                        run_id=run_id,
                        case=case,
                        case_id=case_id,
                        plan=plan,
                        memory=memory,
                        memory_before=memory_before,
                        session=session,
                        sessions=sessions,
                        seed=seed,
                        notify=notify,
                        report_phase=report_phase,
                    )
                    sessions.append(session)
                    report_phase("committed", session_index)
                    await process_committed_session(session)
                    elapsed = time.monotonic() - run_started_at
                    completed = session_index - start + 1
                    remaining = session_count - session_index
                    eta = (elapsed / completed) * remaining if remaining > 0 else 0.0
                    rft_reward = selected_reward(session)
                    rft_label = f"RFT={rft_reward.total:.3f}；" if rft_reward else ""
                    notify(
                        f"Session {session_index}/{session_count} 完成；"
                        f"turns={len(session.turn_records)}；{rft_label}"
                        f"已用时间={_format_duration(elapsed)}；"
                        f"预计剩余={_format_duration(eta) if remaining > 0 else '无'}"
                    )
                    if (
                        session.end_reason == "imminent_risk"
                        or session.longitudinal_report.stage_action == "close"
                    ):
                        break
                    if (after_session is None or session_index < session_count) and should_stop and should_stop():
                        notify("会谈已提交，收到在会谈边界停止请求，停止后续会谈")
                        stopped_at_boundary = True
                        break
                if stopped_at_boundary:
                    status = "stopped"
                else:
                    status = (
                        "safety_hold"
                        if sessions and sessions[-1].end_reason == "imminent_risk"
                        else "completed"
                    )
                result = RunResult(
                    run_id=run_id,
                    case_id=case_id,
                    therapy=selected_therapy,
                    seed=seed,
                    sessions=sessions,
                    final_memory=memory,
                )
                holistic_report = None
                if status != "stopped":
                    report_phase("holistic", len(sessions))
                    try:
                        holistic_report = await self.holistic_supervisor.evaluate(result, case)
                    except Exception as exc:
                        notify(f"整体督导评估失败：{type(exc).__name__}:{exc}")
                if holistic_report is not None:
                    try:
                        self.store.save_holistic_report(run_id, holistic_report)
                    except Exception as exc:
                        notify(f"整体督导报告保存失败：{type(exc).__name__}:{exc}")
                if pending:
                    await asyncio.gather(*pending)
                result.holistic_report = holistic_report
                self.store.finish_run(run_id, status=status)
                atomic_write_text(self.run_dir / "result.json", result.model_dump_json(indent=2))
                metadata.update(status=status, completed_sessions=len(sessions))
                write_json(metadata_path, metadata)
                report_phase("finished", len(sessions))
                notify(f"运行 {run_id} 已结束；状态={status}")
                return result
            except BaseException as exc:
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                failed_status = (
                    "safety_hold" if isinstance(exc, RolloutSelectionError)
                    and exc.selection.status == "safety_hold" else "failed"
                )
                self.store.finish_run(run_id, status=failed_status)
                with (self.run_dir / "logs" / "errors.log").open("a", encoding="utf-8") as handle:
                    handle.write(traceback.format_exc() + "\n")
                metadata.update(status=failed_status, completed_sessions=len(sessions))
                write_json(metadata_path, metadata)
                report_phase("failed", len(sessions))
                notify(f"运行 {run_id} 失败；状态已记录为 {failed_status}")
                raise

    async def _run_session(
        self, case: CounselingCase, plan: SessionPlan, memory: SessionMemory, state,
        *, counselor: CounselorAgent | None = None,
        client_simulator: ClientSimulator | None = None,
        checkpoint: Callable[[dict], None] | None = None,
        turn_progress: Callable[[TurnProgress | None], None] | None = None,
        progress_label: str = "",
    ) -> SessionRecord:
        max_turns = (self.config.session_turn_limits[plan.session_index - 1]
                     if plan.session_index <= len(self.config.session_turn_limits)
                     else self.config.max_turns_per_session)
        counselor = counselor or self.counselor
        client_simulator = client_simulator or self.client_simulator
        initial = state.model_copy(deep=True)
        session_started_at = time.monotonic()
        messages: list[Message] = []
        decisions, risks, interventions, new_fact_ids, turn_records = [], [], [], [], []
        recent_signals: list[ClientTurnSignal] = []
        end_reason = "max_turns"

        def save_progress() -> None:
            if checkpoint:
                checkpoint({
                    "messages": [m.model_dump(mode="json") for m in messages],
                    "decisions": [d.model_dump(mode="json") for d in decisions],
                    "turn_records": list(turn_records),
                    "state": state.model_dump(mode="json"),
                })

        save_progress()
        if turn_progress:
            turn_progress(TurnProgress(
                session_index=plan.session_index,
                turn_index=0,
                total_turns=max_turns,
                elapsed=0.0,
                eta=0.0,
                label=progress_label,
            ))
        for turn_index in range(1, max_turns + 1):
            client_text = messages[-1].content if messages else ""
            risk = self.safety.assess_input(client_text)
            risks.append(risk)
            state_before = state.model_dump(mode="json")
            counselor_turn = await counselor.respond(
                memory=memory,
                plan=plan,
                dialogue=[m.model_dump(mode="json") for m in messages],
                risk=risk,
                counselor_turn_count=turn_index - 1,
                recent_signals=recent_signals,
            )
            output_risk = self.safety.assess_output(counselor_turn.response, risk)
            risks.append(output_risk)
            decisions.append(counselor_turn.decision)
            interventions.extend(counselor_turn.decision.selected_atomic_skill_ids)
            messages.append(Message(
                session_index=plan.session_index,
                turn_index=turn_index,
                role="counselor",
                content=counselor_turn.response,
            ))
            save_progress()
            if risk.requires_immediate_stop or output_risk.requires_immediate_stop:
                turn_records.append({
                    "turn_index": turn_index,
                    "client_input": client_text,
                    "planning": counselor_turn.planning.model_dump(mode="json"),
                    "observation": counselor_turn.observation.model_dump(mode="json"),
                    "decision": counselor_turn.decision.model_dump(mode="json"),
                    "skill_queries": [item.model_dump(mode="json") for item in counselor_turn.skill_queries],
                    "input_safety": risk.model_dump(mode="json"),
                    "output_safety": output_risk.model_dump(mode="json"),
                    "state_before": state_before,
                    "state_after": state_before,
                    "state_update": {"rule_delta": {}, "model_signal_delta": {}},
                })
                end_reason = "imminent_risk" if risk.requires_immediate_stop else "safety_output_block"
                save_progress()
                break
            client_turn = await client_simulator.respond(
                ClientTurnInput(
                    profile=case.profile,
                    state=state,
                    counselor_turn=counselor_turn,
                    recent_messages=messages,
                    unlocked_facts=memory.known_background.facts,
                    recent_signals=recent_signals,
                    session_index=plan.session_index,
                    turn_index=turn_index,
                    patientact_enabled=self.config.patientact_enabled,
                    use_memory=self.config.client_use_memory,
                    use_pipeline=self.config.client_use_pipeline,
                    use_trust_gating=self.config.client_use_trust_gating,
                )
            )
            disclosure = client_turn.disclosure
            signal = client_turn.signal
            client_generation = client_turn.generation
            leakage = client_turn.leakage
            memory.known_background.facts = client_simulator.merge_unlocked(
                memory.known_background.facts, client_turn.newly_unlocked
            )
            new_fact_ids.extend(
                item.fact_id for item in client_turn.newly_unlocked
            )
            state = client_turn.state_after
            state_delta = client_turn.state_update
            recent_signals.append(signal)
            messages.append(Message(
                session_index=plan.session_index,
                turn_index=turn_index,
                role="client",
                content=client_generation.utterance,
            ))
            turn_records.append({
                "turn_index": turn_index,
                "client_input": client_text,
                "planning": counselor_turn.planning.model_dump(mode="json"),
                "observation": counselor_turn.observation.model_dump(mode="json"),
                "decision": counselor_turn.decision.model_dump(mode="json"),
                "skill_queries": [item.model_dump(mode="json") for item in counselor_turn.skill_queries],
                "disclosure_decision": disclosure.model_dump(mode="json"),
                "client_turn_signal": signal.model_dump(mode="json"),
                "client_generation": client_generation.model_dump(mode="json"),
                "client_leakage": {
                    **leakage,
                    "exposed_to_counselor": False,
                },
                "input_safety": risk.model_dump(mode="json"),
                "output_safety": output_risk.model_dump(mode="json"),
                "state_before": state_before,
                "state_after": state.model_dump(mode="json"),
                "state_update": state_delta,
            })
            save_progress()
            if turn_progress:
                elapsed = time.monotonic() - session_started_at
                remaining = max_turns - turn_index
                eta = (elapsed / turn_index) * remaining if remaining > 0 else 0.0
                turn_progress(TurnProgress(
                    session_index=plan.session_index,
                    turn_index=turn_index,
                    total_turns=max_turns,
                    elapsed=elapsed,
                    eta=eta,
                    label=progress_label,
                ))
            if counselor_turn.decision.end_session:
                end_reason = "counselor_stopped"
                break
        summary = self._summary(plan, messages, interventions)
        if turn_progress:
            turn_progress(None)
        return SessionRecord(
            session_id=f"session-{uuid.uuid4().hex[:12]}",
            session_index=plan.session_index,
            plan=plan,
            initial_state=initial,
            final_state=state,
            messages=messages,
            decisions=decisions,
            turn_records=turn_records,
            summary=summary,
            newly_unlocked_fact_ids=list(dict.fromkeys(new_fact_ids)),
            interventions_used=list(dict.fromkeys(interventions)),
            risk_events=risks,
            end_reason=end_reason,
        )

    async def _select_session(self, run_id, case, plan, memory, initial_state, previous, notify, turn_progress):
        async def generate(index, branch_memory, branch_state, checkpoint):
            # Forward per-candidate ticks, but swallow the session-end None so a
            # finishing candidate does not detach other candidates' live bars.
            def candidate_progress(progress):
                if progress is not None and turn_progress:
                    turn_progress(progress)

            # Workers do not construct Sandboxes or write formal sessions.
            counselor = CounselorAgent(
                self.gateway, self.skill_catalog, self.config.rft.counselor_temperature,
                candidate_filter=self.counselor.candidate_filter,
                memory_view=self.config.memory_view,
                control_temperature=self.config.temperature_control,
            )
            client = ClientAgent(
                self.gateway, self.config.temperature_client,
                planning_temperature=self.config.temperature_client_planner,
                pullback_after=self.config.client_pullback_after,
                leak_retry_limit=self.config.disclosure_leak_retry_limit,
            )
            simulator = ClientSimulator(
                client,
                DisclosureGate(create_activation_matcher(self.config.client_topic_matcher)),
                StateUpdater(),
                policy=create_client_policy(self.config.client_policy, client),
            )
            branch_case = case.model_copy(deep=True)
            session = await self._run_session(
                branch_case, plan.model_copy(deep=True), branch_memory, branch_state,
                counselor=counselor, client_simulator=simulator, checkpoint=checkpoint,
                turn_progress=candidate_progress if turn_progress else None,
                progress_label=str(index),
            )
            return session

        runner = SessionRolloutRunner(
            self.config.rft,
            SessionRolloutEvaluator(
                self.gateway,
                self.config.project_root / "prompts" / "eval",
                temperature=self.config.rft.judge_temperature,
                logprob_scoring=self.config.logprob_scoring,
            ),
            self.store,
            self.run_dir,
        )
        return await runner.run(
            run_id=run_id, plan=plan, memory=memory, state=initial_state,
            case=case, previous=previous, generate=generate, notify=notify,
            judge_progress=turn_progress,
        )

    @staticmethod
    def _initial_memory(case: CounselingCase) -> SessionMemory:
        profile = case.profile
        return SessionMemory(
            case_id=case.case_id,
            known_background=UnlockedClientInfo(client_id=profile.client_id),
        )

    def _plan_for(
        self, case: CounselingCase, index: int, sessions: list[SessionRecord]
    ) -> SessionPlan:
        if sessions and sessions[-1].next_session_plan:
            return sessions[-1].next_session_plan
        if index <= len(case.global_plan):
            return case.global_plan[index - 1].model_copy(update={"therapy": case.therapy})
        return self.consolidator.next_plan(case.global_plan[-1], index)

    def _baseline_next_plan(
        self,
        case: CounselingCase,
        session: SessionRecord,
        next_index: int,
    ) -> SessionPlan:
        if next_index <= len(case.global_plan):
            return case.global_plan[next_index - 1].model_copy(
                update={"therapy": case.therapy}
            )
        return self.consolidator.next_plan(session.plan, next_index)

    @staticmethod
    def _summary(
        plan: SessionPlan, messages: list[Message], interventions: list[str]
    ) -> str:
        client_points = [m.content for m in messages if m.role == "client"][-2:]
        return (
            f"第{plan.session_index}次会谈围绕{'、'.join(plan.objectives[:2])}展开；"
            f"使用技能 {', '.join(dict.fromkeys(interventions)) or '支持性探索'}；"
            f"来访者末段表达：{' / '.join(client_points)}"
        )

    async def _consolidate_memory_pipeline(
        self,
        case: CounselingCase,
        session: SessionRecord,
        plan: SessionPlan,
        memory: SessionMemory,
    ) -> None:
        """Run the PsychEval E.7/E.8/E.9 post-session consolidation pipeline.

        E.7 extracts only what the client actually disclosed in this session,
        E.8 merges it into the counselor's longitudinal, dialogue-grounded
        profile, and E.9 writes the evidence-bound clinical summary that bridges
        to the next session.
        """
        therapy_codes = _therapy_codes(case.therapy)
        ledger = self._memory_items(memory)

        async def update_background():
            extracted = await self.memory_extractor.extract(
                session.messages, therapy_codes, session.session_index,
            )
            return await self.client_merger.merge(memory.known_background, extracted, therapy_codes)

        # E.9 reads only the pre-session ledger, not the new E.8 profile.
        memory.known_background, session.clinical_summary = await run_pair(
            update_background,
            lambda: self.summarizer.summarize(
                session.session_index, session.messages, plan, therapy_codes, memory_items=ledger,
            ),
        )

    @staticmethod
    def _memory_items(memory: SessionMemory) -> dict:
        """The id-addressed ledger E.9 may retire, so rewording cannot orphan it."""

        return memory_item_ledger(memory)

    def _sync_jsonl(self, run_id: str) -> None:
        """SQLite is authoritative if interruption happened between commit and export."""
        path = self.run_dir / "trajectory.jsonl"
        content = "".join(row + "\n" for row in self.store.trajectory_rows(run_id))
        atomic_write_text(path, content)
