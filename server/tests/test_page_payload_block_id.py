from __future__ import annotations

import pathlib

from app.config import Settings
from app.db import Database
from app.models import Base, Block, Document, Evidence, Page, ParseRun, Project
from app.services.documents_query import page_payload


def test_page_payload_exposes_evidence_block_id(tmp_path: pathlib.Path) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_payload", name="页面", research_direction="反馈"))
        session.flush()
        session.add(
            Document(
                id="doc_payload",
                project_id="prj_payload",
                paper_no="P1",
                title="页面",
                file_sha256="hash",
                stored_path="synthetic.pdf",
                page_count=1,
                status="ready",
            )
        )
        session.flush()
        session.add(ParseRun(id="pr_payload", document_id="doc_payload", status="succeeded"))
        session.flush()
        session.add(
            Page(
                id="pg_payload",
                document_id="doc_payload",
                parse_run_id="pr_payload",
                pdf_page_index=0,
                width=600,
                height=800,
                text="Participants were 96 children.",
            )
        )
        session.flush()
        session.add(
            Block(
                id="blk_payload",
                document_id="doc_payload",
                page_id="pg_payload",
                page_index=0,
                block_no=0,
                reading_order=0,
                kind="text",
                section="methods",
                indexed=True,
                text="Participants were 96 children.",
            )
        )
        session.flush()
        session.add(
            Evidence(
                id="ev_payload",
                project_id="prj_payload",
                document_id="doc_payload",
                block_id="blk_payload",
                page_id="pg_payload",
                page_index=0,
                quote_raw="Participants were 96 children.",
                quote_norm="participants were 96 children.",
                quote_hash="hash-ev",
                bbox_json=[0.1, 0.1, 0.9, 0.2],
                char_start=0,
                char_end=32,
                parser_version="4.2.3-adapter-6",
                state="active",
                confidence="high",
            )
        )
        session.commit()
        payload = page_payload(session, "doc_payload", 0)
        assert payload["evidence"][0]["block_id"] == "blk_payload"
