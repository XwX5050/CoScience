"""Reciprocal Rank Fusion helpers for local retrieval routes.

Routes are ranked independently; RRF uses ranks only and never mixes FTS bm25
with vector similarities. Keyword hits stay ahead of vector-only candidates.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

RRF_K = 60


@dataclass(frozen=True)
class RRFFusion:
    scores: dict[str, float]
    keyword_scores: dict[str, float]
    vector_scores: dict[str, float]


def route_queries(question: str, keywords: list[str]) -> list[tuple[str, str]]:
    original = (question or "").strip()
    routes: list[tuple[str, str]] = []
    seen: set[str] = set()
    if original:
        routes.append(("original", original))
        seen.add(original.lower())
    for keyword in keywords:
        value = (keyword or "").strip()
        if not value:
            continue
        canonical = value.lower()
        if canonical in seen:
            continue
        seen.add(canonical)
        routes.append((f"kw:{value}", value))
    return routes


def fuse_route_ranks(route_ranks: Mapping[str, Mapping[str, int]]) -> RRFFusion:
    scores: dict[str, float] = {}
    keyword_scores: dict[str, float] = {}
    for name, ranks in route_ranks.items():
        for evidence_id, rank in ranks.items():
            contribution = 1.0 / (RRF_K + rank)
            scores[evidence_id] = scores.get(evidence_id, 0.0) + contribution
            if name != "vector":
                keyword_scores[evidence_id] = keyword_scores.get(evidence_id, 0.0) + contribution
    vector_scores = {
        evidence_id: scores.get(evidence_id, 0.0) - keyword_scores.get(evidence_id, 0.0) for evidence_id in scores
    }
    return RRFFusion(scores, keyword_scores, vector_scores)


def rank_key(
    evidence_id: str,
    *,
    keyword_scores: Mapping[str, float],
    vector_scores: Mapping[str, float],
    section_weight: float,
) -> tuple[int, float, float]:
    weight = 1.0 + 0.01 * section_weight
    keyword_score = keyword_scores.get(evidence_id, 0.0) * weight
    vector_score = vector_scores.get(evidence_id, 0.0) * weight
    return (1 if keyword_scores.get(evidence_id, 0.0) > 0 else 0, keyword_score, vector_score)
