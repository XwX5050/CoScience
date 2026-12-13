from __future__ import annotations

import pathlib

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database, ensure_fts
from app.errors import CoScienceError
from app.models import Annotation, Base, Block, Document, Evidence, Page, ParseRun, Project
from app.services import documents_persist
from app.services.documents_query import page_payload


def _seed(tmp_path: pathlib.Path) -> tuple[Settings, Database]:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    ensure_fts(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_fid", name="保真", research_direction="解析"))
        session.flush()
        session.add(
            Document(
                id="doc_fid",
                project_id="prj_fid",
                paper_no="P1",
                title="旧解析",
                file_sha256="hash",
                stored_path="synthetic.pdf",
                page_count=1,
                status="ready",
                quality="good",
            )
        )
        session.flush()
        session.add(ParseRun(id="pr_old", document_id="doc_fid", status="succeeded", parser_version="4.2.3-adapter-5"))
        session.flush()
        session.add(Page(id="pg_old", document_id="doc_fid", parse_run_id="pr_old", pdf_page_index=0, text="旧正文"))
        session.flush()
        session.add(
            Block(
                id="blk_old",
                document_id="doc_fid",
                page_id="pg_old",
                page_index=0,
                block_no=0,
                reading_order=0,
                kind="text",
                section="body",
                indexed=True,
                text="旧正文",
            )
        )
        session.flush()
        session.add(
            Evidence(
                id="ev_old",
                project_id="prj_fid",
                document_id="doc_fid",
                block_id="blk_old",
                page_id="pg_old",
                page_index=0,
                quote_raw="旧正文",
                quote_norm="旧正文",
                quote_hash="old-hash",
                bbox_json=[0.1, 0.1, 0.9, 0.2],
                parser_version="4.2.3-adapter-5",
                state="active",
            )
        )
        session.add(
            Annotation(
                id="ann_old",
                project_id="prj_fid",
                document_id="doc_fid",
                evidence_id="ev_old",
                kind="support",
                comment="旧批注",
                quote="旧正文",
                locator_json={"page_index": 0},
            )
        )
        session.commit()
    return settings, db


def test_evidence_id_collision_is_rejected_before_overwriting(tmp_path: pathlib.Path, monkeypatch) -> None:
    settings, db = _seed(tmp_path)
    monkeypatch.setattr(documents_persist, "build_evidence_id", lambda *args, **kwargs: "ev_old")
    parsed = {
        "page_count": 1,
        "quality": "good",
        "parser_name": "mineru",
        "parser_version": "4.2.3-adapter-6",
        "text_layer_ratio": 1.0,
        "pages": [
            {
                "page_index": 0,
                "width": 600,
                "height": 800,
                "rotation": 0,
                "text": "新正文",
                "text_source": "mineru_native",
                "blocks": [
                    {"block_no": 0, "reading_order": 0, "kind": "text", "block_type": "body", "bbox": [0.1, 0.1, 0.9, 0.2], "text": "新正文", "section": "body", "indexed": True, "char_start": 0, "char_end": 3}
                ],
            }
        ],
    }
    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_persist.persist_parse(session, settings, "doc_fid", parsed)
        assert caught.value.code == "EVIDENCE_ID_COLLISION"
        session.rollback()
    with db.session() as session:
        evidence = session.get(Evidence, "ev_old")
        assert evidence is not None and evidence.quote_raw == "旧正文"


def test_fidelity_failure_keeps_old_parse_and_does_not_mark_document_failed(tmp_path: pathlib.Path, monkeypatch) -> None:
    settings, db = _seed(tmp_path)
    failed = {
        "page_count": 1,
        "quality": "low",
        "parser_version": "4.2.3-adapter-6",
        "routing": {
            "version": "tiered-1",
            "document_route": "native",
            "page_routes": ["native"],
            "fidelity": {"status": "failed", "score": 0.0, "failed_pages": [0], "reason_counts": {"table_loss": 1}},
        },
        "pages": [{"page_index": 0, "width": 600, "height": 800, "text": "新正文", "blocks": []}],
    }
    monkeypatch.setattr(documents_persist, "parse_sync", lambda path: failed)
    monkeypatch.setattr(
        documents_persist,
        "document_path",
        lambda session, settings, document_id: pathlib.Path("/tmp/synthetic.pdf"),
    )
    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_persist.parse_document(session, settings, "doc_fid")
        assert caught.value.code == "PARSE_FIDELITY_FAILED"
        session.commit()
    with db.session() as session:
        document = session.get(Document, "doc_fid")
        assert document is not None and document.status == "ready"
        runs = session.execute(select(ParseRun).where(ParseRun.document_id == "doc_fid")).scalars().all()
        assert [row.status for row in runs] == ["succeeded"]
        page = session.execute(select(Page).where(Page.document_id == "doc_fid")).scalars().one()
        assert page.text == "旧正文"
        payload = page_payload(session, "doc_fid", 0)
        assert payload["blocks"][0]["text"] == "旧正文"
        assert payload["evidence"][0]["quote"] == "旧正文"
        assert session.get(Annotation, "ann_old") is not None


def test_persist_parse_also_rejects_a_failed_fidelity_payload(tmp_path: pathlib.Path) -> None:
    """The task runner calls persist_parse directly; a failed gate must not write."""
    settings, db = _seed(tmp_path)
    failed = {
        "page_count": 1,
        "quality": "low",
        "parser_version": "4.2.3-adapter-6",
        "routing": {"fidelity": {"status": "failed", "failed_pages": [0]}},
        "pages": [{"page_index": 0, "width": 600, "height": 800, "text": "新正文", "blocks": []}],
    }
    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_persist.persist_parse(session, settings, "doc_fid", failed)
        assert caught.value.code == "PARSE_FIDELITY_FAILED"
        session.rollback()
    with db.session() as session:
        runs = session.execute(select(ParseRun).where(ParseRun.document_id == "doc_fid")).scalars().all()
        assert [row.status for row in runs] == ["succeeded"]
        assert session.get(Annotation, "ann_old") is not None


def test_unverified_fidelity_is_not_persisted_as_success(tmp_path: pathlib.Path) -> None:
    settings, db = _seed(tmp_path)
    unverified = {
        "page_count": 1,
        "quality": "partial",
        "parser_version": "4.2.3-adapter-6",
        "routing": {"fidelity": {"status": "unverified", "failed_pages": [0], "reason_counts": {"geometry_unverified": 1}}},
        "pages": [{"page_index": 0, "width": 600, "height": 800, "text": "新正文", "blocks": []}],
    }
    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_persist.persist_parse(session, settings, "doc_fid", unverified)
        assert caught.value.code == "PARSE_FIDELITY_FAILED"
        assert caught.value.detail["status"] == "unverified"
        session.rollback()
    with db.session() as session:
        runs = session.execute(select(ParseRun).where(ParseRun.document_id == "doc_fid")).scalars().all()
        assert [row.status for row in runs] == ["succeeded"]
        assert session.get(Annotation, "ann_old") is not None


def test_invalid_geometry_is_unverified_and_rejected_before_writing(tmp_path: pathlib.Path) -> None:
    from app.parsing.fidelity import evaluate_fidelity
    from app.parsing.pdf_probe import PageProbe

    settings, db = _seed(tmp_path)
    body = (
        "participants completed the main experiment and the results were compared "
        "across all conditions for every participant within the research study"
    )
    probe = PageProbe(
        page_index=0,
        width=600.0,
        height=800.0,
        rotation=0,
        char_count=sum(1 for char in body if char.isalnum()),
        max_image_area=0.0,
        image_count=0,
        text=body,
    )
    raw = {
        "blocks": [
            {
                "type": "image",
                "bbox": [0.2, 0.2, 0.2, 0.3],
                "content": [{"type": "image_body", "bbox": [0.2, 0.2, 0.2, 0.3], "content": "label"}],
            }
        ]
    }
    page = {"page_index": 0, "text": body, "blocks": [{"block_type": "body", "kind": "text", "text": body}]}
    report = evaluate_fidelity([page], [probe], {0: raw}, ["native"])
    assert report.status == "unverified"

    parsed = {
        "page_count": 1,
        "quality": "partial",
        "parser_version": "4.2.3-adapter-6",
        "routing": {"fidelity": report.as_dict()},
        "pages": [
            {
                "page_index": 0,
                "width": 600,
                "height": 800,
                "rotation": 0,
                "text": body,
                "text_source": "mineru_native",
                "blocks": [
                    {
                        "block_no": 0,
                        "reading_order": 0,
                        "kind": "text",
                        "block_type": "body",
                        "bbox": [0.1, 0.1, 0.9, 0.2],
                        "text": body,
                        "section": "body",
                        "indexed": True,
                        "char_start": 0,
                        "char_end": len(body),
                    }
                ],
            }
        ],
    }
    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_persist.persist_parse(session, settings, "doc_fid", parsed)
        assert caught.value.code == "PARSE_FIDELITY_FAILED"
        assert caught.value.detail["status"] == "unverified"
        session.rollback()
    with db.session() as session:
        runs = session.execute(select(ParseRun).where(ParseRun.document_id == "doc_fid")).scalars().all()
        assert [row.status for row in runs] == ["succeeded"]
        assert session.get(Annotation, "ann_old") is not None
