"""量表评分公式、Logprob 概率期望门控与并行批评分契约测试。"""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from types import SimpleNamespace
import pytest
from tenacity import wait_none
from psychsandbox.domain import (
    LogprobScoringConfig,
    SandboxConfig,
    ScaleItem,
    ScaleItems,
)
from psychsandbox.evaluation import instrument_registry
from psychsandbox.evaluation.item_logprob import BatchItemRatings
from psychsandbox.evaluation.psycheval_supervisor import PsychEvalSupervisor
from psychsandbox.evaluation.scoring_probe import (
    PROBE_FIXTURE_DIALOGUE,
    probe_instrument_rating,
    write_probe_record,
)
from psychsandbox.logprob import (
    LogprobRefusalError,
    LogprobScoringUnsupported,
    logprob_band,
    parse_integer_token,
    rating_from_top_logprobs,
)
from psychsandbox.model_client import ModelGateway, OpenAICompatibleGateway
from psychsandbox.runtime import CounselingSandbox
from tests.deterministic_gateway import DeterministicGateway
from types import SimpleNamespace as NS
from psychsandbox.domain import LogprobScoringConfig, SandboxConfig, ScaleScore
from psychsandbox.evaluation.item_logprob import BatchScoringError, ratings_from_choice
from psychsandbox.evaluation.psycheval_supervisor import PsychEvalSupervisor, instrument_registry
from psychsandbox.logprob import LogprobScoringUnsupported, logprob_band, rating_from_top_logprobs
from tests.helpers import ScriptedSupervisorGateway, logprob_gateway as _logprob_gateway
from psychsandbox.domain import LogprobScoringConfig
from psychsandbox.evaluation import psycheval_supervisor as scoring
from psychsandbox.logprob import LogprobScoringUnsupported
from tests.helpers import ScriptedSupervisorGateway
from psychsandbox.domain import ScaleItem, ScaleItems, ScaleScore
from psychsandbox.evaluation.psycheval_supervisor import (
    Instrument,
    PsychEvalSupervisor,
    _specific_client_instruments,
)


# --- 来自 test_logprob_scoring.py ---
def token_prob(token: str, probability: float) -> SimpleNamespace:
    return SimpleNamespace(token=token, logprob=math.log(probability))


def _choice(*pairs, top: bool = True) -> SimpleNamespace:
    content = [SimpleNamespace(top_logprobs=[token_prob(t, p) for t, p in pairs] if top else None)]
    return SimpleNamespace(logprobs=SimpleNamespace(content=content))


def test_weighted_expectation_ignores_out_of_band_tokens():
    rating = rating_from_top_logprobs(
        [token_prob("3", 0.5), token_prob("5", 0.25), token_prob("9", 0.25)], band=(0, 6)
    )

    assert rating.mass == pytest.approx(0.75)
    assert rating.value == pytest.approx(2.75 / 0.75)
    assert dict(rating.distribution) == {3: pytest.approx(0.5), 5: pytest.approx(0.25)}
    assert rating.as_record()["distribution"] == {"3": 0.5, "5": 0.25}


def test_uniform_distribution_returns_the_middle_of_the_band():
    pairs = [(str(value), 1 / 7) for value in range(7)]

    rating = rating_from_top_logprobs([token_prob(t, p) for t, p in pairs], band=(0, 6))

    assert rating.mass == pytest.approx(1.0)
    assert rating.value == pytest.approx(3.0)


def test_mass_floor_boundary_is_exclusive_below_the_floor():
    accepted = rating_from_top_logprobs([token_prob("4", 0.25)], band=(0, 6))
    assert accepted.mass == pytest.approx(0.25)

    with pytest.raises(LogprobRefusalError) as error:
        rating_from_top_logprobs([token_prob("4", 0.24)], band=(0, 6))
    assert error.value.mass == pytest.approx(0.24)
    assert error.value.mass_floor == pytest.approx(0.25)
    assert error.value.band == (0, 6)
    assert dict(error.value.distribution) == {4: pytest.approx(0.24)}
    assert "0.2400" in str(error.value)



def test_custom_mass_floor_can_reject_a_usable_distribution():
    with pytest.raises(LogprobRefusalError):
        rating_from_top_logprobs([token_prob("3", 0.5), token_prob("5", 0.25)], band=(0, 6), mass_floor=0.9)


def test_duplicate_and_noisy_tokens_are_handled():
    rating = rating_from_top_logprobs(
        [
            token_prob("4", 0.2),
            token_prob(" 4", 0.2),
            token_prob("4.0", 0.3),
            token_prob("10", 0.1),
            token_prob("yes", 0.1),
            token_prob("5", 0.1),
        ],
        band=(0, 6),
    )

    assert dict(rating.distribution) == {4: pytest.approx(0.4), 5: pytest.approx(0.1)}
    assert rating.value == pytest.approx((4 * 0.4 + 5 * 0.1) / 0.5)


def test_integer_token_parsing_is_ascii_and_whole_number_only():
    cases = [("4", 4), (" 4 ", 4), ("+4", 4), ("-3", -3), ("4.0", None), ("", None), ("四", None), ("４", None)]
    for token, expected in cases:
        assert parse_integer_token(token) == expected


def test_malformed_logprob_entries_are_reported_as_unsupported():
    with pytest.raises(LogprobScoringUnsupported):
        rating_from_top_logprobs([SimpleNamespace(token=None, logprob=0.0)], band=(0, 6))
    with pytest.raises(LogprobScoringUnsupported):
        rating_from_top_logprobs([SimpleNamespace(token="4", logprob="high")], band=(0, 6))


def test_logprob_band_reads_integer_instrument_scales():
    for scale, expected in [((1.0, 5.0), (1, 5)), ((0.0, 6.0), (0, 6)), ((1.0, 7.0), (1, 7))]:
        assert logprob_band(scale) == expected


def test_logprob_band_rejects_scales_a_single_token_cannot_cover():
    for scale in [(0.0, 100.0), (0.5, 4.5), (1.0, 20.0)]:
        with pytest.raises(ValueError, match="logprob scoring"):
            logprob_band(scale)








def _supervisor(root, gateway, **kwargs) -> PsychEvalSupervisor:
    return PsychEvalSupervisor(gateway, Path(root) / "prompts" / "eval", **kwargs)


def _enabled(**overrides) -> LogprobScoringConfig:
    return LogprobScoringConfig(enabled=True, **overrides)


def _wai():
    return instrument_registry("cbt")["wai"]


def test_default_scoring_keeps_the_item_average(root):
    gateway = ScriptedSupervisorGateway(item_score=5.0)

    score = asyncio.run(_supervisor(root, gateway)._score(_wai(), "背景", "对话"))

    assert score.score == pytest.approx(10.0)
    assert score.item_scores == {"1": 5.0, "2": 5.0, "3": 5.0}
    assert gateway.rating_calls == []
    first = gateway.structured_calls[0]
    asyncio.run(_supervisor(root, gateway)._score(_wai(), "背景", "另一段对话"))
    second = gateway.structured_calls[1]
    assert first["input_payload"] == {"intake_form": "背景", "dialogue": "对话"}
    assert second["input_payload"] == {"intake_form": "背景", "dialogue": "另一段对话"}
    assert first["system_prompt"] == second["system_prompt"]
    assert "WAI" in first["system_prompt"]


def test_disabled_config_keeps_the_item_average(root):
    gateway = ScriptedSupervisorGateway(item_score=5.0)
    supervisor = _supervisor(root, gateway, logprob_scoring=LogprobScoringConfig(enabled=False))

    score = asyncio.run(supervisor._score(_wai(), "背景", "对话"))

    assert supervisor.logprob_scoring is None
    assert score.score == pytest.approx(10.0)
    assert gateway.rating_calls == []


def test_enabled_scoring_uses_the_weighted_rating_and_keeps_item_audit(root):
    gateway = ScriptedSupervisorGateway(item_score=5.0, probabilities={3: 0.5, 5: 0.5})
    supervisor = _supervisor(root, gateway, logprob_scoring=_enabled())

    score = asyncio.run(supervisor._score(_wai(), "背景标记INT", "对话标记DLG"))

    # Weighted rating 4.0 on the 1-5 band instead of the 5.0 item average.
    assert score.score == pytest.approx(7.5)
    assert score.item_scores == {str(i): 4.0 for i in range(1, 13)}
    assert len(score.item_logprobs) == 12
    assert len(gateway.structured_calls) == 0
    call = gateway.rating_calls[0]
    assert call["role"] == "supervisor"
    assert call["band"] == (1, 5)
    assert call["temperature"] == pytest.approx(0.0)
    assert call["top_logprobs"] == 20
    assert call["max_tokens"] == 8192
    assert call["mass_floor"] == pytest.approx(0.25)
    assert "WAI" in call["system_prompt"]
    assert "JSON" in call["system_prompt"]
    # Intake and dialogue are carried once, not appended twice.
    assert call["system_prompt"].count("背景标记INT") == 1
    assert call["system_prompt"].count("对话标记DLG") == 1


@pytest.mark.parametrize(
    "error",
    [
        LogprobRefusalError(mass=0.1, band=(1, 5), distribution={3: 0.1}, mass_floor=0.25),
        LogprobScoringUnsupported("no payload"),
        RuntimeError("This gateway does not support logprob scoring"),
    ],
)
def test_scoring_failures_propagate_instead_of_falling_back(root, error):
    gateway = ScriptedSupervisorGateway(rating_error=error)
    supervisor = _supervisor(root, gateway, logprob_scoring=_enabled())

    with pytest.raises(type(error)):
        asyncio.run(supervisor._score(_wai(), "背景", "对话"))


def test_rating_scoring_requires_the_optional_mode(root):
    supervisor = _supervisor(root, ScriptedSupervisorGateway())

    with pytest.raises(RuntimeError, match="not enabled"):
        asyncio.run(supervisor.score_instrument_items(_wai(), "背景", "对话"))




def test_composite_instruments_keep_their_official_formulas(root):
    panas_gateway = ScriptedSupervisorGateway(item_score=5.0, labels=list(_PANAS_ORDER))
    panas = asyncio.run(
        _supervisor(root, panas_gateway, logprob_scoring=_enabled())._score(
            instrument_registry("cbt")["panas"], "背景", "对话"
        )
    )
    rro_gateway = ScriptedSupervisorGateway(item_score=5.0)
    counselor, client = asyncio.run(
        _supervisor(root, rro_gateway, logprob_scoring=_enabled())._score_rro("背景", "对话")
    )

    assert panas.score == pytest.approx(5.0)  # (10 - 10 + 10) / 2 for flat item scores
    assert 0.0 <= counselor.score <= 10.0
    assert 0.0 <= client.score <= 10.0
    assert len(panas_gateway.rating_calls) == 1
    assert len(rro_gateway.rating_calls) == 1


def _probe_record(root, gateway, **overrides):
    return asyncio.run(
        probe_instrument_rating(
            gateway,
            Path(root) / "prompts" / "eval",
            instrument=instrument_registry("cbt")["wai"],
            intake="背景",
            dialogue=PROBE_FIXTURE_DIALOGUE,
            config=LogprobScoringConfig(**overrides),
        )
    )


def test_probe_records_a_supported_endpoint(root, tmp_path):
    gateway = ScriptedSupervisorGateway(item_score=5.0, probabilities={3: 0.5, 5: 0.5})

    record = _probe_record(root, gateway)

    assert record["supported"] is True
    assert record["accepted"] is True
    assert record["band"] == [1, 5]
    assert record["mass"] == pytest.approx(1.0)
    assert record["rating"]["value"] == pytest.approx(7.5)
    assert len(record["items"]) == 12
    assert all(item["distribution"] == {"3": pytest.approx(0.5), "5": pytest.approx(0.5)} for item in record["items"].values())
    assert record["dialogue_note"]  # the fixture is labelled, not passed off as data
    assert record["request"]["top_logprobs"] == 20
    path = write_probe_record(tmp_path / "invocation", record)
    assert path.name == "probe.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["rating"]["value"] == pytest.approx(7.5)


def test_probe_records_an_endpoint_without_logprobs(root):
    gateway = ScriptedSupervisorGateway(rating_error=LogprobScoringUnsupported("no payload"))

    record = _probe_record(root, gateway)

    assert record["supported"] is False
    assert record["accepted"] is False
    assert record["rating"] is None
    assert "unsupported" in record["error"]


def test_probe_records_a_refused_judgement(root):
    gateway = ScriptedSupervisorGateway(
        rating_error=LogprobRefusalError(
            mass=0.1, band=(1, 5), distribution={3: 0.1}, mass_floor=0.25
        )
    )

    record = _probe_record(root, gateway)

    assert record["supported"] is True
    assert record["accepted"] is False
    assert record["rating"] is None
    assert record["mass"] == pytest.approx(0.1)
    assert record["distribution"]["3"] == pytest.approx(0.1)
    assert "refused" in record["error"]


def test_probe_uses_its_own_config_not_a_disabled_block(root):
    gateway = ScriptedSupervisorGateway(item_score=5.0)

    record = _probe_record(root, gateway, top_logprobs=5, max_tokens=4, temperature=0.2)

    assert record["accepted"] is True
    assert gateway.rating_calls[0]["top_logprobs"] == 5
    assert gateway.rating_calls[0]["max_tokens"] == 4
    assert gateway.rating_calls[0]["temperature"] == pytest.approx(0.2)



def test_probe_cli_keeps_one_directory_per_invocation(
    monkeypatch, tmp_path, root, repository, sample_case
):
    from psychsandbox import cli

    gateway = ScriptedSupervisorGateway(item_score=5.0)
    monkeypatch.setattr(cli, "create_gateway", lambda **_kwargs: gateway)
    monkeypatch.setattr(cli.CaseRepository, "from_project", lambda _root: repository)
    monkeypatch.setenv("PSYCHSANDBOX_RUNTIME_DIR", str(tmp_path / "runtime"))
    args = cli.build_parser().parse_args(
        [
            "probe", "logprob-scoring",
            "--case", sample_case.case_id,
            "--instrument", "wai",
            "--json",
        ]
    )

    assert asyncio.run(cli._probe(args, Path(root))) == 0
    assert asyncio.run(cli._probe(args, Path(root))) == 0

    directories = sorted((tmp_path / "runtime").glob("*__probe-logprob-scoring__*"))
    assert len(directories) == 2
    for directory in directories:
        metadata = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        assert metadata["status"] == "completed"
        assert metadata["instrument"] == "wai"
        assert metadata["dialogue_source"] == "fixture"
        assert (directory / "probe.json").is_file()


def test_probe_cli_reports_an_unsupported_endpoint(
    monkeypatch, tmp_path, root, repository, sample_case
):
    from psychsandbox import cli

    gateway = ScriptedSupervisorGateway(rating_error=LogprobScoringUnsupported("no payload"))
    monkeypatch.setattr(cli, "create_gateway", lambda **_kwargs: gateway)
    monkeypatch.setattr(cli.CaseRepository, "from_project", lambda _root: repository)
    monkeypatch.setenv("PSYCHSANDBOX_RUNTIME_DIR", str(tmp_path / "runtime"))
    args = cli.build_parser().parse_args(
        ["probe", "logprob-scoring", "--case", sample_case.case_id, "--instrument", "wai"]
    )

    assert asyncio.run(cli._probe(args, Path(root))) == 1
    directory = next((tmp_path / "runtime").glob("*__probe-logprob-scoring__*"))
    metadata = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "inconclusive"
    assert metadata["supported"] is False
    assert (directory / "probe.json").is_file()


def test_probe_cli_rejects_an_unknown_instrument(
    monkeypatch, tmp_path, root, repository, sample_case
):
    from psychsandbox import cli

    monkeypatch.setattr(cli.CaseRepository, "from_project", lambda _root: repository)
    monkeypatch.setenv("PSYCHSANDBOX_RUNTIME_DIR", str(tmp_path / "runtime"))
    args = cli.build_parser().parse_args(
        ["probe", "logprob-scoring", "--case", sample_case.case_id, "--instrument", "not-a-scale"]
    )

    with pytest.raises(ValueError, match="unknown instrument"):
        asyncio.run(cli._probe(args, Path(root)))
    assert not list((tmp_path / "runtime").glob("*__probe-logprob-scoring__*"))




@pytest.mark.parametrize("enabled", [True, False])
def test_runtime_config_exposes_the_scoring_block(root, tmp_path, enabled):
    from psychsandbox.config import default_config

    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "runtime.yaml").write_text(
        "logprob_scoring:\n  enabled: " + str(enabled).lower() + "\n", encoding="utf-8"
    )
    block = default_config(tmp_path).logprob_scoring

    assert block.enabled is enabled
    assert SandboxConfig(project_root=Path(root)).logprob_scoring.enabled is False
    assert block.mass_floor == pytest.approx(0.25)
    assert (block.top_logprobs, block.max_tokens, block.temperature) == (20, 8192, 0.0)


def test_cli_flag_enables_the_scoring_block(root):
    from psychsandbox import cli

    args = cli.build_parser().parse_args(
        ["--root", str(root), "simulate", "--case", "psycheval-cbt-001", "--logprob-scoring"]
    )

    assert cli._config(args).logprob_scoring.enabled is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"mass_floor": 0.0},
        {"mass_floor": 1.5},
        {"top_logprobs": 21},
        {"max_tokens": 0},
        {"temperature": 3.0},
    ],
)
def test_scoring_config_validates_its_budget(overrides):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        LogprobScoringConfig(**overrides)

class ItemAverageOnlyGateway(DeterministicGateway):
    """Offline double that stays item-average only: no logprob capability."""


def test_enabled_logprob_fails_loudly_without_substituting_item_averages(
    root, tmp_path, repository
):
    config = SandboxConfig(
        project_root=root,
        max_turns_per_session=1,
        database_path=tmp_path / "default-logprob.sqlite3",
        trace_dir=tmp_path / "default-logprob-traces",
        rft={"enabled": False},
        logprob_scoring=_enabled(),
    )
    sandbox = CounselingSandbox(
        config, gateway=ItemAverageOnlyGateway(), repository=repository
    )
    messages: list[str] = []
    try:
        result = asyncio.run(
            sandbox.run_case(
                "psycheval-cbt-001", session_count=1, progress_callback=messages.append
            )
        )
        assert config.logprob_scoring.enabled is True
        assert result.holistic_report is None
        assert sandbox.store.load_holistic_report(result.run_id) is None
        assert any("整体督导评估失败" in message for message in messages)
    finally:
        sandbox.store.close()


# --- 来自 test_item_logprob.py ---
def choice(text, *, byte_tokens=False, probabilities=None):
    probabilities = probabilities or {2: 0.4, 4: 0.6}
    tokens = []
    for char in text:
        for piece in ([bytes([b]) for b in char.encode()] if byte_tokens else [char.encode()]):
            tokens.append(NS(token=char, bytes=list(piece), logprob=math.log(probabilities.get(int(char), .1))
                             if char.isascii() and char.isdigit() else 0.0,
                             top_logprobs=[NS(token=str(k), logprob=math.log(v)) for k, v in probabilities.items()]))
    return NS(finish_reason="stop", message=NS(content=text), logprobs=NS(content=tokens))


def batch(payload=None, **kwargs):
    return choice(json.dumps(payload or {"items": [{"item": "1", "score": 2}]},
                             ensure_ascii=False), **kwargs)


def score(response, ids=("1",), band=(0, 6)):
    return ratings_from_choice(response, expected_ids=ids, band=band)


def test_score_path_ignores_numbers_in_ids_and_escaped_evidence():
    response = batch({"items": [{"evidence_pos": ['中文 9，\"score\":9'],
                                  "score": 2, "item": "1"}]}, byte_tokens=True)
    result = score(response)
    assert result.items.items[0].score == pytest.approx(3.2)
    assert result.records["1"]["mass"] == pytest.approx(1)
    assert result.records["1"]["sampled_score"] == 2


def test_reordered_items_are_scored_by_id():
    result = score(batch({"items": [{"item": "2", "score": 4}, {"item": "1", "score": 2}]}), ids=("1", "2"))
    assert set(result.records) == {"1", "2"}
    assert all(item.score == pytest.approx(3.2) for item in result.items.items)


def test_invalid_json_and_item_contracts_fail_without_score():
    payloads = [
        '{"items":[{"item":"1","score":2,"score":4}]}',
        '{"items":[{"item":"1","score":2}],"items":[]}',
        '{"items":[{"item":"1","score":2},{"item":"1","score":4}]}',
        '{"items":[]}', '{"items":[{"item":"2","score":2}]}',
        '{"items":[{"item":"1","score":2.0}]}',
        '{"items":[{"item":"1","score":"2"}]}',
        '{"items":[{"item":"1","score":true}]}',
        '{"items":[{"item":"1","score":9}]}',
        '{"items":[{"item":"1","score":NaN}]}',
        '{"items":[{"item":"1","score":2}]} trailing',
        '{"items":[{"item":"1","score":2}',
    ]
    for text in payloads:
        with pytest.raises(BatchScoringError):
            score(choice(text))


def test_merged_score_token_is_not_scored_as_an_integer():
    response = batch()
    tokens = response.logprobs.content
    index = response.message.content.index('2')
    tokens[index].bytes += tokens[index + 1].bytes
    tokens[index].token += tokens[index + 1].token
    del tokens[index + 1]
    with pytest.raises(BatchScoringError) as error:
        score(response)
    assert "JSON syntax" in error.value.records["1"]["error"]


def test_missing_top_logprobs_fails_even_with_sampled_score():
    response = batch()
    response.logprobs.content[response.message.content.index('2')].top_logprobs = []
    with pytest.raises(BatchScoringError):
        score(response)


def test_sampled_score_metadata_must_be_valid_even_when_in_top():
    for field, value in [("token", "wrong"), ("logprob", math.nan), ("logprob", .1)]:
        response = batch()
        setattr(response.logprobs.content[response.message.content.index('2')], field, value)
        with pytest.raises(BatchScoringError):
            score(response)


def test_missing_sampled_candidate_is_added_exactly_once():
    response = batch(probabilities={4: .6})
    result = score(response)
    assert result.records["1"]["mass"] == pytest.approx(.7)
    assert result.items.items[0].score == pytest.approx(2.6 / .7)


def test_refusal_retains_each_items_diagnostic_and_invalidates_batch():
    with pytest.raises(BatchScoringError) as error:
        score(batch(probabilities={2: .1}))
    record = error.value.records["1"]
    assert record["accepted"] is False
    assert record["mass"] == pytest.approx(.1)
    assert error.value.supported is True


@pytest.mark.parametrize("attribute,value", [("finish_reason", "length"), ("logprobs", None)])
def test_truncation_and_missing_payload_fail(attribute, value):
    response = batch()
    setattr(response, attribute, value)
    with pytest.raises(BatchScoringError):
        score(response)


def test_only_recognized_terminal_eos_can_be_excluded():
    response = batch()
    marker = '<｜end▁of▁sentence｜>'
    response.logprobs.content.append(NS(token=marker, bytes=list(marker.encode())))
    assert score(response).items.items[0].score == pytest.approx(3.2)
    response.logprobs.content[-1] = NS(token='extra', bytes=list(b'extra'))
    with pytest.raises(BatchScoringError, match="reconstruct"):
        score(response)


def test_invalid_logprobs_are_not_clamped():
    for number in [math.nan, math.inf, .1, "bad"]:
        with pytest.raises(LogprobScoringUnsupported):
            rating_from_top_logprobs([NS(token="2", logprob=number)], band=(0, 6))


def test_negative_infinity_is_zero_and_duplicate_token_is_not_double_counted():
    token = NS(token="2", logprob=math.log(.4))
    result = rating_from_top_logprobs([token, token, NS(token="3", logprob=-math.inf)], band=(0, 6))
    assert result.mass == pytest.approx(.4)


def test_excess_or_conflicting_probability_mass_fails():
    for entries in ([NS(token="2", logprob=0), NS(token="4", logprob=0)],
                    [NS(token="2", logprob=0), NS(token="2", logprob=-1)]):
        with pytest.raises(LogprobScoringUnsupported):
            rating_from_top_logprobs(entries, band=(0, 6))


def test_strict_single_digit_band():
    for band in [(10, 11), (-1, 5), (4, 4), (6, 0), (math.inf, 6)]:
        with pytest.raises(ValueError):
            logprob_band(band)


def test_batch_gateway_contract(tmp_path):
    gateway, completions = _logprob_gateway(tmp_path, NS(choices=[batch()]))
    result = asyncio.run(gateway.complete_item_ratings(role="supervisor", system_prompt="JSON",
                         input_payload={}, expected_ids=("1",), band=(0, 6)))
    assert result.items.items[0].score == pytest.approx(3.2)
    request = completions.calls[0]
    assert request["temperature"] == 0
    assert request["max_tokens"] == 8192
    assert request["top_logprobs"] == 20
    assert request["logprobs"] is True
    assert "response_format" not in request and "tools" not in request


@pytest.mark.parametrize("therapy", ["cbt", "behavioral", "humanistic_existential", "psychodynamic", "postmodern"])
def test_full_therapy_batches_cover_every_item_and_preserve_formula(root, therapy):
    gateway = ScriptedSupervisorGateway(probabilities={2: .4, 4: .6})
    supervisor = PsychEvalSupervisor(gateway, root / 'prompts/eval', logprob_scoring=LogprobScoringConfig(enabled=True))
    groups = asyncio.run(supervisor._score_instruments(therapy, "背景", "对话"))
    scores = [item for group in groups for item in group]
    assert all(item.item_logprobs for item in scores)
    assert gateway.structured_calls == []
    assert all(len(item.item_scores) == len(item.item_logprobs) for item in scores)
    assert next(item for item in scores if item.name == 'panas').score == 5
    assert len(next(item for item in scores if item.name == 'custom_dim').item_scores) == 65
    assert len(next(item for item in scores if item.name == 'scl90').item_scores) == 90


def test_stale_catalog_rejected_before_judgement(root, tmp_path):
    import shutil
    shutil.copytree(root / 'prompts/eval', tmp_path / 'eval')
    path = tmp_path / 'eval/wai/wai.txt'
    path.write_text('changed prompt', encoding='utf-8')
    gateway = ScriptedSupervisorGateway()
    supervisor = PsychEvalSupervisor(gateway, tmp_path / 'eval', logprob_scoring=LogprobScoringConfig(enabled=True))
    with pytest.raises(ValueError, match='stale'):
        asyncio.run(supervisor._score(instrument_registry('cbt')['wai'], 'i', 'd'))
    assert gateway.rating_calls == []


def test_legacy_scale_scores_load_without_audit():
    score = ScaleScore(name="wai", level="counselor", category="therapy_shared",
                       direction="higher_better", score=5, item_scores={"1": 3})
    assert score.item_logprobs == {}


def test_default_temperatures_and_explicit_override(root):
    from psychsandbox.config import default_config
    for config in (SandboxConfig(project_root=root), default_config(root)):
        assert (config.temperature_client, config.temperature_counselor, config.temperature_supervisor,
                config.temperature_client_planner, config.temperature_control) == (.7, .9, 0, 0, 0)
        assert config.rft.judge_temperature == config.logprob_scoring.temperature == 0
    assert SandboxConfig(project_root=root, temperature_control=.2).temperature_control == .2


@pytest.mark.parametrize("rft", [False, True])
def test_all_runtime_calls_use_task_temperature(root, tmp_path, repository, rft):
    from psychsandbox.runtime import CounselingSandbox
    from psychsandbox.domain import RFTConfig
    from tests.helpers import RolloutGateway

    class RecordingGateway(RolloutGateway):
        def __init__(self):
            super().__init__()
            self.calls = []

        async def complete_structured(self, **kwargs):
            self.calls.append((kwargs["output_schema"].__name__, kwargs["temperature"]))
            return await super().complete_structured(**kwargs)

    gateway = RecordingGateway()
    config = SandboxConfig(project_root=root, max_turns_per_session=2,
                           trace_dir=tmp_path / 'runs', database_path=tmp_path / 'store.sqlite3',
                           logprob_scoring=LogprobScoringConfig(enabled=False),
                           rft=RFTConfig(enabled=rft, candidates=2, min_eligible=2))
    sandbox = CounselingSandbox(config, gateway=gateway, repository=repository)
    try:
        asyncio.run(sandbox.run_case('psycheval-cbt-001', session_count=1))
        assert gateway.calls
        for schema, temperature in gateway.calls:
            expected = .9 if schema == 'CounselorActorOutput' else .7 if schema == 'ClientUtterance' else 0
            assert temperature == expected, schema
        trace = json.loads((sandbox.run_dir / 'trajectory.jsonl').read_text(encoding='utf-8'))
        assert trace['model_config_snapshot']['temperature_control'] == 0
        assert trace['model_config_snapshot']['scoring_method'] == 'discrete_items_v1'
    finally:
        sandbox.store.close()


def test_rft_resume_rejects_historical_scoring_method(root, tmp_path, repository):
    from tests.helpers import RolloutGateway, sandbox_for

    sandbox = sandbox_for(root, tmp_path, RolloutGateway(), repository)
    try:
        first = asyncio.run(sandbox.run_case('psycheval-cbt-001', session_count=1))
        row = sandbox.store.load_run_metadata(first.run_id)
        saved = row['config']
        saved['logprob_scoring'] = {'enabled': True}  # historical overall-rating method
        sandbox.store.connection.execute('UPDATE experiment_runs SET config_json=? WHERE run_id=?',
                                         (json.dumps(saved), first.run_id))
        sandbox.store.connection.commit()
        sandbox.config.logprob_scoring = LogprobScoringConfig(enabled=True)
        before = (sandbox.run_dir / 'trajectory.jsonl').read_bytes()
        with pytest.raises(ValueError, match='scoring method'):
            asyncio.run(sandbox.run_case(first.case_id, session_count=2, resume_run_id=first.run_id))
        assert (sandbox.run_dir / 'trajectory.jsonl').read_bytes() == before
        assert len(sandbox.store.load_sessions(first.run_id)) == 1
    finally:
        sandbox.store.close()


def test_shared_supervisor_keeps_concurrent_candidate_audits_separate(root):
    class InterleavedGateway(ScriptedSupervisorGateway):
        async def complete_item_ratings(self, **kwargs):
            await asyncio.sleep(0)
            return await super().complete_item_ratings(**kwargs)

    supervisor = PsychEvalSupervisor(InterleavedGateway(), root / 'prompts/eval',
                                    logprob_scoring=LogprobScoringConfig(enabled=True))

    async def scenario():
        registry = instrument_registry('cbt')
        return await asyncio.gather(supervisor._score(registry['ctrs'], 'i', 'candidate A'),
                                    supervisor._score(registry['custom_dim'], 'i', 'candidate B'))

    left, right = asyncio.run(scenario())
    assert len(left.item_logprobs) == 6
    assert len(right.item_logprobs) == 65
    assert all(key.startswith('ctrs/') for key in left.item_logprobs)
    assert all(key.startswith('custom_dim/') for key in right.item_logprobs)


def test_cli_explicitly_disables_default_logprob(root):
    from psychsandbox.cli import build_parser, _config
    args = build_parser().parse_args(['--root', str(root), 'simulate', '--case', 'psycheval-cbt-001',
                                     '--no-logprob-scoring'])
    assert _config(args).logprob_scoring.enabled is False


def test_catalog_covers_exact_prompt_tree_and_registered_bands(root):
    import hashlib
    catalog = json.loads((root / 'prompts/eval/_scoring/item_catalog.json').read_text(encoding='utf-8'))
    files = {p.relative_to(root / 'prompts/eval').as_posix() for p in (root / 'prompts/eval').rglob('*.txt')}
    assert set(catalog) == files
    for source, entry in catalog.items():
        assert len(set(entry['ids'])) == len(entry['ids']) > 0
        assert entry['source'] == 'prompts/eval/' + source
        assert hashlib.sha256((root / entry['source']).read_text(encoding="utf-8").encode("utf-8")).hexdigest() == entry['sha256']
    for therapy in ['cbt', 'behavioral', 'humanistic_existential', 'psychodynamic', 'postmodern']:
        supervisor = PsychEvalSupervisor(ScriptedSupervisorGateway(), root / 'prompts/eval')
        for instrument in instrument_registry(therapy).values():
            for name in instrument.prompt_files:
                source = supervisor._resolve_prompt(name).relative_to(root / 'prompts/eval').as_posix()
                assert tuple(catalog[source]['band']) == instrument.scale


# --- 来自 test_parallel_scoring.py ---
@pytest.mark.parametrize("therapy,requests", [
    ("cbt", 17),
])
@pytest.mark.parametrize("logprobs", [False, True])
def test_parallel_scoring_matches_serial_formulas_order_and_audits(root, monkeypatch, therapy, requests, logprobs):
    class YieldingGateway(ScriptedSupervisorGateway):
        active = peak = 0

        async def complete_structured(self, **kwargs):
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0)
                assert kwargs["input_payload"] == {
                    "intake_form": "UNIQUE_INTAKE_MARKER", "dialogue": "UNIQUE_DIALOGUE_MARKER",
                }
                assert "UNIQUE_INTAKE_MARKER" not in kwargs["system_prompt"]
                assert "UNIQUE_DIALOGUE_MARKER" not in kwargs["system_prompt"]
                return await super().complete_structured(**kwargs)
            finally:
                self.active -= 1

        async def complete_item_ratings(self, **kwargs):
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0)
                return await super().complete_item_ratings(**kwargs)
            finally:
                self.active -= 1

    def perform():
        gateway = YieldingGateway(probabilities={2: .4, 4: .6})
        supervisor = PsychEvalSupervisor(gateway, root / "prompts/eval",
            logprob_scoring=LogprobScoringConfig(enabled=logprobs))
        ticks = []
        groups = asyncio.run(supervisor._score_instruments(
            therapy, "UNIQUE_INTAKE_MARKER", "UNIQUE_DIALOGUE_MARKER",
            on_step=lambda done, total, key: ticks.append((done, total, key)),
        ))
        assert len(gateway.rating_calls or gateway.structured_calls) == requests
        assert [done for done, _, _ in ticks] == list(range(1, 10))
        assert len({key for _, _, key in ticks}) == 9
        assert gateway.active == 0
        return [[score.model_dump() for score in group] for group in groups], gateway.peak

    parallel, peak = perform()

    async def serial(coroutines):
        return [await coroutine for coroutine in coroutines]

    monkeypatch.setattr(scoring, "gather_and_drain", serial)
    sequential, serial_peak = perform()
    assert parallel == sequential
    assert peak > 1 and serial_peak == 1


def test_subprompts_run_together_and_failure_cancels_remaining_files(root):
    started = set()
    stopped = set()
    all_started = asyncio.Event()
    supervisor = PsychEvalSupervisor(ScriptedSupervisorGateway(), root / "prompts/eval")
    instrument = instrument_registry("cbt")["ctrs"]

    async def collect(relative, intake, dialogue, *, records):
        started.add(relative)
        if len(started) == len(instrument.prompt_files):
            all_started.set()
        try:
            await asyncio.wait_for(all_started.wait(), 2)
            if relative == instrument.prompt_files[0]:
                raise LogprobScoringUnsupported("missing item distribution")
            await asyncio.Event().wait()
        finally:
            stopped.add(relative)

    supervisor._collect_items = collect
    with pytest.raises(LogprobScoringUnsupported, match="missing item distribution"):
        asyncio.run(supervisor._score(instrument, "intake", "dialogue"))
    assert started == stopped == set(instrument.prompt_files)


def test_whole_scoring_pass_drains_other_instruments_on_failure(root):
    supervisor = PsychEvalSupervisor(ScriptedSupervisorGateway(), root / "prompts/eval")
    running = 0
    ready = asyncio.Event()

    async def collect(relative, intake, dialogue, *, records=None):
        nonlocal running
        running += 1
        if running == 24:
            ready.set()
        try:
            await asyncio.wait_for(ready.wait(), 2)
            if relative == "wai/wai.txt":
                raise ValueError("invalid scale JSON")
            await asyncio.Event().wait()
        finally:
            running -= 1

    supervisor._collect_items = collect
    with pytest.raises(ValueError, match="invalid scale JSON"):
        asyncio.run(supervisor._score_instruments("humanistic_existential", "i", "d"))
    assert running == 0


# --- 来自 test_supervisor_scoring.py ---
def test_stai_is_higher_better():
    instruments = _specific_client_instruments("behavioral")
    assert instruments["stai"].direction == "higher_better"


@pytest.mark.parametrize(
    ("direction", "scale", "values", "expected"),
    [
        ("higher_better", (1.0, 5.0), [3.0], 5.0),
        # Lower-better symptom scales stay raw (higher = worse), matching the
        # official eval methods; the RFT reward inverts their delta, not this.
        ("lower_better", (0.0, 4.0), [2.0], 5.0),
        ("lower_better", (0.0, 3.0), [3.0], 10.0),
    ],
)
def test_normalize_returns_raw_without_inversion(direction, scale, values, expected):
    instrument = Instrument("x", "client", "therapy_shared", direction, ("p",), scale=scale)
    assert PsychEvalSupervisor._normalize(instrument, values) == pytest.approx(expected)


def test_overall_is_direction_aware():
    scores = [
        ScaleScore(
            name="wai", level="counselor", category="therapy_shared",
            direction="higher_better", score=8.0,
        ),
        ScaleScore(
            name="scl90", level="client", category="therapy_shared",
            direction="lower_better", score=3.0,
        ),
    ]
    # wai 8.0 + (10 - scl90 3.0) = 15.0 -> 7.5
    assert PsychEvalSupervisor._overall(scores) == pytest.approx(7.5)




class PanasGateway:
    def __init__(self, positive_score: float, negative_score: float) -> None:
        self._scores = {
            name: positive_score if index < 10 else negative_score
            for index, name in enumerate(_PANAS_ORDER)
        }

    async def complete_structured(self, **kwargs):
        return ScaleItems(
            items=[
                ScaleItem(item=name, score=self._scores[name])
                for name in _PANAS_ORDER
            ]
        )


def _panas_supervisor(root: Path, gateway: PanasGateway) -> PsychEvalSupervisor:
    return PsychEvalSupervisor(gateway, Path(root) / "prompts" / "eval")


@pytest.mark.parametrize(
    ("positive", "negative", "expected"),
    [
        # (positive - negative + 10) / 2 with each item mapped (score - 1) * 2.5
        (5, 1, 10.0),
        (5, 5, 5.0),
        (1, 5, 0.0),
    ],
)
def test_panas_uses_affect_balance(root, positive, negative, expected):
    supervisor = _panas_supervisor(root, PanasGateway(positive, negative))
    instrument = Instrument(
        "panas", "client", "therapy_shared", "higher_better", ("panas/panas.txt",)
    )
    result = asyncio.run(supervisor._score_panas(instrument, "", ""))
    assert result.score == pytest.approx(expected)
    assert len(result.item_scores) == 20


from tests.helpers import ScriptedSupervisorGateway, logprob_gateway as _logprob_gateway, token_prob  # noqa: E402

_PANAS_ORDER = [
    "Interested", "Excited", "Strong", "Enthusiastic", "Proud",
    "Alert", "Inspired", "Determined", "Attentive", "Active",
    "Distressed", "Upset", "Guilty", "Scared", "Hostile",
    "Irritable", "Ashamed", "Nervous", "Jittery", "Afraid",
]


def test_item_logprob_rejects_sampled_and_top_conflict():
    from types import SimpleNamespace as NS
    from psychsandbox.evaluation.item_logprob import BatchScoringError, ratings_from_choice
    import math

    # 采样得分 token '2' 存在于文本中，但 top_logprobs 声明只有 '5' 且概率之和无法自洽
    payload = '{"items":[{"item":"1","score":2}]}'
    tokens = []
    for ch in payload:
        top = [NS(token="5", logprob=math.log(0.95))] if ch == "2" else [NS(token=ch, logprob=0.0)]
        tokens.append(NS(token=ch, bytes=list(ch.encode()), logprob=0.0 if ch != "2" else math.log(0.95), top_logprobs=top))
    resp = NS(finish_reason="stop", message=NS(content=payload), logprobs=NS(content=tokens))
    with pytest.raises(BatchScoringError):
        ratings_from_choice(resp, expected_ids=("1",), band=(0, 6))
