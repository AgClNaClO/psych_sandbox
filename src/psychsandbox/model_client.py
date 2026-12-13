from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic import BaseModel, ValidationError

from .domain import ClinicalSummary, CounselorActorOutput, ScaleItems
from .prompt_payloads import compact_observation
from .concurrency import gather_and_drain, model_concurrency
from .request_control import (
    RequestSlots, RequestTiming, current_request, instrumented_http_client,
)

if TYPE_CHECKING:
    from .evaluation.item_logprob import BatchItemRatings
from tenacity import AsyncRetrying, stop_after_attempt, wait_exponential

from .logprob import (
    DEFAULT_MASS_FLOOR,
    DEFAULT_MAX_TOKENS,
    DEFAULT_TEMPERATURE,
    DEFAULT_TOP_LOGPROBS,
    LogprobScoringUnsupported,
    NumericRating,
    RatingBand,
    rating_from_choice,
)


ECNU_JSON_SCHEMA_MODELS = {"ecnu-plus", "ecnu-turbo"}
ECNU_BASE_URL = "https://chat.ecnu.edu.cn/open/api/v1"
# ChatECNU embedding contract, measured against the live endpoint on 2026-09-28:
# 32 inputs per request succeed, 33 or more answer HTTP 500; a single input of
# 8192 characters succeeds, 8200 characters answer HTTP 500. The character limit
# is per input, not per request (32 x 300 and 4 x 3000 characters both succeed).
ECNU_EMBEDDING_MAX_CHARS = 8192
ECNU_EMBEDDING_MAX_BATCH = 32
# Other OpenAI-compatible services keep the original engineering budget.
DEFAULT_EMBEDDING_MAX_BATCH = 64
_diagnostic_scope: ContextVar[Path | None] = ContextVar("model_diagnostic_scope", default=None)
_request_meta: ContextVar[dict | None] = ContextVar("model_request_meta", default=None)

# Transport attempts per model call. The default reproduces the previous
# hard-coded tenacity budget; a run that has to survive a 5xx storm can raise
# it with ``MODEL_MAX_ATTEMPTS``. The OpenAI SDK keeps its own built-in
# retries, so the HTTP attempt count is ``attempts * (1 + SDK retries)``.
DEFAULT_MAX_ATTEMPTS = 3
TRANSPORT_RETRY_WAIT = wait_exponential(min=1, max=8)
# One initial response, one repair, then a fresh generation from original input.
STRUCTURED_OUTPUT_MAX_ATTEMPTS = 3


def _usage_metrics(usage: Any) -> dict[str, int | None]:
    """Only report provider counters. Missing cache telemetry is not a zero."""
    def field(obj: Any, name: str) -> Any:
        return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)

    counts = {key: field(usage, key) for key in
              ("prompt_tokens", "completion_tokens", "total_tokens")}
    prompt = counts["prompt_tokens"]
    if type(prompt) is int and prompt >= 0:
        for cached in (
            field(field(usage, "prompt_tokens_details"), "cached_tokens"),
            field(usage, "prompt_cache_hit_tokens"),
            field(usage, "cached_tokens"),
        ):
            if type(cached) is int and 0 <= cached <= prompt:
                counts.update(cached_tokens=cached, uncached_tokens=prompt - cached)
                break
    return counts


def _structured_payload(inputs: dict[str, Any], schema: dict) -> dict[str, Any]:
    # Keep insertion order: fixed contract, task context, changing turn, repair.
    # The original messages (including audit timestamps) stay in the trajectory.
    payload = {"output_schema": schema}
    payload.update((key, value) for key, value in inputs.items() if key != "output_schema")
    for key in ("dialogue", "recent_messages"):
        messages = inputs.get(key)
        if isinstance(messages, list):
            payload[key] = [
                {k: v for k, v in msg.items() if k != "created_at"}
                if isinstance(msg, dict) and "role" in msg and "content" in msg else msg
                for msg in messages
            ]
    return payload


@contextmanager
def model_diagnostic_scope(directory: Path):
    """Attribute API diagnostics to the current async candidate, not its peers."""
    token = _diagnostic_scope.set(directory)
    try:
        yield
    finally:
        _diagnostic_scope.reset(token)


def _max_attempts_from_env() -> int:
    """Read the transient-retry budget of one transport call.

    The default reproduces the previous hard-coded tenacity budget (three
    attempts). Raising ``MODEL_MAX_ATTEMPTS`` lets a run survive a 5xx storm
    without touching code; the backoff policy itself is unchanged.
    """
    raw = os.getenv("MODEL_MAX_ATTEMPTS", str(DEFAULT_MAX_ATTEMPTS)).strip()
    try:
        attempts = int(raw)
    except ValueError as exc:
        raise RuntimeError("MODEL_MAX_ATTEMPTS must be a positive integer") from exc
    if attempts < 1:
        raise RuntimeError("MODEL_MAX_ATTEMPTS must be a positive integer")
    return attempts


class ModelGateway(ABC):
    provider_name = "abstract"

    async def complete_item_ratings(
        self, *, role: str, system_prompt: str, input_payload: dict[str, Any],
        expected_ids: tuple[str, ...], band: RatingBand,
        temperature: float = DEFAULT_TEMPERATURE,
        top_logprobs: int = DEFAULT_TOP_LOGPROBS,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        mass_floor: float = DEFAULT_MASS_FLOOR,
    ) -> BatchItemRatings:
        """Return complete per-item expectations or raise; never use discrete fallback."""
        raise LogprobScoringUnsupported("This gateway does not support batch item logprob scoring")

    @abstractmethod
    async def complete_structured(
        self,
        *,
        role: str,
        system_prompt: str,
        input_payload: dict[str, Any],
        output_schema: type[BaseModel],
        temperature: float,
    ) -> BaseModel:
        raise NotImplementedError

    @property
    def embedding_model(self) -> str:
        raise RuntimeError("This gateway does not configure an embedding model")

    @property
    def embedding_identity(self) -> str:
        return self.embedding_model

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("This gateway does not support embeddings")

    async def complete_numeric_rating(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        band: RatingBand,
        temperature: float = DEFAULT_TEMPERATURE,
        top_logprobs: int = DEFAULT_TOP_LOGPROBS,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        mass_floor: float = DEFAULT_MASS_FLOOR,
    ) -> NumericRating:
        """Score one judge call from the model's numeric token probabilities.

        Only :class:`OpenAICompatibleGateway` implements this. Test doubles and
        other gateways inherit a loud failure instead of a fabricated score, so
        enabling logprob scoring can never silently fall back to a discrete
        number.
        """
        raise RuntimeError("This gateway does not support logprob scoring")


class OpenAICompatibleGateway(ModelGateway):
    provider_name = "openai_compatible"

    def __init__(
        self,
        diagnostic_dir: Path | None = None,
        *,
        required_roles: set[str] | None = None,
    ) -> None:
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise RuntimeError("API mode requires the openai package") from exc
        api_key = os.getenv("MODEL_API_KEY")
        if not api_key:
            raise RuntimeError("MODEL_API_KEY is required for API mode")
        base_url = os.getenv("MODEL_BASE_URL") or None
        self.request_limit = model_concurrency()
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=float(os.getenv("MODEL_TIMEOUT_SECONDS", "90")),
            http_client=instrumented_http_client(),
        )
        counselor = os.getenv("COUNSELOR_MODEL", "")
        self.models = {
            "client": os.getenv("CLIENT_MODEL", ""),
            "counselor": counselor,
            "supervisor": os.getenv("SUPERVISOR_MODEL", counselor),
            "summarizer": os.getenv("SUMMARY_MODEL", counselor),
            "profile": os.getenv("PROFILE_MODEL", ""),
        }
        required = required_roles or {"client", "counselor"}
        missing = sorted(role for role in required if not self.models.get(role))
        if missing:
            raise RuntimeError(f"Required model roles are not configured: {', '.join(missing)}")
        structured_mode = os.getenv("MODEL_STRUCTURED_OUTPUT", "auto").strip().lower()
        if structured_mode not in {"auto", "json_schema", "off"}:
            raise RuntimeError(
                "MODEL_STRUCTURED_OUTPUT must be auto, json_schema, or off"
            )
        self.json_schema_roles = _structured_output_roles(
            mode=structured_mode,
            base_url=base_url,
            models=self.models,
        )
        self.json_object_roles = _json_object_roles(
            mode=structured_mode,
            models=self.models,
            json_schema_roles=self.json_schema_roles,
        )
        self.max_tokens = int(os.getenv("MODEL_MAX_TOKENS", "4096"))
        self.max_attempts = _max_attempts_from_env()
        self.diagnostic_dir = Path(diagnostic_dir) if diagnostic_dir else None

    def _embedding_config(self) -> tuple[str, str, str]:
        chat_base_url = os.getenv("MODEL_BASE_URL", "").strip()
        base_url = os.getenv("EMBEDDING_BASE_URL", "").strip()
        model = os.getenv("EMBEDDING_MODEL", "").strip()
        api_key = os.getenv("EMBEDDING_API_KEY", "").strip()
        if _is_ecnu_endpoint(chat_base_url):
            base_url = base_url or chat_base_url
            if _is_ecnu_endpoint(base_url):
                model = model or "ecnu-embedding-small"
                api_key = api_key or os.getenv("MODEL_API_KEY", "").strip()
        if _is_ecnu_endpoint(base_url):
            base_url = ECNU_BASE_URL
        missing = [name for name, value in (
            ("EMBEDDING_MODEL", model), ("EMBEDDING_BASE_URL", base_url),
            ("EMBEDDING_API_KEY", api_key),
        ) if not value]
        if missing:
            raise RuntimeError("Large skill queries require " + ", ".join(missing))
        return base_url, model, api_key

    @property
    def embedding_model(self) -> str:
        return self._embedding_config()[1]

    @property
    def embedding_identity(self) -> str:
        base_url, model, _ = self._embedding_config()
        identity = [base_url.rstrip("/"), model]
        return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Embed skill texts under the shared transport budget.

        Batching follows the measured endpoint contract: ChatECNU accepts at
        most ``ECNU_EMBEDDING_MAX_BATCH`` inputs per request and rejects more
        with HTTP 500, so a 33-item skill query is split instead of being sent
        as one over-long request. Every batch call shares ``MODEL_MAX_ATTEMPTS``
        with the chat calls and archives an ``api_error`` diagnostic when that
        budget is exhausted, so a transient embedding 5xx cannot end a
        candidate or a session without leaving request metadata behind.
        """
        if not texts:
            return []
        from openai import AsyncOpenAI

        base_url, model, api_key = self._embedding_config()
        ecnu = _is_ecnu_endpoint(base_url)
        max_batch = ECNU_EMBEDDING_MAX_BATCH if ecnu else DEFAULT_EMBEDDING_MAX_BATCH
        batches: list[list[str]] = []
        batch: list[str] = []
        batch_chars = 0
        for index, text in enumerate(texts):
            if ecnu and len(text) > ECNU_EMBEDDING_MAX_CHARS:
                raise ValueError(
                    f"Embedding input at index {index} exceeds the ChatECNU "
                    f"limit of {ECNU_EMBEDDING_MAX_CHARS} characters"
                )
            if batch and (len(batch) == max_batch or (
                ecnu and batch_chars + len(text) > ECNU_EMBEDDING_MAX_CHARS
            )):
                batches.append(batch)
                batch, batch_chars = [], 0
            batch.append(text)
            batch_chars += len(text)
        if batch:
            batches.append(batch)
        async with AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=float(os.getenv("EMBEDDING_TIMEOUT_SECONDS", "60")),
            http_client=instrumented_http_client(),
        ) as client:
            async def embed_batch(batch_index: int, batch: list[str]) -> list[list[float]]:
                _request_meta.set(
                    {
                        "response_format": "embeddings",
                        "model": model,
                        "batch_index": batch_index,
                        "batch_size": len(batch),
                    }
                )
                result = await self._call_transport(
                    role="embedding",
                    output_schema_name="Embedding",
                    model=model,
                    call=lambda: client.embeddings.create(
                        model=model, input=batch, encoding_format="float",
                    ),
                )
                rows = sorted(result.data, key=lambda row: row.index)
                if [row.index for row in rows] != list(range(len(batch))):
                    raise ValueError("Embedding API returned missing or duplicate indices")
                return [row.embedding for row in rows]

            # Keep inputs in their original order even when later batches
            # finish first. Drain cancelled requests before closing the client.
            results = await gather_and_drain(embed_batch(i, batch) for i, batch in enumerate(batches))
        return [vector for batch_vectors in results for vector in batch_vectors]

    async def _call_transport(
        self, *, role: str, output_schema_name: str,
        call: Callable[[], Awaitable[Any]], model: str | None = None,
    ) -> Any:
        """Run one transport call under the configured transient-retry budget.

        Chat completions, logprob judgements and embedding batches all pass
        through here. Exceptions are retried as before and cancellation still
        propagates; when the budget is exhausted the failing request is archived
        as an ``api_error`` diagnostic and the error is re-raised rather than the
        result being silently substituted. ``model`` overrides the role-based
        model lookup for calls whose model is not one of ``self.models`` (the
        embedding endpoint, for example).
        """
        attempt_number = 0
        request_model = model if model is not None else getattr(self, "models", {}).get(role, "")
        timing = RequestTiming(RequestSlots(
            getattr(self, "request_limit", None) or model_concurrency(),
            scoring=role == "supervisor",
        ))
        timing_token = current_request.set(timing)
        outcome = "cancelled"
        result = None
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self.max_attempts),
                wait=TRANSPORT_RETRY_WAIT,
                reraise=True,
            ):
                with attempt:
                    attempt_number = attempt.retry_state.attempt_number
                    result = await call()
                    outcome = "success"
                    return result
        except Exception as exc:
            outcome = "error"
            self._write_api_failure(
                role=role, output_schema_name=output_schema_name,
                attempt=attempt_number, error=exc, model=model,
            )
            raise
        finally:
            current_request.reset(timing_token)
            self._write_request_metrics(
                role=role, model=request_model, output_schema_name=output_schema_name,
                timing=timing, outcome=outcome, transport_attempts=attempt_number, result=result,
            )
        raise RuntimeError("transport retry loop ended without a result")

    def _write_request_metrics(
        self, *, role: str, model: str, output_schema_name: str,
        timing: RequestTiming, outcome: str, transport_attempts: int, result: Any,
    ) -> None:
        directory = _diagnostic_scope.get() or self.diagnostic_dir
        if directory is None:
            return
        usage = getattr(result, "usage", None)
        record = {
            "kind": "request_metrics", "timestamp": datetime.now(UTC).isoformat(),
            "request_id": uuid.uuid4().hex, "role": role, "model": model,
            "output_schema": output_schema_name, "outcome": outcome,
            "transport_attempts": transport_attempts, **timing.summary(),
        }
        if usage is not None:
            record["usage"] = _usage_metrics(usage)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / "request_metrics.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            # Telemetry cannot turn a valid response into a failed simulation.
            logging.getLogger(__name__).warning("Could not write model request timing")

    async def _complete_text(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        output_schema: type[BaseModel],
    ) -> str:
        request: dict[str, Any] = {
            "model": self.models[role],
            "temperature": temperature,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if role in self.json_schema_roles:
            schema_name = re.sub(r"[^a-zA-Z0-9_-]", "_", output_schema.__name__)
            request.update(
                {
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {
                            "name": schema_name,
                            "schema": output_schema.model_json_schema(),
                        },
                    }
                }
            )
            _request_meta.set({"response_format": "json_schema", "temperature": temperature})
        elif role in getattr(self, "json_object_roles", set()):
            request.update({"response_format": {"type": "json_object"}})
            _request_meta.set({"response_format": "json_object", "temperature": temperature})
        else:
            _request_meta.set({"response_format": "none", "temperature": temperature})
        result = await self._call_transport(
            role=role,
            output_schema_name=output_schema.__name__,
            call=lambda: self.client.chat.completions.create(**request),
        )
        usage = getattr(result, "usage", None)
        _request_meta.set({
            **(_request_meta.get() or {}),
            **({"finish_reason": result.choices[0].finish_reason}
               if hasattr(result.choices[0], "finish_reason") else {}),
            **({"usage": _usage_metrics(usage)} if usage is not None else {}),
        })
        return result.choices[0].message.content or ""

    async def _create_logprob_completion(
        self, request: dict[str, Any], *, role: str,
    ) -> Any:
        """Retry only the transport call; a refused judgement is not retried."""
        return await self._call_transport(
            role=role,
            output_schema_name="NumericRating",
            call=lambda: self.client.chat.completions.create(**request),
        )

    async def complete_item_ratings(
        self, *, role: str, system_prompt: str, input_payload: dict[str, Any],
        expected_ids: tuple[str, ...], band: RatingBand,
        temperature: float = DEFAULT_TEMPERATURE,
        top_logprobs: int = DEFAULT_TOP_LOGPROBS,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        mass_floor: float = DEFAULT_MASS_FLOOR,
    ) -> BatchItemRatings:
        from .evaluation.item_logprob import ratings_from_choice, SCORING_METHOD

        request = {
            "model": self.models[role], "temperature": temperature,
            "max_tokens": max_tokens, "logprobs": True, "top_logprobs": top_logprobs,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps({
                    **input_payload, "expected_item_ids": list(expected_ids),
                    "output_schema": ScaleItems.model_json_schema(),
                    "instruction": "严格输出 JSON；完整覆盖 expected_item_ids；score 必须为范围内的单数字整数。",
                }, ensure_ascii=False)},
            ],
        }
        _request_meta.set({"response_format": "none", "temperature": temperature,
                           "top_logprobs": top_logprobs, "band": list(band),
                           "scoring_method": SCORING_METHOD})
        result = await self._call_transport(
            role=role, output_schema_name="BatchItemRatings",
            call=lambda: self.client.chat.completions.create(**request))
        choices = getattr(result, "choices", None) or []
        if not choices:
            raise LogprobScoringUnsupported("batch item response returned no choices")
        try:
            return ratings_from_choice(choices[0], expected_ids=expected_ids,
                                       band=band, mass_floor=mass_floor)
        except LogprobScoringUnsupported as exc:
            self._write_invalid_output(role=role, output_schema=ScaleItems,
                                       attempt=1, error=str(exc),
                                       text=json.dumps(getattr(exc, "records", {}), ensure_ascii=False))
            raise

    async def complete_numeric_rating(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        band: RatingBand,
        temperature: float = DEFAULT_TEMPERATURE,
        top_logprobs: int = DEFAULT_TOP_LOGPROBS,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        mass_floor: float = DEFAULT_MASS_FLOOR,
    ) -> NumericRating:
        """Score one judgement from the numeric token distribution (paper Eq. 8).

        The request deliberately sends no ``response_format``: JSON-schema
        constrained decoding would restrict the distribution to the grammar, and
        the paper's gate needs the judge's own probability over rating values.
        Endpoints that ignore ``logprobs``/``top_logprobs`` raise
        :class:`~psychsandbox.logprob.LogprobScoringUnsupported`, and a
        judgement below ``mass_floor`` raises
        :class:`~psychsandbox.logprob.LogprobRefusalError`; neither is replaced
        by a score.
        """
        request: dict[str, Any] = {
            "model": self.models[role],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "logprobs": True,
            "top_logprobs": top_logprobs,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        _request_meta.set(
            {
                "response_format": "logprobs",
                "temperature": temperature,
                "top_logprobs": top_logprobs,
                "band": list(band),
            }
        )
        result = await self._create_logprob_completion(request, role=role)
        choices = getattr(result, "choices", None) or []
        if not choices:
            raise LogprobScoringUnsupported(
                f"{self.provider_name}/{role} returned no choices for logprob scoring"
            )
        return rating_from_choice(choices[0], band=band, mass_floor=mass_floor)

    async def complete_structured(
        self,
        *,
        role: str,
        system_prompt: str,
        input_payload: dict[str, Any],
        output_schema: type[BaseModel],
        temperature: float,
    ) -> BaseModel:
        schema = output_schema.model_json_schema()
        original_payload = _structured_payload(input_payload, schema)
        if output_schema is CounselorActorOutput and "observation" in original_payload:
            original_payload["observation"] = compact_observation(
                original_payload["observation"], original_payload.get("session_stage")
            )
        # json_object constrains syntax at best, not the application's schema.
        # Put the contract in the system message as well as supplying the schema.
        contract = (
            "【结构化输出格式约束】\n"
            "只返回一个符合用户消息中 output_schema 的完整 JSON 对象，不输出 Markdown 或解释。\n"
            f"顶层允许字段：{json.dumps(list(schema.get('properties', {})), ensure_ascii=False)}。\n"
            f"顶层必需字段：{json.dumps(schema.get('required', []), ensure_ascii=False)}。\n"
            "所有层级的字段名和枚举值必须与 schema 完全一致，不得翻译成中文或自行改名；"
            "文本内容仍按原任务要求的语言生成。\n"
            "逐层检查 required，不得省略必需字段；additionalProperties=false 的对象不得增加字段。\n"
            "output_schema、repair_instruction、validation_error、invalid_previous_output 和 "
            "response_format 是请求元数据，不是输出字段；不要额外添加 type=json_object。\n"
            "输出前检查双引号、逗号和每层大括号/方括号成对闭合，对象结束后不得再输出额外括号或内容。"
        )
        # Discrete scales share the same output contract across instruments.
        if output_schema is ScaleItems:
            system_prompt = f"{contract}\n\n{system_prompt}"
        else:
            system_prompt = f"{system_prompt}\n\n{contract}"
        error = ""
        text = ""
        finish_reason = None
        for attempt in range(STRUCTURED_OUTPUT_MAX_ATTEMPTS):
            payload = dict(original_payload)
            if error:
                payload["validation_error"] = error
                if attempt == 1 and finish_reason != "length" and len(text) <= 12000:
                    payload["repair_instruction"] = (
                        "上次输出未通过 JSON 解析或 schema 校验。请根据错误修复上次输出，"
                        "保留符合 schema 的内容，修正语法、错误键名、缺失必需字段和多余字段；"
                        "字段名和枚举值不得翻译。返回完整的 JSON 对象，不要只返回修改片段或解释。"
                        "保持简洁，每项信息只写一次，禁止重复扩写或复制长段对话，预留空间闭合 JSON。"
                    )
                    payload["invalid_previous_output"] = text
                else:
                    # Never feed a truncated tail or a failed repair back into
                    # the model: either can anchor it to malformed repetition.
                    payload["repair_instruction"] = (
                        "之前的输出未通过校验。请仅根据原始任务输入和 output_schema 重新生成，"
                        "不要续写或模仿之前的错误输出。返回完整的 JSON 对象，不输出解释。"
                        "严格遵守字段层级和类型，每项信息只写一次，文字简洁，预留空间闭合 JSON。"
                    )
            text = await self._complete_text(
                role=role,
                system_prompt=system_prompt,
                user_prompt=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                temperature=temperature,
                output_schema=output_schema,
            )
            finish_reason = (_request_meta.get() or {}).get("finish_reason")
            repairs = []
            try:
                if finish_reason == "length":
                    raise ValueError("Model output reached its token limit (finish_reason=length)")
                try:
                    value = json.loads(_strip_fence(text))
                except json.JSONDecodeError as exc:
                    prefix = exc.doc[:exc.pos]
                    malformed_tail = '","},"'
                    if (output_schema.__name__ != "_SessionSummaryWrapper"
                            or exc.msg != "Expecting ':' delimiter"
                            or not prefix.endswith(malformed_tail)):
                        raise
                    value = json.loads(prefix.removesuffix(malformed_tail) + '"},"' + exc.doc[exc.pos:])
                    repairs.append("removed stray comma and quote before object closure")

                repairs.extend(_repair_summary_shape(output_schema, value))
                try:
                    result = output_schema.model_validate(value)
                except ValidationError as exc:
                    removed = _remove_empty_extra_fields(value, exc)
                    if not removed:
                        raise
                    result = output_schema.model_validate(value)
                    repairs.append(f"removed empty extra fields: {', '.join(removed)}")
            except Exception as exc:
                error = str(exc)
                self._write_invalid_output(
                    role=role,
                    output_schema=output_schema,
                    attempt=attempt + 1,
                    error=error,
                    text=text,
                )
            else:
                if repairs:
                    self._write_invalid_output(
                        role=role, output_schema=output_schema, attempt=attempt + 1,
                        error="local_repair: " + "; ".join(repairs), text=text,
                    )
                return result
        fallback = _lenient_parse(output_schema, text) if finish_reason != "length" else None
        if fallback is not None:
            self._write_invalid_output(
                role=role,
                output_schema=output_schema,
                attempt=STRUCTURED_OUTPUT_MAX_ATTEMPTS + 1,
                error="fell back to lenient single-field text parse",
                text=text,
            )
            return fallback
        raise ValueError(
            f"{self.provider_name}/{role} failed {output_schema.__name__}: {error}"
        )

    def _write_api_failure(
        self, *, role: str, output_schema_name: str,
        attempt: int, error: BaseException, model: str | None = None,
    ) -> None:
        """Archive one exhausted transport call (for example an HTTP 5xx).

        Only request metadata is recorded: prompts and credentials never reach
        disk. The record lands in the same per-candidate scope as the
        validation diagnostics, so ``dNNN/`` shows which role, model and
        endpoint error ended a candidate instead of only its exception text.
        """
        diagnostic_dir = _diagnostic_scope.get() or self.diagnostic_dir
        if diagnostic_dir is None:
            return
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        path = diagnostic_dir / f"{uuid.uuid4().hex[:12]}.json"
        meta = _request_meta.get() or {}
        path.write_text(
            json.dumps(
                {
                    "kind": "api_error",
                    "timestamp": timestamp,
                    "role": role,
                    "model": model if model is not None else self.models.get(role, ""),
                    "output_schema": output_schema_name,
                    "attempt": attempt,
                    "max_attempts": self.max_attempts,
                    "error_type": type(error).__name__,
                    "status_code": getattr(error, "status_code", None),
                    "request_id": getattr(error, "request_id", None),
                    "error": str(error)[:1200],
                    "request": meta,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def _write_invalid_output(
        self,
        *,
        role: str,
        output_schema: type[BaseModel],
        attempt: int,
        error: str,
        text: str,
    ) -> None:
        diagnostic_dir = _diagnostic_scope.get() or self.diagnostic_dir
        if diagnostic_dir is None:
            return
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        path = diagnostic_dir / f"{uuid.uuid4().hex[:12]}.json"
        meta = _request_meta.get() or {}
        path.write_text(
            json.dumps(
                {
                    "kind": "invalid_output",
                    "timestamp": timestamp,
                    "role": role,
                    "output_schema": output_schema.__name__,
                    "attempt": attempt,
                    "error": error,
                    "raw_response": text,
                    "request": meta,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


def create_gateway(
    *,
    diagnostic_dir: Path | None = None,
    required_roles: set[str] | None = None,
) -> ModelGateway:
    return OpenAICompatibleGateway(
        diagnostic_dir=diagnostic_dir,
        required_roles=required_roles,
    )


def _is_ecnu_endpoint(base_url: str) -> bool:
    """Match the official HTTPS API endpoint without widening the key boundary."""
    if any(char.isspace() for char in base_url):
        return False
    try:
        url = urlsplit(base_url)
    except ValueError:
        return False
    return (
        url.scheme == "https"
        and url.netloc.lower() in {"chat.ecnu.edu.cn", "chat.ecnu.edu.cn:443"}
        and url.path in {"/open/api/v1", "/open/api/v1/"}
        and not url.query
        and not url.fragment
    )


def _structured_output_roles(
    *, mode: str, base_url: str | None, models: dict[str, str],
) -> set[str]:
    if mode == "off":
        return set()
    if mode == "json_schema":
        return set(models)
    if not base_url or "chat.ecnu.edu.cn" not in base_url.lower():
        return set()
    return {
        role
        for role, model in models.items()
        if model.strip().lower() in ECNU_JSON_SCHEMA_MODELS
    }


def _json_object_roles(
    *,
    mode: str,
    models: dict[str, str],
    json_schema_roles: set[str],
) -> set[str]:
    """Return roles that should use ``response_format={"type": "json_object"}``.

    Some OpenAI-compatible backends accept the looser ``json_object`` mode but
    reject the stricter ``json_schema`` mode (for example ``ecnu-max``).  The
    ``off`` mode disables all structured-output hints, while the explicit
    ``json_schema`` mode keeps every role on the stricter path and therefore
    leaves nothing for ``json_object``.
    """
    if mode == "off":
        return set()
    return set(models) - json_schema_roles


def _repair_summary_shape(output_schema: type[BaseModel], value: Any) -> list[str]:
    """Correct only lossless, schema-defined E.9 formatting mistakes.

    Canonical sibling fields can leave goal_assessment only when the correct
    location is absent or identical. Scalar list[str] text stays one verbatim
    item. Conflicts, unknown content and all other errors face full validation;
    judge scores and evidence objects are never coerced.
    """
    field = output_schema.model_fields.get("session_summary")
    if field is None or field.annotation is not ClinicalSummary or not isinstance(value, dict):
        return []
    summary = value.get("session_summary")
    if not isinstance(summary, dict):
        return []
    repairs = []
    assessment = summary.get("goal_assessment")
    if isinstance(assessment, dict):
        for name in list(assessment):
            if name == "goal_assessment" or name not in ClinicalSummary.model_fields:
                continue
            if name not in summary:
                summary[name] = assessment.pop(name)
                repairs.append(f"moved summary field out of goal_assessment: session_summary.{name}")
            elif summary[name] == assessment[name]:
                del assessment[name]
                repairs.append(f"removed identical duplicate from goal_assessment: session_summary.{name}")
    for name, field in ClinicalSummary.model_fields.items():
        if field.annotation == list[str] and isinstance(summary.get(name), str):
            summary[name] = [summary[name]]
            repairs.append(f"wrapped string as single-item array: session_summary.{name}")
    return repairs


def _remove_empty_extra_fields(value: Any, error: ValidationError) -> list[str]:
    """Remove empty strings only where validation rejected an unknown key."""
    errors = error.errors()
    if any(item["type"] != "extra_forbidden" or item["input"] != "" for item in errors):
        return []

    removed = []
    for item in errors:
        path = item["loc"]
        *parents, field = path
        target = value
        try:
            for key in parents:
                target = target[key]
        except (KeyError, IndexError, TypeError):
            return []
        if not isinstance(target, dict) or target.get(field) != "":
            return []
        del target[field]
        removed.append(".".join(map(str, path)))
    return removed


def _lenient_parse(
    output_schema: type[BaseModel],
    text: str,
) -> BaseModel | None:
    """Best-effort fallback for schemas whose single required field is a string.

    Some backends (notably ``ecnu-max`` under a strong role-play system prompt)
    ignore JSON constraints and emit the intended natural-language value
    directly. For text-oriented schemas (for example ``ClientUtterance``) that
    value is still meaningful, so we wrap it back into the schema. Schemas with
    multiple required fields or non-string payloads are left untouched so that
    genuine validation errors still surface.
    """
    stripped = text.strip()
    if not stripped:
        return None
    required = [
        name
        for name, field in output_schema.model_fields.items()
        if field.is_required()
    ]
    if len(required) != 1:
        return None
    candidate = required[0]
    try:
        return output_schema.model_validate({candidate: stripped})
    except Exception:
        return None


def _strip_fence(text: str) -> str:
    value = text.strip()
    if value.startswith("```"):
        lines = value.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines.pop()
        return "\n".join(lines)
    return value
