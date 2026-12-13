"""科研 Web 工作台技能实验室与演化闭环 (Skill Evolution & Laboratory)

严格遵守：
1. 原始五流派技能树只读；
2. 不可变技能发布快照 (SkillRelease) 与规范化 SHA-256 哈希；
3. 演化闭环：经验候选 -> 修改提案 -> 静态校验 -> 固定上下文单轮回放 -> 独立仿真 -> 专家审核 -> 批准发布 -> 回滚；
4. 真实专家审核制度（严格作者回避，禁止自动冒充专家，禁止按分数自动晋升）；
5. 固定上下文单轮对比与独立交互仿真明确分离，杜绝机械拼接旧台词冒充完整效果。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from typing import Any, Literal
from pathlib import Path

from .db import db_transaction, get_connection
from .models import (
    SkillReleaseResponse,
    SkillProposalResponse,
    ExpertReviewResponse,
    ReplayValidationResponse,
)
from .events import append_event, get_event_hub
from ..domain import utc_now, AtomicSkill, SessionStage
from ..skills import SkillRegistry
from ..therapies import THERAPY_TO_CODE, normalize_therapy_id, therapy_code


class EvolutionValidationError(Exception):
    """技能提案或操作校验失败"""
    pass


class SkillEvolutionLab:
    def __init__(self, db_path: str | None = None, assets_dir: Path | None = None):
        self.db_path = db_path
        self.assets_dir = assets_dir or Path("assets/skills/sect")
        self.events = get_event_hub(db_path)

    def register_reviewer(self, reviewer_id: str, reviewer_name: str, registered_by: str) -> None:
        if not all(value.strip() for value in (reviewer_id, reviewer_name, registered_by)):
            raise EvolutionValidationError("Reviewer identity and registrar are required")
        conn = get_connection(self.db_path)
        try:
            try:
                with db_transaction(conn) as cur:
                    cur.execute("INSERT INTO expert_reviewers VALUES (?, ?, ?, 1)",
                                (reviewer_id.strip(), reviewer_name.strip(), registered_by.strip()))
            except sqlite3.IntegrityError as exc:
                raise EvolutionValidationError("Reviewer already registered") from exc
        finally:
            conn.close()

    def runtime_registry(self, project_root: Path, release_ids: list[str] | None = None) -> SkillRegistry:
        """Resolve active immutable overlays without modifying the source tree."""
        registry = SkillRegistry.from_project(project_root)
        releases = [self.get_release(rid) for rid in release_ids] if release_ids is not None else [r for r in self.list_releases() if r.is_active]
        for release in releases:
            if release is None:
                raise EvolutionValidationError("Pinned release not found")
            if release.tree_hash != self.compute_tree_hash(release.therapy, release.overlay_skills):
                raise EvolutionValidationError("Release source hash mismatch")
            for skill_id, overlay in release.overlay_skills.items():
                stage = SessionStage({"early": "case_conceptualization", "conceptualization": "case_conceptualization", "middle": "core_intervention", "intervention": "core_intervention", "late": "consolidation"}.get(overlay["stage"], overlay["stage"]))
                asset = THERAPY_TO_CODE[release.therapy]
                parent = registry.meta_skills.get(overlay["meta_id"]) or registry.meta_skills.get(f"psychagent:{asset}:meta:{overlay['meta_id']}")
                if not parent or parent.therapy != release.therapy or stage not in parent.stages:
                    raise EvolutionValidationError("Overlay parent must belong to the release therapy and stage")
                previous = registry.atomic_skills.get(skill_id)
                if previous and (previous.therapy != release.therapy or previous.meta_skill_id != parent.meta_skill_id):
                    raise EvolutionValidationError("Overlay cannot move skills across therapy or parent")
                data = overlay["data"]
                replacement = AtomicSkill(
                    skill_id=skill_id, name=data["name"], description=data["description"],
                    therapy=release.therapy, stages=[stage], meta_skill_id=parent.meta_skill_id,
                    when_to_use=data["timing"], triggers=data["triggers"],
                    contraindications=data.get("contraindications", []),
                    version=data.get("version", 1),
                    source=f"release:{release.release_id}",
                    paths={stage.value: f"{release.therapy} / {stage.value} / {parent.name} / {data['name']}"},
                )
                if previous:
                    paths = previous.paths
                    if "version" in data and stage.value in paths:
                        prefix = paths[stage.value].rpartition(" / ")[0]
                        paths = {**paths, stage.value: f"{prefix} / {replacement.name} [{skill_id}]"}
                    replacement = previous.model_copy(update={
                        "paths": paths,
                        "name": replacement.name, "description": replacement.description,
                        "when_to_use": replacement.when_to_use, "triggers": replacement.triggers,
                        "contraindications": data.get("contraindications", previous.contraindications),
                        "version": data.get("version", previous.version),
                        "source": replacement.source,
                    })
                registry.atomic_skills[skill_id] = replacement
        return registry

    def load_raw_skill_tree(self, therapy: str) -> dict[str, Any] | None:
        """加载流派原始只读技能树资产（支持单文件与分阶段目录）"""
        norm = normalize_therapy_id(therapy)
        asset_name = therapy_code(norm)

        # 1. 单 JSON 文件模式
        for fname in (f"{norm}.json", f"{asset_name}.json"):
            single_file = self.assets_dir / fname
            if single_file.exists():
                return json.loads(single_file.read_text(encoding="utf-8"))

        # 2. 分阶段资产目录模式 (assets/skills/sect/{bt,cbt,het,pdt,pmt})
        for dname in (asset_name, norm):
            therapy_dir = self.assets_dir / dname
            if therapy_dir.is_dir():
                stage_titles = {
                    "stage1": "概念化阶段 (Conceptualization)",
                    "stage2": "干预阶段 (Intervention)",
                    "stage3": "巩固阶段 (Consolidation)",
                }
                stages_data = {}
                total_meta = 0
                total_micro = 0
                for stage_dir in sorted(therapy_dir.iterdir()):
                    if not stage_dir.is_dir():
                        continue
                    s_name = stage_dir.name
                    meta_file = stage_dir / "meta_skills.json"
                    micro_file = stage_dir / "micro_skills.json"
                    m_meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
                    m_micro = json.loads(micro_file.read_text(encoding="utf-8")) if micro_file.exists() else {}
                    total_meta += len(m_meta)
                    total_micro += len(m_micro)
                    stages_data[s_name] = {
                        "title": stage_titles.get(s_name, s_name),
                        "meta_count": len(m_meta),
                        "micro_count": len(m_micro),
                        "meta_skills": m_meta,
                        "micro_skills": m_micro,
                    }
                return {
                    "therapy": norm,
                    "asset_name": asset_name,
                    "total_meta_count": total_meta,
                    "total_micro_count": total_micro,
                    "stages": stages_data,
                }
        return None

    def compute_tree_hash(self, therapy: str, overlay: dict[str, Any] | None = None) -> str:
        """计算原始资产加扩展层的规范化哈希"""
        norm_therapy = normalize_therapy_id(therapy)
        asset_name = therapy_code(norm_therapy)

        hasher = hashlib.sha256()
        single_file = self.assets_dir / f"{norm_therapy}.json"
        if not single_file.exists():
            single_file = self.assets_dir / f"{asset_name}.json"

        if single_file.exists():
            hasher.update(single_file.read_bytes())
        else:
            therapy_dir = self.assets_dir / asset_name
            if not therapy_dir.is_dir():
                therapy_dir = self.assets_dir / norm_therapy
            if therapy_dir.is_dir():
                for f in sorted(therapy_dir.rglob("*.json")):
                    hasher.update(f.read_bytes())
            else:
                hasher.update(b"{}")

        base_hash = hasher.hexdigest()
        overlay_str = json.dumps(overlay or {}, sort_keys=True, ensure_ascii=False)
        combined = f"{base_hash}:{hashlib.sha256(overlay_str.encode('utf-8')).hexdigest()}"
        return hashlib.sha256(combined.encode("utf-8")).hexdigest()

    def create_release(
        self,
        therapy: str,
        name: str,
        description: str,
        created_by: str,
        overlay_skills: dict[str, Any] | None = None,
        parent_release_id: str | None = None,
        set_active: bool = False,
    ) -> SkillReleaseResponse:
        norm_therapy = normalize_therapy_id(therapy)
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                release_id = self.write_release(
                    cur, norm_therapy, name, description, created_by, overlay_skills or {},
                    parent_release_id, set_active,
                )
            self.events.emit(
                "skills", "release_created",
                {"release_id": release_id, "therapy": norm_therapy, "is_active": set_active},
            )
            return self.get_release(release_id)
        finally:
            conn.close()

    def write_release(
        self, cur: sqlite3.Cursor, therapy: str, name: str, description: str,
        created_by: str, overlay_skills: dict[str, Any], parent_release_id: str | None,
        set_active: bool,
    ) -> str:
        """Insert the snapshot and update its pointer within the caller's transaction."""
        release_id = f"rel-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        cur.execute(
            """INSERT INTO skill_releases
            (release_id, therapy, name, description, tree_hash, parent_release_id,
             overlay_skills_json, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (release_id, therapy, name, description, self.compute_tree_hash(therapy, overlay_skills),
             parent_release_id, json.dumps(overlay_skills, ensure_ascii=False), created_by, now),
        )
        if set_active:
            cur.execute(
                """INSERT OR REPLACE INTO active_skill_releases
                (therapy, release_id, updated_at) VALUES (?, ?, ?)""",
                (therapy, release_id, now),
            )
        return release_id

    @staticmethod
    def _row_to_release(row: sqlite3.Row, is_active: bool) -> SkillReleaseResponse:
        return SkillReleaseResponse(
            release_id=row["release_id"],
            therapy=row["therapy"],
            name=row["name"],
            description=row["description"],
            tree_hash=row["tree_hash"],
            parent_release_id=row["parent_release_id"],
            overlay_skills=json.loads(row["overlay_skills_json"]),
            created_by=row["created_by"],
            created_at=row["created_at"],
            is_active=is_active,
        )

    @staticmethod
    def _row_to_proposal(row: sqlite3.Row) -> SkillProposalResponse:
        return SkillProposalResponse(
            proposal_id=row["proposal_id"],
            therapy=row["therapy"],
            base_release_id=row["base_release_id"],
            title=row["title"],
            target_skill_id=row["target_skill_id"],
            parent_meta_id=row["parent_meta_id"],
            stage=row["stage"],
            content=json.loads(row["content_json"]),
            status=row["status"],
            justification=row["justification"],
            author=row["author"],
            validation_summary=json.loads(row["validation_summary_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_release(self, release_id: str) -> SkillReleaseResponse | None:
        with closing(get_connection(self.db_path)) as conn:
            row = conn.execute(
                """SELECT r.*, CASE WHEN a.release_id IS NOT NULL THEN 1 ELSE 0 END AS is_active
                   FROM skill_releases r
                   LEFT JOIN active_skill_releases a
                     ON a.therapy = r.therapy AND a.release_id = r.release_id
                   WHERE r.release_id = ?""",
                (release_id,),
            ).fetchone()
            return self._row_to_release(row, bool(row["is_active"])) if row else None

    def get_active_release(self, therapy: str) -> SkillReleaseResponse | None:
        norm_therapy = normalize_therapy_id(therapy)
        with closing(get_connection(self.db_path)) as conn:
            row = conn.execute(
                """SELECT r.*
                   FROM active_skill_releases a
                   JOIN skill_releases r ON r.release_id = a.release_id
                   WHERE a.therapy = ?""",
                (norm_therapy,),
            ).fetchone()
            return self._row_to_release(row, True) if row else None

    def list_releases(self, therapy: str | None = None) -> list[SkillReleaseResponse]:
        with closing(get_connection(self.db_path)) as conn:
            base_sql = (
                "SELECT r.*, CASE WHEN a.release_id IS NOT NULL THEN 1 ELSE 0 END AS is_active "
                "FROM skill_releases r LEFT JOIN active_skill_releases a "
                "ON a.therapy = r.therapy AND a.release_id = r.release_id"
            )
            if therapy:
                norm_therapy = normalize_therapy_id(therapy)
                rows = conn.execute(
                    base_sql + " WHERE r.therapy = ? ORDER BY r.created_at DESC, r.rowid DESC",
                    (norm_therapy,),
                ).fetchall()
            else:
                rows = conn.execute(base_sql + " ORDER BY r.created_at DESC, r.rowid DESC").fetchall()
            return [self._row_to_release(r, bool(r["is_active"])) for r in rows]

    def rollback_release(self, therapy: str, target_release_id: str) -> SkillReleaseResponse:
        """回滚活动技能版本指针到指定的历史发布"""
        norm_therapy = normalize_therapy_id(therapy)
        target = self.get_release(target_release_id)
        if not target or target.therapy != norm_therapy:
            raise EvolutionValidationError("Invalid target release for rollback")

        now = utc_now()
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute(
                    """INSERT OR REPLACE INTO active_skill_releases
                    (therapy, release_id, updated_at) VALUES (?, ?, ?)""",
                    (norm_therapy, target_release_id, now),
                )
            self.events.emit(
                "skills",
                "release_rolled_back",
                {"therapy": norm_therapy, "active_release_id": target_release_id},
            )
            return self.get_release(target_release_id)
        finally:
            conn.close()

    def submit_proposal(
        self,
        therapy: str,
        base_release_id: str,
        title: str,
        target_skill_id: str | None,
        parent_meta_id: str,
        stage: str,
        content: dict[str, Any],
        justification: str,
        author: str,
    ) -> SkillProposalResponse:
        norm_therapy = normalize_therapy_id(therapy)
        # 静态结构校验
        required_fields = ["name", "description", "timing", "triggers"]
        for field in required_fields:
            if not content.get(field):
                raise EvolutionValidationError(f"Skill proposal content missing required field: {field}")

        if not justification or len(justification.strip()) < 5:
            raise EvolutionValidationError("Justification must contain at least 5 characters")

        if not author:
            raise EvolutionValidationError("Proposal author is required")

        proposal_id = f"prop-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        conn = get_connection(self.db_path)
        try:
            with db_transaction(conn) as cur:
                cur.execute(
                    """INSERT INTO skill_proposals
                    (proposal_id, therapy, base_release_id, title, target_skill_id,
                     parent_meta_id, stage, content_json, status, justification,
                     author, validation_summary_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, '{}', ?, ?)""",
                    (
                        proposal_id,
                        norm_therapy,
                        base_release_id,
                        title,
                        target_skill_id,
                        parent_meta_id,
                        stage,
                        json.dumps(content, ensure_ascii=False),
                        justification,
                        author,
                        now,
                        now,
                    ),
                )
            self.events.emit("skills", "proposal_created", {"proposal_id": proposal_id})
            return self.get_proposal(proposal_id)
        finally:
            conn.close()

    def get_proposal(self, proposal_id: str) -> SkillProposalResponse | None:
        with closing(get_connection(self.db_path)) as conn:
            row = conn.execute(
                "SELECT * FROM skill_proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
            return self._row_to_proposal(row) if row else None

    def list_proposals(self, therapy: str | None = None) -> list[SkillProposalResponse]:
        with closing(get_connection(self.db_path)) as conn:
            if therapy:
                norm_therapy = normalize_therapy_id(therapy)
                rows = conn.execute(
                    "SELECT * FROM skill_proposals WHERE therapy = ? ORDER BY created_at DESC, rowid DESC",
                    (norm_therapy,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM skill_proposals ORDER BY created_at DESC, rowid DESC"
                ).fetchall()
            return [self._row_to_proposal(r) for r in rows]

    def record_replay_validation(
        self,
        proposal_id: str,
        replay_type: Literal["fixed_context", "simulation"],
        candidate_outputs: dict[str, Any],
        baseline_outputs: dict[str, Any],
        diff_summary: str,
    ) -> ReplayValidationResponse:
        """记录固定上下文回放或独立仿真验证结果"""
        if replay_type not in {"fixed_context", "simulation"} or not candidate_outputs or not baseline_outputs or not diff_summary.strip():
            raise EvolutionValidationError("Validation requires candidate, baseline and comparison evidence")
        val_id = f"val-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with closing(get_connection(self.db_path)) as conn:
            with db_transaction(conn) as cur:
                row = cur.execute(
                    "SELECT status FROM skill_proposals WHERE proposal_id = ?", (proposal_id,)
                ).fetchone()
                if not row or row["status"] not in {"draft", "replayed", "simulated"}:
                    raise EvolutionValidationError("Proposal is not open for validation")
                if replay_type == "simulation" and row["status"] not in {"replayed", "simulated"}:
                    raise EvolutionValidationError("Fixed-context replay must precede simulation")
                cur.execute(
                    """INSERT INTO replay_validations
                    (validation_id, proposal_id, replay_type, status,
                     candidate_outputs_json, baseline_outputs_json, diff_summary, created_at)
                    VALUES (?, ?, ?, 'completed', ?, ?, ?, ?)""",
                    (
                        val_id,
                        proposal_id,
                        replay_type,
                        json.dumps(candidate_outputs, ensure_ascii=False),
                        json.dumps(baseline_outputs, ensure_ascii=False),
                        diff_summary,
                        now,
                    ),
                )
                # 已完成 simulation 验证时补录 fixed_context 不应把状态回退为 replayed
                target_status = "simulated" if (replay_type == "simulation" or row["status"] == "simulated") else "replayed"
                cur.execute(
                    "UPDATE skill_proposals SET status = ?, updated_at = ? WHERE proposal_id = ?",
                    (target_status, now, proposal_id),
                )
                append_event(
                    cur, "skills", "validation_recorded",
                    {"proposal_id": proposal_id, "replay_type": replay_type},
                )
            return ReplayValidationResponse(
                validation_id=val_id,
                proposal_id=proposal_id,
                replay_type=replay_type,
                status="completed",
                candidate_outputs=candidate_outputs,
                baseline_outputs=baseline_outputs,
                diff_summary=diff_summary,
                created_at=now,
            )

    def submit_expert_review(
        self,
        proposal_id: str,
        reviewer_id: str,
        reviewer_name: str,
        verdict: Literal["approve", "reject", "revise"],
        rationale: str,
        checklist: dict[str, bool],
    ) -> ExpertReviewResponse:
        """提交真实专家审核记录。强制作者回避原则。"""
        review_id = f"rev-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with closing(get_connection(self.db_path)) as conn:
            with db_transaction(conn) as cur:
                proposal = cur.execute(
                    "SELECT author, status FROM skill_proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if not proposal:
                    raise EvolutionValidationError("Proposal not found")
                if proposal["status"] in {"published", "rejected"}:
                    raise EvolutionValidationError(f"Cannot review a {proposal['status']} proposal")

                # 严格回避原则：作者不能审核自己的提案（优先级高于理由长度校验）
                author_norm = proposal["author"].strip().lower()
                if author_norm == reviewer_id.strip().lower() or author_norm == reviewer_name.strip().lower():
                    raise EvolutionValidationError("Author cannot review their own proposal (conflict of interest)")
                if not rationale or len(rationale.strip()) < 10:
                    raise EvolutionValidationError("Expert review rationale must be substantive (at least 10 chars)")

                if verdict == "approve":
                    if proposal["status"] != "simulated":
                        raise EvolutionValidationError("Approval requires replay and independent simulation")
                    cur.execute("SELECT reviewer_name FROM expert_reviewers WHERE reviewer_id = ? AND active = 1", (reviewer_id,))
                    registered = cur.fetchone()
                    if not registered or registered["reviewer_name"] != reviewer_name:
                        raise EvolutionValidationError("Reviewer must be registered and active")
                    if not all(checklist.get(key) is True for key in ("clinical_safety", "evidence_grounding")):
                        raise EvolutionValidationError("Required review checklist must pass")
                    cur.execute("SELECT replay_type FROM replay_validations WHERE proposal_id = ? AND status = 'completed' AND candidate_outputs_json != '{}' AND baseline_outputs_json != '{}'", (proposal_id,))
                    if {row["replay_type"] for row in cur.fetchall()} != {"fixed_context", "simulation"}:
                        raise EvolutionValidationError("Approval requires replay and independent simulation")
                cur.execute(
                    """INSERT INTO expert_reviews
                    (review_id, proposal_id, reviewer_id, reviewer_name, verdict, rationale, checklist_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        review_id,
                        proposal_id,
                        reviewer_id,
                        reviewer_name,
                        verdict,
                        rationale,
                        json.dumps(checklist, ensure_ascii=False),
                        now,
                    ),
                )
                # 更新提案状态
                if verdict == "approve":
                    new_status = "approved"
                elif verdict == "reject":
                    new_status = "rejected"
                else:
                    new_status = "draft"
                cur.execute(
                    "UPDATE skill_proposals SET status = ?, updated_at = ? WHERE proposal_id = ?",
                    (new_status, now, proposal_id),
                )
                append_event(
                    cur, "skills", "review_submitted",
                    {"proposal_id": proposal_id, "verdict": verdict, "reviewer": reviewer_name},
                )
            return ExpertReviewResponse(
                review_id=review_id,
                proposal_id=proposal_id,
                reviewer_id=reviewer_id,
                reviewer_name=reviewer_name,
                verdict=verdict,
                rationale=rationale,
                checklist=checklist,
                created_at=now,
            )

    def publish_approved_proposal(
        self,
        proposal_id: str,
        published_by: str,
        release_name: str,
    ) -> SkillReleaseResponse:
        """将已通过专家审核的提案在单事务内合并到当前活动扩展层，并发布不可变新快照"""
        now = utc_now()
        with closing(get_connection(self.db_path)) as conn:
            with db_transaction(conn) as cur:
                p_row = cur.execute(
                    "SELECT * FROM skill_proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if not p_row or p_row["status"] != "approved":
                    raise EvolutionValidationError("Only expert-approved proposals can be published")
                proposal = self._row_to_proposal(p_row)

                # 优先基于当前活动发布指针合并，避免静默覆盖并发已发布的其他技能更改
                active_row = cur.execute(
                    """SELECT r.release_id, r.overlay_skills_json
                       FROM active_skill_releases a
                       JOIN skill_releases r ON r.release_id = a.release_id
                       WHERE a.therapy = ?""",
                    (proposal.therapy,),
                ).fetchone()
                if active_row:
                    parent_release_id = active_row["release_id"]
                    current_overlay = json.loads(active_row["overlay_skills_json"])
                else:
                    base_row = cur.execute(
                        "SELECT overlay_skills_json FROM skill_releases WHERE release_id = ?",
                        (proposal.base_release_id,),
                    ).fetchone()
                    parent_release_id = proposal.base_release_id
                    current_overlay = json.loads(base_row["overlay_skills_json"]) if base_row else {}

                target_id = proposal.target_skill_id or f"overlay:{proposal.therapy}:skill:{uuid.uuid4().hex[:8]}"
                current_overlay[target_id] = {
                    "meta_id": proposal.parent_meta_id,
                    "stage": proposal.stage,
                    "data": proposal.content,
                }
                release_id = self.write_release(
                    cur,
                    proposal.therapy,
                    release_name,
                    f"Published proposal: {proposal.title}",
                    published_by,
                    current_overlay,
                    parent_release_id,
                    set_active=True,
                )
                cur.execute(
                    "UPDATE skill_proposals SET status = 'published', updated_at = ? WHERE proposal_id = ?",
                    (now, proposal_id),
                )
                append_event(
                    cur, "skills", "proposal_published",
                    {"proposal_id": proposal_id, "release_id": release_id},
                )
            return self.get_release(release_id)
