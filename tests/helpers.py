"""跨测试文件复用的公共离线测试桩与构造辅助函数（无 pytest 用例）。"""

from __future__ import annotations

import asyncio
import math
import re
from pathlib import Path
from types import SimpleNamespace

from psychsandbox.domain import (
    ClientState,
    CounselorActorOutput,
    CounselorDecision,
    CounselorSessionReview,
    Message,
    RFTConfig,
    SandboxConfig,
    ScaleItem,
    ScaleItems,
    ScaleScore,
    SessionEvaluationReport,
    SessionPlan,
    SessionRecord,
    SessionSafetyVerdict,
    SessionStage,
)
from psychsandbox.evaluation.item_logprob import BatchItemRatings
from psychsandbox.logprob import rating_from_top_logprobs
from psychsandbox.model_client import (
    DEFAULT_MAX_ATTEMPTS,
    ModelGateway,
    OpenAICompatibleGateway,
)
from psychsandbox.runtime import CounselingSandbox, SQLiteStore
from psychsandbox.runtime.rollout import SessionRolloutRunner
from tests.deterministic_gateway import (
    DISABLED_LOGPROB_SCORING,
    DeterministicGateway,
)


def record(stage: SessionStage = SessionStage.CONCEPTUALIZATION) -> SessionRecord:
    return SessionRecord(
        session_id="s1",
        session_index=1,
        plan=SessionPlan(session_index=1, stage=stage, objectives=["确认下一步行动"]),
        initial_state=ClientState(),
        final_state=ClientState(),
        messages=[Message(session_index=1, turn_index=1, role="client", content="今天很累了。")],
        decisions=[
            CounselorDecision(
                assessment="暂定进度",
                state_observation="疲劳",
                strategy="收尾",
                goal_progress=0.95,
            )
        ],
        summary="来访者疲劳，本场结束。",
        end_reason="counselor_stopped",
    )


class FakeCompletions:
    def __init__(self, responses: list[str]):
        self.responses = iter(responses)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        content = next(self.responses)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )


def structured_gateway(tmp_path: Path, responses: list[str]) -> tuple[
    OpenAICompatibleGateway, FakeCompletions
]:
    completions = FakeCompletions(responses)
    gateway = object.__new__(OpenAICompatibleGateway)
    gateway.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    gateway.models = {
        "client": "ecnu-plus",
        "counselor": "ecnu-plus",
        "supervisor": "ecnu-plus",
        "summarizer": "ecnu-plus",
    }
    gateway.json_schema_roles = {"client", "counselor", "supervisor", "summarizer"}
    gateway.max_tokens = 2048
    gateway.max_attempts = DEFAULT_MAX_ATTEMPTS
    gateway.diagnostic_dir = tmp_path / "diagnostics"
    return gateway, completions


class ResultCompletions:
    """Offline stand-in returning a prebuilt response object for ``chat.completions``."""

    def __init__(self, result) -> None:
        self.result = result
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


def logprob_gateway(tmp_path: Path, result) -> tuple[OpenAICompatibleGateway, ResultCompletions]:
    completions = ResultCompletions(result)
    gateway = object.__new__(OpenAICompatibleGateway)
    gateway.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    gateway.models = {"supervisor": "ecnu-plus"}
    gateway.max_tokens = 2048
    gateway.max_attempts = 3
    gateway.diagnostic_dir = tmp_path / "diagnostics"
    return gateway, completions


def token_prob(token: str, probability: float) -> SimpleNamespace:
    return SimpleNamespace(token=token, logprob=math.log(probability))


class ScriptedSupervisorGateway(ModelGateway):
    """Offline supervisor double: item-level JSON plus a scripted distribution."""

    provider_name = "logprob-test"

    def __init__(
        self,
        *,
        item_score: float = 5.0,
        labels: list[str] | None = None,
        probabilities: dict[int, float] | None = None,
        rating_error: Exception | None = None,
    ) -> None:
        self.item_score = item_score
        self.labels = labels or [str(index) for index in range(1, 4)]
        self.probabilities = probabilities or {3: 0.5, 5: 0.5}
        self.rating_error = rating_error
        self.structured_calls: list[dict] = []
        self.rating_calls: list[dict] = []

    async def complete_structured(self, **kwargs):
        self.structured_calls.append(kwargs)
        return ScaleItems(
            items=[ScaleItem(item=label, score=self.item_score) for label in self.labels]
        )

    async def complete_item_ratings(self, **kwargs):
        self.rating_calls.append(kwargs)
        if self.rating_error is not None:
            raise self.rating_error
        rating = rating_from_top_logprobs(
            [token_prob(str(token), probability) for token, probability in self.probabilities.items()],
            band=kwargs["band"],
            mass_floor=kwargs["mass_floor"],
        )
        labels = kwargs["expected_ids"]
        return BatchItemRatings(
            ScaleItems(items=[ScaleItem(item=label, score=rating.value) for label in labels]),
            {label: {**rating.as_record(), "accepted": True} for label in labels},
        )


def session_for(index, plan, state, *, text=None) -> SessionRecord:
    return SessionRecord(
        session_id=f"session-{plan.session_index}-{index}",
        session_index=plan.session_index,
        plan=plan.model_copy(deep=True),
        initial_state=state.model_copy(deep=True),
        final_state=state.model_copy(deep=True),
        summary=f"候选 {index}",
        end_reason="max_turns",
        messages=[
            Message(session_index=plan.session_index, turn_index=0, role="client", content="我想慢慢谈一谈"),
            Message(
                session_index=plan.session_index,
                turn_index=1,
                role="counselor",
                content=text or f"我愿意理解你的感受，先从片段 {index} 谈起",
            ),
        ],
        turn_records=[{"turn_index": 1}],
    )


def report_for(session: SessionRecord, score: float) -> SessionEvaluationReport:
    def scale(name, level):
        return ScaleScore(
            name=name,
            level=level,
            category="therapy_shared",
            direction="higher_better",
            score=float(score),
        )

    return SessionEvaluationReport(
        session_index=session.session_index,
        therapy=session.plan.therapy,
        counselor_shared=[scale("wai", "counselor")],
        counselor_specific=[],
        client_shared=[scale("srs", "client")],
        client_specific=[],
        counselor_overall=float(score),
        client_overall=6.0,
    )


class Judge:
    def __init__(self):
        self.calls: list[str] = []

    async def evaluate(self, session, case, memory_before):
        del case, memory_before
        self.calls.append(session.session_id)
        index = int(session.session_id.split("-")[-1])
        report = report_for(session, 6 + index)
        session.safety_verdict = SessionSafetyVerdict(
            session_index=session.session_index, passed=True,
        )
        return report


def runner_for(setup, judge=None, **settings) -> SessionRolloutRunner:
    *_, store, path = setup
    config = RFTConfig(enabled=True, candidates=3, **settings)
    return SessionRolloutRunner(config, judge or Judge(), store, path)


async def run_rollout(runner, setup, generate, **kwargs):
    case, memory, plan, state, _, _ = setup
    return await runner.run(
        run_id="run-test",
        plan=plan,
        memory=memory,
        state=state,
        case=case,
        previous=None,
        generate=generate,
        notify=lambda _: None,
        **kwargs,
    )


class RolloutGateway(DeterministicGateway):
    """Distinct offline draws; never an available production provider."""

    def __init__(self):
        self.branches = {}
        self.review_payloads = []
        self.fail_judge = False

    async def complete_structured(self, **kwargs):
        schema = kwargs["output_schema"]
        if schema is ScaleItems:
            if self.fail_judge:
                raise RuntimeError("judge temporarily unavailable")
            dialogue = kwargs["input_payload"]["dialogue"]
            match = re.search(r"离线样本 (\d+)", dialogue)
            number = int(match.group(1)) if match else 0
            score = 5.0 if number % 2 == 0 else 4.0
            return ScaleItems(items=[ScaleItem(item=str(i), score=score) for i in range(1, 16)])
        if schema is CounselorSessionReview:
            self.review_payloads.append(kwargs["input_payload"])
        result = await super().complete_structured(**kwargs)
        if schema is CounselorActorOutput:
            task = asyncio.current_task()
            if task not in self.branches:
                self.branches[task] = len(self.branches) + 1
            result.response += f"（离线样本 {self.branches[task]}）"
        return result


def sandbox_for(root, tmp_path, gateway, repository) -> CounselingSandbox:
    return CounselingSandbox(
        SandboxConfig(
            project_root=root,
            max_turns_per_session=1,
            logprob_scoring=DISABLED_LOGPROB_SCORING,
            database_path=tmp_path / "course.sqlite3",
            trace_dir=tmp_path / "artifacts",
            rft={"enabled": True, "candidates": 2},
        ),
        gateway=gateway,
        repository=repository,
    )
