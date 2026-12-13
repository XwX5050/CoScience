"""Routing diagnostics persistence for PDFPERSIST23 (design §10.4).

The parse artifact may describe *how* pages were routed, but it must never
carry page/block text, bbox, titles, authors, file paths or secrets, and the
detail must stay bounded (200 page entries, 32 chunks, 64 KiB).  The page API
exposes block types and keeps the diagnostic out of the reader contract.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.ids import new_id
from app.models import Artifact, Document, ReadingProgress
from app.parsing.pdf import PARSER_VERSION
from app.services import documents as documents_service
from app.services import documents_query

FORBIDDEN_KEYS = frozenset(
    {"text", "bbox", "bbox_json", "title", "authors", "path", "api_key", "secret", "quote", "quote_raw"}
)
SENTINELS = (
    "SECRET-BODY-TEXT",
    "Secret title",
    "alice@example.org",
    "/Users/private/paper.pdf",
    "sk-canary-secret",
)


@pytest.fixture()
def runtime(tmp_path: pathlib.Path):
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    yield db, settings
    db.dispose()


def _project(db: Database) -> str:
    from app.services import projects as projects_service

    with db.session() as session:
        return projects_service.create_project(session, name="诊断测试").id


def _document(db: Database, project_id: str) -> str:
    document_id = new_id("doc")
    with db.session() as session:
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no="P1",
                title="Diagnostics paper",
                authors_json=[],
                file_sha256=hashlib.sha256(document_id.encode()).hexdigest(),
                file_size=1,
                stored_path=f"/tmp/{document_id}.pdf",
                page_count=1,
                status="imported",
                quality="unknown",
            )
        )
        session.add(
            ReadingProgress(
                document_id=document_id,
                project_id=project_id,
                last_page_index=0,
                max_page_read=0,
                status="unread",
            )
        )
    return document_id


def _parsed(*, routing: dict[str, Any] | None = None, page_count: int = 1) -> dict[str, Any]:
    texts = ["Diagnostics body sentence."]
    blocks = [
        {
            "block_no": 0,
            "reading_order": 0,
            "kind": "text",
            "block_type": "body",
            "bbox": [0.1, 0.1, 0.9, 0.2],
            "text": texts[0],
            "section": None,
            "indexed": True,
            "char_start": 0,
            "char_end": len(texts[0]),
        }
    ]
    parsed: dict[str, Any] = {
        "title": "Diagnostics paper",
        "authors": [],
        "year": 2026,
        "doi": None,
        "page_count": page_count,
        "quality": "good",
        "text_layer_ratio": 1.0,
        "parser_name": "mineru",
        "parser_version": PARSER_VERSION,
        "pages": [
            {
                "page_index": 0,
                "width": 612.0,
                "height": 792.0,
                "rotation": 0,
                "text": texts[0],
                "text_source": "mineru_native",
                "blocks": blocks,
            }
        ],
    }
    if routing is not None:
        parsed["routing"] = routing
    return parsed


def _current_artifact(session: Any, document_id: str) -> Artifact:
    return session.execute(
        select(Artifact)
        .where(Artifact.kind == "parse", Artifact.key == document_id, Artifact.is_current.is_(True))
    ).scalars().one()


def _routing_for(document_id: str, db: Database, settings: Settings, parsed: dict[str, Any]) -> dict[str, Any]:
    with db.session() as session:
        documents_service.persist_parse(session, settings, document_id, parsed, run_id="test-diagnostics")
    with db.session() as session:
        artifact = _current_artifact(session, document_id)
        routing = artifact.metadata_json.get("routing")
        assert isinstance(routing, dict)
        return routing


def _walk_keys(value: Any) -> list[str]:
    keys: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            keys.append(str(key))
            keys.extend(_walk_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.extend(_walk_keys(item))
    return keys


def _routing_size(routing: dict[str, Any]) -> int:
    return len(json.dumps(routing, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def test_rotated_routing_persists_ocr_parse_mode(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    routing = {
        "version": "tiered-1",
        "probe_version": "probe-1",
        "mineru_version": "4.2.3",
        "adapter_version": PARSER_VERSION,
        "document_route": "rotated",
        "counts": {"native": 0, "structured": 0, "ocr": 0, "standard": 0, "rotated": 1, "unavailable": 0},
        "page_routes": ["rotated"],
        "chunks": [{"id": "c0", "pages": [0], "tier": "standard", "parse_mode": "ocr", "duration_ms": 1200}],
        "pages": [
            {
                "page_index": 0,
                "route": "rotated",
                "reasons": ["rotated_document"],
                "chunk_id": "c0",
                "tables": 0,
                "equations": 0,
                "escalated_to": None,
                "arbitration": None,
            }
        ],
        "warnings": {},
        "truncated": False,
    }

    stored = _routing_for(document_id, db, settings, _parsed(routing=routing))
    assert stored["document_route"] == "rotated"
    assert stored["chunks"] == [
        {"id": "c0", "pages": [0], "tier": "standard", "parse_mode": "ocr", "duration_ms": 1200}
    ]
    assert stored["pages"] == [
        {
            "page_index": 0,
            "route": "rotated",
            "reasons": ["rotated_document"],
            "chunk_id": "c0",
            "tables": 0,
            "equations": 0,
        }
    ]
    assert stored["truncated"] is False


def test_parse_artifact_records_routing_metadata(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    routing = {
        "version": "tiered-1",
        "probe_version": "probe-1",
        "mineru_version": "4.2.3",
        "adapter_version": PARSER_VERSION,
        "document_route": "tiered",
        "counts": {"native": 1, "structured": 1, "ocr": 0, "standard": 0, "rotated": 0, "unavailable": 0},
        "page_routes": ["native", "structured"],
        "chunks": [{"id": "c0", "pages": [0], "tier": "flash", "parse_mode": "txt", "duration_ms": 12}],
        "pages": [
            {
                "page_index": 1,
                "route": "structured",
                "reasons": ["empty_equation"],
                "chunk_id": "c0",
                "recall": None,
                "tables": 1,
                "equations": 0,
                "escalated_to": None,
                "arbitration": "kept_higher",
            }
        ],
        "warnings": {"unknown_block_type": 1},
        "truncated": False,
    }

    stored = _routing_for(document_id, db, settings, _parsed(routing=routing, page_count=2))
    assert stored == {
        "version": "tiered-1",
        "probe_version": "probe-1",
        "mineru_version": "4.2.3",
        "adapter_version": PARSER_VERSION,
        "document_route": "tiered",
        "counts": {"native": 1, "structured": 1, "ocr": 0, "standard": 0, "rotated": 0, "unavailable": 0},
        "page_routes": ["native", "structured"],
        "chunks": [{"id": "c0", "pages": [0], "tier": "flash", "parse_mode": "txt", "duration_ms": 12}],
        "pages": [
            {
                "page_index": 1,
                "route": "structured",
                "reasons": ["empty_equation"],
                "chunk_id": "c0",
                "tables": 1,
                "equations": 0,
                "arbitration": "kept_higher",
            }
        ],
        "warnings": {"unknown_block_type": 1},
        "truncated": False,
    }


def test_routing_diagnostics_never_store_text_bbox_or_pii(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    routing = {
        "version": "tiered-1",
        "probe_version": "probe-1",
        "mineru_version": "4.2.3",
        "adapter_version": PARSER_VERSION,
        "text": "SECRET-BODY-TEXT",
        "bbox": [0.1, 0.2, 0.3, 0.4],
        "title": "Secret title",
        "authors": ["alice@example.org"],
        "path": "/Users/private/paper.pdf",
        "api_key": "sk-canary-secret",
        "pages": [
            {
                "page_index": 0,
                "route": "native",
                "reasons": ["text_layer"],
                "text": "SECRET-BODY-TEXT",
                "bbox": [0.1, 0.2, 0.3, 0.4],
                "title": "Secret title",
                "authors": ["alice@example.org"],
                "path": "/Users/private/paper.pdf",
            }
        ],
        "chunks": [
            {
                "id": "c0",
                "pages": [0],
                "tier": "flash",
                "parse_mode": "txt",
                "duration_ms": 1,
                "text": "SECRET-BODY-TEXT",
                "bbox": [0.1, 0.2, 0.3, 0.4],
            }
        ],
        "warnings": {"unknown_block_type": 0, "SECRET_BODY_TEXT": 5},
        "counts": {"native": 1, "SECRET": 5},
    }

    stored = _routing_for(document_id, db, settings, _parsed(routing=routing))
    assert set(_walk_keys(stored)).isdisjoint(FORBIDDEN_KEYS)
    serialized = json.dumps(stored, ensure_ascii=False)
    for sentinel in SENTINELS:
        assert sentinel not in serialized, sentinel
    assert stored["warnings"] == {"unknown_block_type": 0}
    assert stored["counts"] == {"native": 1}
    assert stored["pages"] == [{"page_index": 0, "route": "native", "reasons": ["text_layer"]}]


def test_routing_page_and_chunk_entries_are_capped(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    page_count = 500
    routing = {
        "version": "tiered-1",
        "probe_version": "probe-1",
        "mineru_version": "4.2.3",
        "adapter_version": PARSER_VERSION,
        "document_route": "tiered",
        "counts": {"native": 0, "structured": page_count, "ocr": 0, "standard": 0, "rotated": 0, "unavailable": 0},
        "page_routes": ["structured"] * page_count,
        "pages": [
            {
                "page_index": index,
                "route": "structured",
                "reasons": ["empty_equation"] * 20,
                "chunk_id": f"c{index % 1000}",
                "recall": 0.5,
                "tables": 1,
                "equations": 2,
                "escalated_to": "standard",
                "arbitration": "kept_higher",
                "text": "X" * 4000,
                "bbox": [0.0, 0.0, 1.0, 1.0],
            }
            for index in range(page_count)
        ],
        "chunks": [
            {
                "id": f"c{index}",
                "pages": [index],
                "tier": "basic",
                "parse_mode": "txt",
                "duration_ms": index,
                "text": "X" * 4000,
            }
            for index in range(100)
        ],
        "warnings": {"unknown_block_type": 0},
        "truncated": False,
    }

    stored = _routing_for(document_id, db, settings, _parsed(routing=routing, page_count=page_count))
    assert len(stored["pages"]) == 200
    assert len(stored["chunks"]) == 32
    assert len(stored["page_routes"]) == page_count
    assert stored["truncated"] is True
    assert stored["counts"]["structured"] == page_count
    assert set(_walk_keys(stored)).isdisjoint(FORBIDDEN_KEYS)
    assert _routing_size(stored) <= 64 * 1024


def test_routing_detail_is_bounded_at_64_kib(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    page_count = 6000
    routing = {
        "version": "tiered-1",
        "probe_version": "probe-1",
        "mineru_version": "4.2.3",
        "adapter_version": PARSER_VERSION,
        "document_route": "tiered",
        "counts": {"native": 0, "structured": page_count, "ocr": 0, "standard": 0, "rotated": 0, "unavailable": 0},
        "page_routes": ["structured"] * page_count,
        "pages": [
            {"page_index": index, "route": "structured", "reasons": ["empty_equation"]}
            for index in range(200)
        ],
        "chunks": [{"id": "c0", "pages": [0], "tier": "basic", "parse_mode": "txt", "duration_ms": 1}],
        "warnings": {"unknown_block_type": 0},
    }

    stored = _routing_for(document_id, db, settings, _parsed(routing=routing, page_count=page_count))
    assert _routing_size(stored) <= 64 * 1024
    assert stored["truncated"] is True
    assert stored["counts"]["structured"] == page_count
    assert "page_routes" not in stored
    assert "pages" not in stored
    assert "chunks" not in stored


def test_page_api_exposes_block_type_without_routing(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    parsed = _parsed(routing={"version": "tiered-1", "page_routes": ["native"]})
    texts = ["Diagnostics paper", "Diagnostics body sentence."]
    parsed["pages"][0]["text"] = "\n".join(texts)
    parsed["pages"][0]["blocks"] = [
        {
            "block_no": 0,
            "reading_order": 0,
            "kind": "text",
            "block_type": "title",
            "bbox": [0.1, 0.05, 0.9, 0.08],
            "text": texts[0],
            "section": None,
            "indexed": False,
            "char_start": 0,
            "char_end": len(texts[0]),
        },
        {
            "block_no": 1,
            "reading_order": 1,
            "kind": "text",
            "block_type": "body",
            "bbox": [0.1, 0.1, 0.9, 0.2],
            "text": texts[1],
            "section": None,
            "indexed": True,
            "char_start": len(texts[0]) + 1,
            "char_end": len(texts[0]) + 1 + len(texts[1]),
        },
    ]

    with db.session() as session:
        documents_service.persist_parse(session, settings, document_id, parsed, run_id="test-page-api")

    with db.session() as session:
        payload = documents_query.page_payload(session, document_id, 0)
    assert set(payload) == {
        "page_index",
        "width",
        "height",
        "rotation",
        "text",
        "text_source",
        "ocr_confidence",
        "blocks",
        "evidence",
    }
    assert [block["block_type"] for block in payload["blocks"]] == ["title", "body"]
    for block in payload["blocks"]:
        assert set(block) == {"id", "block_no", "kind", "block_type", "bbox", "text", "section", "indexed"}

    serialized = json.dumps(payload, ensure_ascii=False)
    assert "routing" not in serialized
    assert "tiered-1" not in serialized


def test_routing_fidelity_keeps_metrics_but_never_examples(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    routing = {
        "version": "tiered-1",
        "adapter_version": PARSER_VERSION,
        "fidelity": {
            "status": "passed",
            "score": 0.975,
            "source_pages": 2,
            "failed_pages": [1],
            "reason_counts": {"word_glue": 1, "table_loss": 0, "unknown_reason": 3},
            "pages": [{"page_index": 1, "missing_examples": ["SECRET-BODY-TEXT"], "reasons": ["text_loss"]}],
            "metrics": [
                {
                    "page_index": 0,
                    "word_boundary": 0.99,
                    "text_recall": 0.98,
                    "table_recall": None,
                    "table_rows": [2, 2],
                    "table_columns": [2, 2],
                    "reasons": [],
                    "missing_examples": ["SECRET-BODY-TEXT"],
                }
            ],
            "metrics_truncated": False,
            "fallback": "standard",
            "truncated": False,
        },
    }

    stored = _routing_for(document_id, db, settings, _parsed(routing=routing))

    assert stored["fidelity"] == {
        "status": "passed",
        "score": 0.975,
        "source_pages": 2,
        "failed_pages": [1],
        "reason_counts": {"word_glue": 1, "table_loss": 0},
        "truncated": False,
        "metrics": [
            {
                "page_index": 0,
                "word_boundary": 0.99,
                "text_recall": 0.98,
                "table_recall": None,
                "table_rows": [2, 2],
                "table_columns": [2, 2],
                "reasons": [],
            }
        ],
        "fallback": "standard",
    }
    assert "SECRET-BODY-TEXT" not in json.dumps(stored)
    assert "missing_examples" not in json.dumps(stored)
