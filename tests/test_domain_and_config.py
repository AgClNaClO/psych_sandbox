"""核心领域模型、配置加载、启动脚本、临时目录隔离与进度条渲染测试。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from psychsandbox.domain import BigFive, ClientState, HiddenFact, RiskLevel, SessionStage
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import yaml
from psychsandbox import cli
from psychsandbox.cli import _config, build_parser
from psychsandbox.config import default_config
from psychsandbox.domain import RFTConfig, SandboxConfig
import tempfile
import io
import os
import re
from psychsandbox.cli import _ProgressRenderer
from psychsandbox.console import ProgressDisplay, fit_text, progress_text, text_width
from psychsandbox.runtime.progress import RunProgress, ScoringProgress, SimulationProgressTracker, TurnProgress
from psychsandbox.workbench.db import get_connection, init_db
from psychsandbox.workbench.events import EventHub
from psychsandbox.workbench.job_manager import JobManager


# --- 来自 test_domain.py ---
def test_big_five_bounds():
    for field in ("openness", "conscientiousness", "extraversion", "agreeableness", "neuroticism"):
        with pytest.raises(ValidationError):
            BigFive(**{field: 1.1})


def test_state_bounds():
    for field in ("valence", "arousal", "distress", "trust", "resistance", "hope"):
        with pytest.raises(ValidationError):
            ClientState(**{field: -0.1})


def test_hidden_fact_trust_bounds():
    with pytest.raises(ValidationError):
        HiddenFact(fact_id="x", content="x", minimum_trust=2)


def test_hidden_fact_legacy_topics_fill_new_fields():
    fact = HiddenFact(
        fact_id="legacy",
        content="一段敏感经历",
        required_topics=["过去"],
        sensitivity=0.8,
    )
    assert fact.activation_tags == ["过去"]
    assert fact.generates_discomfort is True


def test_risk_levels_are_complete():
    assert [x.value for x in RiskLevel] == ["low", "medium", "high", "imminent"]


def test_stages_are_three_phase():
    assert len(SessionStage) == 3


# --- 来自 test_config.py ---
def _write_runtime(root, settings):
    configs = root / "configs"
    configs.mkdir(exist_ok=True)
    (configs / "runtime.yaml").write_text(
        yaml.safe_dump(settings), encoding="utf-8"
    )


@pytest.fixture
def configured_root(tmp_path):
    _write_runtime(tmp_path, {
        "seed": 7,
        "session_count": 6,
        "max_turns_per_session": 5,
        "trace_dir": "custom-runs",
        "database_path": "custom-runs/custom.sqlite3",
        "temperature": {
            "client": 0.6, "client_planner": 0.05,
            "counselor": 0.2, "supervisor": 0.0,
        },
        "patientact": {
            "enabled": False, "pullback_after": 3,
            "disclosure_leak_retry_limit": 2,
        },
        "skill_selection": {"vector_threshold": 30, "vector_top_k": 10},
        "rft": {
            "enabled": True, "candidates": 6, "concurrency": 3,
            "judge_concurrency": 4, "min_eligible": 3,
            "counselor_temperature": 1.1, "judge_temperature": 0.2,
            "candidate_timeout_sec": 90, "judge_timeout_sec": 30,
        },
    })
    return tmp_path


def test_default_artifact_paths_are_under_runtime(tmp_path, monkeypatch):
    monkeypatch.delenv("PSYCHSANDBOX_RUNTIME_DIR", raising=False)
    config = SandboxConfig(project_root=tmp_path)
    assert config.trace_dir == tmp_path / "runs" / "runtime"
    assert config.database_path == config.trace_dir / "psychsandbox.sqlite3"


def test_default_rft_is_enabled_with_three_candidates(root):
    assert RFTConfig().enabled is True
    assert RFTConfig().candidates == 3
    assert default_config(root).rft.candidates == 3
    assert default_config(root).rft.enabled is True
    assert SandboxConfig(project_root=root).logprob_scoring.enabled is False
    assert default_config(root).logprob_scoring.enabled is False


def test_rft_concurrency_uses_project_limit(root, monkeypatch):
    # An unset budget must not split three candidates into a 2 + 1 wave.
    monkeypatch.setenv("MODEL_MAX_CONCURRENCY", "3")
    monkeypatch.setenv("MODEL_CONCURRENCY_ENABLED", "1")
    assert RFTConfig().concurrency is None
    assert RFTConfig().judge_concurrency is None
    assert RFTConfig().effective_concurrency == 3
    assert RFTConfig().effective_judge_concurrency == 3
    assert RFTConfig(candidates=8).effective_concurrency == 3
    assert RFTConfig(candidates=8).effective_judge_concurrency == 3
    explicit = RFTConfig(candidates=8, concurrency=2, judge_concurrency=1)
    assert explicit.effective_concurrency == 2
    assert explicit.effective_judge_concurrency == 1
    # The project YAML relies on that default instead of pinning a budget.
    project_rft = default_config(root).rft
    assert project_rft.concurrency is None
    assert project_rft.judge_concurrency is None
    assert project_rft.effective_concurrency == project_rft.candidates
    monkeypatch.setenv("MODEL_CONCURRENCY_ENABLED", "0")
    assert explicit.effective_concurrency == explicit.effective_judge_concurrency == 1


def test_pytest_keeps_stdlib_temp_and_default_runtime_in_test_session(root, tmp_path):
    import tempfile

    assert tmp_path.is_relative_to(root / "runs" / "tests")
    assert SandboxConfig(project_root=root).trace_dir.is_relative_to(root / "runs" / "tests")
    assert Path(tempfile.gettempdir()).is_relative_to(root / "runs" / "tests")


def test_default_config_loads_runtime_settings(configured_root):
    tmp_path = configured_root
    config = default_config(tmp_path)

    assert config.seed == 7
    assert config.session_count == 6
    assert config.max_turns_per_session == 5
    assert config.trace_dir == tmp_path / "custom-runs"
    assert config.database_path == tmp_path / "custom-runs" / "custom.sqlite3"
    assert config.temperature_client == 0.6
    assert config.temperature_client_planner == 0.05
    assert config.temperature_counselor == 0.2
    assert config.temperature_supervisor == 0.0
    assert config.patientact_enabled is False
    assert config.client_pullback_after == 3
    assert config.disclosure_leak_retry_limit == 2
    assert config.skill_selection.vector_threshold == 30
    assert config.skill_selection.vector_top_k == 10
    assert config.rft == RFTConfig(
        enabled=True, candidates=6, concurrency=3, judge_concurrency=4,
        min_eligible=3, counselor_temperature=1.1, judge_temperature=0.2,
        candidate_timeout_sec=90, judge_timeout_sec=30,
    )


@pytest.mark.parametrize("settings", [None, {}, {"seed": 7}])
def test_missing_or_legacy_runtime_uses_domain_defaults(tmp_path, settings):
    if settings is not None:
        _write_runtime(tmp_path, settings)

    config = default_config(tmp_path)

    assert config == SandboxConfig(
        project_root=tmp_path, seed=(settings or {}).get("seed", 42)
    )
    assert config.session_count == 3
    assert config.rft == RFTConfig()
    assert config.rft.enabled is True
    assert config.logprob_scoring.enabled is False


def test_skill_selection_rejects_top_k_larger_than_threshold(tmp_path):
    with pytest.raises(ValueError, match="vector_top_k"):
        SandboxConfig(
            project_root=tmp_path,
            skill_selection={"vector_threshold": 4, "vector_top_k": 5},
        )


def test_cli_builds_api_only_config(tmp_path):
    args = build_parser().parse_args(
        [
            "--root",
            str(tmp_path),
            "simulate",
            "--case",
            "psycheval-cbt-001",
        ]
    )

    config = _config(args)

    assert config.project_root == tmp_path.resolve()
    assert not hasattr(config, "provider")
    assert not hasattr(config, "local_model_name")
    assert not hasattr(config, "local_device")
    assert config == SandboxConfig(project_root=tmp_path.resolve())
    assert args.seed is None
    assert args.sessions is None
    assert args.max_turns is None
    assert config.rft.enabled is True
    assert config.logprob_scoring.enabled is False


@pytest.mark.parametrize(
    ("options", "overrides", "rft_overrides"),
    [
        ([], {}, {}),
        (
            ["--seed", "0", "--sessions", "2", "--max-turns", "3"],
            {"seed": 0, "session_count": 2, "max_turns_per_session": 3},
            {},
        ),
        (["--rollouts", "8"], {}, {"enabled": True, "candidates": 8}),
        (["--rollouts", "1"], {}, {"enabled": False}),
        (
            ["--no-rft", "--rollout-concurrency", "1", "--judge-concurrency", "1"],
            {},
            {"enabled": False, "concurrency": 1, "judge_concurrency": 1},
        ),
    ],
)
def test_cli_overrides_only_explicit_settings(
    configured_root, options, overrides, rft_overrides
):
    args = build_parser().parse_args([
        "--root", str(configured_root), "simulate",
        "--case", "psycheval-cbt-001", *options,
    ])
    expected = default_config(configured_root).model_dump()
    expected.update(overrides)
    expected["rft"].update(rft_overrides)

    assert _config(args).model_dump() == expected


@pytest.mark.parametrize("rollouts", [2, 32])
def test_cli_rollouts_enable_rft_from_defaults(tmp_path, rollouts):
    args = build_parser().parse_args([
        "--root", str(tmp_path), "simulate", "--case", "psycheval-cbt-001",
        "--rollouts", str(rollouts),
    ])

    config = _config(args)

    assert config.rft.enabled is True
    assert config.rft.candidates == rollouts


def test_cli_concurrency_alone_does_not_enable_rft(tmp_path):
    _write_runtime(tmp_path, {"rft": {"enabled": False}})
    args = build_parser().parse_args([
        "--root", str(tmp_path), "simulate", "--case", "psycheval-cbt-001",
        "--rollout-concurrency", "3", "--judge-concurrency", "4",
    ])

    config = _config(args)

    assert config.rft.enabled is False
    assert config.rft.concurrency == 3
    assert config.rft.judge_concurrency == 4


def test_runtime_rejects_invalid_budgets(tmp_path):
    cases = [
        ({"session_count": 0}, "session_count"),
        ({"session_count": 101}, "session_count"),
        ({"max_turns_per_session": 0}, "max_turns_per_session"),
        ({"rft": {"candidates": 0}}, "candidates"),
        ({"rft": {"candidates": 1}}, "candidates"),
        ({"rft": {"candidates": 33}}, "candidates"),
        ({"rft": {"concurrency": 0}}, "concurrency"),
        ({"rft": {"judge_concurrency": 0}}, "judge_concurrency"),
        ({"rft": {"min_eligible": 1}}, "min_eligible"),
        ({"rft": {"candidates": 2, "min_eligible": 3}}, "min_eligible"),
        ({"rft": {"candidate_timeout_sec": 0}}, "candidate_timeout_sec"),
        ({"rft": {"judge_timeout_sec": 0}}, "judge_timeout_sec"),
    ]
    for settings, field in cases:
        _write_runtime(tmp_path, settings)
        with pytest.raises(ValidationError, match=field):
            default_config(tmp_path)


def test_cli_revalidates_overridden_budgets(tmp_path):
    cases = [
        ("--sessions", "0", "session_count"),
        ("--sessions", "101", "session_count"),
        ("--max-turns", "0", "max_turns_per_session"),
        ("--max-turns", "51", "max_turns_per_session"),
        ("--rollouts", "0", "rollouts"),
        ("--rollouts", "-1", "rollouts"),
        ("--rollouts", "33", "candidates"),
        ("--rollout-concurrency", "0", "concurrency"),
        ("--rollout-concurrency", "33", "concurrency"),
        ("--judge-concurrency", "0", "judge_concurrency"),
        ("--judge-concurrency", "17", "judge_concurrency"),
    ]
    for option, value, field in cases:
        args = build_parser().parse_args([
            "--root", str(tmp_path), "simulate", "--case", "psycheval-cbt-001",
            option, value,
        ])
        with pytest.raises(ValueError, match=field):
            _config(args)


def test_cli_checks_rollouts_against_yaml_min_eligible(configured_root):
    args = build_parser().parse_args([
        "--root", str(configured_root), "simulate",
        "--case", "psycheval-cbt-001", "--rollouts", "2",
    ])

    with pytest.raises(ValidationError, match="min_eligible"):
        _config(args)


def test_cli_rejects_conflicting_rft_flags():
    with pytest.raises(SystemExit):
        build_parser().parse_args([
            "simulate", "--case", "psycheval-cbt-001",
            "--rollouts", "8", "--no-rft",
        ])


@pytest.mark.parametrize(
    ("options", "expected_seed"),
    [
        ([], 7),
        (["--seed", "0", "--sessions", "2", "--max-turns", "3"], 0),
        (["--resume-run", "run-existing"], None),
        (["--resume-run", "run-existing", "--seed", "0"], 0),
        (["--resume-run", "run-existing", "--seed", "7"], 7),
    ],
)
def test_simulate_uses_resolved_config(
    configured_root, monkeypatch, options, expected_seed
):
    args = build_parser().parse_args([
        "--root", str(configured_root), "simulate", "--case", "psycheval-cbt-001",
        "--json", "--no-visualization", *options,
    ])
    result = Mock()
    result.model_dump_json.return_value = "{}"
    sandbox = SimpleNamespace(store=Mock(), run_case=AsyncMock(return_value=result))
    constructor = Mock(return_value=sandbox)
    monkeypatch.setattr(cli, "CounselingSandbox", constructor)

    assert asyncio.run(cli._simulate(args)) == 0

    config = constructor.call_args.args[0]
    assert config == _config(args)
    sandbox.run_case.assert_awaited_once_with(
        "psycheval-cbt-001", therapy=None, session_count=config.session_count,
        seed=expected_seed, resume_run_id=args.resume_run, progress_callback=None,
        turn_progress=None,
        status_progress=None,
    )
    sandbox.store.close.assert_called_once_with()


@pytest.mark.parametrize(
    "command", [["data", "fetch", "psycheval"], ["data", "convert", "--therapy", "all"]]
)
def test_data_commands_do_not_require_runtime_config(tmp_path, monkeypatch, command):
    _write_runtime(tmp_path, {"rft": {"candidates": 0}})
    if command[1] == "fetch":
        handler = Mock(return_value=0)
        monkeypatch.setattr(cli, "_data", handler)
    else:
        handler = AsyncMock(return_value={})
        monkeypatch.setattr(cli, "_convert_data", handler)
    monkeypatch.setattr(cli, "load_dotenv", Mock())
    monkeypatch.setattr("sys.argv", ["psych-sandbox", "--root", str(tmp_path), *command])

    assert cli.main() == 0

    args, root = handler.call_args.args
    assert root == tmp_path.resolve()
    assert args.data_command == command[1]


def test_cli_rejects_removed_provider_option():
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            [
                "simulate",
                "--case",
                "psycheval-cbt-001",
                "--provider",
                "api",
            ]
        )


# --- 来自 test_launcher_script.py ---
@pytest.fixture(scope="module")
def launcher(root: Path) -> str:
    return (Path(root) / "run_simulate.bat").read_text(encoding="utf-8")


def test_launcher_wires_the_user_adjustable_logprob_switch(launcher):
    settings = [line.strip() for line in launcher.splitlines() if line.startswith("set LOGPROB_SCORING=")]
    assert len(settings) == 1
    assert settings[0] == "set LOGPROB_SCORING=0"
    assert "set ROLLOUTS=3" in launcher
    assert "set LOGPROB_ARG=--logprob-scoring" in launcher
    assert "%LOGPROB_ARG%" in launcher
    # The switch must stay a real switch, not a hard-coded flag.
    assert 'if "%LOGPROB_SCORING%"=="1" set LOGPROB_ARG=--logprob-scoring' in launcher

def test_launcher_wires_the_turn_cap_and_the_transient_retry_budget(launcher):
    assert "set TURNS=8" in launcher
    assert "--max-turns %TURNS%" in launcher
    assert "set MODEL_MAX_ATTEMPTS=6" in launcher
    # The budget must be exported before the invocation, which appears once.
    invocation = launcher.index("psych-sandbox simulate ^")
    assert launcher.index("set MODEL_MAX_ATTEMPTS=") < invocation
    assert launcher.count("psych-sandbox simulate ^") == 1



def test_launcher_keeps_the_endpoint_probe_and_the_probe_subcommand(launcher):
    assert 'if /i "%~1"=="probe"' in launcher
    assert "psych-sandbox probe logprob-scoring" in launcher
    assert launcher.count("--json") == 1  # full record only for the probe run


def test_launcher_stays_ascii_only_and_never_changes_the_codepage(launcher):
    assert launcher.isascii()
    commands = [
        line.strip()
        for line in launcher.splitlines()
        if line.strip() and not line.strip().lower().startswith("rem")
    ]
    assert not [line for line in commands if line.lower().startswith("chcp")]


# --- 来自 test_test_environment.py ---
def test_pytest_temporary_directories_remain_writable(tmp_path, tmp_path_factory):
    for directory in (tmp_path, tmp_path_factory.mktemp("permissions")):
        child = directory / "owner-only"
        child.mkdir(mode=0o700)
        output = child / "probe.txt"
        output.write_text("writable", encoding="utf-8")
        assert output.read_text(encoding="utf-8") == "writable"


def test_standard_library_temporary_directory_remains_writable(tmp_path):
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        output = Path(directory) / "probe.txt"
        output.write_text("writable", encoding="utf-8")
        assert output.read_text(encoding="utf-8") == "writable"
    assert not Path(directory).exists()


# --- 来自 test_progress_display.py ---
class Terminal(io.StringIO):
    def isatty(self):
        return True


def test_narrow_terminal_clips_chinese_by_cells_and_never_wraps():
    stream = Terminal()
    display = ProgressDisplay(stream, ansi=True, size=lambda: os.terminal_size((42, 12)))
    text = progress_text('第 123 场 候选 32/32', 12, 20, 41, unit='轮上限', elapsed=123, eta=456)
    display.show([text, '正在执行候选评估，中文不能按字符个数截断。' * 5])
    clean = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', stream.getvalue())
    assert all(text_width(line) <= 41 for line in clean.splitlines())
    assert '12/20' in clean
    assert text_width(fit_text('中文abcd', 5)) <= 5


def test_redirected_simulation_is_bounded_plain_text_not_carriage_return_frames():
    stream = io.StringIO()
    renderer = _ProgressRenderer(False, stream=stream)
    for index in range(1001):
        renderer.progress(TurnProgress(1, index, 1000, index, 1000 - index, '1/3'))
    renderer.progress(None)
    renderer.finish()
    assert len(stream.getvalue().splitlines()) == 11
    assert '\r' not in stream.getvalue() and '\x1b' not in stream.getvalue()
    assert '1000/1000' in stream.getvalue()


def test_legacy_cmd_finishes_one_line_before_regular_output():
    stream = Terminal()
    renderer = _ProgressRenderer(False, stream=stream, size=lambda: os.terminal_size((80, 24)))
    renderer.progress(TurnProgress(1, 2, 20, 10, 90, '1/3'))
    renderer.line('会谈已提交')
    renderer.progress(None)
    renderer.finish()
    assert '\x1b' not in stream.getvalue()
    assert stream.getvalue().endswith('\n')
    assert '会谈已提交\n' in stream.getvalue()


def test_terminal_limits_candidate_rows_and_recovers_from_resize():
    stream = Terminal()
    size = [os.terminal_size((90, 9))]
    display = ProgressDisplay(stream, ansi=True, size=lambda: size[0])
    display.show([f'候选 {i}' for i in range(32)])
    assert display.rows == 5
    assert '另有 28 项' in stream.getvalue()
    size[0] = os.terminal_size((30, 9))
    before = len(stream.getvalue())
    display.show(['更窄的窗口中也不能越界' * 4])
    assert '\x1b[5A' not in stream.getvalue()[before:]
    assert text_width(display.lines[0]) <= 29


def test_progress_tracker_resumes_committed_sessions_and_keeps_parallel_candidates():
    now = [100.0]
    tracker = SimulationProgressTracker(7, candidates_total=3, clock=lambda: now[0])
    tracker.update(RunProgress('planning', 4, 7, 3, 0))
    tracker.update(TurnProgress(4, 3, 20, 10, 60, '1/3'))
    snapshot = tracker.update(TurnProgress(4, 2, 20, 8, 72, '2/3'))
    assert snapshot['sessions_completed'] == 3
    assert [candidate['turn_index'] for candidate in snapshot['candidates']] == [3, 2]
    snapshot = tracker.update(ScoringProgress(4, 2, 12, 0, 3, 5, 25))
    assert snapshot['phase'] == 'scoring' and snapshot['scoring']['instruments_done'] == 2
    snapshot = tracker.update(RunProgress('planning', 5, 7, 4, 120))
    assert snapshot['candidates'] == [] and snapshot['scoring'] is None
    assert snapshot['sessions_completed'] == 4


def test_snapshot_is_durable_and_rejects_expired_or_old_attempts(tmp_path):
    database = str(tmp_path / 'workbench.sqlite3')
    init_db(database)
    jobs = JobManager(database)
    hub = EventHub(database)
    queued = jobs.enqueue_job('simulation', 'long', {'case_id': 'fixture'})
    first = jobs.claim_job('long', 'worker-one')
    payload = {'attempt': first.attempt, 'progress': {'attempt': first.attempt, 'revision': 1, 'phase': 'scoring'}}
    assert hub.emit(f'job:{queued.job_id}', 'simulation_status', payload, job_fence=(queued.job_id, first.attempt, 'worker-one'))
    assert jobs.get_job(queued.job_id).progress['phase'] == 'scoring'
    assert jobs.list_jobs('long')[0].progress['revision'] == 1
    connection = get_connection(database)
    connection.execute("UPDATE jobs SET status = 'queued' WHERE job_id = ?", (queued.job_id,))
    connection.close()
    second = jobs.claim_job('long', 'worker-two')
    assert second.attempt == first.attempt + 1
    assert jobs.get_job(queued.job_id).progress is None
    assert hub.emit(f'job:{queued.job_id}', 'simulation_status', payload, job_fence=(queued.job_id, first.attempt, 'worker-one')) is None
    connection = get_connection(database)
    connection.execute("UPDATE jobs SET lease_expires_at = '2000-01-01' WHERE job_id = ?", (queued.job_id,))
    connection.close()
    assert hub.emit(f'job:{queued.job_id}', 'simulation_status', {'attempt': second.attempt}, job_fence=(queued.job_id, second.attempt, 'worker-two')) is None
    assert len(hub.get_events(f'job:{queued.job_id}')) == 1


def test_utc_now_uses_microsecond_precision():
    from psychsandbox.domain import utc_now

    ts = utc_now()
    assert len(ts.split(".")[1]) >= 6
