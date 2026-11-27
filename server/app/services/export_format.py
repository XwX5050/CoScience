"""JSON, CSV and Markdown formatters for the export service.

Formatters consume the read-side selection produced by
``services.export_collect`` and never query the database. They preserve the
public payload shape, evidence locators (id/page/quote/bbox), CSV formula
injection defence and Markdown plain-text escaping.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any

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


CSV_HEADER = [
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


def safe_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(FORMULA_PREFIXES):
        return "'" + text
    return text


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
        "schema_version": 1,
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
        "evidence": evidence_entries(data),
        "checks": check,
    }


def csv_payload(data: dict[str, Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_HEADER)
    paper_no_by_id = {document.id: document.paper_no for document in data["documents"]}
    evidence_by_id = {entry["id"]: entry for entry in evidence_entries(data)}

    def page_of(evidence_id: str) -> str:
        row = evidence_by_id.get(evidence_id)
        return str(row["page_number"]) if row and row["page_number"] is not None else ""

    for document in data["documents"]:
        for sentence in summary_sentences(data, document.id):
            writer.writerow(
                [
                    safe_cell("summary"),
                    safe_cell(document.paper_no),
                    safe_cell(document.id),
                    safe_cell(sentence.get("slot", "")),
                    safe_cell(sentence.get("text", "")),
                    "",
                    "",
                    safe_cell(";".join(sentence.get("evidence_ids") or [])),
                    "",
                ]
            )
    for cell in data["cells"]:
        writer.writerow(
            [
                safe_cell("matrix_cell"),
                safe_cell(paper_no_by_id.get(cell.document_id, "")),
                safe_cell(cell.document_id),
                safe_cell(cell.dimension_key),
                safe_cell(cell.text),
                "",
                "",
                safe_cell(";".join(data["cell_links"].get(cell.claim_id, []) if cell.claim_id else [])),
                safe_cell(cell.stance),
            ]
        )
    for group in difference_entries(data):
        for side in group["sides"]:
            writer.writerow(
                [
                    safe_cell("difference_side"),
                    safe_cell(paper_no_by_id.get(side["document_id"], "")),
                    safe_cell(side["document_id"]),
                    safe_cell(group["dimension_key"]),
                    safe_cell(side["position"]),
                    "",
                    "",
                    safe_cell(";".join(side["evidence_ids"])),
                    safe_cell(group["relation"]),
                ]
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
                    [
                        safe_cell("material"),
                        _safe_card_paper(paper_no_by_id, card.get("document_id")),
                        safe_cell(card.get("document_id", "")),
                        safe_cell("relevance"),
                        safe_cell(relevance),
                        "",
                        "",
                        "",
                        "",
                    ]
                )
                continue
            for item in items:
                writer.writerow(
                    [
                        safe_cell("material"),
                        _safe_card_paper(paper_no_by_id, card.get("document_id")),
                        safe_cell(card.get("document_id", "")),
                        safe_cell("usable_content"),
                        safe_cell(item.get("text", "")),
                        "",
                        "",
                        safe_cell(";".join(item.get("evidence_ids") or [])),
                        safe_cell(relevance),
                    ]
                )
    for report_entry in reports_entries(data):
        for section in report_entry["content"].get("sections", []):
            for paragraph in section.get("paragraphs", []):
                writer.writerow(
                    [
                        safe_cell("report"),
                        safe_cell(paper_no_by_id.get(report_entry["document_id"], "")),
                        safe_cell(report_entry["document_id"]),
                        safe_cell(section.get("key", "")),
                        safe_cell(paragraph.get("text", "")),
                        safe_cell(page_of(paragraph.get("evidence_ids", [""])[0]) if paragraph.get("evidence_ids") else ""),
                        safe_cell((evidence_by_id.get(paragraph.get("evidence_ids", [""])[0]) or {}).get("quote", "")),
                        safe_cell(";".join(paragraph.get("evidence_ids") or [])),
                        safe_cell(report_entry.get("focus", "")),
                    ]
                )
    for note_entry in notes_entries(data):
        writer.writerow(
            [
                safe_cell("note"),
                "",
                "",
                safe_cell(note_entry.get("title", "")),
                safe_cell(note_entry.get("body", "")),
                "",
                "",
                safe_cell(";".join(link["id"] for link in note_entry.get("links", []) if link.get("type") == "evidence")),
                "",
            ]
        )
    for entry in evidence_entries(data):
        writer.writerow(
            [
                safe_cell("evidence"),
                safe_cell(paper_no_by_id.get(entry["document_id"], "")),
                safe_cell(entry["document_id"]),
                "",
                safe_cell(entry["quote"]),
                safe_cell(str(entry["page_number"]) if entry["page_number"] is not None else ""),
                safe_cell(entry["quote"]),
                safe_cell(entry["id"]),
                "",
            ]
        )
    return buffer.getvalue()


def _safe_card_paper(paper_no_by_id: dict[str, str], document_id: str | None) -> str:
    return safe_cell(paper_no_by_id.get(document_id or "", ""))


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
    "cell_for",
    "csv_payload",
    "difference_entries",
    "evidence_entries",
    "json_payload",
    "links_for_document",
    "markdown_payload",
    "materials_entries",
    "notes_entries",
    "reports_entries",
    "safe_cell",
    "summary_sentences",
    "used_evidence_ids",
]
