"""Table-cell text extraction shared by the adapter and fidelity gates."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

_TABLE_TAG = re.compile(r"<table\b", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def html_table_rows(value: str) -> list[list[str]]:
    """Cell rows of an HTML table, preserving row and column boundaries."""
    if not _TABLE_TAG.search(value or ""):
        return []
    soup = BeautifulSoup(value, "html.parser")
    rows: list[list[str]] = []
    for row in soup.find_all("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"])]
        if any(cells):
            rows.append(cells)
    return rows


def html_table_text(value: str) -> str:
    """Render an HTML table as tab-separated rows, preserving row boundaries."""
    return "\n".join("\t".join(row) for row in html_table_rows(value))


def looks_like_table_body(text: str) -> bool:
    """True for HTML tables and plain text with at least two numeric rows."""
    if _TABLE_TAG.search(text or ""):
        return True
    lines = [line for line in (text or "").splitlines() if line.strip()]
    numeric_rows = sum(1 for line in lines if len(_NUMBER.findall(line)) >= 2)
    return len(lines) >= 2 and numeric_rows >= 2


__all__ = ["html_table_rows", "html_table_text", "looks_like_table_body"]
