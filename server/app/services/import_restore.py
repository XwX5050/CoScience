"""RESTORE07: transactional import of a version-2 CoScience project archive.

The JSON contract is produced by ``export_format.json_payload``. Restore is
deliberately conservative:

* only ``schema_version == 2`` archives are accepted; every nested reference is
  checked against the archive's own project before a row is written;
* IDs are preserved so questions, branches, messages and evidence links keep
  working. The archive is rejected with ``CONFLICT`` (and zero writes) when any
  ID already exists, so an existing project is never overwritten;
* importing the same archive twice is idempotent: the canonical archive digest
  is kept in ``idempotency_keys`` and the second call returns the stored result;
* PDF bytes are not part of the archive. Document rows are metadata-only and
  their evidence locators are restored on clearly marked ``archive_restore``
  parse scaffolding (empty page/block text, archived quote on the evidence row);
* matrix/materials/reports and model/provider settings are never inserted.
  The response lists what was not restored instead of pretending it succeeded.

Everything happens in the caller's single session transaction: validation and
the conflict preflight run before the first insert, so any failure leaves the
workspace exactly as it was.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import math
import re
from contextvars import ContextVar
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import Settings
from ..errors import CoScienceError
from ..ids import new_id
from ..models import (
    Annotation,
    Block,
    Conversation,
    Document,
    Evidence,
    IdempotencyKey,
    Message,
    MessageEvidenceLink,
    Note,
    NoteLink,
    Page,
    ParseRun,
    Project,
    Question,
    QuestionLink,
    ReadingProgress,
    ResearchProfile,
    utcnow,
)
from ..parsing.pdf import normalize_quote, quote_hash
from .templates import build_default_template
from .validity import research_profile_hash

ARCHIVE_SCHEMA_VERSION = 2
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_MESSAGE_CONTENT_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 32
MAX_NOTE_LOCATOR_BYTES = 100 * 1024
MAX_BBOX_COMPONENT = 1_000_000.0

# Last field reached by the handwritten validator. The public validation
# boundary uses it only when a data-driven type/value error escapes a helper.
_VALIDATION_FIELD: ContextVar[str] = ContextVar("restore_validation_field", default="archive")

MAX_SECTION_ITEMS = {
    "documents": 5000,
    "evidence": 50000,
    "questions": 10000,
    "question_links": 50000,
    "conversations": 10000,
    "messages": 100000,
    "message_evidence_links": 200000,
    "annotations": 50000,
    "notes": 10000,
}

ROLES = {"user", "assistant", "system", "tool"}
MESSAGE_STATUSES = {"complete", "failed", "cancelled", "interrupted"}
QUESTION_STATUSES = {"open", "partial", "resolved"}
ANNOTATION_KINDS = {"support", "refute", "question", "definition"}
QUESTION_LINK_TARGETS = {"conversation", "message", "evidence"}
NOTE_LINK_TARGETS = {"evidence", "message", "claim", "matrix_cell"}
REQUIRED_SECTIONS = (
    "project",
    "documents",
    "evidence",
    "questions",
    "question_links",
    "conversations",
    "messages",
    "message_evidence_links",
    "annotations",
    "notes",
)

_EVIDENCE_LIST_FIELDS = frozenset({"cited_evidence_ids", "unverified_evidence_ids", "evidence_ids"})
_EVIDENCE_ID_FIELDS = frozenset({"evidence_id"})
_DOCUMENT_LIST_FIELDS = frozenset(
    {
        "used_document_ids",
        "retrieved_not_used_document_ids",
        "not_retrieved_document_ids",
        "scope_document_ids",
        "document_ids",
    }
)
_DOCUMENT_ID_FIELDS = frozenset({"document_id"})
_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

RESTORE_PARSER_NAME = "archive_restore"
RESTORE_PARSER_VERSION = "restore-v1"


def _fail(message: str, *, detail: dict[str, Any] | None = None) -> None:
    payload = dict(detail or {})
    payload.setdefault("field", _VALIDATION_FIELD.get())
    raise CoScienceError("VALIDATION_FAILED", message=message, detail=payload)


def parse_archive(raw: bytes) -> dict[str, Any]:
    """Decode the uploaded JSON with a hard size limit and no NaN/Infinity."""
    if not isinstance(raw, (bytes, bytearray)):
        _fail("归档请求必须是 JSON 字节流。")
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise CoScienceError(
            "PAYLOAD_TOO_LARGE",
            message=f"项目归档超过 {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB 上限，已拒绝。",
            detail={"size": len(raw), "max_bytes": MAX_ARCHIVE_BYTES},
        )
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        _fail("项目归档不是有效的 UTF-8 文本。")
    try:
        payload = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        _fail("项目归档不是有效的 JSON。", detail={"error": type(exc).__name__})
    if not isinstance(payload, dict):
        _fail("项目归档的顶层必须是 JSON 对象。")
    _validate_finite_numbers(payload)
    return payload


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"非标准 JSON 常量: {value}")


def _validate_finite_numbers(value: Any, *, field: str = "archive") -> None:
    """Reject NaN/Infinity anywhere, including 1e400 parsed as ``inf``."""
    stack: list[tuple[Any, str]] = [(value, field)]
    while stack:
        node, path = stack.pop()
        if isinstance(node, float):
            if not math.isfinite(node):
                _VALIDATION_FIELD.set(path)
                _fail(
                    "项目归档包含非有限数字（NaN/Infinity），已拒绝解析。",
                    detail={"field": path[:200]},
                )
        elif isinstance(node, dict):
            for key, child in node.items():
                stack.append((child, f"{path}.{key}"[:200]))
        elif isinstance(node, list):
            for index, child in enumerate(node):
                stack.append((child, f"{path}[{index}]"))


def _archive_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _id(value: Any, field: str, *, max_len: int = 40) -> str:
    _VALIDATION_FIELD.set(field)
    if not isinstance(value, str) or not value:
        _fail(f"{field} 必须是非空字符串。", detail={"field": field})
    if value in {".", ".."} or len(value) > max_len or not _ID_RE.fullmatch(value):
        _fail(
            f"{field} 含非法字符或超出长度上限（{max_len}）。",
            detail={"field": field, "length": len(value)},
        )
    return value


def _text(value: Any, field: str, *, max_len: int, required: bool = False) -> str:
    _VALIDATION_FIELD.set(field)
    if value is None:
        if required:
            _fail(f"{field} 不能为空。", detail={"field": field})
        return ""
    if not isinstance(value, str):
        _fail(f"{field} 必须是字符串。", detail={"field": field})
    if len(value) > max_len:
        _fail(f"{field} 超出长度上限（{max_len}）。", detail={"field": field, "length": len(value)})
    if required and not value.strip():
        _fail(f"{field} 不能为空。", detail={"field": field})
    return value


def _optional_text(value: Any, field: str, *, max_len: int) -> str | None:
    _VALIDATION_FIELD.set(field)
    if value is None or value == "":
        return None
    return _text(value, field, max_len=max_len)


def _integer(value: Any, field: str, *, minimum: int, maximum: int) -> int:
    _VALIDATION_FIELD.set(field)
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(f"{field} 必须是整数。", detail={"field": field})
    if value < minimum or value > maximum:
        _fail(f"{field} 超出合法范围。", detail={"field": field, "value": value})
    return value


def _timestamp(value: Any, field: str, *, default: dt.datetime | None = None) -> dt.datetime:
    _VALIDATION_FIELD.set(field)
    if value is None or value == "":
        return default or utcnow()
    if not isinstance(value, str):
        _fail(f"{field} 必须是 ISO-8601 时间字符串。", detail={"field": field})
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed.astimezone(dt.UTC)
    except (ValueError, OverflowError):
        _fail(
            f"{field} 不是合法的 ISO-8601 时间，或超出 UTC 可转换范围。",
            detail={"field": field},
        )


def _optional_timestamp(value: Any, field: str) -> dt.datetime | None:
    if value is None or value == "":
        return None
    return _timestamp(value, field)


def _list(value: Any, field: str, *, maximum: int) -> list[Any]:
    _VALIDATION_FIELD.set(field)
    if value is None:
        return []
    if not isinstance(value, list):
        _fail(f"{field} 必须是数组。", detail={"field": field})
    if len(value) > maximum:
        _fail(f"{field} 条目数量超出上限（{maximum}）。", detail={"field": field, "count": len(value)})
    return value


def _dict(value: Any, field: str) -> dict[str, Any]:
    _VALIDATION_FIELD.set(field)
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail(f"{field} 必须是 JSON 对象。", detail={"field": field})
    return value


def _string_list(value: Any, field: str, *, item_max: int, maximum: int = 2000) -> list[str]:
    _VALIDATION_FIELD.set(field)
    if value is None:
        return []
    if not isinstance(value, list):
        _fail(f"{field} 必须是字符串数组。", detail={"field": field})
    if len(value) > maximum:
        _fail(f"{field} 条目数量超出上限（{maximum}）。", detail={"field": field, "count": len(value)})
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or len(item) > item_max:
            _fail(f"{field} 中的条目必须是长度不超过 {item_max} 的字符串。", detail={"field": field})
        result.append(item)
    return result


def _enum(value: Any, field: str, allowed: set[str]) -> str:
    """Require a string before set membership; lists/dicts are unhashable."""
    _VALIDATION_FIELD.set(field)
    if not isinstance(value, str):
        _fail(f"{field} 必须是字符串。", detail={"field": field})
    if value not in allowed:
        _fail(f"{field} 不是合法值。", detail={"field": field})
    return value


def _bbox(value: Any, field: str) -> list[Any]:
    """Validate evidence coordinates without float(huge_int) overflow."""
    _VALIDATION_FIELD.set(field)
    if value is None:
        return []
    if not isinstance(value, list):
        _fail(f"{field} 必须是数字数组。", detail={"field": field})
    if len(value) > 8:
        _fail(f"{field} 条目数量超出上限（8）。", detail={"field": field, "count": len(value)})
    for index, component in enumerate(value):
        component_field = f"{field}[{index}]"
        _VALIDATION_FIELD.set(component_field)
        if isinstance(component, bool) or not isinstance(component, (int, float)):
            _fail(f"{component_field} 必须是数字。", detail={"field": component_field})
        if isinstance(component, float) and not math.isfinite(component):
            _fail(f"{component_field} 必须是有限数字。", detail={"field": component_field})
        if abs(component) > MAX_BBOX_COMPONENT:
            _fail(f"{component_field} 超出合法坐标范围。", detail={"field": component_field})
    _VALIDATION_FIELD.set(field)
    return value


def _json_depth(value: Any) -> int:
    deepest = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, (dict, list)):
            deepest = max(deepest, depth)
            if deepest > MAX_JSON_DEPTH:
                return deepest
            children = node.values() if isinstance(node, dict) else node
            stack.extend((child, depth + 1) for child in children)
    return deepest


def _validate_content_refs(
    content: dict[str, Any],
    *,
    evidence_ids: set[str],
    document_ids: set[str],
    paper_nos: set[str],
    field: str,
) -> None:
    def bad(ref: str, kind: str) -> None:
        _fail(
            f"{field} 引用了归档中不存在的{kind}：{ref}",
            detail={"field": field, "ref": ref, "kind": kind},
        )

    def check_evidence_list(value: Any, key: str) -> None:
        for evidence_id in _string_list(value, f"{field}.{key}", item_max=120):
            if evidence_id not in evidence_ids:
                bad(evidence_id, "证据")

    def check_document_list(value: Any, key: str) -> None:
        for document_id in _string_list(value, f"{field}.{key}", item_max=40):
            if document_id not in document_ids:
                bad(document_id, "论文")

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _EVIDENCE_LIST_FIELDS:
                    check_evidence_list(value, key)
                elif key in _EVIDENCE_ID_FIELDS:
                    if value is not None:
                        evidence_id = _id(value, f"{field}.{key}", max_len=120)
                        if evidence_id not in evidence_ids:
                            bad(evidence_id, "证据")
                elif key in _DOCUMENT_LIST_FIELDS:
                    check_document_list(value, key)
                elif key in _DOCUMENT_ID_FIELDS:
                    if value is not None:
                        document_id = _id(value, f"{field}.{key}")
                        if document_id not in document_ids:
                            bad(document_id, "论文")
                elif key == "used_paper_nos":
                    for paper_no in _string_list(value, f"{field}.used_paper_nos", item_max=8):
                        if paper_no not in paper_nos:
                            bad(paper_no, "论文编号")
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(content)


def validate_archive(payload: dict[str, Any]) -> dict[str, Any]:
    """Public validation boundary for a v2 archive.

    Precise helpers raise field-level VALIDATION_FAILED. If a data-driven
    TypeError/ValueError/OverflowError still escapes while inspecting malformed
    JSON, normalize only those exception types with the last field path; do not
    catch Exception and mask programmer defects.
    """
    _VALIDATION_FIELD.set("archive")
    try:
        return _validate_archive(payload)
    except CoScienceError:
        raise
    except (TypeError, ValueError, OverflowError) as exc:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message="项目归档包含类型或数值不合法的字段。",
            detail={"field": _VALIDATION_FIELD.get(), "error": type(exc).__name__},
        ) from exc


def _validate_archive(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate the whole archive and return normalised data for insertion."""
    if not isinstance(payload, dict):
        _fail("项目归档必须是 JSON 对象。")
    _validate_finite_numbers(payload)
    if _json_depth(payload) > MAX_JSON_DEPTH:
        _fail("项目归档嵌套层级过深，已拒绝解析。")
    schema_version = payload.get("schema_version")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version != ARCHIVE_SCHEMA_VERSION
    ):
        _fail(
            "仅支持 schema_version=2 的项目归档；请使用当前版本重新导出。",
            detail={"schema_version": schema_version, "supported": ARCHIVE_SCHEMA_VERSION},
        )
    missing_sections = [key for key in REQUIRED_SECTIONS if key not in payload]
    if missing_sections:
        _fail(
            "项目归档缺少恢复所需的 v2 数据段，可能已损坏或被截断。",
            detail={"missing": missing_sections},
        )

    project_raw = _dict(payload.get("project"), "project")
    project = {
        "id": _id(project_raw.get("id"), "project.id"),
        "name": _text(project_raw.get("name"), "project.name", max_len=200, required=True).strip(),
        "research_direction": _text(project_raw.get("research_direction"), "project.research_direction", max_len=20000),
    }

    documents: list[dict[str, Any]] = []
    document_ids: set[str] = set()
    paper_nos: set[str] = set()
    for index, raw in enumerate(_list(payload.get("documents"), "documents", maximum=MAX_SECTION_ITEMS["documents"])):
        item = _dict(raw, f"documents[{index}]")
        document_id = _id(item.get("id"), f"documents[{index}].id")
        if document_id in document_ids:
            _fail("归档中存在重复的论文 ID。", detail={"document_id": document_id})
        paper_no = _text(item.get("paper_no"), f"documents[{index}].paper_no", max_len=8, required=True)
        if paper_no in paper_nos:
            _fail("归档中存在重复的论文编号。", detail={"paper_no": paper_no})
        authors = _string_list(item.get("authors"), f"documents[{index}].authors", item_max=200, maximum=200)
        year_raw = item.get("year")
        year = None if year_raw is None else _integer(year_raw, f"documents[{index}].year", minimum=0, maximum=9999)
        documents.append(
            {
                "id": document_id,
                "paper_no": paper_no,
                "title": _text(item.get("title"), f"documents[{index}].title", max_len=20000),
                "authors": authors,
                "year": year,
                "doi": _optional_text(item.get("doi"), f"documents[{index}].doi", max_len=200),
            }
        )
        document_ids.add(document_id)
        paper_nos.add(paper_no)

    evidence_by_id: dict[str, dict[str, Any]] = {}
    for index, raw in enumerate(_list(payload.get("evidence"), "evidence", maximum=MAX_SECTION_ITEMS["evidence"])):
        item = _dict(raw, f"evidence[{index}]")
        evidence_id = _id(item.get("id"), f"evidence[{index}].id", max_len=120)
        if evidence_id in evidence_by_id:
            _fail("归档中存在重复的证据 ID。", detail={"evidence_id": evidence_id})
        document_id = _id(item.get("document_id"), f"evidence[{index}].document_id")
        if document_id not in document_ids:
            _fail(
                "证据引用了归档中不存在的论文。",
                detail={"evidence_id": evidence_id, "document_id": document_id},
            )
        if item.get("missing"):
            _fail(
                "归档包含缺失的证据定位，无法安全恢复；请在源项目重新解析或删除该引用后重新导出。",
                detail={"evidence_id": evidence_id},
            )
        state = item.get("state")
        if state is not None:
            _enum(state, f"evidence[{index}].state", {"active"})
        page_index = _integer(item.get("page_index"), f"evidence[{index}].page_index", minimum=0, maximum=1_000_000)
        bbox = _bbox(item.get("bbox"), f"evidence[{index}].bbox")
        evidence_by_id[evidence_id] = {
            "id": evidence_id,
            "document_id": document_id,
            "page_index": page_index,
            "quote": _text(item.get("quote"), f"evidence[{index}].quote", max_len=200000),
            "bbox": bbox,
        }

    questions: list[dict[str, Any]] = []
    question_ids: set[str] = set()
    dropped_question_documents: list[dict[str, str]] = []
    for index, raw in enumerate(_list(payload.get("questions"), "questions", maximum=MAX_SECTION_ITEMS["questions"])):
        item = _dict(raw, f"questions[{index}]")
        question_id = _id(item.get("id"), f"questions[{index}].id")
        if question_id in question_ids:
            _fail("归档中存在重复的疑问 ID。", detail={"question_id": question_id})
        document_id = item.get("document_id")
        if document_id is not None:
            document_id = _id(document_id, f"questions[{index}].document_id")
            if document_id not in document_ids:
                # EXPORT07 keeps the question text when its paper was archived,
                # even though the paper itself is omitted from the archive. The
                # safe restore keeps the text and drops only the dead link.
                dropped_question_documents.append({"question_id": question_id, "document_id": document_id})
                document_id = None
        status = _enum(item.get("status", "open"), f"questions[{index}].status", QUESTION_STATUSES)
        created_at = _timestamp(item.get("created_at"), f"questions[{index}].created_at")
        updated_at = _timestamp(item.get("updated_at"), f"questions[{index}].updated_at", default=created_at)
        questions.append(
            {
                "id": question_id,
                "document_id": document_id,
                "body": _text(item.get("body"), f"questions[{index}].body", max_len=200000, required=True),
                "status": status,
                "answer_note": _text(item.get("answer_note"), f"questions[{index}].answer_note", max_len=200000),
                "created_at": created_at,
                "updated_at": updated_at,
            }
        )
        question_ids.add(question_id)

    conversations: list[dict[str, Any]] = []
    conversation_ids: set[str] = set()
    side_chat_documents: set[str] = set()
    side_chat_ids: set[str] = set()
    for index, raw in enumerate(
        _list(payload.get("conversations"), "conversations", maximum=MAX_SECTION_ITEMS["conversations"])
    ):
        item = _dict(raw, f"conversations[{index}]")
        conversation_id = _id(item.get("id"), f"conversations[{index}].id")
        if conversation_id in conversation_ids:
            _fail("归档中存在重复的对话 ID。", detail={"conversation_id": conversation_id})
        doc_id = item.get("document_id")
        if doc_id is not None:
            doc_id = _id(doc_id, f"conversations[{index}].document_id")
            if doc_id not in document_ids:
                _fail(
                    "侧聊会话引用了归档中不存在的论文。",
                    detail={"conversation_id": conversation_id, "document_id": doc_id},
                )
            if doc_id in side_chat_documents:
                _fail(
                    "归档中同一篇论文存在多个侧聊会话。",
                    detail={"conversation_id": conversation_id, "document_id": doc_id},
                )
            side_chat_documents.add(doc_id)
            side_chat_ids.add(conversation_id)
        parent_id = item.get("parent_id")
        if parent_id is not None:
            parent_id = _id(parent_id, f"conversations[{index}].parent_id")
        if doc_id is not None and parent_id is not None:
            _fail(
                "侧聊会话不允许存在父分支关系。",
                detail={"conversation_id": conversation_id, "parent_id": parent_id},
            )
        fork_from = item.get("fork_from_message_id")
        if fork_from is not None:
            fork_from = _id(fork_from, f"conversations[{index}].fork_from_message_id")
        created_at = _timestamp(item.get("created_at"), f"conversations[{index}].created_at")
        conversations.append(
            {
                "id": conversation_id,
                "document_id": doc_id,
                "title": _text(item.get("title"), f"conversations[{index}].title", max_len=2000),
                "parent_id": parent_id,
                "fork_from_message_id": fork_from,
                "created_at": created_at,
                "updated_at": _timestamp(
                    item.get("updated_at"), f"conversations[{index}].updated_at", default=created_at
                ),
            }
        )
        conversation_ids.add(conversation_id)
    for item in conversations:
        if item["parent_id"] is not None and item["parent_id"] in side_chat_ids:
            _fail(
                "侧聊会话不允许被分支。",
                detail={"conversation_id": item["id"], "parent_id": item["parent_id"]},
            )

    messages: list[dict[str, Any]] = []
    message_ids: set[str] = set()
    message_conversations: dict[str, str] = {}
    message_seqs: set[tuple[str, int]] = set()
    omitted_message_evidence: set[str] = set()
    omitted_message_documents: set[str] = set()
    omitted_message_count = 0
    for index, raw in enumerate(_list(payload.get("messages"), "messages", maximum=MAX_SECTION_ITEMS["messages"])):
        item = _dict(raw, f"messages[{index}]")
        message_id = _id(item.get("id"), f"messages[{index}].id")
        if message_id in message_ids:
            _fail("归档中存在重复的消息 ID。", detail={"message_id": message_id})
        conversation_id = _id(item.get("conversation_id"), f"messages[{index}].conversation_id")
        if conversation_id not in conversation_ids:
            _fail(
                "消息属于归档中不存在的对话。",
                detail={"message_id": message_id, "conversation_id": conversation_id},
            )
        seq = _integer(item.get("seq"), f"messages[{index}].seq", minimum=1, maximum=1_000_000)
        if (conversation_id, seq) in message_seqs:
            _fail(
                "同一对话中存在重复的消息序号。",
                detail={"conversation_id": conversation_id, "seq": seq},
            )
        role = _enum(item.get("role"), f"messages[{index}].role", ROLES)
        status = _enum(
            _text(item.get("status", "complete"), f"messages[{index}].status", max_len=16, required=True),
            f"messages[{index}].status",
            MESSAGE_STATUSES,
        )
        content = _dict(item.get("content"), f"messages[{index}].content")
        if _json_depth(content) > MAX_JSON_DEPTH:
            _fail("消息内容嵌套过深。", detail={"message_id": message_id})
        content_size = len(json.dumps(content, ensure_ascii=False, separators=(",", ":")))
        if content_size > MAX_MESSAGE_CONTENT_BYTES:
            raise CoScienceError(
                "PAYLOAD_TOO_LARGE",
                message="单条消息内容超出上限。",
                detail={"message_id": message_id, "size": content_size, "max_bytes": MAX_MESSAGE_CONTENT_BYTES},
            )
        unresolved = item.get("unresolved_evidence")
        if unresolved:
            _fail(
                "归档包含未解析或失效的消息证据引用，无法安全恢复。",
                detail={"message_id": message_id, "refs": len(unresolved) if isinstance(unresolved, list) else 1},
            )
        omitted_evidence = item.get("omitted_evidence")
        if omitted_evidence is not None:
            if not isinstance(omitted_evidence, list) or len(omitted_evidence) > 1000:
                _fail(
                    "消息省略证据元数据必须是数组且不超过 1000 条。",
                    detail={"message_id": message_id},
                )
            for ref_index, raw_reference in enumerate(omitted_evidence):
                reference = _dict(raw_reference, f"messages[{index}].omitted_evidence[{ref_index}]")
                evidence_id = reference.get("evidence_id")
                if evidence_id is not None:
                    omitted_message_evidence.add(
                        _id(evidence_id, f"messages[{index}].omitted_evidence[{ref_index}].evidence_id", max_len=120)
                    )
                document_id = reference.get("document_id")
                if document_id is not None:
                    omitted_message_documents.add(
                        _id(document_id, f"messages[{index}].omitted_evidence[{ref_index}].document_id")
                    )
        omitted_document_ids = [
            _id(value, f"messages[{index}].omitted_document_ids[{ref_index}]")
            for ref_index, value in enumerate(
                _list(item.get("omitted_document_ids"), f"messages[{index}].omitted_document_ids", maximum=1000)
            )
        ]
        omitted_message_documents.update(omitted_document_ids)
        if omitted_evidence or omitted_document_ids:
            omitted_message_count += 1
        used_document_ids = _string_list(
            item.get("used_document_ids"), f"messages[{index}].used_document_ids", item_max=40
        )
        for document_id in used_document_ids:
            if document_id not in document_ids:
                _fail(
                    "消息引用了归档中不存在的论文。",
                    detail={"message_id": message_id, "document_id": document_id},
                )
        _validate_content_refs(
            content,
            evidence_ids=set(evidence_by_id),
            document_ids=document_ids,
            paper_nos=paper_nos,
            field=f"messages[{index}].content",
        )
        messages.append(
            {
                "id": message_id,
                "conversation_id": conversation_id,
                "seq": seq,
                "role": role,
                "status": status,
                "content": content,
                "used_document_ids": used_document_ids,
                "run_id": _optional_text(item.get("run_id"), f"messages[{index}].run_id", max_len=40),
                "created_at": _timestamp(item.get("created_at"), f"messages[{index}].created_at"),
            }
        )
        message_ids.add(message_id)
        message_conversations[message_id] = conversation_id
        message_seqs.add((conversation_id, seq))

    conversation_by_id = {item["id"]: item for item in conversations}
    for conversation in conversations:
        parent_id = conversation["parent_id"]
        if conversation["fork_from_message_id"] is not None and parent_id is None:
            _fail(
                "分支对话缺少父对话，无法恢复分支关系。",
                detail={"conversation_id": conversation["id"]},
            )
        if parent_id is not None:
            if parent_id not in conversation_ids:
                _fail(
                    "对话分支指向归档中不存在的父对话。",
                    detail={"conversation_id": conversation["id"], "parent_id": parent_id},
                )
            fork_from = conversation["fork_from_message_id"]
            if fork_from is not None and message_conversations.get(fork_from) != parent_id:
                _fail(
                    "分支点消息不属于父对话。",
                    detail={"conversation_id": conversation["id"], "message_id": fork_from},
                )
    for conversation in conversations:
        seen: set[str] = set()
        current: str | None = conversation["id"]
        while current is not None:
            if current in seen:
                _fail("对话分支存在循环引用。", detail={"conversation_id": conversation["id"]})
            seen.add(current)
            current = conversation_by_id[current]["parent_id"]

    question_links: list[dict[str, Any]] = []
    question_link_ids: set[str] = set()
    question_link_targets: set[tuple[str, str, str]] = set()
    for index, raw in enumerate(
        _list(payload.get("question_links"), "question_links", maximum=MAX_SECTION_ITEMS["question_links"])
    ):
        item = _dict(raw, f"question_links[{index}]")
        link_id = _id(item.get("id"), f"question_links[{index}].id")
        if link_id in question_link_ids:
            _fail("归档中存在重复的疑问关联 ID。", detail={"question_link_id": link_id})
        question_id = _id(item.get("question_id"), f"question_links[{index}].question_id")
        if question_id not in question_ids:
            _fail("疑问关联指向不存在的疑问。", detail={"question_link_id": link_id})
        target_type = _enum(item.get("target_type"), f"question_links[{index}].target_type", QUESTION_LINK_TARGETS)
        target_id = _id(item.get("target_id"), f"question_links[{index}].target_id", max_len=120)
        targets = {
            "conversation": conversation_ids,
            "message": message_ids,
            "evidence": set(evidence_by_id),
        }[target_type]
        if target_id not in targets:
            _fail(
                "疑问关联指向归档中不存在的记录。",
                detail={"question_link_id": link_id, "target_type": target_type, "target_id": target_id},
            )
        triple = (question_id, target_type, target_id)
        if triple in question_link_targets:
            _fail("归档中存在重复的疑问关联。", detail={"question_link_id": link_id})
        question_links.append(
            {
                "id": link_id,
                "question_id": question_id,
                "target_type": target_type,
                "target_id": target_id,
                "created_at": _timestamp(item.get("created_at"), f"question_links[{index}].created_at"),
            }
        )
        question_link_ids.add(link_id)
        question_link_targets.add(triple)

    message_links: list[dict[str, Any]] = []
    message_link_ids: set[str] = set()
    message_link_pairs: set[tuple[str, str]] = set()
    for index, raw in enumerate(
        _list(
            payload.get("message_evidence_links"),
            "message_evidence_links",
            maximum=MAX_SECTION_ITEMS["message_evidence_links"],
        )
    ):
        item = _dict(raw, f"message_evidence_links[{index}]")
        link_id = _id(item.get("id"), f"message_evidence_links[{index}].id")
        if link_id in message_link_ids:
            _fail("归档中存在重复的消息证据关联 ID。", detail={"message_link_id": link_id})
        message_id = _id(item.get("message_id"), f"message_evidence_links[{index}].message_id")
        if message_id not in message_ids:
            _fail("消息证据关联指向不存在的消息。", detail={"message_link_id": link_id})
        evidence_id = _id(item.get("evidence_id"), f"message_evidence_links[{index}].evidence_id", max_len=120)
        if evidence_id not in evidence_by_id:
            _fail("消息证据关联指向不存在的证据。", detail={"message_link_id": link_id})
        pair = (message_id, evidence_id)
        if pair in message_link_pairs:
            _fail("归档中存在重复的消息证据关联。", detail={"message_link_id": link_id})
        message_links.append(
            {
                "id": link_id,
                "message_id": message_id,
                "evidence_id": evidence_id,
                "support_level": _text(
                    item.get("support_level", "unverified"),
                    f"message_evidence_links[{index}].support_level",
                    max_len=20,
                ),
                "citation_state": _text(
                    item.get("citation_state", "pending"),
                    f"message_evidence_links[{index}].citation_state",
                    max_len=20,
                ),
            }
        )
        message_link_ids.add(link_id)
        message_link_pairs.add(pair)

    annotations: list[dict[str, Any]] = []
    annotation_ids: set[str] = set()
    for index, raw in enumerate(
        _list(payload.get("annotations"), "annotations", maximum=MAX_SECTION_ITEMS["annotations"])
    ):
        item = _dict(raw, f"annotations[{index}]")
        annotation_id = _id(item.get("id"), f"annotations[{index}].id")
        if annotation_id in annotation_ids:
            _fail("归档中存在重复的批注 ID。", detail={"annotation_id": annotation_id})
        document_id = _id(item.get("document_id"), f"annotations[{index}].document_id")
        if document_id not in document_ids:
            _fail("批注关联了归档中不存在的论文。", detail={"annotation_id": annotation_id})
        evidence_id = item.get("evidence_id")
        if evidence_id is not None:
            evidence_id = _id(evidence_id, f"annotations[{index}].evidence_id", max_len=120)
            evidence = evidence_by_id.get(evidence_id)
            if evidence is None:
                _fail("批注引用了归档中不存在的证据。", detail={"annotation_id": annotation_id})
            if evidence["document_id"] != document_id:
                _fail(
                    "批注与证据属于不同论文。",
                    detail={"annotation_id": annotation_id, "document_id": document_id},
                )
        kind = _enum(item.get("kind", "support"), f"annotations[{index}].kind", ANNOTATION_KINDS)
        locator = _dict(item.get("locator"), f"annotations[{index}].locator")
        if _json_depth(locator) > MAX_JSON_DEPTH:
            _fail("批注定位嵌套过深。", detail={"annotation_id": annotation_id})
        if len(json.dumps(locator, ensure_ascii=False, separators=(",", ":"))) > MAX_NOTE_LOCATOR_BYTES:
            raise CoScienceError(
                "PAYLOAD_TOO_LARGE",
                message="批注定位超出上限。",
                detail={"annotation_id": annotation_id},
            )
        annotations.append(
            {
                "id": annotation_id,
                "document_id": document_id,
                "evidence_id": evidence_id,
                "kind": kind,
                "comment": _text(item.get("comment"), f"annotations[{index}].comment", max_len=200000),
                "quote": _text(item.get("quote"), f"annotations[{index}].quote", max_len=200000),
                "locator": locator,
                "created_at": _timestamp(item.get("created_at"), f"annotations[{index}].created_at"),
            }
        )
        annotation_ids.add(annotation_id)

    notes: list[dict[str, Any]] = []
    note_ids: set[str] = set()
    skipped_note_links = 0
    for index, raw in enumerate(_list(payload.get("notes"), "notes", maximum=MAX_SECTION_ITEMS["notes"])):
        item = _dict(raw, f"notes[{index}]")
        note_id = _id(item.get("note_id"), f"notes[{index}].note_id")
        if note_id in note_ids:
            _fail("归档中存在重复的笔记 ID。", detail={"note_id": note_id})
        note_links: list[dict[str, str]] = []
        for link_index, raw_link in enumerate(_list(item.get("links"), f"notes[{index}].links", maximum=1000)):
            link = _dict(raw_link, f"notes[{index}].links[{link_index}]")
            target_type = _enum(link.get("type"), f"notes[{index}].links[{link_index}].type", NOTE_LINK_TARGETS)
            target_id = _id(link.get("id"), f"notes[{index}].links[{link_index}].id", max_len=120)
            if target_type == "evidence":
                if target_id not in evidence_by_id:
                    _fail("笔记链接指向归档中不存在的证据。", detail={"note_id": note_id})
            elif target_type == "message":
                if target_id not in message_ids:
                    _fail("笔记链接指向归档中不存在的消息。", detail={"note_id": note_id})
            else:
                # AI-product links (claim / matrix cell) are not part of the
                # restorable payload; keep the note, skip the dangling link.
                skipped_note_links += 1
                continue
            note_links.append({"type": target_type, "id": target_id})
        notes.append(
            {
                "id": note_id,
                "title": _text(item.get("title"), f"notes[{index}].title", max_len=20000),
                "body": _text(item.get("body"), f"notes[{index}].body", max_len=1_000_000),
                "links": note_links,
            }
        )
        note_ids.add(note_id)

    unrestored: list[dict[str, str]] = []
    if payload.get("matrix"):
        unrestored.append({"section": "matrix", "reason": "ai_artifact_not_restored"})
    if payload.get("materials"):
        unrestored.append({"section": "materials", "reason": "ai_artifact_not_restored"})
    if payload.get("reports"):
        unrestored.append({"section": "reports", "reason": "ai_artifact_not_restored"})
    if documents:
        unrestored.append({"section": "pdf_files", "reason": "not_in_archive"})

    warnings: list[dict[str, Any]] = []
    if documents:
        warnings.append(
            {
                "code": "PDF_NOT_INCLUDED",
                "message": "归档不含 PDF 原文；恢复的是论文元数据、证据定位与用户历史。阅读原文、重新解析或全文检索前需重新导入 PDF。",
            }
        )
    if skipped_note_links:
        warnings.append(
            {
                "code": "NOTE_LINKS_SKIPPED",
                "message": f"{skipped_note_links} 条笔记链接指向未恢复的 AI 产物，已跳过。",
                "count": skipped_note_links,
            }
        )
    if dropped_question_documents:
        warnings.append(
            {
                "code": "QUESTION_DOCUMENT_LINKS_DROPPED",
                "message": (
                    f"{len(dropped_question_documents)} 个疑问关联的论文不在归档中（论文已归档或被省略），"
                    "疑问正文已恢复，论文链接已移除。"
                ),
                "count": len(dropped_question_documents),
                "question_ids": [item["question_id"] for item in dropped_question_documents],
            }
        )
    if omitted_message_count:
        warnings.append(
            {
                "code": "MESSAGE_REFERENCES_OMITTED",
                "message": (
                    f"{omitted_message_count} 条消息在导出时已省略 "
                    f"{len(omitted_message_evidence)} 条证据引用和 "
                    f"{len(omitted_message_documents)} 篇论文关联；"
                    "这些引用不在归档中，恢复后不会出现。"
                ),
                "count": omitted_message_count,
                "messages": omitted_message_count,
                "evidence_count": len(omitted_message_evidence),
                "document_count": len(omitted_message_documents),
                "evidence_ids": sorted(omitted_message_evidence)[:20],
                "document_ids": sorted(omitted_message_documents)[:20],
            }
        )

    return {
        "archive_sha256": _archive_digest(payload),
        "project": project,
        "documents": documents,
        "evidence": evidence_by_id,
        "questions": questions,
        "question_links": question_links,
        "conversations": conversations,
        "messages": messages,
        "message_evidence_links": message_links,
        "annotations": annotations,
        "notes": notes,
        "unrestored": unrestored,
        "warnings": warnings,
        "skipped_note_links": skipped_note_links,
        "dropped_question_documents": dropped_question_documents,
    }


_CONFLICT_MODELS = (
    ("projects", Project),
    ("documents", Document),
    ("evidence", Evidence),
    ("questions", Question),
    ("question_links", QuestionLink),
    ("conversations", Conversation),
    ("messages", Message),
    ("message_evidence_links", MessageEvidenceLink),
    ("annotations", Annotation),
    ("notes", Note),
)


def _existing_conflicts(session: Session, validated: dict[str, Any]) -> list[dict[str, str]]:
    ids_by_table = {
        "projects": [validated["project"]["id"]],
        "documents": [item["id"] for item in validated["documents"]],
        "evidence": list(validated["evidence"]),
        "questions": [item["id"] for item in validated["questions"]],
        "question_links": [item["id"] for item in validated["question_links"]],
        "conversations": [item["id"] for item in validated["conversations"]],
        "messages": [item["id"] for item in validated["messages"]],
        "message_evidence_links": [item["id"] for item in validated["message_evidence_links"]],
        "annotations": [item["id"] for item in validated["annotations"]],
        "notes": [item["id"] for item in validated["notes"]],
    }
    conflicts: list[dict[str, str]] = []
    for table, model in _CONFLICT_MODELS:
        ids = ids_by_table[table]
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            if not chunk:
                continue
            found = session.execute(select(model.id).where(model.id.in_(chunk))).scalars()
            conflicts.extend({"table": table, "id": row_id} for row_id in found)
    return conflicts


def _restore_result(
    validated: dict[str, Any],
    project_id: str,
    *,
    status: str,
) -> dict[str, Any]:
    documents = validated["documents"]
    return {
        "status": status,
        "archive_sha256": validated["archive_sha256"],
        "project_id": project_id,
        "project": {
            "id": project_id,
            "name": validated["project"]["name"],
            "research_direction": validated["project"]["research_direction"],
        },
        "counts": {
            "documents": len(documents),
            "evidence": len(validated["evidence"]),
            "questions": len(validated["questions"]),
            "question_links": len(validated["question_links"]),
            "conversations": len(validated["conversations"]),
            "messages": len(validated["messages"]),
            "message_evidence_links": len(validated["message_evidence_links"]),
            "annotations": len(validated["annotations"]),
            "notes": len(validated["notes"]),
        },
        "assets": {
            "pdf_included": False,
            "pdf_missing_document_ids": [item["id"] for item in documents],
            "note": (
                "PDF 原文不在项目归档中。论文元数据、证据引文与定位、疑问、对话分支、"
                "消息证据关联和批注已恢复；阅读原文或重新解析前需重新导入 PDF。"
                "当前版本不会把重新导入的 PDF 自动关联到这些元数据论文条目。"
                "v2 归档也未包含研究问题与用途字段，恢复后这两项保持为空。"
            ),
        },
        "unrestored": validated["unrestored"],
        "warnings": validated["warnings"],
    }


def restore_archive(session: Session, settings: Settings, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and insert one archive atomically in the caller's transaction."""
    validated = validate_archive(payload)
    digest = validated["archive_sha256"]
    idempotency_key = f"restore:{digest}"

    existing = _receipt_result(session, idempotency_key)
    if existing is not None:
        return existing

    conflicts = _existing_conflicts(session, validated)
    if conflicts:
        raise CoScienceError(
            "CONFLICT",
            message=(
                "项目归档中的标识与当前工作区已有数据冲突，为避免覆盖现有项目，本次恢复未做任何修改。"
                "请使用空工作区恢复，或先在源项目重新导出。"
            ),
            detail={"conflicts": conflicts[:10], "conflict_count": len(conflicts)},
        )

    try:
        with session.begin_nested():
            return _insert_validated(session, settings, validated, idempotency_key, digest)
    except IntegrityError as exc:
        # A concurrent writer passed the same preflight between our check and
        # insert. Roll back the failed savepoint/transaction, then re-read the
        # receipt: the same archive becomes an idempotent duplicate, any other
        # archive is a conflict, never a 500.
        session.rollback()
        receipt = _receipt_result(session, idempotency_key)
        if receipt is not None:
            return receipt
        conflicts = _existing_conflicts(session, validated)
        detail: dict[str, Any] = {
            "conflicts": conflicts[:10],
            "conflict_count": len(conflicts),
            "error": type(exc).__name__,
        }
        raise CoScienceError(
            "CONFLICT",
            message=(
                "项目归档在恢复过程中与当前工作区发生并发写入冲突，本次恢复未做任何修改。"
                "请确认该归档是否已恢复，或使用空工作区恢复。"
            ),
            detail=detail,
        ) from exc


def _receipt_result(session: Session, idempotency_key: str) -> dict[str, Any] | None:
    """Return a duplicate receipt for a live restored project, if any."""
    previous = session.get(IdempotencyKey, idempotency_key)
    if previous is None:
        return None
    stored = previous.response_json if isinstance(previous.response_json, dict) else {}
    stored_project = session.get(Project, stored.get("project_id")) if stored.get("project_id") else None
    if stored_project is not None and stored_project.deleted_at is None:
        result = copy.deepcopy(stored)
        result["status"] = "duplicate"
        return result
    # The project was deleted after the first attempt: the old receipt must
    # not claim a live restore, and the ID preflight will still protect any
    # lingering rows from being overwritten.
    session.delete(previous)
    session.flush()
    return None


def _insert_validated(
    session: Session,
    settings: Settings,
    validated: dict[str, Any],
    idempotency_key: str,
    digest: str,
) -> dict[str, Any]:
    """Insert every validated row inside the caller's savepoint."""
    project_data = validated["project"]
    project = Project(
        id=project_data["id"],
        name=project_data["name"],
        research_direction=project_data["research_direction"],
        research_question="",
        purpose="",
        schema_version=1,
        status="active",
    )
    session.add(project)
    session.flush()
    session.add(
        ResearchProfile(
            id=new_id("rp"),
            project_id=project.id,
            direction_hash=research_profile_hash(project.research_direction, "", ""),
            question="",
            purpose="",
            version=1,
            is_current=True,
        )
    )
    session.add(build_default_template(project.id))
    session.flush()

    for item in validated["documents"]:
        stored_path = settings.projects_dir / project.id / "files" / f"{item['id']}.pdf"
        session.add(
            Document(
                id=item["id"],
                project_id=project.id,
                paper_no=item["paper_no"],
                title=item["title"],
                authors_json=item["authors"],
                year=item["year"],
                doi=item["doi"],
                file_sha256="",
                file_size=0,
                stored_path=str(stored_path),
                page_count=0,
                status="imported",
                quality="unknown",
            )
        )
    session.flush()
    session.add_all(
        ReadingProgress(
            document_id=item["id"],
            project_id=project.id,
            last_page_index=0,
            max_page_read=0,
            status="unread",
        )
        for item in validated["documents"]
    )
    session.flush()

    evidence_by_document: dict[str, list[dict[str, Any]]] = {}
    for item in validated["evidence"].values():
        evidence_by_document.setdefault(item["document_id"], []).append(item)
    restored_at = utcnow()
    for document_id, items in evidence_by_document.items():
        run = ParseRun(
            id=new_id("prs"),
            document_id=document_id,
            parser_name=RESTORE_PARSER_NAME,
            parser_version=RESTORE_PARSER_VERSION,
            quality="unknown",
            text_layer_ratio=0.0,
            status="partial",
            started_at=restored_at,
            finished_at=restored_at,
        )
        session.add(run)
        session.flush()
        pages: dict[int, Page] = {}
        for item in items:
            page_index = item["page_index"]
            if page_index not in pages:
                page = Page(
                    id=new_id("pg"),
                    document_id=document_id,
                    parse_run_id=run.id,
                    pdf_page_index=page_index,
                    width=0.0,
                    height=0.0,
                    rotation=0,
                    text="",
                    text_source="restored_metadata",
                )
                pages[page_index] = page
                session.add(page)
        session.flush()
        for block_no, item in enumerate(items):
            page = pages[item["page_index"]]
            block = Block(
                id=new_id("blk"),
                document_id=document_id,
                page_id=page.id,
                page_index=item["page_index"],
                block_no=block_no,
                reading_order=block_no,
                kind="text",
                block_type=None,
                bbox_json=item["bbox"],
                char_start=0,
                char_end=0,
                text="",
                section=None,
                indexed=False,
            )
            session.add(block)
            session.flush()
            quote = item["quote"]
            session.add(
                Evidence(
                    id=item["id"],
                    project_id=project.id,
                    document_id=document_id,
                    block_id=block.id,
                    page_id=page.id,
                    page_index=item["page_index"],
                    quote_raw=quote,
                    quote_norm=normalize_quote(quote),
                    quote_hash=quote_hash(quote),
                    bbox_json=item["bbox"],
                    char_start=0,
                    char_end=0,
                    parser_version=RESTORE_PARSER_VERSION,
                    state="active",
                    confidence="low_confidence",
                )
            )
    session.flush()
    fts_rows = [
        {
            "evidence_id": item["id"],
            "project_id": project.id,
            "document_id": item["document_id"],
            "page_index": item["page_index"],
            "body": item["quote"],
        }
        for item in validated["evidence"].values()
    ]
    if fts_rows:
        session.execute(
            text(
                "INSERT INTO evidence_fts(evidence_id, project_id, document_id, page_index, body) "
                "VALUES (:evidence_id, :project_id, :document_id, :page_index, :body)"
            ),
            fts_rows,
        )

    for item in validated["questions"]:
        session.add(Question(**item, project_id=project.id))
    depths = _conversation_depths(validated["conversations"])
    for item in sorted(validated["conversations"], key=lambda row: depths[row["id"]]):
        doc_id = item.get("document_id")
        scope = {"project_id": project.id, "kind": "reader_side_chat"} if doc_id else {"project_id": project.id}
        session.add(
            Conversation(
                id=item["id"],
                project_id=project.id,
                document_id=doc_id,
                parent_id=item["parent_id"],
                fork_from_message_id=item["fork_from_message_id"],
                title=item["title"],
                scope_json=scope,
                created_at=item["created_at"],
                updated_at=item["updated_at"],
            )
        )
    session.flush()

    for item in validated["messages"]:
        session.add(
            Message(
                id=item["id"],
                conversation_id=item["conversation_id"],
                project_id=project.id,
                seq=item["seq"],
                role=item["role"],
                status=item["status"],
                content_json=item["content"],
                used_document_ids_json=item["used_document_ids"],
                run_id=item["run_id"],
                created_at=item["created_at"],
            )
        )
    session.flush()

    session.add_all(MessageEvidenceLink(**item) for item in validated["message_evidence_links"])
    session.add_all(
        Annotation(
            id=item["id"],
            project_id=project.id,
            document_id=item["document_id"],
            evidence_id=item["evidence_id"],
            kind=item["kind"],
            comment=item["comment"],
            quote=item["quote"],
            locator_json=item["locator"],
            created_at=item["created_at"],
        )
        for item in validated["annotations"]
    )
    for item in validated["notes"]:
        session.add(Note(id=item["id"], project_id=project.id, title=item["title"], body=item["body"]))
        session.flush()
        for link in item["links"]:
            session.add(
                NoteLink(
                    id=new_id("nl"),
                    note_id=item["id"],
                    target_type=link["type"],
                    target_id=link["id"],
                )
            )
    session.flush()

    for item in validated["question_links"]:
        session.add(QuestionLink(**item))
    session.flush()

    result = _restore_result(validated, project.id, status="restored")
    session.add(
        IdempotencyKey(
            key=idempotency_key,
            actor="local",
            request_hash=digest,
            response_json=result,
        )
    )
    session.flush()
    return result


def _conversation_depths(items: list[dict[str, Any]]) -> dict[str, int]:
    parents = {item["id"]: item["parent_id"] for item in items}
    depths: dict[str, int] = {}
    for item in items:
        depth = 0
        current = item["id"]
        while parents.get(current) is not None:
            depth += 1
            current = parents[current]
        depths[item["id"]] = depth
    return depths
