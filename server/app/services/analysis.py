"""Compatibility facade for paper-card, summary and matrix generation.

The implementation moved to :mod:`app.services.paper_cards` (single-paper card,
strict five-sentence summary, claim persistence) and :mod:`app.services.matrices`
(cross-paper matrix, difference groups and carry-over). Shared session helpers
live in :mod:`app.services.analysis_shared`.

Existing imports from ``app.services.analysis`` keep working unchanged; this
module only re-exports the public surface.
"""

from __future__ import annotations

from .matrices import ALLOWED_RELATIONS, DIMENSION_KEYS, DIMENSIONS, MATRIX_SCHEMA, generate_matrix
from .paper_cards import (
    CARD_FIELDS,
    PAPER_CARD_SCHEMA,
    SUMMARY_SLOTS,
    field_hash_by_key,
    generate_paper_card,
    validate_summary_sentences,
)

__all__ = [
    "ALLOWED_RELATIONS",
    "CARD_FIELDS",
    "DIMENSIONS",
    "DIMENSION_KEYS",
    "MATRIX_SCHEMA",
    "PAPER_CARD_SCHEMA",
    "SUMMARY_SLOTS",
    "field_hash_by_key",
    "generate_matrix",
    "generate_paper_card",
    "validate_summary_sentences",
]
