"""Read provider-reported prefix cache usage without loading dialogue or profiles."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class _Usage:
    requests: int = 0
    covered_requests: int = 0
    prompt_tokens: int = 0
    covered_prompt_tokens: int = 0
    cached_tokens: int = 0
    zero_hit_requests: int = 0
    zero_hit_prompt_tokens: int = 0

    def add(self, usage: dict) -> None:
        self.requests += 1
        prompt = usage.get("prompt_tokens")
        if type(prompt) is not int or prompt < 0:
            return
        self.prompt_tokens += prompt
        cached = usage.get("cached_tokens")
        if type(cached) is int and 0 <= cached <= prompt:
            self.covered_requests += 1
            self.covered_prompt_tokens += prompt
            self.cached_tokens += cached
            if cached == 0 and prompt:
                self.zero_hit_requests += 1
                self.zero_hit_prompt_tokens += prompt

    def report(self) -> dict:
        total = self.covered_prompt_tokens
        return {
            **asdict(self),
            "uncached_tokens": total - self.cached_tokens,
            "hit_percent": round(100 * self.cached_tokens / total, 4) if total else None,
        }

    def target(self, *, invalid_records: int) -> dict:
        """Do not certify a run from partial telemetry or rounded percentages."""
        total = self.covered_prompt_tokens
        complete = total > 0 and self.covered_requests == self.requests and not invalid_records
        def gap(percent: int) -> int | None:
            if not complete:
                return None
            return max(0, (total * percent + 99) // 100 - self.cached_tokens)

        return {
            "status": (
                "insufficient_data" if not complete else
                "below_75" if gap(75) else
                "75_to_below_80" if gap(80) else "at_least_80"
            ),
            "additional_hits_at_fixed_input": {"75%": gap(75), "80%": gap(80)},
        }


def cache_report(directory: Path) -> dict:
    """Count each chat request once across the main and RFT diagnostics."""
    overall = _Usage()
    totals = defaultdict(_Usage)
    groups = defaultdict(lambda: defaultdict(_Usage))
    seen = set()
    skipped = duplicates = embeddings = 0
    for path in sorted(directory.rglob("request_metrics.jsonl")):
        if not path.resolve().is_relative_to(directory.resolve()):
            raise ValueError("Metrics path escapes the run directory")
        with path.open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    skipped += 1
                    continue
                if not isinstance(row, dict) or row.get("kind") != "request_metrics":
                    skipped += 1
                    continue
                request_id = row.get("request_id")
                if isinstance(request_id, str) and request_id:
                    if request_id in seen:
                        duplicates += 1
                        continue
                    seen.add(request_id)
                if row.get("role") == "embedding":
                    embeddings += 1
                    continue
                model = str(row.get("model") or "unknown")
                schema = str(row.get("output_schema") or "unknown")
                usage = row["usage"] if isinstance(row.get("usage"), dict) else {}
                overall.add(usage)
                totals[model].add(usage)
                groups[model][schema].add(usage)
    models = {}
    for model, total in totals.items():
        details = {name: value.report() for name, value in groups[model].items()}
        models[model] = {
            **total.report(),
            "by_schema": dict(sorted(details.items(), key=lambda item: -item[1]["uncached_tokens"])),
        }
    return {"overall": overall.report(), "target": overall.target(invalid_records=skipped),
            "models": models, "excluded_embeddings": embeddings,
            "duplicate_records": duplicates, "invalid_records": skipped}
