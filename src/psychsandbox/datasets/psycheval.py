from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Iterable

from ..domain import (
    AtomicSkill,
    ClientProfile,
    ClientState,
    CounselingCase,
    MetaSkill,
    SessionPlan,
    SessionStage,
    StaticTraits,
)
from ..concurrency import gather_and_drain, model_concurrency
from ..skills import SkillRegistry
from ..therapies import CODE_TO_THERAPY, normalize_therapy_id
from .profile_compiler import (
    ATOMIZER_PROMPT_VERSION,
    CONVERSION_POLICY_VERSION,
    PROFILE_SCHEMA_VERSION,
    AtomicSpan,
    PsychEvalProfileCompiler,
)
from ..evidence_text import has_semantic_content
from .progress import ConversionProgress


PSYCHEVAL_REPOSITORY = "https://github.com/ECNU-ICALK/PsychEval.git"
PSYCHEVAL_REVISION = "e04df535749e5bca76fcc45d9a85f3f46a082d91"


def _contains_unnegated_term(text: str, terms: tuple[str, ...]) -> bool:
    """Recognize local negation in symptom lists; not a clinical classifier.

    Negation spans only short modifiers and coordinated symptom words. Clause
    boundaries and contrast words prevent it from masking later affirmations.
    """
    symptoms = "焦虑|紧张|担心|失眠|抑郁|低落|无力|疲惫"
    negation = re.compile(
        rf"(?:没有|否认|未见|未出现|未|无|不再|并不|不)"
        rf"(?:(?:出现|感到|觉得|感觉|明显|任何|的|了|症状|也|和|及|、|\s)|(?:{symptoms}))*$"
    )
    for term in terms:
        for match in re.finditer(re.escape(term), text):
            prefix = re.split(r"[。！？；，\n]|但是|但|然而|不过", text[:match.start()])[-1]
            if re.search(r"(?:不是|并非|不能说)(?:没有|不).*?$", prefix):
                return True
            if not negation.search(prefix):
                return True
    return False


def fetch_psycheval(destination: Path, revision: str = PSYCHEVAL_REVISION) -> Path:
    """Fetch the five supported therapy datasets and evaluation prompts."""

    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not (destination / ".git").exists():
        subprocess.run(
            [
                "git",
                "clone",
                "--filter=blob:none",
                "--sparse",
                PSYCHEVAL_REPOSITORY,
                str(destination),
            ],
            check=True,
        )
    subprocess.run(
        [
            "git", "-C", str(destination), "sparse-checkout", "set",
            "data/bt", "data/cbt", "data/het", "data/pdt", "data/pmt",
            "eval/prompts_cn",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(destination), "checkout", "--detach", revision],
        check=True,
    )
    return destination


class PsychEvalAdapter:
    def __init__(
        self,
        revision: str = PSYCHEVAL_REVISION,
        *,
        therapy_code: str = "cbt",
        source_name: str = "PsychEval",
    ):
        if therapy_code not in CODE_TO_THERAPY:
            supported = ", ".join(sorted(CODE_TO_THERAPY))
            raise ValueError(
                f"Unsupported raw therapy {therapy_code!r}; supported: {supported}"
            )
        self.revision = revision
        self.therapy_code = therapy_code
        self.therapy_id = CODE_TO_THERAPY[therapy_code]
        self.source_name = source_name

    def convert_case(
        self,
        raw: dict[str, Any],
        source_path: str = "",
        *,
        free_text_spans: dict[str, list[AtomicSpan]] | None = None,
    ) -> CounselingCase:
        client_id = str(raw["client_id"])
        case_id = f"psycheval-{self.therapy_code}-{client_id.zfill(3)}"
        info = raw["client_info"]
        static = info.get("static_traits", {})
        plans = self._session_plans(raw)
        compiled = PsychEvalProfileCompiler().compile(
            case_id=case_id,
            info=info,
            therapy_code=self.therapy_code,
            plans=plans,
            free_text_spans=free_text_spans,
        )
        reference_sessions = raw.get("sessions", [])
        profile = ClientProfile(
            client_id=client_id,
            static_traits=StaticTraits(
                name=str(static.get("name", "")),
                age=str(static.get("age", "")),
                gender=str(static.get("gender", "")),
                occupation=str(static.get("occupation", "")),
                educational_background=str(static.get("educational_background", "")),
                marital_status=str(static.get("marital_status", "")),
                family_status=str(static.get("family_status", "")),
                social_status=str(static.get("social_status", "")),
                medical_history=str(static.get("medical_history", "")),
                language_features=str(static.get("language_features", "")),
            ),
            main_problem=str(info.get("main_problem", "")),
            topic=str(info.get("topic", "")),
            core_demands=str(info.get("core_demands", "")),
            growth_experiences=[str(item) for item in info.get("growth_experiences", [])],
            formulation_5ps=compiled.formulation_5ps,
            theory={
                self.therapy_code: {
                    key: value
                    for key, value in info.items()
                    if key
                    not in {
                        "static_traits",
                        "main_problem",
                        "topic",
                        "core_demands",
                        "growth_experiences",
                    }
                },
                "_source_path": source_path,
                "_profile_schema_version": PROFILE_SCHEMA_VERSION,
            },
            evidence_nodes=compiled.evidence_nodes,
            disclosure_items=compiled.disclosure_items,
            interaction_prior=compiled.interaction_prior,
            expression_style=compiled.expression_style,
            initial_state=self._initial_state(info),
        )
        return CounselingCase(
            case_id=case_id,
            therapy=self.therapy_id,
            profile=profile,
            global_plan=plans,
            reference_sessions=reference_sessions,
            source=self.source_name,
            source_revision=self.revision,
        )

    def extract_skills(
        self, raw_cases: Iterable[dict[str, Any]]
    ) -> SkillRegistry:
        meta: dict[str, MetaSkill] = {}
        atomic: dict[str, AtomicSkill] = {}
        for raw in raw_cases:
            for session in raw.get("sessions", []):
                stage = _map_stage(
                    session.get("session_goals", {}).get("overall_stage", "")
                )
                for bundle in session.get("suggest_skills", []):
                    meta_text = str(bundle.get("meta_skill", "")).strip()
                    meta_name = meta_text.split(":", 1)[0] or "未命名元技能"
                    meta_id = _derived_meta_id(meta_text)
                    meta.setdefault(
                        meta_id,
                        MetaSkill(
                            meta_skill_id=meta_id,
                            name=meta_name,
                            description=meta_text,
                            therapy=self.therapy_id,
                            stages=[stage],
                            source="PsychEval",
                        ),
                    )
                    if stage not in meta[meta_id].stages:
                        meta[meta_id].stages.append(stage)
                    for item in bundle.get("micro_skills", []):
                        skill_id = str(item.get("skill_id", "")).strip()
                        if not skill_id:
                            continue
                        candidate = AtomicSkill(
                            skill_id=skill_id,
                            name=str(item.get("skill_name", "")),
                            description=str(item.get("skill_description", "")),
                            therapy=self.therapy_id,
                            stages=[stage],
                            meta_skill_id=meta_id,
                            when_to_use=str(item.get("when_to_use", "")),
                            triggers=_trigger_phrases(str(item.get("trigger", ""))),
                            intervention_type=_intervention_type(
                                str(item.get("skill_name", "")),
                                str(item.get("skill_description", "")),
                            ),
                            source="PsychEval",
                        )
                        if skill_id not in atomic:
                            atomic[skill_id] = candidate
                        elif stage not in atomic[skill_id].stages:
                            atomic[skill_id].stages.append(stage)
        return SkillRegistry(list(meta.values()), list(atomic.values()))

    def _session_plans(self, raw: dict[str, Any]) -> list[SessionPlan]:
        plans: list[SessionPlan] = []
        for session in raw.get("sessions", []):
            index = int(session.get("session_number", len(plans) + 1))
            goals = session.get("session_goals", {})
            focus = goals.get("session_focus", {})
            objectives = focus.get("objective", [])
            if isinstance(objectives, str):
                objectives = [objectives]
            content = _global_content(raw.get("global_plan", []), index)
            suggested = session.get("suggest_skills", [])
            target_atomic = [
                str(skill.get("skill_id"))
                for bundle in suggested
                for skill in bundle.get("micro_skills", [])
                if skill.get("skill_id") is not None
            ]
            target_meta = [
                _derived_meta_id(str(bundle.get("meta_skill", "")))
                for bundle in suggested
            ]
            plans.append(
                SessionPlan(
                    session_index=index,
                    therapy=self.therapy_id,
                    stage=_map_stage(goals.get("overall_stage", "")),
                    objectives=[str(item) for item in objectives],
                    persona_links=[str(item) for item in content.get("persona_links", [])],
                    case_materials=[
                        str(item)
                        for item in content.get(
                            "case_material",
                            content.get("case_materials", []),
                        )
                    ],
                    target_meta_skill_ids=list(dict.fromkeys(target_meta)),
                    target_atomic_skill_ids=list(dict.fromkeys(target_atomic)),
                    forbidden_actions=[
                        "医学诊断",
                        "使用未披露档案",
                        "危机时继续普通干预",
                    ],
                )
            )
        return plans
    @staticmethod
    def _initial_state(info: dict[str, Any]) -> ClientState:
        texts = [
            str(value or "")
            for value in (
                info.get("main_problem", ""),
                info.get("core_demands", ""),
                info.get("static_traits", {}).get("medical_history", ""),
            )
        ]
        anxious = any(_contains_unnegated_term(text, ("焦虑", "紧张", "担心", "失眠")) for text in texts)
        depressed = any(_contains_unnegated_term(text, ("抑郁", "低落", "无力", "疲惫")) for text in texts)
        return ClientState(
            valence=0.28 if depressed else 0.38,
            arousal=0.7 if anxious else 0.56,
            distress=0.72 if anxious or depressed else 0.6,
            trust=0.25,
            resistance=0.4,
            hope=0.4 if str(info.get("core_demands", "")).strip() else 0.32,
        )

def convert_psycheval(
    source_dir: Path,
    output_dir: Path,
    *,
    therapy: str = "cbt",
    revision: str = PSYCHEVAL_REVISION,
    free_text_spans_by_case: dict[str, dict[str, list[AtomicSpan]]] | None = None,
    atomizer: str = "rules",
    atomization_audit: dict[str, int] | None = None,
    atomizer_model: str | None = None,
    progress_callback: Callable[[ConversionProgress], None] | None = None,
    _raw_cases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if therapy not in CODE_TO_THERAPY:
        supported = ", ".join(sorted(CODE_TO_THERAPY))
        raise ValueError(f"Unsupported therapy {therapy!r}; supported: {supported}")
    source = source_dir / "data" / therapy
    files = sorted(
        (path for path in source.glob("*.json") if path.stem.isdigit()),
        key=lambda path: int(path.stem),
    )
    if not files:
        raise FileNotFoundError(f"No PsychEval files found under {source}")
    adapter = PsychEvalAdapter(revision, therapy_code=therapy)
    raw_cases = _raw_cases if _raw_cases is not None else [
        json.loads(path.read_text(encoding="utf-8"))
        for path in files
    ]
    started = time.monotonic()
    def report(completed: int) -> None:
        if progress_callback:
            progress_callback(ConversionProgress(
                therapy, "compile", completed, len(files), time.monotonic() - started,
            ))
    report(0)
    output_dir.mkdir(parents=True, exist_ok=True)
    split_counts = {"train": 0, "validation": 0, "test": 0}
    with ExitStack() as stack:
        handles = {
            name: stack.enter_context((output_dir / f"{name}.jsonl").open("w", encoding="utf-8"))
            for name in split_counts
        }
        all_handle = stack.enter_context((output_dir / "all.jsonl").open("w", encoding="utf-8"))
        for index, (raw, path) in enumerate(zip(raw_cases, files, strict=True), 1):
            case = adapter.convert_case(
                raw,
                str(path.relative_to(source_dir)),
                free_text_spans=(free_text_spans_by_case or {}).get(str(raw["client_id"])),
            )
            line = case.model_dump_json()
            split = _case_split(case.case_id)
            handles[split].write(line + "\n")
            all_handle.write(line + "\n")
            split_counts[split] += 1
            report(index)
    registry = adapter.extract_skills(raw_cases)
    registry.save(output_dir / "skills.json")
    manifest = {
        "source": PSYCHEVAL_REPOSITORY,
        "revision": revision,
        "license": "CC BY-NC 4.0",
        "therapy": therapy,
        "case_count": len(raw_cases),
        "meta_skill_count": len(registry.meta_skills),
        "atomic_skill_count": len(registry.atomic_skills),
        "split_counts": split_counts,
        "source_digest": _files_digest(files),
        "profile_schema_version": PROFILE_SCHEMA_VERSION,
        "atomizer": atomizer,
        "atomizer_prompt_version": (
            ATOMIZER_PROMPT_VERSION if atomizer == "extractive" else None
        ),
        "atomizer_model": atomizer_model,
        "conversion_policy_version": CONVERSION_POLICY_VERSION,
        "atomization_audit": atomization_audit or {
            "cache_hits": 0,
            "fallbacks": 0,
            "validation_failures": 0,
        },
    }
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


async def convert_psycheval_extractive(
    source_dir: Path,
    output_dir: Path,
    *,
    therapy: str,
    gateway,
    revision: str = PSYCHEVAL_REVISION,
    cache_dir: Path | None = None,
    temperature: float = 0.0,
    concurrency: int | None = None,
    extraction_slots: asyncio.Semaphore | None = None,
    progress_callback: Callable[[ConversionProgress], None] | None = None,
) -> dict[str, Any]:
    """Atomize growth, language features and core demands before conversion."""

    from .atomizer import ExtractiveAtomizer

    if concurrency is not None and (type(concurrency) is not int or not 1 <= concurrency <= 32):
        raise ValueError("conversion concurrency must be an integer from 1 to 32")
    concurrency = model_concurrency(concurrency)
    slots = extraction_slots or asyncio.Semaphore(concurrency)
    if therapy not in CODE_TO_THERAPY:
        raise ValueError(f"Unsupported therapy {therapy!r}")

    source = source_dir / "data" / therapy
    files = sorted(
        (path for path in source.glob("*.json") if path.stem.isdigit()),
        key=lambda path: int(path.stem),
    )
    atomizer = ExtractiveAtomizer(gateway, cache_dir or output_dir / ".profile-cache", temperature)
    source_digest = _files_digest(files)
    raw_by_path = {
        path: json.loads(path.read_text(encoding="utf-8")) for path in files
    }

    def sources_for(raw: dict[str, Any]) -> list[tuple[str, str, str]]:
        info = raw.get("client_info", {})
        values = [
            (f"client_info.growth_experiences[{index}]", str(value).strip(), "growth")
            for index, value in enumerate(info.get("growth_experiences", []) or [])
        ]
        values.extend([
            ("client_info.static_traits.language_features", str(info.get("static_traits", {}).get("language_features", "")).strip(), "language"),
            ("client_info.core_demands", str(info.get("core_demands", "")).strip(), "core_demands"),
        ])
        for field in ("family_status", "social_status", "medical_history"):
            values.append((
                f"client_info.static_traits.{field}",
                str(info.get("static_traits", {}).get(field, "")).strip(),
                "five_ps",
            ))
        return [item for item in values if item[1]]

    sources_by_path = {path: sources_for(raw) for path, raw in raw_by_path.items()}
    # One request for each distinct input, shared by pilot and full conversion.
    # Therapy-specific atomizers/cache directories keep the namespaces separate.
    resolved = {}

    async def extract(paths: list[Path], phase: str):
        jobs = [(path, *entry) for path in paths for entry in sources_by_path[path]]
        grouped = {}
        for index, (_, source_path, text, purpose) in enumerate(jobs):
            grouped.setdefault((source_path, text, purpose), []).append(index)
        results = [None] * len(jobs)
        counts = {"completed": 0, "cache_hits": 0, "reused": 0, "fallbacks": 0, "skipped": 0}
        started = time.monotonic()

        def report():
            if progress_callback:
                progress_callback(ConversionProgress(
                    therapy, phase, total=len(jobs), elapsed=time.monotonic() - started, **counts,
                ))

        def finish(key, reused: bool):
            spans, audit = resolved[key]
            for offset, index in enumerate(grouped[key]):
                item_audit = audit
                if reused or offset > 0:
                    item_audit = audit.model_copy(update={"cache_hit": False, "reused": True})
                results[index] = (jobs[index], spans, item_audit)
                counts["completed"] += 1
                counts["cache_hits"] += int(item_audit.cache_hit)
                counts["reused"] += int(item_audit.reused)
                counts["fallbacks"] += int(item_audit.fallback)
                counts["skipped"] += int(item_audit.skipped)
            report()

        report()
        pending = []
        for key in grouped:
            if key in resolved:
                finish(key, reused=True)
            else:
                pending.append(key)
        inputs = iter(pending)

        async def worker():
            for key in inputs:
                source_path, text, purpose = key
                async with slots:
                    resolved[key] = await atomizer.atomize(
                        source_path=source_path, source_text=text, purpose=purpose,
                    )
                finish(key, reused=False)

        await gather_and_drain(
            worker() for _ in range(min(concurrency, len(pending)))
        )
        return results

    lengths = sorted(
        (
            sum(len(text) for _, text, purpose in sources_by_path[path] if purpose == "growth"),
            path,
        )
        for path, raw in raw_by_path.items()
    )
    if not lengths:
        raise FileNotFoundError(f"No PsychEval files found under {source}")
    pilot_paths = list(dict.fromkeys([
        lengths[0][1], lengths[len(lengths) // 2][1], lengths[-1][1]
    ]))
    remaining = [path for _, path in lengths if path not in pilot_paths]
    pilot_paths.extend(random.Random(42).sample(remaining, k=min(2, len(remaining))))
    pilot_results = await extract(pilot_paths, "pilot")
    pilot_total = len(pilot_results)
    pilot_fallbacks = sum(int(result[2].fallback) for result in pilot_results)
    pilot_failure_reasons: dict[str, int] = {}
    for (_, source_path, _, purpose), _, item_audit in pilot_results:
        if item_audit.fallback:
            detail = item_audit.reason or "unknown atomizer failure"
            reason = f"{source_path} [{purpose}]: {detail}"
            pilot_failure_reasons[reason] = pilot_failure_reasons.get(reason, 0) + 1
    if pilot_total and pilot_fallbacks / pilot_total > 0.05:
        reasons = sorted(
            pilot_failure_reasons.items(), key=lambda item: (-item[1], item[0])
        )[:3]
        reason_summary = "; ".join(
            f"{count}x {reason}" for reason, count in reasons
        )
        raise RuntimeError(
            f"{therapy} pilot fallback ratio {pilot_fallbacks}/{pilot_total} exceeds 5%; "
            f"reasons: {reason_summary}"
        )

    spans_by_case: dict[str, dict[str, list[AtomicSpan]]] = {}
    audit = {
        "pilot_cases": [str(raw_by_path[path]["client_id"]) for path in pilot_paths],
        "pilot_items": pilot_total,
        "pilot_fallbacks": pilot_fallbacks,
        "pilot_cache_hits": sum(int(result[2].cache_hit) for result in pilot_results),
        "cache_hits": 0,
        "reused": 0,
        "skipped": 0,
        "fallbacks": 0,
        "validation_failures": 0,
        "needs_review": 0,
    }
    audit_records: list[dict[str, Any]] = []
    for (path, source_path, _, purpose), spans, item_audit in await extract(files, "extract"):
        raw = raw_by_path[path]
        spans_by_case.setdefault(str(raw["client_id"]), {})[source_path] = spans
        for counter, field in (
            ("cache_hits", "cache_hit"), ("reused", "reused"), ("skipped", "skipped"),
            ("fallbacks", "fallback"), ("validation_failures", "validation_failed"),
            ("needs_review", "needs_review"),
        ):
            audit[counter] += int(getattr(item_audit, field))
        audit_records.append({
            "client_id": str(raw["client_id"]),
            "source_path": source_path,
            "purpose": purpose,
            "spans": [
                {
                    "start": span.start,
                    "end": span.end,
                    "text": span.text,
                    "kind": span.kind,
                    "trust_tier": span.trust_tier.value,
                    "five_ps_roles": list(span.five_ps_roles),
                    "needs_review": span.needs_review,
                }
                for span in spans
            ],
            **item_audit.model_dump(mode="json"),
        })
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "atomization_audit.jsonl").write_text(
        "".join(
            json.dumps(item, ensure_ascii=False) + "\n" for item in audit_records
        ),
        encoding="utf-8",
    )
    models = getattr(gateway, "models", {})
    manifest = convert_psycheval(
        source_dir,
        output_dir,
        therapy=therapy,
        revision=revision,
        free_text_spans_by_case=spans_by_case,
        atomizer="extractive",
        atomization_audit=audit,
        atomizer_model=models.get(
            "profile", getattr(gateway, "provider_name", "unknown")
        ),
        progress_callback=progress_callback,
        _raw_cases=list(raw_by_path.values()),
    )
    if manifest["source_digest"] != source_digest:
        raise RuntimeError(f"PsychEval {therapy} source changed during conversion; retry with stable source files.")
    return manifest


def merge_therapy_conversions(
    output_dir: Path, manifests: list[dict[str, Any]]
) -> dict[str, Any]:
    """Merge isolated therapy outputs without merging their skill namespaces."""

    output_dir.mkdir(parents=True, exist_ok=True)
    split_counts = {"train": 0, "validation": 0, "test": 0}
    for split in (*split_counts, "all"):
        target = output_dir / f"{split}.jsonl"
        with target.open("w", encoding="utf-8") as writer:
            for manifest in manifests:
                source = (
                    output_dir / "by_therapy" / manifest["therapy"] / f"{split}.jsonl"
                )
                if source.exists():
                    writer.write(source.read_text(encoding="utf-8"))
    for manifest in manifests:
        for split, count in manifest["split_counts"].items():
            split_counts[split] += count
    therapy_counts = {item["therapy"]: item["case_count"] for item in manifests}
    expected_counts = {"bt": 43, "cbt": 148, "het": 50, "pdt": 50, "pmt": 50}
    if therapy_counts != expected_counts:
        raise RuntimeError(f"Unexpected PsychEval therapy counts: {therapy_counts}")
    coverage_counts = {status: 0 for status in ("supported", "source_absent", "uncertain")}
    case_rows = [
        CounselingCase.model_validate_json(line)
        for line in (output_dir / "all.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for case in case_rows:
        evidence_ids = {node.evidence_id for node in case.profile.evidence_nodes}
        for item in (
            case.profile.formulation_5ps.presenting_problem
            + case.profile.formulation_5ps.predisposing_factors
            + case.profile.formulation_5ps.precipitating_factors
            + case.profile.formulation_5ps.perpetuating_factors
            + case.profile.formulation_5ps.protective_factors
        ):
            if not item.source_ids or not set(item.source_ids).issubset(evidence_ids):
                raise RuntimeError(f"Illegal 5Ps source ID in {case.case_id}")
            if item.derivation.value == "model_hypothesis":
                raise RuntimeError(f"Model hypothesis entered 5Ps facts in {case.case_id}")
        for coverage in case.profile.formulation_5ps.coverage.values():
            coverage_counts[coverage.status.value] += 1
            if not set(coverage.source_ids).issubset(evidence_ids):
                raise RuntimeError(f"Illegal 5Ps coverage source ID in {case.case_id}")
    atomization_totals = {
        key: sum(int(item.get("atomization_audit", {}).get(key, 0)) for item in manifests)
        for key in ("pilot_items", "pilot_fallbacks", "pilot_cache_hits", "cache_hits", "reused", "skipped", "fallbacks", "validation_failures", "needs_review")
    }
    combined = {
        "source": PSYCHEVAL_REPOSITORY,
        "revision": PSYCHEVAL_REVISION,
        "license": "CC BY-NC 4.0",
        "therapy": "all",
        "therapies": {item["therapy"]: item for item in manifests},
        "case_count": sum(item["case_count"] for item in manifests),
        "therapy_counts": therapy_counts,
        "split_counts": split_counts,
        "profile_schema_version": PROFILE_SCHEMA_VERSION,
        "source_digest": hashlib.sha256(
            "\0".join(item["source_digest"] for item in manifests).encode("utf-8")
        ).hexdigest(),
        "atomizer": (
            "extractive" if all(item.get("atomizer") == "extractive" for item in manifests)
            else "mixed"
        ),
        "atomizer_prompt_version": (
            ATOMIZER_PROMPT_VERSION
            if all(item.get("atomizer_prompt_version") == ATOMIZER_PROMPT_VERSION for item in manifests)
            else None
        ),
        "atomizer_model": next((item.get("atomizer_model") for item in manifests if item.get("atomizer_model")), None),
        "atomization_audit": atomization_totals,
        "conversion_policy_version": (
            CONVERSION_POLICY_VERSION
            if all(item.get("conversion_policy_version") == CONVERSION_POLICY_VERSION for item in manifests)
            else None
        ),
        "five_ps_coverage": coverage_counts,
    }
    (output_dir / "manifest.json").write_text(
        json.dumps(combined, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / "compilation_audit.json").write_text(
        json.dumps(
            {
                "case_count": len(case_rows),
                "therapy_counts": therapy_counts,
                "profile_schema_version": PROFILE_SCHEMA_VERSION,
                "atomization": atomization_totals,
                "five_ps_coverage": coverage_counts,
                "accepted_model_hypotheses": 0,
                "invalid_source_ids": 0,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return combined


class CaseRepository:
    def __init__(
        self,
        processed_dir: Path,
        raw_data_dir: Path | None = None,
        *,
        retain_profiles: bool = True,
    ):
        self.processed_dir = processed_dir
        if raw_data_dir is None and processed_dir.parent.name == "processed":
            candidate = processed_dir.parent.parent
            if any((candidate / code).is_dir() for code in CODE_TO_THERAPY):
                raw_data_dir = candidate
        self.raw_data_dir = raw_data_dir
        self._index: dict[str, CounselingCase] | None = None
        self._verified_rows: dict[bytes, str] = {}
        self._retain_profiles = retain_profiles

    @classmethod
    def from_project(cls, project_root: Path) -> "CaseRepository":
        """Create a repository using the checkout's canonical resource layout."""
        return cls(
            project_root / "data" / "processed" / "psycheval",
            raw_data_dir=project_root / "data",
        )

    def list(self, therapy: str | None = None) -> list[CounselingCase]:
        self._ensure_index()
        assert self._index is not None
        normalized_therapy = normalize_therapy_id(therapy) if therapy else None
        return sorted(
            [
                item
                for item in self._index.values()
                if normalized_therapy is None or item.therapy == normalized_therapy
            ],
            key=lambda item: item.case_id,
        )

    def get(self, case_id: str) -> CounselingCase:
        if self._retain_profiles:
            self._ensure_index()
            assert self._index is not None
            index = self._index
        else:
            # A worker serves independent runs. Recheck sources on each job and
            # construct a fresh instance of the requested case only.
            index = self._load_index(only=case_id)
        if case_id in index:
            return index[case_id]
        available = ", ".join(sorted(index or self._verified_rows.values())[:10])
        raise FileNotFoundError(f"Unknown case {case_id!r}; examples: {available}")

    def _ensure_index(self) -> None:
        if self._index is None:
            self._index = self._load_index()

    def _load_index(self, *, only: str | None = None) -> dict[str, CounselingCase]:
        manifest_path = self.processed_dir / "manifest.json"
        path = self.processed_dir / "all.jsonl"
        if not manifest_path.exists() or not path.exists():
            raise RuntimeError(
                "PsychEval schema-v4 processed data is required; run "
                "`psych-sandbox data convert --therapy all --atomizer extractive`."
            )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or str(manifest.get("profile_schema_version")) != PROFILE_SCHEMA_VERSION
            or int(manifest.get("case_count", 0)) != 341
            or manifest.get("atomizer") != "extractive"
            or manifest.get("atomizer_prompt_version") != ATOMIZER_PROMPT_VERSION
            or manifest.get("conversion_policy_version") != CONVERSION_POLICY_VERSION
            or not manifest.get("atomizer_model")
        ):
            raise RuntimeError(
                "PsychEval schema-v4 processed data is required; stale processed "
                "data is never upgraded or combined with raw cases at runtime."
            )
        therapies = manifest.get("therapies")
        if not isinstance(therapies, dict) or set(therapies) != set(CODE_TO_THERAPY):
            raise RuntimeError("Processed PsychEval manifest must describe all five therapies.")
        expected_counts = {"bt": 43, "cbt": 148, "het": 50, "pdt": 50, "pmt": 50}
        if manifest.get("therapy_counts") != expected_counts:
            raise RuntimeError("Processed PsychEval manifest has invalid therapy counts.")
        if self.raw_data_dir is not None:
            for therapy, item in therapies.items():
                files = sorted(
                    (
                        path for path in (self.raw_data_dir / "data" / therapy).glob("*.json")
                        if path.stem.isdigit()
                    ),
                    key=lambda candidate: int(candidate.stem),
                )
                if not files:
                    files = sorted(
                        (
                            path for path in (self.raw_data_dir / therapy).glob("*.json")
                            if path.stem.isdigit()
                        ),
                        key=lambda candidate: int(candidate.stem),
                    )
                if not files or not isinstance(item, dict) or item.get("source_digest") != _files_digest(files):
                    raise RuntimeError(
                        f"Processed PsychEval source digest mismatch for {therapy}; "
                        "run explicit data convert."
                    )
        loaded: dict[str, CounselingCase] = {}
        verified: dict[bytes, str] = {}
        ids: set[str] = set()
        with path.open("rb") as handle:
            for line in handle:
                if not line.strip():
                    continue
                # Only byte-identical, previously validated rows may skip
                # Pydantic. Never cache mutable profiles or skip the requested row.
                digest = hashlib.sha256(line).digest() if only is not None else None
                case_id = self._verified_rows.get(digest) if digest is not None else None
                if case_id is None or case_id == only:
                    case = self._validate_case(line)
                    case_id = case.case_id
                    if only is None or case_id == only:
                        loaded[case_id] = case
                if digest is not None:
                    verified[digest] = case_id
                if case_id in ids:
                    raise RuntimeError(f"Duplicate processed case id: {case_id}")
                ids.add(case_id)
        if len(ids) != 341:
            raise RuntimeError(
                f"PsychEval schema-v4 processed data expected 341 cases; "
                f"found {len(ids)}."
            )
        actual_counts = {
            therapy: sum(case_id.startswith(f"psycheval-{therapy}-") for case_id in ids)
            for therapy in CODE_TO_THERAPY
        }
        if actual_counts != expected_counts:
            raise RuntimeError(f"Processed PsychEval case distribution is invalid: {actual_counts}")
        if only is not None:
            self._verified_rows = verified
        return loaded

    @staticmethod
    def _validate_case(line: bytes) -> CounselingCase:
        payload = json.loads(line)
        raw_profile = payload.get("profile") if isinstance(payload, dict) else None
        if (
            not isinstance(raw_profile, dict)
            or raw_profile.get("schema_version") != PROFILE_SCHEMA_VERSION
            or "hidden_facts" in raw_profile
        ):
            raise RuntimeError(
                "Processed case is not a strict schema-v4 profile."
            )
        case = CounselingCase.model_validate(payload)
        if any(not has_semantic_content(n.source_text) for n in case.profile.evidence_nodes) or any(
            not has_semantic_content(d.content) for d in case.profile.disclosure_items
        ):
            raise RuntimeError(
                "Processed case contains punctuation-only evidence; run explicit "
                "scripts/clean_punctuation_evidence.py --apply or data convert."
            )
        return case


def _map_stage(text: str) -> SessionStage:
    lowered = text.lower()
    if any(term in lowered for term in ["核心", "干预", "intervention"]):
        return SessionStage.INTERVENTION
    if any(term in lowered for term in ["巩固", "结束", "consolidation", "termination"]):
        return SessionStage.CONSOLIDATION
    return SessionStage.CONCEPTUALIZATION


def _global_content(global_plan: list[dict[str, Any]], session_index: int) -> dict[str, Any]:
    key = f"第{session_index}次_session_content"
    for stage in global_plan:
        content = stage.get("content", {})
        if key in content:
            return content[key]
    return {}


def _derived_meta_id(text: str) -> str:
    return "psycheval:meta:" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _trigger_phrases(text: str) -> list[str]:
    parts = [
        part.strip()
        for part in text.replace("；", "，").replace("。", "，").split("，")
        if part.strip()
    ]
    return parts[:8]


def _intervention_type(name: str, description: str) -> str:
    text = name + description
    mapping = [
        ("共情", "empathic_reflection"),
        ("开放", "open_question"),
        ("澄清", "clarification"),
        ("苏格拉底", "socratic_question"),
        ("认知", "cognitive_restructuring"),
        ("作业", "behavioral_suggestion"),
        ("总结", "session_summary"),
        ("正常化", "normalization"),
        ("情绪", "emotion_labeling"),
    ]
    return next((value for term, value in mapping if term in text), "supportive_exploration")


def _case_split(case_id: str) -> str:
    value = int(hashlib.sha256(case_id.encode()).hexdigest()[:8], 16) % 100
    if value < 70:
        return "train"
    if value < 85:
        return "validation"
    return "test"


def _files_digest(files: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
