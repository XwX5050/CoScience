"""Evidence identity, alias maps and deterministic citation validation.

The model never invents page numbers or quotes. It receives short aliases
(E1..En) for the evidence selected for that call, and the backend maps them back
to persistent Evidence IDs, rejecting anything outside the whitelist.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..ids import short
from ..models import Evidence
from ..parsing.pdf import normalize_quote, quote_hash

FORBIDDEN_MODEL_FIELDS = {"quote", "page", "page_index", "url", "link", "pdf_page"}


def build_evidence_id(project_id: str, document_id: str, page_index: int, block_no: int, text: str, parser_major: int = 1) -> str:
    digest = quote_hash(text)[:10].upper()
    return f"EV-{short(project_id, 6)}-{short(document_id, 6)}-{parser_major}-{page_index}-{block_no}-{digest}"


@dataclass
class ValidationReport:
    violations: list[dict[str, Any]] = field(default_factory=list)
    stripped_fields: int = 0
    used_evidence_ids: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        # Model-emitted quote/page fields are stripped and recorded but NOT fatal:
        # real models habitually attach them, and quotes/pages are rendered from the
        # local evidence store anyway. Only genuine evidence problems (fabricated
        # alias, stale, cross-project, out-of-scope) make the payload unacceptable.
        fatal = {
            "EVIDENCE_UNKNOWN_ALIAS",
            "EVIDENCE_ALIAS_NOT_STRING",
            "EVIDENCE_IDS_NOT_LIST",
            "EVIDENCE_STALE",
            "EVIDENCE_CROSS_PROJECT",
            "EVIDENCE_OUT_OF_SCOPE",
        }
        return not any(violation["code"] in fatal for violation in self.violations)

    def add(self, code: str, **detail: Any) -> None:
        self.violations.append({"code": code, **detail})


class AliasMap:
    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self.mapping: dict[str, str] = mapping or {}
        self.reverse: dict[str, str] = {v: k for k, v in self.mapping.items()}

    def add(self, evidence_id: str) -> str:
        if evidence_id in self.reverse:
            return self.reverse[evidence_id]
        alias = f"E{len(self.mapping) + 1}"
        self.mapping[alias] = evidence_id
        self.reverse[evidence_id] = alias
        return alias

    def alias_for(self, evidence_id: str) -> str | None:
        return self.reverse.get(evidence_id)

    def as_dict(self) -> dict[str, str]:
        return dict(self.mapping)


def clean_and_validate(
    data: Any,
    *,
    alias_map: AliasMap,
    evidence_by_id: dict[str, Evidence],
    project_id: str,
    allowed_document_ids: set[str],
) -> tuple[Any, ValidationReport]:
    """Strip model-authored citation fields and validate every alias."""
    report = ValidationReport()

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if key in FORBIDDEN_MODEL_FIELDS:
                    # Stripped and recorded (audited) but not fatal — see ok above.
                    report.stripped_fields += 1
                    report.add("MODEL_EMITTED_QUOTE_FIELD", field=key, sample=str(item)[:60])
                    continue
                if key == "evidence_ids":
                    if not isinstance(item, list):
                        # Never iterate a string/dict: downstream code expects a
                        # list of aliases, and a wrong shape is a model contract
                        # violation rather than a crash or a character split.
                        report.add("EVIDENCE_IDS_NOT_LIST", actual_type=type(item).__name__, sample=str(item)[:60])
                        cleaned[key] = []
                        continue
                    valid: list[str] = []
                    for alias in item:
                        if not isinstance(alias, str):
                            report.add("EVIDENCE_ALIAS_NOT_STRING", alias=repr(alias)[:60])
                            continue
                        evidence_id = alias_map.mapping.get(alias)
                        if not evidence_id:
                            report.add("EVIDENCE_UNKNOWN_ALIAS", alias=alias)
                            continue
                        evidence = evidence_by_id.get(evidence_id)
                        if evidence is None:
                            report.add("EVIDENCE_STALE", evidence_id=evidence_id)
                            continue
                        if getattr(evidence, "state", "active") != "active":
                            # A row superseded while the model call was in
                            # flight is stale even if a caller passed it in.
                            report.add("EVIDENCE_STALE", evidence_id=evidence_id)
                            continue
                        if evidence.project_id != project_id:
                            report.add("EVIDENCE_CROSS_PROJECT", evidence_id=evidence_id)
                            continue
                        if evidence.document_id not in allowed_document_ids:
                            report.add("EVIDENCE_OUT_OF_SCOPE", evidence_id=evidence_id, document_id=evidence.document_id)
                            continue
                        valid.append(evidence_id)
                        if evidence_id not in report.used_evidence_ids:
                            report.used_evidence_ids.append(evidence_id)
                    cleaned[key] = valid
                    continue
                cleaned[key] = walk(item)
            return cleaned
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return walk(data), report


def collect_alias_references(data: Any) -> list[str]:
    """All aliases mentioned in a payload, in order, including nested sides."""
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "evidence_ids" and isinstance(item, list):
                    found.extend(a for a in item if isinstance(a, str))
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    return found


@dataclass
class LocateResult:
    state: str  # exact | normalized | low_confidence | unlocatable | not_found
    evidence: Evidence | None = None
    candidates: int = 0


def locate_quote(session: Session, document_id: str, quote: str, page_index: int | None = None) -> LocateResult:
    target_norm = normalize_quote(quote)
    if not target_norm:
        return LocateResult("not_found")
    digest = quote_hash(quote)
    stmt = select(Evidence).where(Evidence.document_id == document_id, Evidence.state == "active")
    if page_index is not None:
        stmt = stmt.where(Evidence.page_index == page_index)
    exact = session.execute(stmt.where(Evidence.quote_hash == digest)).scalars().all()
    if len(exact) == 1:
        return LocateResult("exact", exact[0], 1)
    if len(exact) > 1:
        return LocateResult("unlocatable", None, len(exact))
    pattern = f"%{_escape_like(target_norm)}%"
    loose = session.execute(stmt.where(Evidence.quote_norm.like(pattern, escape="\\"))).scalars().all()
    if len(loose) == 1:
        return LocateResult("normalized", loose[0], 1)
    if len(loose) > 1:
        return LocateResult("unlocatable", None, len(loose))
    return LocateResult("not_found", None, 0)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def require_single_hit(result: LocateResult, *, scope: dict[str, Any]) -> Evidence:
    if result.state in ("exact", "normalized") and result.evidence is not None:
        return result.evidence
    if result.state == "unlocatable":
        raise CoScienceError("EVIDENCE_QUOTE_NOT_FOUND", message="引用原文在该论文中命中多处，无法唯一定位。", scope=scope, detail={"candidates": result.candidates})
    raise CoScienceError("EVIDENCE_QUOTE_NOT_FOUND", scope=scope)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def evidence_text_hash(evidence: Evidence) -> str:
    return sha256_text(evidence.quote_raw)


_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?])\s*")


def count_sentences(text: str) -> int:
    """Reference implementation used only for diagnostics, never for the 5-slot rule."""
    return len([s for s in _SENTENCE_SPLIT.split(text) if s.strip()])
