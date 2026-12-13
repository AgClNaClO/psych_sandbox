"""Lossless wire representation for the counselor's authorized skill list."""

from __future__ import annotations

from collections import defaultdict
from typing import Any


def compact_observation(observation: dict[str, Any], stage: str | None) -> dict[str, Any]:
    """Encode repeated field names and exact parent paths once, in rank order.

    Only the HTTP input changes. Local skill validation and audit keep the
    expanded objects. Unknown layouts are passed through without losing data.
    """
    skills = observation.get("atomic_skills", [])
    if len(skills) < 2:
        return observation
    columns = list(skills[0])
    if not {"skill_id", "meta_skill_id", "paths"} <= set(columns) or any(
        skill.keys() != skills[0].keys() for skill in skills
    ):
        return observation

    # A parent can have several different paths, including historical ones.
    # Factor only a repeated, identical prefix in the current stage.
    parents = defaultdict(list)
    for skill in skills:
        paths = skill["paths"]
        path = paths[stage] if stage and paths.keys() == {stage} else ""
        root, separator, _ = path.rpartition(" / ")
        parents[skill["meta_skill_id"]].append(root + separator)
    prefixes = {
        group: roots[0] for group, roots in parents.items()
        if len(roots) > 1 and roots[0] and len(set(roots)) == 1
    }
    rows = []
    for skill in skills:
        prefix = prefixes.get(skill["meta_skill_id"])
        if prefix:
            skill = {**skill, "paths": skill["paths"][stage].removeprefix(prefix)}
        rows.append([skill[key] for key in columns])
    return {
        "atomic_skill_columns": columns,
        "path_prefix_by_group": prefixes,
        **observation,
        "atomic_skills": rows,
    }
