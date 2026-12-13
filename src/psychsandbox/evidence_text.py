"""Shared lexical guard; meaningful text is not necessarily a valid fact."""

from __future__ import annotations

import re


def has_semantic_content(text: str) -> bool:
    # Preserve short names, numbers and Chinese negations; no length heuristic.
    return any(character.isalnum() for character in text)


def normalize_lexical_text(text: str) -> str:
    """去除空白、标点并做大小写折叠，用于词汇级精确匹配。"""
    return re.sub(r"[\W_]+", "", text.casefold(), flags=re.UNICODE)
