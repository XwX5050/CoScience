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

# Qualitative direction checks are deterministic alerts, not claim approval.
# They understand a deliberately narrow grammar: one subject, one explicit
# change and one outcome, optionally with a comparison baseline. Numeric
# up/down words are distinguished from metric-aware "improve" valence; a
# comparison keeps both sides so swapped sides invert the relation while
# mismatched baselines abstain. Ambiguous, mixed or hedged passages abstain.
_OUTCOMES = {
    "accuracy": ("准确率", "正确率", "准确度", "accuracy", "accuracies"),
    "error_rate": ("错误率", "差错率", "error rate", "error rates"),
    "response_time": ("反应时长", "反应时间", "响应时间", "response time", "reaction time"),
}
_OUTCOME_NAMES = {name.casefold(): key for key, names in _OUTCOMES.items() for name in names}
_METRIC = re.compile(
    r"(?<![a-z])(?:" + "|".join(map(re.escape, sorted(_OUTCOME_NAMES, key=len, reverse=True))) + r")(?![a-z])",
    re.I,
)

_UP_CN = r"提高|提升|增加|升高|上升|增高|增强"
_DOWN_CN = r"降低|减少|下降|减低|减弱|削弱"
_IMPROVE_CN = r"改善|改进"
_EN_UP = r"(?<![a-z])(?:increase[ds]?|raise[ds]?|higher|greater|enhance[ds]?)\b"
_EN_DOWN = r"(?<![a-z])(?:decrease[ds]?|reduce[ds]?|lower(?:ed|s)?|declin(?:e[ds]?|ing)|drop(?:s|ped)?|weaker)\b"
_IMPROVE_EN = r"(?<![a-z])improve[ds]?\b"
_IMPROVE_DIRECTIONS = {"accuracy": "up", "error_rate": "down", "response_time": "down"}
_NEG_CN = r"(?:并未能|并没有|并未|并不能|未能|不曾|不能|无法|不会|未见|未发现|没有|未|没|不|无)"
_ADV_CN = r"(?:显著地|显著|明显|统计学上|统计上)"
_NEG_EN = r"(?:did\s+not|does\s+not|do\s+not|didn't|doesn't|don't|was\s+not|were\s+not|is\s+not|are\s+not|no\s+longer|never|not)"
_ADV_EN = r"(?:significantly|substantially|markedly)"
_CHANGE = re.compile(
    rf"(?:(?P<neg_cn>{_NEG_CN})\s*)?(?:(?P<adv_cn>{_ADV_CN})\s*)?(?P<up_cn>{_UP_CN})"
    rf"|(?:(?P<neg_cn_down>{_NEG_CN})\s*)?(?:(?P<adv_cn_down>{_ADV_CN})\s*)?(?P<down_cn>{_DOWN_CN})"
    rf"|(?:(?P<neg_cn_improve>{_NEG_CN})\s*)?(?:(?P<adv_cn_improve>{_ADV_CN})\s*)?(?P<improve_cn>{_IMPROVE_CN})"
    rf"|(?:(?P<neg_en>{_NEG_EN})\s+)?(?:(?P<adv_en>{_ADV_EN})\s+)?(?P<up_en>{_EN_UP})"
    rf"|(?:(?P<neg_en_down>{_NEG_EN})\s+)?(?:(?P<adv_en_down>{_ADV_EN})\s+)?(?P<down_en>{_EN_DOWN})"
    rf"|(?:(?P<neg_en_improve>{_NEG_EN})\s+)?(?:(?P<adv_en_improve>{_ADV_EN})\s+)?(?P<improve_en>{_IMPROVE_EN})",
    re.I,
)
_NO_DIFFERENCE = re.compile(
    r"(?:没有|无|未见|未发现|不存在|未显示|未表现出)\s*"
    r"(?:统计学上|统计上|统计学|显著|明显)?\s*(?:的)?\s*(?:显著|明显)?\s*"
    r"(?:差异|区别|不同|变化|改变|影响|作用)"
    r"|(?:差异|区别)\s*(?:并)?\s*(?:不显著|无统计学意义|无显著意义)"
    r"|(?:不|未)\s*(?:显著|明显)\s*(?:不同|差异|变化|改变|影响)"
    r"|(?:did\s+not|does\s+not|do\s+not|didn't|doesn't|don't)\s+(?:differ|change)\s+"
    r"(?:significantly|substantially|markedly)?"
    r"|(?:did\s+not|does\s+not|do\s+not|didn't|doesn't|don't)\s+show\s+(?:a\s+)?"
    r"(?:statistically\s+)?(?:significant\s+)?(?:difference|effect|change)"
    r"|(?:was|were|is|are)\s+not\s+(?:significantly|substantially|markedly)\s+different"
    r"|(?:not|no)\s+(?:significantly|substantially|markedly)\s+different"
    r"|(?:no|not\s+a|without\s+a)\s+(?:statistically\s+)?(?:significant\s+)?(?:difference|effect|change)",
    re.I,
)
# Hedges and contrast/qualifier words make the sentence too weak to compare.
# Conjunctions are checked per clause so that "与 X 相比，…" survives stripping.
_SENTENCE_HEDGE = re.compile(
    r"可能|或许|也许|大概|似乎|看来|如果|假如|假设|是否|能否|会不会|"
    r"但|但是|然而|不过|仅|只|尤其|特别是|同时|分别|以及|则|而|"
    r"\b(?:may|might|could|would|if|whether|possibly|probably|apparently|"
    r"suggest(?:s|ed)?|but|however|whereas|while|although|though|only|respectively)\b"
    r"|[?？]",
    re.I,
)
_CLAUSE_HEDGE = re.compile(_SENTENCE_HEDGE.pattern + r"|和|与|\b(?:and|or)\b", re.I)
_SUBJECT_ALIASES = {
    "延迟反馈": "delayed feedback",
    "延时反馈": "delayed feedback",
    "延迟的反馈": "delayed feedback",
    "即时反馈": "immediate feedback",
    "立即反馈": "immediate feedback",
    "无反馈": "no feedback",
    "没有反馈": "no feedback",
    "delayed feedback": "delayed feedback",
    "immediate feedback": "immediate feedback",
    "no feedback": "no feedback",
}
_COMPATIBLE_EFFECTS = {
    "up": {"up", "not_down"},
    "down": {"down", "not_up"},
    "not_up": {"not_up", "not_down", "down", "none"},
    "not_down": {"not_down", "not_up", "up", "none"},
    "none": {"none", "not_up", "not_down"},
}
_CONFLICT_LABELS = {
    "opposite": "方向相反",
    "negation": "否定结论冲突",
    "no_difference": "「无显著差异」结论冲突",
}


@dataclass(frozen=True)
class DirectionConflict:
    """A specific, displayable conflict between an answer and its quote."""

    kind: str  # opposite | negation | no_difference
    claim: str
    quote: str
    note: str


@dataclass(frozen=True)
class _DirectionalStatement:
    subject: str | None  # canonical subject; None for a no-difference statement
    metric: str  # accuracy | error_rate | response_time | * for a two-group no-difference
    effect: str  # up | down | not_up | not_down | none
    sentence: str  # display excerpt (full sentence, layout labels removed)
    subject_terms: frozenset[str] = frozenset()  # no-difference entities, canonical
    comparator: str | None = None  # canonical comparison baseline for directional claims


def _strip_layout(text: str) -> str:
    value = str(text or "").strip()
    value = re.sub(r"^\s*(?:\d{1,9}[.)、]|[-*•])\s+", "", value)
    value = re.sub(r"^(?:\*\*)?P\d+(?:\*\*)?\s*[:：]\s*", "", value, flags=re.I)
    return value.strip()


def _split_comparison(text: str) -> tuple[str, str | None, bool]:
    """Return (main clause, canonical comparator, ambiguous).

    The comparison pair is kept because "A > B" and "B > A" are the same
    relation only after the sides are swapped and the direction is inverted.
    A comparison phrase with several baselines is ambiguous and must abstain.
    """
    value = text.strip()
    comparator_raw: str | None = None
    rest = value
    match = re.match(
        r"^(?:相比|相较于|相比于|相对于|对比|与|和|跟)\s*"
        r"(?P<comp>[^，,；;:：]{1,40}?)\s*(?:相比|相较|比较)?\s*[，,：:]\s*(?P<rest>.+)$",
        value,
    )
    if match:
        comparator_raw = match.group("comp")
        rest = match.group("rest")
    else:
        match = re.match(
            r"^(?:compared\s+(?:with|to)|in\s+comparison\s+(?:with|to)|versus|vs\.?)\s+"
            r"(?P<comp>[^,]{1,60}?),\s*(?P<rest>.+)$",
            value,
            flags=re.I,
        )
        if match:
            comparator_raw = match.group("comp")
            rest = match.group("rest")
        else:
            match = re.match(
                r"^(?P<rest>.+?)\s*,?\s*(?:compared\s+(?:with|to)|versus|vs\.?)\s+"
                r"(?P<comp>[^,]{1,60})$",
                value,
                flags=re.I,
            )
            if match:
                comparator_raw = match.group("comp")
                rest = match.group("rest")
    if comparator_raw is None:
        return value, None, False
    if re.search(r"(?:与|和|跟|\band\b)", comparator_raw, re.I):
        return rest.strip(), None, True
    cleaned = _clean_subject_candidate(comparator_raw)
    if cleaned is None:
        return rest.strip(), None, True
    return rest.strip(), _canonical_subject(cleaned), False


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;])|\n+", str(text or ""))
    return [part.strip().strip("。！？!?；;.") for part in parts if part.strip().strip("。！？!?；;.")]


def _split_clauses(sentence: str) -> list[str]:
    return [part.strip() for part in re.split(r"[，,；;：:]", sentence) if part.strip()]


def _canonical_subject(subject: str) -> str:
    value = subject.casefold().strip()
    return _SUBJECT_ALIASES.get(value, value)


def _clean_subject_candidate(value: str) -> str | None:
    candidate = value.strip()
    candidate = re.sub(
        r"^(?:在|对于|关于|there\s+(?:was|were|is|are)\s+|in\s+|on\s+|for\s+|the\s+)",
        "",
        candidate,
        flags=re.I,
    )
    candidate = re.sub(
        r"(?:上|中|方面|的|在|里|之间|相比|比较|in|on|for|of|with|regarding)+$",
        "",
        candidate,
        flags=re.I,
    )
    candidate = candidate.strip()
    if re.search(
        r"(?:差异|区别|不同|相同|相似|一致|相当|显著|影响|作用|变化|改变|"
        r"difference|different|differ(?:s|ed|ing)?|significant|effect|change|similar|comparable|same)",
        candidate,
        re.I,
    ):
        return None
    if re.fullmatch(r"[\u4e00-\u9fff]{2,18}", candidate):
        return candidate
    if re.fullmatch(r"[A-Za-z]+(?:[ -][A-Za-z]+){0,5}", candidate):
        return candidate.casefold()
    return None


def _no_difference_subject_terms(sentence: str) -> frozenset[str]:
    terms: set[str] = set()
    metric = _METRIC.search(sentence)
    marker = _NO_DIFFERENCE.search(sentence) if metric is None else None
    boundary = metric.start() if metric is not None else (marker.start() if marker is not None else len(sentence))
    prefix = sentence[:boundary]
    for part in re.split(r"(?:与|和|跟|、|,|，|\band\b|\bbetween\b)", prefix, flags=re.I):
        cleaned = _clean_subject_candidate(part)
        if cleaned:
            terms.add(_canonical_subject(cleaned))
    for match in re.finditer(
        r"between\s+(.+?)\s+and\s+(.+?)(?=\s+(?:in|on|for|with|regarding)\b|[.,;]|$)",
        sentence,
        re.I,
    ):
        for part in match.groups():
            cleaned = _clean_subject_candidate(part)
            if cleaned:
                terms.add(_canonical_subject(cleaned))
    lowered = sentence.casefold()
    for alias, canonical in _SUBJECT_ALIASES.items():
        if alias in lowered:
            terms.add(canonical)
    return frozenset(terms)


def _no_difference_statements(
    sentence: str,
    display: str,
    comparator: str | None,
    metric_context: str | None = None,
) -> list[_DirectionalStatement]:
    metrics: list[str] = []
    for match in _METRIC.finditer(sentence):
        key = _OUTCOME_NAMES[match.group(0).casefold()]
        if key not in metrics:
            metrics.append(key)
    terms = set(_no_difference_subject_terms(sentence))
    if comparator:
        terms.add(comparator)
        if len(terms) < 2:
            # "Compared with X, there was no significant difference" names
            # only the baseline; the other side is absent, so the scope is
            # not knowable (and the baseline's absolute direction is not
            # what the sentence reported).
            return []
    if not metrics:
        if metric_context is not None:
            # The no-difference clause omitted the outcome, but another
            # clause in the same sentence names exactly one outcome. Adopt
            # that context instead of matching every claim metric.
            metrics = [metric_context]
        else:
            # A comparison such as "延迟反馈与即时反馈没有显著差异" names the
            # groups but not the outcome, and the sentence names no outcome
            # either. Only an explicit two-group comparison may adopt the
            # claim's sole metric; a bare "没有显著差异" is too vague.
            if len(terms) < 2:
                return []
            metrics = ["*"]
    return [
        _DirectionalStatement(
            subject=None,
            metric=metric,
            effect="none",
            sentence=display,
            subject_terms=frozenset(terms),
        )
        for metric in metrics
    ]


def _directional_statement(
    clause: str, display: str, comparator: str | None
) -> _DirectionalStatement | None:
    metric_matches = list(_METRIC.finditer(clause))
    if len(metric_matches) != 1:
        return None
    changes = list(_CHANGE.finditer(clause))
    if len(changes) != 1:
        return None
    change = changes[0]
    metric_match = metric_matches[0]
    if change.end() > metric_match.start():
        return None
    between = clause[change.end() : metric_match.start()]
    if not re.fullmatch(r"\s*(?:了|the)?\s*", between, re.I):
        return None
    after = clause[metric_match.end() :].strip()
    if after:
        return None

    subject = clause[: change.start()].strip()
    subject = re.sub(r"^the\s+", "", subject, flags=re.I)
    if re.fullmatch(r"[\u4e00-\u9fff]{2,18}", subject):
        pass
    elif re.fullmatch(r"[A-Za-z]+(?:[ -][A-Za-z]+){0,5}", subject):
        subject = subject.casefold()
    else:
        return None

    metric = _OUTCOME_NAMES[metric_match.group(0).casefold()]
    is_up = bool(change.group("up_cn") or change.group("up_en"))
    is_down = bool(change.group("down_cn") or change.group("down_en"))
    is_improve = bool(change.group("improve_cn") or change.group("improve_en"))
    if sum((is_up, is_down, is_improve)) != 1:
        return None
    if is_improve:
        improved = _IMPROVE_DIRECTIONS.get(metric)
        if improved is None:
            return None
        is_up = improved == "up"
    negated = any(
        change.group(name)
        for name in (
            "neg_cn",
            "neg_cn_down",
            "neg_cn_improve",
            "neg_en",
            "neg_en_down",
            "neg_en_improve",
        )
    )
    effect = ("not_" if negated else "") + ("up" if is_up else "down")
    canonical = _canonical_subject(subject)
    return _DirectionalStatement(
        subject=canonical,
        metric=metric,
        effect=effect,
        sentence=display,
        comparator=comparator,
    )


def _parse_statements(text: str) -> list[_DirectionalStatement]:
    statements: list[_DirectionalStatement] = []
    for sentence in _split_sentences(text):
        layout = _strip_layout(sentence)
        main, sentence_comparator, ambiguous = _split_comparison(layout)
        if ambiguous or not main:
            continue
        if _SENTENCE_HEDGE.search(main):
            continue
        sentence_metrics: list[str] = []
        for match in _METRIC.finditer(main):
            key = _OUTCOME_NAMES[match.group(0).casefold()]
            if key not in sentence_metrics:
                sentence_metrics.append(key)
        for clause in _split_clauses(main):
            clause_text, clause_comparator, clause_ambiguous = _split_comparison(clause)
            if clause_ambiguous or not clause_text:
                continue
            if sentence_comparator and clause_comparator and sentence_comparator != clause_comparator:
                continue
            comparator = clause_comparator or sentence_comparator
            if _NO_DIFFERENCE.search(clause_text):
                if _CHANGE.search(clause_text):
                    continue
                if _METRIC.search(clause_text):
                    metric_context = None
                elif len(sentence_metrics) > 1:
                    # Several explicit outcomes in the sentence make the
                    # omitted outcome ambiguous; never let a wildcard cross
                    # an explicitly named different metric.
                    continue
                else:
                    metric_context = sentence_metrics[0] if sentence_metrics else None
                statements.extend(
                    _no_difference_statements(clause_text, layout, comparator, metric_context)
                )
                continue
            if not _METRIC.search(clause_text):
                continue
            if _CLAUSE_HEDGE.search(clause_text):
                continue
            statement = _directional_statement(clause_text, layout, comparator)
            if statement is not None:
                statements.append(statement)
    return statements


def _scope_entities(statement: _DirectionalStatement) -> frozenset[str]:
    """Normalized entity set for the statement's scope.

    A simple direction covers its subject; a comparison covers both sides; a
    no-difference statement covers the compared groups extracted from its own
    clause. Two scopes must agree on these entities before effects are compared.
    """
    if statement.subject is None:
        return frozenset(statement.subject_terms)
    if statement.comparator:
        return frozenset((statement.subject, statement.comparator))
    return frozenset((statement.subject,))


def _same_scope(claim: _DirectionalStatement, statement: _DirectionalStatement) -> bool:
    if claim.metric != "*" and statement.metric != "*" and claim.metric != statement.metric:
        return False
    claim_entities = _scope_entities(claim)
    statement_entities = _scope_entities(statement)
    if claim.subject is None and statement.subject is None:
        # Unrelated no-difference statements must never suppress a real
        # conflict, so require the normalized entity sets to agree exactly.
        return claim_entities == statement_entities
    if claim.subject and statement.subject:
        if bool(claim.comparator) != bool(statement.comparator):
            # A comparison and an absolute claim do not share a baseline.
            return False
        return claim_entities == statement_entities
    directional, no_difference = (claim, statement) if claim.subject else (statement, claim)
    no_difference_entities = _scope_entities(no_difference)
    if directional.comparator:
        return _scope_entities(directional) == no_difference_entities
    return directional.subject in no_difference_entities


_EFFECT_FLIP = {"up": "down", "down": "up", "not_up": "not_down", "not_down": "not_up", "none": "none"}


def _aligned_effect(claim: _DirectionalStatement, statement: _DirectionalStatement) -> str:
    if claim.subject and statement.subject and claim.comparator and statement.comparator:
        if (claim.subject, claim.comparator) == (statement.comparator, statement.subject):
            return _EFFECT_FLIP[statement.effect]
    return statement.effect


def _effects_conflict(claim_effect: str, quote_effect: str) -> bool:
    return quote_effect not in _COMPATIBLE_EFFECTS[claim_effect]


def _conflict_kind(claim_effect: str, quote_effect: str) -> str:
    if "none" in (claim_effect, quote_effect):
        return "no_difference"
    if claim_effect.startswith("not_") or quote_effect.startswith("not_"):
        return "negation"
    return "opposite"


def _excerpt(text: str, limit: int = 90) -> str:
    value = " ".join(str(text or "").split())
    if len(value) > limit:
        value = value[:limit].rstrip() + "…"
    return value


def direction_conflict(text: str, quotes: list[str]) -> DirectionConflict | None:
    """Return the first clear direction conflict, or None when unsure.

    Every quote that mentions the same subject and outcome must conflict; one
    compatible or ambiguous source suppresses the alert rather than guessing.
    """
    claim_statements = _parse_statements(text)
    if len(claim_statements) != 1:
        return None
    claim = claim_statements[0]

    relevant: list[_DirectionalStatement] = []
    for quote in quotes or []:
        statements = _parse_statements(str(quote or ""))
        # A quote covering several directional scopes is likely a summary of
        # multiple sentences; without a more precise scope, abstain for the
        # whole quote. A no-difference clause is itself symmetric and remains
        # usable, but its own entities are extracted only from that clause.
        scopes = {
            _scope_entities(statement)
            for statement in statements
            if statement.subject and statement.effect != "none"
        }
        if len(scopes) > 1:
            continue
        for statement in statements:
            if _same_scope(claim, statement):
                relevant.append(statement)

    if not relevant:
        return None
    if any(
        not _effects_conflict(claim.effect, _aligned_effect(claim, statement))
        for statement in relevant
    ):
        return None

    first = relevant[0]
    aligned_effect = _aligned_effect(claim, first)
    kind = _conflict_kind(claim.effect, aligned_effect)
    note = (
        f"{_CONFLICT_LABELS[kind]}："
        f"引文「{_excerpt(first.sentence)}」，回答「{_excerpt(claim.sentence)}」。"
    )
    return DirectionConflict(kind=kind, claim=claim.sentence, quote=first.sentence, note=note)


def citation_direction_warning(text: str, quotes: list[str]) -> str | None:
    conflict = direction_conflict(text, quotes)
    return conflict.note if conflict else None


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
