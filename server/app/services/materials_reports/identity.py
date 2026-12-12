"""Cache identity, artifact keys and relevance vocabulary.

The identity strings and keys are a compatibility surface. Logic versions are
bumped only when the generation contract changes in a way that alters output;
the prompt/schema identity comes from the versioned generation contract rather
than the legacy gateway prompt.
"""

from __future__ import annotations

import hashlib

from ...ai.contracts import system_prompt_hash
from ...errors import CoScienceError

# generation-logic version for cache identity: bump when the extraction or
# validation logic of materials/reports changes in a way that alters output.
MATERIALS_LOGIC_VERSION = "2"
# Relevance levels are an explicit enum; the textual reason stays free-form.
# Legacy material without a level is "unrated" (未评估) — never treated as low.
RELEVANCE_LEVELS = ("high", "medium", "low", "unrated")
REPORT_LOGIC_VERSION = "2"

MATERIALS_PROMPT_HASH = system_prompt_hash("materials")
REPORT_PROMPT_HASH = system_prompt_hash("report")


def sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_focus(focus: str | None) -> str:
    """One normalization for write, cache identity and restore.

    An omitted focus (None) means "no focus"; any other non-string value is a
    request contract violation instead of a silently ignored focus."""
    if focus is None:
        return ""
    if not isinstance(focus, str):
        raise CoScienceError("VALIDATION_FAILED", message="focus 必须是字符串。")
    return focus.strip()


def materials_identity(
    *,
    direction: str,
    question: str,
    purpose: str,
    document_ids: list[str],
    evidence_digest: str,
    model_id: str,
) -> str:
    parts = [
        "materials",
        MATERIALS_LOGIC_VERSION,
        MATERIALS_PROMPT_HASH,
        model_id,
        sha("\x1f".join([direction.strip(), question.strip(), purpose.strip()])),
        sha("\x1f".join(sorted(document_ids))),
        evidence_digest,
    ]
    return "\x1e".join(parts)


def report_identity(*, document_id: str, focus: str, evidence_digest: str, model_id: str) -> str:
    parts = [
        "report",
        REPORT_LOGIC_VERSION,
        REPORT_PROMPT_HASH,
        model_id,
        document_id,
        sha(normalize_focus(focus)),
        evidence_digest,
    ]
    return "\x1e".join(parts)


def materials_input_key(
    direction: str,
    question: str,
    purpose: str,
    document_ids: list[str],
) -> str:
    """Group current artifacts per input profile + document scope."""
    return sha(
        "\x1f".join(
            [direction.strip(), question.strip(), purpose.strip()] + sorted(document_ids)
        )
    )


def report_key(document_id: str, focus: str | None) -> str:
    return f"{document_id}\x1f{normalize_focus(focus)}"
