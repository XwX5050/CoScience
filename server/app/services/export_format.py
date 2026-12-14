"""JSON, CSV and Markdown formatters for the export service.

Formatters consume the read-side selection produced by
``services.export_collect`` and never query the database. They preserve the
public payload shape (JSON schema v2 adds questions/question links, project
conversations/messages/message evidence links and body annotations), evidence
locators (id/page/quote/bbox), CSV formula injection defence and Markdown
plain-text escaping.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any

from .datetimes import isoformat_utc

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# User/model text is rendered as literal text: HTML is entity-escaped and every
# Markdown control character is backslash-escaped. Newlines are collapsed so a
# value can never start a new heading, table row or list item.
_MARKDOWN_ESCAPES = str.maketrans(
    {
        "\\": "\\\\",
        "`": "\\`",
        "*": "\\*",
        "_": "\\_",
        "{": "\\{",
        "}": "\\}",
        "[": "\\[",
        "]": "\\]",
        "#": "\\#",
        "~": "\\~",
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
    }
)


def escape_markdown_text(value: Any, *, table: bool = False) -> str:
    """Render arbitrary user/model text as inert Markdown.

    Collapsing whitespace removes injected newlines; entity-encoding ``<``,
    ``>`` and ``&`` prevents raw HTML and entity re-interpretation; the
    backslash table keeps headings, links, emphasis and images literal. A pipe
    is only structural inside a table, so it is escaped only for table cells:
    elsewhere the literal pipe must survive (for example a quoted source line).
    """
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = " ".join(text.split())
    text = text.translate(_MARKDOWN_ESCAPES)
    if table:
        text = text.replace("|", "\\|")
    elif text.startswith("|"):
        # A paragraph that starts with a pipe can become a table header when a
        # later paragraph supplies the delimiter row.
        text = "\\" + text
    # Block markers can only inject a new block at the start of the value
    # because newlines were collapsed above.
    text = re.sub(r"^([-+])", r"\\\1", text)
    text = re.sub(r"^(\d+)\.(?=\s)", r"\1\\.", text)
    text = re.sub(r"^(\d+)\)(?=\s)", r"\1\\)", text)
    if re.fullmatch(r"=+(?: =+)*", text):
        # A standalone "===" is a setext heading underline.
        text = "\\" + text
    if re.fullmatch(r":?-+:?(?:\s*\|\s*:?-+:?)+", text):
        # A delimiter row without a leading pipe can turn the previous
        # paragraph into a table.
        text = "\\" + text
    return text


def _card_relevance(card: dict[str, Any]) -> str:
    value = card.get("relevance_level")
    if value is None or value == "":
        value = card.get("relevance")
    return "" if value is None else str(value)


CSV_BASE_HEADER = [
    "record_type",
    "paper_no",
    "document_id",
    "slot_or_key",
    "text",
    "page_number",
    "quote",
    "evidence_ids",
    "note",
]
# Relation columns shared by the new user-authored rows. They stay empty for
# rows that do not carry the relation so older consumers reading by column name
# keep working.
CSV_RELATION_HEADER = [
    "record_id",
    "question_id",
    "conversation_id",
    "message_id",
    "parent_id",
    "fork_from_message_id",
    "seq",
    "role",
    "status",
    "target_type",
    "target_id",
    "document_ids",
    "omitted_evidence_ids",
    "unresolved_evidence_ids",
    "omitted_document_ids",
    "created_at",
    "updated_at",
]
CSV_HEADER = [*CSV_BASE_HEADER, *CSV_RELATION_HEADER]


def safe_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(FORMULA_PREFIXES):
        return "'" + text
    return text


def _row(base: list[Any], **relation: Any) -> list[Any]:
    return [
        *[safe_cell(value) for value in base],
        *[safe_cell(relation.get(key, "")) for key in CSV_RELATION_HEADER],
    ]


def summary_sentences(data: dict[str, Any], document_id: str) -> list[dict[str, Any]]:
    card = data["cards"].get(document_id)
    if not card:
        return []
    return card.fields_json.get("summary_sentences") or []


def links_for_document(data: dict[str, Any], document_id: str) -> list[str]:
    claims_by_doc: dict[str, list[Any]] = {}
    for claim in data["claims"]:
        claims_by_doc.setdefault(claim.document_id or "", []).append(claim)
    links_by_claim: dict[str, list[str]] = {}
    for link in data["links"]:
        links_by_claim.setdefault(link.claim_id, []).append(link.evidence_id)
    collected: list[str] = []
    for claim in claims_by_doc.get(document_id, []):
        collected.extend(links_by_claim.get(claim.id, []))
    return collected


CONTENT_EVIDENCE_FIELDS = frozenset({"cited_evidence_ids", "unverified_evidence_ids", "evidence_ids"})
CONTENT_EVIDENCE_ID_FIELDS = frozenset({"evidence_id"})


def content_evidence_ids(content: Any) -> list[str]:
    """Evidence ids referenced by the message content itself.

    ``Thread`` renders ``blocks[].evidence_ids`` and ``omissions[].evidence_ids``;
    ``cited_evidence_ids``/``unverified_evidence_ids`` are the matching
    top-level indexes, and ``violations[].evidence_id`` carries validation
    diagnostics. A recursive walk keeps future nested fields covered.
    """
    ordered: list[str] = []
    seen: set[str] = set()

    def add(evidence_id: Any) -> None:
        if isinstance(evidence_id, str) and evidence_id not in seen:
            seen.add(evidence_id)
            ordered.append(evidence_id)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in CONTENT_EVIDENCE_FIELDS and isinstance(value, list):
                    for item in value:
                        add(item)
                elif key in CONTENT_EVIDENCE_ID_FIELDS and isinstance(value, str):
                    add(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(content)
    return ordered


def used_evidence_ids(data: dict[str, Any]) -> list[str]:
    """All evidence ids that appear in the exported artifacts, in stable order."""
    used: list[str] = []
    seen: set[str] = set()

    def add(evidence_id: str) -> None:
        if evidence_id in seen:
            return
        seen.add(evidence_id)
        used.append(evidence_id)

    for document in data["documents"]:
        for sentence in summary_sentences(data, document.id):
            for evidence_id in sentence.get("evidence_ids") or []:
                add(evidence_id)
    for cell in data["cells"]:
        for evidence_id in data["cell_links"].get(cell.claim_id, []) if cell.claim_id else []:
            add(evidence_id)
    for side in data["difference_sides"]:
        for evidence_id in side.evidence_ids_json:
            add(evidence_id)
    for entry in data["materials"]:
        content = entry["content"]
        for card in content.get("cards") or []:
            for item in card.get("usable_content") or []:
                for evidence_id in item.get("evidence_ids") or []:
                    add(evidence_id)
        summary = content.get("summary")
        if isinstance(summary, dict):
            for evidence_id in summary.get("evidence_ids") or []:
                add(evidence_id)
        for challenge in content.get("challenges") or []:
            if isinstance(challenge, dict):
                for evidence_id in challenge.get("evidence_ids") or []:
                    add(evidence_id)
    for entry in data["reports"]:
        content = entry["content"]
        for section in content.get("sections", []):
            for paragraph in section.get("paragraphs", []):
                for evidence_id in paragraph.get("evidence_ids") or []:
                    add(evidence_id)
        for quote in content.get("key_quotes", []):
            for evidence_id in quote.get("evidence_ids") or []:
                add(evidence_id)
    for link in data["note_links"]:
        if link.target_type == "evidence":
            add(link.target_id)
    for message in messages_entries(data):
        for evidence_id in content_evidence_ids(message["content"]):
            add(evidence_id)
    for link in data.get("question_links") or []:
        if link.target_type == "evidence":
            add(link.target_id)
    for link in data.get("message_evidence_links") or []:
        add(link.evidence_id)
    for annotation in data.get("annotations") or []:
        if annotation.evidence_id:
            add(annotation.evidence_id)
    return used


def evidence_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Deduplicated locator table covering the exported evidence only.

    Normally every referenced row is active. A permitted ``allow_unverified``
    export may still reference invalid/superseded evidence or evidence of an
    archived paper; those referenced rows are added from ``all_evidence`` with
    their real locator and state. Unrelated archived rows are never added. An
    id that exists nowhere gets an explicit missing locator, never a silent
    hole.
    """
    ordered = used_evidence_ids(data)
    for evidence_id in sorted(data["evidence"]):
        if evidence_id not in ordered:
            ordered.append(evidence_id)
    all_evidence = data.get("all_evidence") or {}
    entries = []
    for evidence_id in ordered:
        row = data["evidence"].get(evidence_id)
        if row is not None:
            entries.append(
                {
                    "id": row.id,
                    "document_id": row.document_id,
                    "page_index": row.page_index,
                    "page_number": row.page_index + 1,
                    "quote": row.quote_raw,
                    "bbox": row.bbox_json,
                }
            )
            continue
        archived = all_evidence.get(evidence_id)
        if archived is None:
            entries.append(
                {
                    "id": evidence_id,
                    "document_id": None,
                    "page_index": None,
                    "page_number": None,
                    "quote": "",
                    "bbox": [],
                    "state": "missing",
                    "missing": True,
                }
            )
            continue
        page_index = getattr(archived, "page_index", None)
        entries.append(
            {
                "id": archived.id,
                "document_id": archived.document_id,
                "page_index": page_index,
                "page_number": page_index + 1 if isinstance(page_index, int) and page_index >= 0 else None,
                "quote": archived.quote_raw,
                "bbox": archived.bbox_json,
                "state": getattr(archived, "state", None),
            }
        )
    return entries


def materials_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "artifact_id": entry["artifact"].id,
            "provider_mode": (entry["artifact"].metadata_json or {}).get("provider_mode"),
            "document_count": (entry["artifact"].metadata_json or {}).get("documents"),
            "content": entry["content"],
        }
        for entry in data["materials"]
    ]


def reports_entries(data: dict[str, Any], default_provider_mode: str | None = None) -> list[dict[str, Any]]:
    entries = []
    for entry in data["reports"]:
        content = entry["content"]
        content_meta = content.get("_meta") if isinstance(content, dict) else None
        artifact_meta = getattr(entry.get("artifact"), "metadata_json", None) or {}
        provider_mode = (
            artifact_meta.get("provider_mode")
            or (content_meta or {}).get("provider_mode")
            or default_provider_mode
        )
        entries.append(
            {
                "report_id": entry["report"].id,
                "document_id": entry["report"].document_id,
                "focus": entry["report"].focus,
                "provider_mode": provider_mode,
                "content": content,
            }
        )
    return entries


def resolve_provider_mode(data: dict[str, Any], requested: str | None = None) -> str:
    """Prefer the export scope, then collected data, then artifact metadata."""
    if requested:
        return requested
    if data.get("provider_mode"):
        return str(data["provider_mode"])
    for key in ("reports", "materials"):
        for entry in data.get(key) or []:
            if not isinstance(entry, dict):
                continue
            artifact = entry.get("artifact")
            mode = (getattr(artifact, "metadata_json", None) or {}).get("provider_mode")
            if mode:
                return str(mode)
    return ""


def notes_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    links_by_note: dict[str, list[Any]] = {}
    for link in data["note_links"]:
        links_by_note.setdefault(link.note_id, []).append(link)
    return [
        {
            "note_id": note.id,
            "title": note.title,
            "body": note.body,
            "links": [{"type": link.target_type, "id": link.target_id} for link in links_by_note.get(note.id, [])],
        }
        for note in data["notes"]
    ]


def questions_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": question.id,
            "document_id": question.document_id,
            "body": question.body,
            "status": question.status,
            "answer_note": question.answer_note,
            "created_at": isoformat_utc(question.created_at),
            "updated_at": isoformat_utc(question.updated_at),
        }
        for question in data.get("questions") or []
    ]


def question_links_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": link.id,
            "question_id": link.question_id,
            "target_type": link.target_type,
            "target_id": link.target_id,
            "created_at": isoformat_utc(link.created_at),
        }
        for link in data.get("question_links") or []
    ]


def conversations_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": conversation.id,
            "document_id": getattr(conversation, "document_id", None),
            "title": conversation.title,
            "parent_id": conversation.parent_id,
            "fork_from_message_id": conversation.fork_from_message_id,
            "created_at": isoformat_utc(conversation.created_at),
            "updated_at": isoformat_utc(conversation.updated_at),
        }
        for conversation in data.get("conversations") or []
    ]


def message_text(content: Any) -> str:
    if not isinstance(content, dict):
        return ""
    text = content.get("text")
    if isinstance(text, str) and text.strip():
        return text
    blocks = content.get("blocks")
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        block.get("text", "")
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") in {"text", "citation"}
        and isinstance(block.get("text"), str)
    )


def _unresolved_evidence_records(
    evidence_ids: list[str], all_evidence: dict[str, Any]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for evidence_id in evidence_ids:
        row = all_evidence.get(evidence_id)
        if row is None:
            records.append(
                {
                    "evidence_id": evidence_id,
                    "missing": True,
                    "state": "missing",
                    "reason": "missing",
                }
            )
        elif getattr(row, "state", "missing") != "active":
            records.append(
                {
                    "evidence_id": evidence_id,
                    "document_id": getattr(row, "document_id", None),
                    "missing": False,
                    "state": getattr(row, "state", "missing"),
                    "reason": "stale",
                }
            )
    return records


# RESTORE07 message contract (JSON schema v2):
# - ``content`` is the sanitised chat payload consumed by Thread. Archived
#   evidence/document refs are already removed; missing/stale refs stay so the
#   pre-flight check can block or an allow_unverified export can keep them.
# - ``omitted_evidence`` / ``omitted_document_ids`` list the archived refs that
#   were removed from content (non-recoverable in this archive).
# - ``unresolved_evidence`` lists missing/stale refs still present in content
#   (only reachable with allow_unverified); state/missing are explicit.
# - A restore that remaps ids must atomically rewrite content.cited_evidence_ids,
#   content.unverified_evidence_ids, every blocks[].evidence_ids,
#   every omissions[].evidence_ids, violations[].evidence_id/document_id, all
#   content document-id lists (used_document_ids, scope_document_ids,
#   scope.*_document_ids), content.used_paper_nos, message.used_document_ids,
#   message_evidence_links, parent_id/fork_from_message_id and question_links.
def messages_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    contents = data.get("message_contents") or {}
    used_documents = data.get("message_used_document_ids") or {}
    references = data.get("message_references") or {}
    all_evidence = data.get("all_evidence") or {}
    links_by_message: dict[str, list[str]] = {}
    for link in data.get("message_evidence_links") or []:
        links_by_message.setdefault(link.message_id, []).append(link.evidence_id)
    entries: list[dict[str, Any]] = []
    for message in data.get("messages") or []:
        content = contents.get(message.id, message.content_json or {})
        if message.id in references:
            reference = references[message.id] or {}
            unresolved = reference.get("unresolved_evidence") or []
            omitted_evidence = reference.get("omitted_evidence") or []
            omitted_document_ids = reference.get("omitted_document_ids") or []
        else:
            referenced = list(
                dict.fromkeys(
                    [
                        *content_evidence_ids(content),
                        *links_by_message.get(message.id, []),
                    ]
                )
            )
            unresolved = _unresolved_evidence_records(referenced, all_evidence)
            omitted_evidence = []
            omitted_document_ids = []
        entries.append(
            {
                "id": message.id,
                "conversation_id": message.conversation_id,
                "seq": message.seq,
                "role": message.role,
                "status": message.status,
                "content": content,
                "used_document_ids": list(
                    used_documents.get(message.id, message.used_document_ids_json or [])
                ),
                "omitted_evidence": list(omitted_evidence),
                "unresolved_evidence": list(unresolved),
                "omitted_document_ids": list(omitted_document_ids),
                "run_id": message.run_id,
                "created_at": isoformat_utc(message.created_at),
            }
        )
    return entries


def message_evidence_links_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": link.id,
            "message_id": link.message_id,
            "evidence_id": link.evidence_id,
            "support_level": link.support_level,
            "citation_state": link.citation_state,
        }
        for link in data.get("message_evidence_links") or []
    ]


def annotation_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    documents = {document.id: document for document in data.get("documents") or []}
    all_evidence = data.get("all_evidence") or {}
    entries: list[dict[str, Any]] = []
    for annotation in data.get("annotations") or []:
        locator = annotation.locator_json if isinstance(annotation.locator_json, dict) else {}
        source = all_evidence.get(annotation.evidence_id) if annotation.evidence_id else None
        if source is not None and source.document_id != annotation.document_id:
            source = None
        page_index = locator.get("page_index")
        if type(page_index) is not int or page_index < 0:
            page_index = getattr(source, "page_index", None)
        document = documents.get(annotation.document_id)
        entries.append(
            {
                "id": annotation.id,
                "document_id": annotation.document_id,
                "paper_no": getattr(document, "paper_no", ""),
                "title": getattr(document, "title", ""),
                "evidence_id": annotation.evidence_id,
                "kind": annotation.kind,
                "comment": annotation.comment,
                "quote": annotation.quote or "",
                "locator": locator,
                "page_number": page_index + 1 if isinstance(page_index, int) and page_index >= 0 else None,
                "created_at": isoformat_utc(annotation.created_at),
            }
        )
    return entries


def difference_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    sides_by_group: dict[str, list[Any]] = {}
    for side in data["difference_sides"]:
        sides_by_group.setdefault(side.group_id, []).append(side)
    entries = []
    for group in data["difference_groups"]:
        sides = sorted(sides_by_group.get(group.id, []), key=lambda row: row.side)
        entries.append(
            {
                "id": group.id,
                "dimension_key": group.dimension_key,
                "relation": group.relation,
                "comparability": group.comparability,
                "rationale": group.rationale,
                "sides": [
                    {
                        "document_id": side.document_id,
                        "position": side.position,
                        "evidence_ids": side.evidence_ids_json,
                    }
                    for side in sides[:2]
                ],
            }
        )
    return entries


def cell_for(data: dict[str, Any], document_id: str, dimension_key: str) -> Any:
    for cell in data["cells"]:
        if cell.document_id == document_id and cell.dimension_key == dimension_key:
            return cell
    return None


def json_payload(
    data: dict[str, Any], check: dict[str, Any], provider_mode: str | None = None
) -> dict[str, Any]:
    matrix = data["matrix"]
    dimensions = data.get("dimensions") or []
    resolved_provider_mode = resolve_provider_mode(data, provider_mode)
    matrix_payload = None
    if matrix:
        cells = [
            {
                "document_id": cell.document_id,
                "dimension": cell.dimension_key,
                "dimension_key": cell.dimension_key,
                "text": cell.text,
                "stance": cell.stance,
                "evidence_count": cell.evidence_count,
                "evidence_ids": data["cell_links"].get(cell.claim_id, []) if cell.claim_id else [],
            }
            for cell in data["cells"]
        ]
        matrix_payload = {
            "id": matrix.id,
            "status": matrix.status,
            "dimensions": dimensions,
            "cells": cells,
            "difference_groups": difference_entries(data),
        }
    return {
        # v2 adds the complete user-authored project history:
        # questions/question_links, conversations/messages/
        # message_evidence_links, and annotations.
        "schema_version": 2,
        "provider_mode": resolved_provider_mode,
        "project": {"id": data["project"].id, "name": data["project"].name, "research_direction": data["project"].research_direction},
        "documents": [
            {
                "id": document.id,
                "paper_no": document.paper_no,
                "title": document.title,
                "authors": document.authors_json,
                "year": document.year,
                "doi": document.doi,
                "summary": summary_sentences(data, document.id),
                "evidence_ids": links_for_document(data, document.id),
            }
            for document in data["documents"]
        ],
        "matrix": matrix_payload,
        "materials": materials_entries(data),
        "reports": reports_entries(data, resolved_provider_mode or None),
        "notes": notes_entries(data),
        "questions": questions_entries(data),
        "question_links": question_links_entries(data),
        "conversations": conversations_entries(data),
        "messages": messages_entries(data),
        "message_evidence_links": message_evidence_links_entries(data),
        "annotations": annotation_entries(data),
        "evidence": evidence_entries(data),
        "checks": check,
    }


def csv_payload(data: dict[str, Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_HEADER)
    paper_no_by_id = {document.id: document.paper_no for document in data["documents"]}
    document_title_by_id = {document.id: document.title for document in data["documents"]}
    evidence_by_id = {entry["id"]: entry for entry in evidence_entries(data)}
    question_by_id = {question["id"]: question for question in questions_entries(data)}
    message_by_id = {message["id"]: message for message in messages_entries(data)}
    message_links_by_message: dict[str, list[dict[str, Any]]] = {}
    for link in message_evidence_links_entries(data):
        message_links_by_message.setdefault(link["message_id"], []).append(link)

    def page_of(evidence_id: str) -> str:
        row = evidence_by_id.get(evidence_id)
        return str(row["page_number"]) if row and row["page_number"] is not None else ""

    for document in data["documents"]:
        for sentence in summary_sentences(data, document.id):
            writer.writerow(
                _row(
                    [
                        "summary",
                        document.paper_no,
                        document.id,
                        sentence.get("slot", ""),
                        sentence.get("text", ""),
                        "",
                        "",
                        ";".join(sentence.get("evidence_ids") or []),
                        "",
                    ]
                )
            )
    for cell in data["cells"]:
        writer.writerow(
            _row(
                [
                    "matrix_cell",
                    paper_no_by_id.get(cell.document_id, ""),
                    cell.document_id,
                    cell.dimension_key,
                    cell.text,
                    "",
                    "",
                    ";".join(data["cell_links"].get(cell.claim_id, []) if cell.claim_id else []),
                    cell.stance,
                ]
            )
        )
    for group in difference_entries(data):
        for side in group["sides"]:
            writer.writerow(
                _row(
                    [
                        "difference_side",
                        paper_no_by_id.get(side["document_id"], ""),
                        side["document_id"],
                        group["dimension_key"],
                        side["position"],
                        "",
                        "",
                        ";".join(side["evidence_ids"]),
                        group["relation"],
                    ]
                )
            )
    for entry in materials_entries(data):
        for card in entry["content"].get("cards", []):
            if not isinstance(card, dict):
                continue
            relevance = _card_relevance(card)
            items = [item for item in card.get("usable_content") or [] if isinstance(item, dict)]
            if not items:
                # No item to expand: keep the card-level relevance row instead
                # of inventing an empty "usable_content" item.
                writer.writerow(
                    _row(
                        [
                            "material",
                            paper_no_by_id.get(card.get("document_id", ""), ""),
                            card.get("document_id", ""),
                            "relevance",
                            relevance,
                            "",
                            "",
                            "",
                            "",
                        ]
                    )
                )
                continue
            for item in items:
                writer.writerow(
                    _row(
                        [
                            "material",
                            paper_no_by_id.get(card.get("document_id", ""), ""),
                            card.get("document_id", ""),
                            "usable_content",
                            item.get("text", ""),
                            "",
                            "",
                            ";".join(item.get("evidence_ids") or []),
                            relevance,
                        ]
                    )
                )
    for report_entry in reports_entries(data):
        for section in report_entry["content"].get("sections", []):
            for paragraph in section.get("paragraphs", []):
                first_evidence = (paragraph.get("evidence_ids") or [""])[0]
                writer.writerow(
                    _row(
                        [
                            "report",
                            paper_no_by_id.get(report_entry["document_id"], ""),
                            report_entry["document_id"],
                            section.get("key", ""),
                            paragraph.get("text", ""),
                            page_of(first_evidence) if first_evidence else "",
                            (evidence_by_id.get(first_evidence) or {}).get("quote", ""),
                            ";".join(paragraph.get("evidence_ids") or []),
                            report_entry.get("focus", ""),
                        ]
                    )
                )
    for note_entry in notes_entries(data):
        writer.writerow(
            _row(
                [
                    "note",
                    "",
                    "",
                    note_entry.get("title", ""),
                    note_entry.get("body", ""),
                    "",
                    "",
                    ";".join(link["id"] for link in note_entry.get("links", []) if link.get("type") == "evidence"),
                    "",
                ]
            )
        )
    for question in questions_entries(data):
        writer.writerow(
            _row(
                [
                    "question",
                    paper_no_by_id.get(question["document_id"] or "", ""),
                    question["document_id"] or "",
                    "question",
                    question["body"],
                    "",
                    "",
                    "",
                    question["answer_note"],
                ],
                record_id=question["id"],
                question_id=question["id"],
                status=question["status"],
                created_at=question["created_at"],
                updated_at=question["updated_at"],
            )
        )
    for link in question_links_entries(data):
        question = question_by_id.get(link["question_id"], {})
        writer.writerow(
            _row(
                [
                    "question_link",
                    paper_no_by_id.get(question.get("document_id") or "", ""),
                    question.get("document_id") or "",
                    link["target_type"],
                    "",
                    "",
                    "",
                    link["target_id"] if link["target_type"] == "evidence" else "",
                    "",
                ],
                record_id=link["id"],
                question_id=link["question_id"],
                conversation_id=link["target_id"] if link["target_type"] == "conversation" else "",
                message_id=link["target_id"] if link["target_type"] == "message" else "",
                target_type=link["target_type"],
                target_id=link["target_id"],
                created_at=link["created_at"],
            )
        )
    for conversation in conversations_entries(data):
        writer.writerow(
            _row(
                [
                    "conversation",
                    "",
                    "",
                    "conversation",
                    conversation["title"],
                    "",
                    "",
                    "",
                    "",
                ],
                record_id=conversation["id"],
                parent_id=conversation["parent_id"],
                fork_from_message_id=conversation["fork_from_message_id"],
                created_at=conversation["created_at"],
                updated_at=conversation["updated_at"],
            )
        )
    for message in messages_entries(data):
        evidence_ids = [
            *content_evidence_ids(message["content"]),
            *[link["evidence_id"] for link in message_links_by_message.get(message["id"], [])],
        ]
        evidence_ids = list(dict.fromkeys(evidence_ids))
        writer.writerow(
            _row(
                [
                    "message",
                    "",
                    "",
                    f"seq {message['seq']}",
                    message_text(message["content"]),
                    "",
                    "",
                    ";".join(evidence_ids),
                    "",
                ],
                record_id=message["id"],
                conversation_id=message["conversation_id"],
                message_id=message["id"],
                seq=message["seq"],
                role=message["role"],
                status=message["status"],
                document_ids=";".join(message["used_document_ids"]),
                omitted_evidence_ids=";".join(
                    reference["evidence_id"] for reference in message["omitted_evidence"]
                ),
                unresolved_evidence_ids=";".join(
                    reference["evidence_id"] for reference in message["unresolved_evidence"]
                ),
                omitted_document_ids=";".join(message["omitted_document_ids"]),
                created_at=message["created_at"],
            )
        )
    for link in message_evidence_links_entries(data):
        message = message_by_id.get(link["message_id"], {})
        writer.writerow(
            _row(
                [
                    "message_evidence_link",
                    "",
                    "",
                    link["support_level"],
                    "",
                    page_of(link["evidence_id"]),
                    (evidence_by_id.get(link["evidence_id"]) or {}).get("quote", ""),
                    link["evidence_id"],
                    link["citation_state"],
                ],
                record_id=link["id"],
                conversation_id=message.get("conversation_id", ""),
                message_id=link["message_id"],
                target_type="evidence",
                target_id=link["evidence_id"],
            )
        )
    for annotation in annotation_entries(data):
        writer.writerow(
            _row(
                [
                    "annotation",
                    annotation["paper_no"],
                    annotation["document_id"],
                    annotation["kind"],
                    annotation["comment"],
                    annotation["page_number"] if annotation["page_number"] is not None else "",
                    annotation["quote"],
                    annotation["evidence_id"] or "",
                    document_title_by_id.get(annotation["document_id"], ""),
                ],
                record_id=annotation["id"],
                created_at=annotation["created_at"],
            )
        )
    for entry in evidence_entries(data):
        writer.writerow(
            _row(
                [
                    "evidence",
                    paper_no_by_id.get(entry["document_id"], ""),
                    entry["document_id"] or "",
                    "",
                    entry["quote"],
                    entry["page_number"] if entry["page_number"] is not None else "",
                    entry["quote"],
                    entry["id"],
                    "",
                ]
            )
        )
    return buffer.getvalue()


def markdown_payload(data: dict[str, Any]) -> str:
    project = data["project"]
    paper_no_by_id = {document.id: document.paper_no for document in data["documents"]}
    evidence_by_id = {entry["id"]: entry for entry in evidence_entries(data)}

    def citation(evidence_id: str, *, indent: str = "", paper: bool = False) -> list[str]:
        row = evidence_by_id.get(evidence_id)
        if row is None:
            return []
        if row["page_number"] is None:
            return [f"{indent}- [{evidence_id}] 缺失证据（导出时不存在）"]
        label = ""
        if paper:
            label = escape_markdown_text(paper_no_by_id.get(row["document_id"], "")) + " "
        return [
            f"{indent}- [{evidence_id}] {label}第 {row['page_number']} 页："
            f"{escape_markdown_text(row['quote'])}"
        ]

    lines: list[str] = [
        f"# {escape_markdown_text(project.name)}",
        "",
        f"研究方向：{escape_markdown_text(project.research_direction)}",
        "",
    ]

    lines += ["## 文献摘要", ""]
    for document in data["documents"]:
        lines.append(
            f"### {escape_markdown_text(document.paper_no)} {escape_markdown_text(document.title)}"
        )
        for sentence in summary_sentences(data, document.id):
            lines.append(
                f"- **{escape_markdown_text(sentence.get('slot'))}**："
                f"{escape_markdown_text(sentence.get('text'))}"
            )
        lines.append("")

    lines += ["## 观点矩阵", ""]
    matrix = data["matrix"]
    if matrix:
        dimensions = data.get("dimensions") or []
        dimension_label = {
            dimension["key"]: escape_markdown_text(dimension.get("label", dimension["key"]), table=True)
            for dimension in dimensions
        }
        header = ["维度"] + [
            escape_markdown_text(document.paper_no, table=True) for document in data["documents"]
        ]
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "|".join(["---"] * len(header)) + "|")
        cell_by_pair = {(cell.document_id, cell.dimension_key): cell for cell in data["cells"]}
        for dimension in dimensions:
            row = [dimension_label.get(dimension["key"], escape_markdown_text(dimension["key"], table=True))]
            for document in data["documents"]:
                cell = cell_by_pair.get((document.id, dimension["key"]))
                row.append(escape_markdown_text((cell.text or "未报告") if cell else "未报告", table=True))
            lines.append("| " + " | ".join(row) + " |")
        lines.append("")
        lines += ["### 观点差异组", ""]
        for group in difference_entries(data):
            lines.append(
                f"**{escape_markdown_text(group['dimension_key'])} · "
                f"{escape_markdown_text(group['relation'])}**："
                f"{escape_markdown_text(group['rationale'])}"
            )
            for side in group["sides"]:
                paper = escape_markdown_text(paper_no_by_id.get(side["document_id"], ""))
                quote_refs = []
                for evidence_id in side["evidence_ids"]:
                    row = evidence_by_id.get(evidence_id)
                    if row and row["page_number"] is not None:
                        quote_refs.append(f"第 {row['page_number']} 页")
                    elif row:
                        quote_refs.append("缺失证据")
                lines.append(
                    f"- {paper}：{escape_markdown_text(side['position'])}"
                    f"（{', '.join(quote_refs) or '无证据'}）"
                )
            lines.append("")

    lines += ["## 研究材料", ""]
    for entry in materials_entries(data):
        content = entry["content"]
        for card in content.get("cards", []):
            if not isinstance(card, dict):
                continue
            paper = escape_markdown_text(paper_no_by_id.get(card.get("document_id"), ""))
            lines.append(f"### {paper} 材料")
            lines.append(f"- 相关度：{escape_markdown_text(_card_relevance(card))}")
            for item in card.get("usable_content", []):
                if not isinstance(item, dict):
                    continue
                lines.append(f"- 可用内容：{escape_markdown_text(item.get('text', ''))}")
                for evidence_id in item.get("evidence_ids", []):
                    lines.extend(citation(evidence_id, indent="  "))
            lines.append(
                f"- 用途：{escape_markdown_text(card.get('purpose', ''))}；"
                f"边界：{escape_markdown_text(card.get('boundary', ''))}"
            )
            lines.append("")
        summary = content.get("summary")
        if isinstance(summary, dict) and (summary.get("text") or summary.get("evidence_ids")):
            lines.append("### 材料汇总")
            if summary.get("text"):
                lines.append(escape_markdown_text(summary.get("text")))
            for evidence_id in summary.get("evidence_ids") or []:
                lines.extend(citation(evidence_id))
            lines.append("")
        challenges = content.get("challenges")
        if isinstance(challenges, list) and challenges:
            lines.append("### 材料挑战")
            for item in challenges:
                if not isinstance(item, dict):
                    continue
                lines.append(f"- {escape_markdown_text(item.get('text', ''))}")
                for evidence_id in item.get("evidence_ids") or []:
                    lines.extend(citation(evidence_id, indent="  "))
            lines.append("")

    lines += ["## 研究笔记", ""]
    for note_entry in notes_entries(data):
        lines.append(f"### {escape_markdown_text(note_entry.get('title', ''))}")
        lines.append(escape_markdown_text(note_entry.get("body", "")))
        for link in note_entry.get("links", []):
            if link.get("type") == "evidence":
                lines.extend(citation(link["id"], paper=True))
        lines.append("")

    document_by_id = {document.id: document for document in data["documents"]}
    question_links_by_question: dict[str, list[dict[str, Any]]] = {}
    for link in question_links_entries(data):
        question_links_by_question.setdefault(link["question_id"], []).append(link)
    conversation_by_id = {conversation["id"]: conversation for conversation in conversations_entries(data)}
    message_by_id = {message["id"]: message for message in messages_entries(data)}

    def identifier(value: str) -> str:
        # IDs are machine keys: render them in code spans so underscores stay
        # literal and the value can be copied into a restore tool unchanged.
        return f"`{value}`"

    def paper_label(document_id: str | None) -> str:
        document = document_by_id.get(document_id or "")
        if document is None:
            return f"{identifier(document_id)}（未包含）" if document_id else "未关联论文"
        return f"{escape_markdown_text(document.paper_no)} {escape_markdown_text(document.title)}"

    lines += ["## 我的疑问", ""]
    for question in questions_entries(data):
        lines.append(f"### {escape_markdown_text(question['body'])}")
        metadata = [f"状态：{escape_markdown_text(question['status'])}", f"论文：{paper_label(question['document_id'])}"]
        if question["created_at"]:
            metadata.append(f"创建：{escape_markdown_text(question['created_at'])}")
        lines.append("- " + "；".join(metadata))
        if question["answer_note"]:
            lines.append(f"- 答注：{escape_markdown_text(question['answer_note'])}")
        for link in question_links_by_question.get(question["id"], []):
            if link["target_type"] == "evidence":
                lines.extend(citation(link["target_id"], indent="  ", paper=True))
            elif link["target_type"] == "conversation":
                conversation = conversation_by_id.get(link["target_id"])
                title = conversation["title"] if conversation else link["target_id"]
                lines.append(
                    f"- 关联对话：{escape_markdown_text(title)}"
                    f"（{identifier(link['target_id'])}）"
                )
            elif link["target_type"] == "message":
                message = message_by_id.get(link["target_id"])
                label = f"#{message['seq']}" if message else ""
                lines.append(
                    f"- 关联消息：{escape_markdown_text(label)}"
                    f"（{identifier(link['target_id'])}）"
                )
        lines.append("")

    lines += ["## 项目对话", ""]
    messages_by_conversation: dict[str, list[dict[str, Any]]] = {}
    for message in messages_entries(data):
        messages_by_conversation.setdefault(message["conversation_id"], []).append(message)
    message_links_by_message: dict[str, list[dict[str, Any]]] = {}
    for link in message_evidence_links_entries(data):
        message_links_by_message.setdefault(link["message_id"], []).append(link)
    for conversation in conversations_entries(data):
        lines.append(f"### {escape_markdown_text(conversation['title'] or conversation['id'])}")
        metadata = [f"会话：{identifier(conversation['id'])}"]
        if conversation["created_at"]:
            metadata.append(f"创建：{escape_markdown_text(conversation['created_at'])}")
        if conversation["parent_id"]:
            parent = conversation_by_id.get(conversation["parent_id"])
            parent_title = parent["title"] if parent else conversation["parent_id"]
            metadata.append(
                f"分支自：{escape_markdown_text(parent_title)}"
                f"（{identifier(conversation['parent_id'])}）"
            )
        if conversation["fork_from_message_id"]:
            fork = message_by_id.get(conversation["fork_from_message_id"])
            fork_label = f"#{fork['seq']}" if fork else ""
            metadata.append(
                f"分支点消息：{escape_markdown_text(fork_label)}"
                f"（{identifier(conversation['fork_from_message_id'])}）"
            )
        lines.append("- " + "；".join(metadata))
        for message in messages_by_conversation.get(conversation["id"], []):
            role = {"user": "用户", "assistant": "助手"}.get(message["role"], message["role"])
            lines.append(
                f"- **{escape_markdown_text(role)} #{message['seq']}**"
                f"（{escape_markdown_text(message['status'])}；"
                f"{escape_markdown_text(message['created_at'])}；"
                f"消息 ID：{identifier(message['id'])}）："
                f"{escape_markdown_text(message_text(message['content']))}"
            )
            if message["used_document_ids"]:
                papers = "；".join(paper_label(document_id) for document_id in message["used_document_ids"])
                lines.append(f"  - 使用论文：{papers}")
            message_evidence_ids = list(
                dict.fromkeys(
                    [
                        *content_evidence_ids(message["content"]),
                        *[
                            link["evidence_id"]
                            for link in message_links_by_message.get(message["id"], [])
                        ],
                    ]
                )
            )
            for evidence_id in message_evidence_ids:
                lines.extend(citation(evidence_id, indent="  ", paper=True))
            if message["unresolved_evidence"]:
                unresolved = "、".join(
                    f"{identifier(reference['evidence_id'])}（{escape_markdown_text(reference['state'])}）"
                    for reference in message["unresolved_evidence"]
                )
                lines.append(f"  - 未解决引用：{unresolved}（导出时已显式允许）")
            if message["omitted_evidence"] or message["omitted_document_ids"]:
                omitted_evidence = "、".join(
                    identifier(reference["evidence_id"]) for reference in message["omitted_evidence"]
                )
                omitted_documents = "、".join(
                    identifier(document_id) for document_id in message["omitted_document_ids"]
                )
                parts = []
                if omitted_evidence:
                    parts.append(f"证据 {omitted_evidence}")
                if omitted_documents:
                    parts.append(f"论文 {omitted_documents}")
                lines.append(
                    f"  - 已省略不可恢复引用：{'；'.join(parts)}（详见导出警告）"
                )
        lines.append("")

    lines += ["## 正文批注", ""]
    for annotation in annotation_entries(data):
        page = f"第 {annotation['page_number']} 页" if annotation["page_number"] is not None else "页码未记录"
        lines.append(
            f"### {escape_markdown_text(annotation['paper_no'])} · "
            f"{escape_markdown_text(annotation['title'])} · {escape_markdown_text(page)}"
        )
        metadata = [f"类型：{escape_markdown_text(annotation['kind'])}"]
        if annotation["created_at"]:
            metadata.append(f"创建：{escape_markdown_text(annotation['created_at'])}")
        lines.append("- " + "；".join(metadata))
        if annotation["quote"]:
            lines.append(f"原文：{escape_markdown_text(annotation['quote'])}")
        lines.append(f"批注：{escape_markdown_text(annotation['comment'])}")
        if annotation["evidence_id"]:
            lines.extend(citation(annotation["evidence_id"], paper=True))
        lines.append("")

    lines += ["## 精读报告", ""]
    for report_entry in reports_entries(data):
        paper = escape_markdown_text(paper_no_by_id.get(report_entry["document_id"], ""))
        title = f"{paper} 精读报告"
        if report_entry.get("focus"):
            title += f"（焦点：{escape_markdown_text(report_entry['focus'])}）"
        lines.append(f"### {title}")
        for section in report_entry["content"].get("sections", []):
            lines.append(f"#### {escape_markdown_text(section.get('title', ''))}")
            for paragraph in section.get("paragraphs", []):
                lines.append(escape_markdown_text(paragraph.get("text", "")))
                for evidence_id in paragraph.get("evidence_ids", []):
                    lines.extend(citation(evidence_id))
        lines.append("")

    lines += ["## 证据", ""]
    for entry in evidence_entries(data):
        lines.extend(citation(entry["id"], paper=True))
    return "\n".join(lines) + "\n"


__all__ = [
    "CSV_HEADER",
    "FORMULA_PREFIXES",
    "annotation_entries",
    "cell_for",
    "content_evidence_ids",
    "conversations_entries",
    "csv_payload",
    "difference_entries",
    "evidence_entries",
    "json_payload",
    "links_for_document",
    "markdown_payload",
    "materials_entries",
    "message_evidence_links_entries",
    "message_text",
    "messages_entries",
    "notes_entries",
    "question_links_entries",
    "questions_entries",
    "reports_entries",
    "safe_cell",
    "summary_sentences",
    "used_evidence_ids",
]
