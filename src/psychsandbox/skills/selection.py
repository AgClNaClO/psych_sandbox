"""Optional vector narrowing after exact lookup, with no mutation of the tree."""

from __future__ import annotations

import asyncio
import hashlib
import math

from ..domain import AtomicSkill, CounselorObservation, SkillSelectionConfig
from ..model_client import ModelGateway


class SkillCandidateFilter:
    """Run-scoped cache for public skill text. Query and ranking stay local."""

    def __init__(self, gateway: ModelGateway, config: SkillSelectionConfig) -> None:
        self.gateway = gateway
        self.config = config
        self._vectors: dict[tuple[str, str], list[float]] = {}
        self._pending: dict[tuple[str, str], asyncio.Event] = {}

    def reset(self) -> None:
        """Skill-only cache is scoped to a run; queries are never cached."""
        self._vectors.clear()

    async def narrow(
        self, observation: CounselorObservation, *, query: str, stage: str,
    ) -> CounselorObservation:
        skills = observation.atomic_skills
        if observation.status != "skills_found" or len(skills) <= self.config.vector_threshold:
            return observation
        identity = self.gateway.embedding_identity
        texts = [self._skill_text(skill, stage) for skill in skills]
        keys = [(identity, hashlib.sha256(text.encode("utf-8")).hexdigest()) for text in texts]
        text_by_key = dict(zip(keys, texts))
        query_vector = await self._embed(query, text_by_key)
        vectors = [self._vectors[key] for key in keys]
        if any(len(vector) != len(query_vector) for vector in vectors):
            raise ValueError("Embedding dimensions differ within the skill query")
        scored = sorted(
            ((sum(a * b for a, b in zip(query_vector, vector)), skill)
             for skill, vector in zip(skills, vectors)),
            key=lambda item: (-item[0], item[1].skill_id),
        )[:self.config.vector_top_k]
        return observation.model_copy(update={
            "atomic_skills": [skill for _, skill in scored],
            "candidate_count": len(skills),
            "vector_filtered": True,
            "embedding_model": self.gateway.embedding_model,
            "similarity_scores": {skill.skill_id: score for score, skill in scored},
            "note": f"已精确展开{len(skills)}项；超过阈值{self.config.vector_threshold}，按向量相似度保留{len(scored)}项。相似度不是适用性判断。",
        })

    async def _embed(self, query: str, texts: dict[tuple[str, str], str]) -> list[float]:
        # Reserve missing texts before yielding. Each branch sends its own
        # query immediately, even when every skill is already in flight.
        query_vector = None
        while True:
            missing = [key for key in texts if key not in self._vectors]
            waiting = {self._pending[key] for key in missing if key in self._pending}
            owned = [key for key in missing if key not in self._pending]
            if owned or query_vector is None:
                ready = asyncio.Event()
                self._pending.update(dict.fromkeys(owned, ready))
                try:
                    batch = [texts[key] for key in owned]
                    if query_vector is None:
                        batch.insert(0, query)
                    result = await self.gateway.embed_texts(batch)
                    if len(result) != len(batch):
                        raise ValueError("Embedding result count does not match the skill query")
                    vectors = [self._normalize(vector) for vector in result]
                    if query_vector is None:
                        query_vector = vectors.pop(0)
                    if any(len(vector) != len(query_vector) for vector in vectors):
                        raise ValueError("Embedding dimensions differ within the skill query")
                    self._vectors.update(zip(owned, vectors))
                finally:
                    for key in owned:
                        del self._pending[key]
                    ready.set()
            if not waiting:
                return query_vector
            # A failed/cancelled owner publishes nothing. A surviving branch
            # can then claim just the missing texts without resending its query.
            for event in waiting:
                await event.wait()

    @staticmethod
    def _skill_text(skill: AtomicSkill, stage: str) -> str:
        return "\n".join([
            f"路径：{skill.paths.get(stage, skill.name)}",
            f"说明：{skill.description}",
            f"使用时机：{skill.when_to_use}",
            f"触发线索：{'；'.join(skill.triggers)}",
        ])

    @staticmethod
    def _normalize(vector: list[float]) -> list[float]:
        if not isinstance(vector, list) or not vector:
            raise ValueError("Embedding must be a non-empty numeric vector")
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in vector):
            raise ValueError("Embedding must contain only finite numbers")
        if not all(math.isfinite(value) for value in vector):
            raise ValueError("Embedding must contain only finite numbers")
        norm = math.hypot(*vector)
        if not math.isfinite(norm) or norm == 0:
            raise ValueError("Embedding norm must be finite and non-zero")
        return [value / norm for value in vector]
