"""PsychEval 数据集转换、边界保护与原子化性能流水线测试。"""

from __future__ import annotations

import pytest
import json
from psychsandbox.datasets.psycheval import (
    CaseRepository,
    PsychEvalAdapter,
    _case_split,
    _files_digest,
    convert_psycheval,
)
from psychsandbox.datasets.profile_compiler import ATOMIZER_PROMPT_VERSION, CONVERSION_POLICY_VERSION
from psychsandbox.runtime import DisclosureGate
import asyncio
from psychsandbox.datasets.profile_compiler import AtomicSpan, PsychEvalProfileCompiler
from psychsandbox.datasets.psycheval import PsychEvalAdapter
from psychsandbox.domain import ClientState, TrustTier
from psychsandbox.runtime.disclosure import DisclosureGate
import io
from pathlib import Path
import shutil
from psychsandbox import cli
from psychsandbox.datasets import CaseRepository, ConversionProgress, convert_psycheval_extractive
from psychsandbox.datasets.atomizer import ExtractiveAtomizer
from tests.conversion_gateway import ConversionGateway


# --- 来自 test_dataset.py ---
def test_repository_rejects_stale_processed_without_raw_fallback(tmp_path):
    processed = tmp_path / "processed"
    processed.mkdir()
    (processed / "manifest.json").write_text(
        '{"profile_schema_version":"3","case_count":148}', encoding="utf-8"
    )
    (processed / "all.jsonl").write_text("", encoding="utf-8")

    repository = CaseRepository(processed, raw_data_dir=tmp_path / "raw")

    with pytest.raises(RuntimeError, match="schema-v4"):
        repository.list()


THERAPY_COUNTS = {"bt": 43, "cbt": 148, "het": 50, "pdt": 50, "pmt": 50}


def _valid_manifest(root):
    return {
        "profile_schema_version": "4",
        "case_count": 341,
        "atomizer": "extractive",
        "atomizer_prompt_version": ATOMIZER_PROMPT_VERSION,
        "atomizer_model": "test-model",
        "conversion_policy_version": CONVERSION_POLICY_VERSION,
        "therapy_counts": THERAPY_COUNTS.copy(),
        "therapies": {
            therapy: {
                "source_digest": _files_digest(sorted(
                    (root / "data" / therapy).glob("*.json"),
                    key=lambda path: int(path.stem),
                ))
            }
            for therapy in THERAPY_COUNTS
        },
    }


def test_worker_revalidates_selected_and_changed_rows_without_retaining_profiles(root, tmp_path, monkeypatch):
    from types import SimpleNamespace

    manifest = _valid_manifest(root)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    rows = [
        json.dumps({"case_id": f"psycheval-{code}-{i:03d}"})
        for code, count in manifest["therapy_counts"].items() for i in range(1, count + 1)
    ]
    cases = tmp_path / "all.jsonl"
    cases.write_text("\n".join(rows), encoding="utf-8")
    repo = CaseRepository(tmp_path, retain_profiles=False)
    validated = []

    def validate(line):
        row = json.loads(line)
        if row.get("invalid"):
            raise RuntimeError("changed row failed validation")
        validated.append(row["case_id"])
        return SimpleNamespace(**row)

    monkeypatch.setattr(repo, "_validate_case", validate)
    first = repo.get("psycheval-bt-001")
    assert len(validated) == 341
    first.case_id = "mutated"
    assert repo.get("psycheval-bt-001").case_id == "psycheval-bt-001"
    assert repo.get("psycheval-pmt-050").case_id == "psycheval-pmt-050"
    assert validated[341:] == ["psycheval-bt-001", "psycheval-pmt-050"]
    rows[-1] = json.dumps({"invalid": True})
    cases.write_text("\n".join(rows), encoding="utf-8")
    with pytest.raises(RuntimeError, match="changed row"):
        repo.get("psycheval-bt-001")
    manifest["therapy_counts"]["bt"] = 42
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="therapy counts"):
        repo.get("psycheval-bt-001")


def test_repository_rejects_hidden_fact_record_even_with_current_manifest(root, tmp_path):
    processed = tmp_path / "processed"
    processed.mkdir()
    (processed / "manifest.json").write_text(
        json.dumps(_valid_manifest(root)), encoding="utf-8"
    )
    (processed / "all.jsonl").write_text(
        json.dumps({"profile": {"schema_version": "4", "hidden_facts": []}}) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="strict schema-v4"):
        CaseRepository(processed, raw_data_dir=root).list()


def test_repository_rejects_source_digest_mismatch(root, tmp_path):
    processed = tmp_path / "processed"
    processed.mkdir()
    manifest = _valid_manifest(root)
    manifest["therapies"]["cbt"]["source_digest"] = "stale"
    (processed / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (processed / "all.jsonl").write_text("", encoding="utf-8")

    with pytest.raises(RuntimeError, match="source digest mismatch"):
        CaseRepository(processed, raw_data_dir=root).list()


def test_legacy_data_handler_cannot_create_non_atomic_processed_cache(tmp_path):
    from psychsandbox import cli

    args = cli.build_parser().parse_args(["data", "convert", "--therapy", "bt"])
    with pytest.raises(RuntimeError, match="atomic staging pipeline"):
        cli._data(args, tmp_path)
    assert not (tmp_path / "data" / "processed").exists()




def test_repository_ids_are_unique_and_scoped_by_therapy(repository):
    ids = [case.case_id for case in repository.list()]
    assert len(ids) == len(set(ids)) == 341
    for code, count in THERAPY_COUNTS.items():
        cases = repository.list(code)
        assert len(cases) == count
        assert all(case.case_id.startswith(f"psycheval-{code}-") for case in cases)


def test_case_preserves_reference_sessions_and_plan_order(sample_case):
    assert sample_case.reference_sessions
    assert [x.session_index for x in sample_case.global_plan] == list(
        range(1, len(sample_case.global_plan) + 1)
    )


def test_case_split_is_stable():
    assert _case_split("psycheval-cbt-001") == "train"
    assert _case_split("psycheval-cbt-005") == "test"


@pytest.mark.parametrize(
    ("therapy_code", "expected_category"),
    [
        ("bt", "bt_target_behavior"),
        ("cbt", "cbt_special_situation"),
        ("het", "het_existential_topic"),
        ("pdt", "pdt_core_conflict"),
        ("pmt", "pmt_force_field"),
    ],
)
def test_each_therapy_builds_source_grounded_disclosure_items(
    repository, therapy_code, expected_category
):
    case = repository.get(f"psycheval-{therapy_code}-001")
    assert any(
        fact.category == expected_category for fact in case.profile.disclosure_items
    )
    evidence_ids = {item.evidence_id for item in case.profile.evidence_nodes}
    assert all(item.evidence_ids for item in case.profile.disclosure_items)
    assert all(
        set(item.evidence_ids).issubset(evidence_ids)
        for item in case.profile.disclosure_items
    )


def test_adapter_builds_source_grounded_atomic_memories():
    raw = {
        "client_id": 999,
        "client_info": {
            "static_traits": {"name": "测试来访者", "language_features": "表达简短"},
            "main_problem": "最近因为实习失败持续焦虑和失眠。",
            "topic": "职业发展",
            "core_demands": "希望理解自己的担心。",
            "growth_experiences": [
                "小时候父母对成绩要求很高。被批评时会觉得自己不够好。"
            ],
            "core_beliefs": ["只有表现好才有价值"],
            "special_situations": [
                {
                    "event": "实习任务没有完成",
                    "automatic_thoughts": "我肯定没有能力",
                    "conditional_assumptions": "只有成功才会被认可",
                    "compensatory_strategies": "反复检查并回避汇报",
                }
            ],
        },
        "sessions": [],
    }

    case = PsychEvalAdapter().convert_case(raw, "data/cbt/999.json")
    growth = next(
        item for item in case.profile.disclosure_items
        if item.category == "growth_experience"
    )
    situation = [
        item for item in case.profile.disclosure_items
        if item.category == "cbt_special_situation"
    ]

    assert "父母" in growth.activation_tags
    assert growth.content == raw["client_info"]["growth_experiences"][0]
    assert {item.content for item in situation} >= {
        "实习任务没有完成",
        "我肯定没有能力",
        "只有成功才会被认可",
        "反复检查并回避汇报",
    }
    growth_node = next(
        node for node in case.profile.evidence_nodes
        if node.evidence_id == growth.evidence_ids[0]
    )
    assert growth_node.source_path == "client_info.growth_experiences[0]"
    assert case.profile.initial_state.arousal == 0.7
    assert case.profile.interaction_prior.therapist_pattern is None
    assert case.profile.interaction_prior.coping_patterns
    dumped = case.profile.model_dump(mode="json")
    assert "hidden_facts" not in dumped
    assert "personality" not in dumped
    assert "relational" not in dumped


def test_routine_intake_requires_an_explicit_question_at_initial_trust():
    raw = {
        "client_id": 999,
        "client_info": {
            "static_traits": {"name": "测试来访者", "age": "28"},
            "main_problem": "最近总是担心",
            "topic": "情绪管理",
            "core_demands": "",
            "growth_experiences": [],
            "special_situations": [],
        },
        "sessions": [],
    }
    profile = PsychEvalAdapter().convert_case(raw).profile
    gate = DisclosureGate()

    assert gate.allowed(profile, profile.initial_state, "欢迎你来", set()) == []
    asked = gate.allowed(profile, profile.initial_state, "我可以怎么称呼你？", set())

    assert len(asked) == 1
    assert asked[0].category == "name"
    assert asked[0].trust_tier.value == "routine"


# --- 来自 test_conversion_boundaries.py ---
def test_converted_cbt_meaning_requires_its_own_event():
    parts = PsychEvalProfileCompiler().compile(
        case_id="test", therapy_code="cbt", plans=[],
        info={"special_situations": [
            {"event": "同事拒绝了我的建议", "automatic_thoughts": "我觉得自己没有价值"},
            {"event": "考试未通过", "automatic_thoughts": "我觉得自己无法胜任"},
        ]},
    )
    first_event, first_thought, second_event, second_thought = parts.disclosure_items
    assert first_event.depends_on == second_event.depends_on == []
    assert first_thought.depends_on == [first_event.item_id]
    assert second_thought.depends_on == [second_event.item_id]


def test_fallback_evidence_is_not_retrievable_even_without_trust_gating():
    case = PsychEvalAdapter(therapy_code="cbt").convert_case({
        "client_id": "test", "client_info": {"growth_experiences": ["一次失败后我感到羞耻"]},
        "sessions": [],
    }, source_path="test")
    assert any(node.needs_review for node in case.profile.evidence_nodes)
    result = DisclosureGate().evaluate(
        case.profile, ClientState(trust=1), "失败经历", set(), use_trust_gating=False,
    )
    assert result.retrieved == []
    assert result.activated_fact_ids == []


def test_converted_sensitive_atom_has_private_emotional_cost():
    text = "实习失败。"
    parts = PsychEvalProfileCompiler().compile(
        case_id="test", therapy_code="cbt", plans=[],
        info={"growth_experiences": [text]},
        free_text_spans={"client_info.growth_experiences[0]": [AtomicSpan(
            start=0, end=len(text), text=text, kind="event",
            activation_tags=("实习",), trust_tier=TrustTier.SENSITIVE,
        )]},
    )
    item = parts.disclosure_items[0]
    assert item.emotional_cost == 0.3
    assert item.content == text
    assert parts.evidence_nodes[0].source_text == text


@pytest.mark.parametrize("problem", [
    "没有焦虑，也不失眠", "否认抑郁、低落", "未出现明显的焦虑症状",
    "不再感到紧张", "无失眠", "并不觉得疲惫",
])
def test_initial_state_does_not_treat_negated_symptoms_as_present(problem):
    state = PsychEvalAdapter._initial_state({"main_problem": problem})
    assert state.arousal == 0.56
    assert state.valence == 0.38
    assert state.distress == 0.6


@pytest.mark.parametrize("problem", [
    "没有失眠，但仍然焦虑", "不是没有焦虑", "焦虑并不影响睡眠",
])
def test_initial_state_keeps_affirmed_symptoms(problem):
    assert PsychEvalAdapter._initial_state({"main_problem": problem}).arousal == 0.7


def test_empty_extractive_source_reports_missing_files(tmp_path):
    from psychsandbox.datasets.psycheval import convert_psycheval_extractive
    with pytest.raises(FileNotFoundError, match="No PsychEval files"):
        asyncio.run(convert_psycheval_extractive(
            tmp_path, tmp_path / "output", therapy="cbt", gateway=None,
        ))


def test_single_case_pilot_is_not_counted_three_times(tmp_path):
    from psychsandbox.datasets.psycheval import convert_psycheval_extractive
    source = tmp_path / "data" / "cbt"
    source.mkdir(parents=True)
    (source / "1.json").write_text(json.dumps({
        "client_id": "1", "client_info": {}, "sessions": [],
    }), encoding="utf-8")
    manifest = asyncio.run(convert_psycheval_extractive(
        tmp_path, tmp_path / "output", therapy="cbt", gateway=None,
    ))
    assert manifest["atomization_audit"]["pilot_cases"] == ["1"]



def test_initial_state_negation_does_not_cross_profile_fields():
    state = PsychEvalAdapter._initial_state({
        "main_problem": "没有焦虑", "core_demands": "缓解失眠",
    })
    assert state.arousal == 0.7


# --- 来自 test_conversion_performance.py ---
@pytest.fixture
def conversion_source(tmp_path):
    source = tmp_path / "data" / "cbt"
    source.mkdir(parents=True)
    for index in range(1, 9):
        (source / f"{index}.json").write_text(json.dumps({
            "client_id": index,
            "client_info": {
                "static_traits": {
                    "name": f"测试{index}", "age": "28", "gender": "女",
                    "language_features": f"表达情况{index}",
                    "family_status": f"家庭情况{index}",
                    "social_status": "有朋友支持。", "medical_history": f"就医情况{index}",
                },
                "main_problem": "最近考试紧张", "topic": "学习",
                "core_demands": f"希望改善学习{index}",
                "growth_experiences": [f"有过{index}次失败经历。"],
            },
            "sessions": [],
        }, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def test_bounded_conversion_reuses_pilot_and_duplicate_inputs(conversion_source):
    gateway = ConversionGateway()
    ticks = []
    output = conversion_source / "output"
    manifest = asyncio.run(convert_psycheval_extractive(
        conversion_source, output, therapy="cbt", gateway=gateway,
        concurrency=4, cache_dir=conversion_source / "cache", progress_callback=ticks.append,
    ))
    assert gateway.peak == 3
    assert gateway.active == 0
    keys = [(r["source_path"], r["source_text"], r["purpose"]) for r in gateway.requests]
    assert len(keys) == len(set(keys)) == 41  # 40 unique fields + one shared social field.
    audit = manifest["atomization_audit"]
    assert audit["pilot_items"] == 30
    assert audit["reused"] >= audit["pilot_items"]
    assert audit["fallbacks"] == 0
    for phase, total in (("pilot", 30), ("extract", 48), ("compile", 8)):
        events = [tick for tick in ticks if tick.phase == phase]
        assert events[0].completed == 0
        assert events[-1].completed == events[-1].total == total
        assert [e.completed for e in events] == sorted(e.completed for e in events)
    rows = [json.loads(line) for line in (output / "atomization_audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 48
    assert [row["client_id"] for row in rows] == [str(i) for i in range(1, 9) for _ in range(6)]
    assert sum(row["reused"] for row in rows) == audit["reused"]


def test_serial_concurrent_and_warm_cache_produce_identical_cases(conversion_source):
    outputs = []
    for name, concurrency in (("serial", 1), ("parallel", 4), ("warm", 4)):
        gateway = ConversionGateway()
        output = conversion_source / name
        manifest = asyncio.run(convert_psycheval_extractive(
            conversion_source, output, therapy="cbt", gateway=gateway,
            concurrency=concurrency,
            cache_dir=conversion_source / ("serial-cache" if name == "serial" else "parallel-cache"),
        ))
        if name == "serial":
            assert gateway.peak == 1
        if name == "warm":
            assert gateway.requests == []
            assert manifest["atomization_audit"]["cache_hits"] > 0
            assert manifest["atomization_audit"]["pilot_cache_hits"] > 0
        outputs.append(output)
    for filename in ("all.jsonl", "train.jsonl", "validation.jsonl", "test.jsonl", "skills.json"):
        assert len({(out / filename).read_bytes() for out in outputs}) == 1


def test_pilot_fallback_is_reused_but_stays_quarantined(conversion_source):
    # Every pilot has six fields; one failure stays below the existing 5% gate.
    gateway = ConversionGateway(fail_text="有过1次失败经历。")
    output = conversion_source / "output"
    manifest = asyncio.run(convert_psycheval_extractive(
        conversion_source, output, therapy="cbt", gateway=gateway,
        cache_dir=conversion_source / "cache",
    ))
    assert sum(r["source_text"] == gateway.fail_text for r in gateway.requests) == 1
    assert manifest["atomization_audit"]["pilot_fallbacks"] == 1
    assert manifest["atomization_audit"]["fallbacks"] == 1
    first = json.loads((output / "all.jsonl").read_text(encoding="utf-8").splitlines()[0])
    nodes = [node for node in first["profile"]["evidence_nodes"] if node["source_text"] == gateway.fail_text]
    assert nodes and all(node["needs_review"] for node in nodes)


def test_cancelling_conversion_drains_all_workers(conversion_source):
    async def run():
        entered = asyncio.Event()
        gateway = ConversionGateway(delay=30, entered=entered)
        task = asyncio.create_task(convert_psycheval_extractive(
            conversion_source, conversion_source / "output", therapy="cbt", gateway=gateway,
            concurrency=4, cache_dir=conversion_source / "cache",
        ))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert gateway.active == 0
        assert len(gateway.requests) == 3
    asyncio.run(run())


def test_nonsemantic_inputs_skip_model_calls(tmp_path):
    for text in ("", " ，。、→ "):
        gateway = ConversionGateway()
        spans, audit = asyncio.run(ExtractiveAtomizer(gateway, tmp_path).atomize(
            source_path="source", source_text=text,
        ))
        assert spans == [] and audit.skipped and not audit.needs_review
        assert gateway.requests == []


def test_short_semantic_inputs_still_use_strict_extraction(tmp_path):
    for text in ("女", "无", "0"):
        gateway = ConversionGateway()
        spans, audit = asyncio.run(ExtractiveAtomizer(gateway, tmp_path).atomize(
            source_path="source", source_text=text,
        ))
        assert [span.text for span in spans] == [text]
        assert not audit.skipped and not audit.fallback


def test_conversion_rejects_invalid_concurrency_before_requests(tmp_path):
    for value in (0, 33, -1, True, 1.5):
        gateway = ConversionGateway()
        with pytest.raises(ValueError, match="concurrency"):
            asyncio.run(convert_psycheval_extractive(tmp_path, tmp_path / "out", therapy="cbt", gateway=gateway, concurrency=value))
        assert gateway.requests == []


def test_conversion_progress_is_separate_from_json_and_bounded_when_redirected():
    stream = io.StringIO()
    renderer = cli._ConversionProgressRenderer(stream=stream)
    for completed in range(1001):
        renderer(ConversionProgress("cbt", "extract", completed, 1000, completed / 10,
                                    cache_hits=10, reused=5, fallbacks=1))
    lines = stream.getvalue().splitlines()
    assert len(lines) == 11
    assert "0.0%" in lines[0] and "100.0%" in lines[-1]
    assert "缓存 10" in lines[-1] and "回退 1" in lines[-1]
    assert "\r" not in stream.getvalue() and "\x1b" not in stream.getvalue()
    disabled = io.StringIO()
    cli._ConversionProgressRenderer(enabled=False, stream=disabled)(ConversionProgress("cbt", "pilot", 0, 1))
    assert disabled.getvalue() == ""


def test_cli_conversion_options_reject_invalid_limits():
    parser = cli.build_parser()
    assert parser.parse_args(["data", "convert"]).concurrency is None
    assert parser.parse_args(["data", "convert", "--concurrency", "1", "--no-progress"]).no_progress
    for value in ("0", "33", "1.5", "text"):
        with pytest.raises(SystemExit):
            parser.parse_args(["data", "convert", "--concurrency", value])


def test_conversion_refuses_source_changes_during_extraction(conversion_source):
    changed = False
    def mutate(tick):
        nonlocal changed
        if not changed and tick.phase == "extract" and tick.completed == tick.total:
            source = conversion_source / "data" / "cbt" / "1.json"
            source.write_text(source.read_text(encoding="utf-8") + " ", encoding="utf-8")
            changed = True
    with pytest.raises(RuntimeError, match="source changed"):
        asyncio.run(convert_psycheval_extractive(
            conversion_source, conversion_source / "output", therapy="cbt", gateway=ConversionGateway(),
            progress_callback=mutate,
        ))


def test_cli_converts_all_therapies_with_progress_and_retains_previous(root, tmp_path, monkeypatch, capsys):
    for therapy in ("bt", "cbt", "het", "pdt", "pmt"):
        shutil.copytree(root / "data" / therapy, tmp_path / "data" / therapy)
    output = tmp_path / "data" / "processed" / "psycheval"
    output.mkdir(parents=True)
    (output / "previous.txt").write_text("keep previous corpus", encoding="utf-8")
    gateway = ConversionGateway(delay=0)
    monkeypatch.setattr(cli, "create_gateway", lambda **_: gateway)
    monkeypatch.setenv("PROFILE_MODEL", "conversion-test-double")
    monkeypatch.setenv("PSYCHSANDBOX_RUNTIME_DIR", str(tmp_path / "runs" / "runtime"))
    monkeypatch.setattr("sys.argv", ["psych-sandbox", "--root", str(tmp_path), "data", "convert", "--concurrency", "4"])
    assert cli.main() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["case_count"] == 341
    assert gateway.peak == 3
    assert "试转换" in captured.err and "100.0%" in captured.err and "发布" in captured.err
    assert len(CaseRepository.from_project(tmp_path).list()) == 341
    [run_dir] = (tmp_path / "runs" / "runtime").glob("*__data-convert__*")
    metadata = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "completed"
    assert (Path(metadata["previous_processed_backup"]) / "previous.txt").read_text() == "keep previous corpus"
    events = [json.loads(line) for line in (run_dir / "progress.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {e["therapy"] for e in events[:5]} == {"bt", "cbt", "het", "pdt", "pmt"}
    phases = [event["phase"] for event in events]
    assert phases[-6:] == ["merge", "merge", "validate", "validate", "publish", "publish"]


@pytest.mark.parametrize("failure", ["extract", "validate", "publish"])
def test_failed_conversion_preserves_old_output_and_diagnostics(tmp_path, monkeypatch, failure):
    for therapy in ("bt", "cbt", "het", "pdt", "pmt"):
        (tmp_path / "data" / therapy).mkdir(parents=True)
    output = tmp_path / "data" / "processed" / "psycheval"
    output.mkdir(parents=True)
    (output / "previous.txt").write_text("untouched", encoding="utf-8")
    async def convert(_source, destination, **_kwargs):
        destination.mkdir(parents=True)
        (destination / "partial.json").write_text("{}")
        if failure == "extract":
            raise RuntimeError("fixture extraction failed")
        return {}
    monkeypatch.setattr(cli, "convert_psycheval_extractive", convert)
    monkeypatch.setattr(cli, "create_gateway", lambda **_: ConversionGateway())
    monkeypatch.setattr(cli, "merge_therapy_conversions", lambda *_: {"case_count": 341})
    def validate(*_):
        if failure == "validate":
            raise RuntimeError("fixture validation failed")
        return []
    monkeypatch.setattr(cli.CaseRepository, "list", validate)
    monkeypatch.setenv("PROFILE_MODEL", "conversion-test-double")
    monkeypatch.setenv("PSYCHSANDBOX_RUNTIME_DIR", str(tmp_path / "runs" / "runtime"))
    replace = Path.replace
    def publish_fault(path, target):
        if path.name.startswith(".psycheval-staging-"):
            raise PermissionError("fixture publish failed")
        return replace(path, target)
    monkeypatch.setattr(Path, "replace", publish_fault)
    args = cli.build_parser().parse_args(["data", "convert", "--no-progress"])
    with pytest.raises((RuntimeError, PermissionError), match="fixture"):
        asyncio.run(cli._convert_data(args, tmp_path))
    assert (output / "previous.txt").read_text() == "untouched"
    [run_dir] = (tmp_path / "runs" / "runtime").glob("*__data-convert__*")
    metadata = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "failed"
    assert Path(metadata["staging_dir"]).is_dir()
    if failure == "publish":
        assert metadata["previous_processed_restored"]
