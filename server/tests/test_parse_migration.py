"""PDFPERSIST23 migration and reparse semantics (design §10.2, plan Task 4).

Covered here:
- Alembic ``0008_add_block_type`` on top of ``0007_ai_runtime_ledger``:
  nullable column, legacy rows stay NULL, downgrade is clean.
- Parser constants have one source; evidence IDs use ``PARSER_MAJOR=3`` and the
  parse checkpoint identity is still ``<sha256>:<PARSER_VERSION>``.
- ``persist_parse`` round-trips ``block_type`` and the adapter's real character
  offsets, while a legacy payload persists NULL and keeps the page API NULL.
- A reparse across the version bump preserves old runs/pages/artifacts, keeps a
  human ``invalid`` decision frozen, supersedes disappeared evidence with a
  system Revision, and demotes (but keeps) the old card.
"""

from __future__ import annotations

import hashlib
import pathlib
import sqlite3
from typing import Any

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.ids import new_id
from app.models import (
    Artifact,
    Block,
    Document,
    Evidence,
    Page,
    PaperCard,
    ParseRun,
    ReadingProgress,
    Revision,
)
from app.parsing.pdf import PARSER_MAJOR, PARSER_VERSION, quote_hash
from app.services import documents as documents_service
from app.services import documents_query, import_restore
from app.services.evidence import build_evidence_id

SERVER_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _alembic_config(db_path: pathlib.Path):  # type: ignore[no-untyped-def]
    from alembic.config import Config

    config = Config(str(SERVER_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(SERVER_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return config


def test_0008_adds_nullable_block_type_without_backfilling(tmp_path: pathlib.Path) -> None:
    from alembic import command

    db_path = tmp_path / "migration.sqlite3"
    config = _alembic_config(db_path)
    command.upgrade(config, "0007_ai_runtime_ledger")

    with sqlite3.connect(db_path) as con:
        con.execute(
            "INSERT INTO projects (id,name,research_direction,research_question,purpose,schema_version,status,created_at,updated_at) "
            "VALUES ('prj_mig','mig','d','q','p',1,'active','2026-01-01','2026-01-01')"
        )
        con.execute(
            "INSERT INTO documents (id,project_id,paper_no,title,authors_json,file_sha256,file_size,stored_path,page_count,status,quality,created_at,updated_at) "
            "VALUES ('doc_mig','prj_mig','P1','t','[]','" + "a" * 64 + "',1,'/tmp/x.pdf',1,'parsed','good','2026-01-01','2026-01-01')"
        )
        con.execute(
            "INSERT INTO parse_runs (id,document_id,parser_name,parser_version,quality,text_layer_ratio,status,started_at) "
            "VALUES ('pr_mig','doc_mig','pdfplumber','1.2','good',1.0,'succeeded','2026-01-01')"
        )
        con.execute(
            "INSERT INTO pages (id,document_id,parse_run_id,pdf_page_index,width,height,rotation,text,text_source) "
            "VALUES ('pg_mig','doc_mig','pr_mig',0,100,200,0,'legacy page','text_layer')"
        )
        con.execute(
            "INSERT INTO blocks (id,document_id,page_id,page_index,block_no,reading_order,kind,bbox_json,char_start,char_end,text,section,indexed) "
            "VALUES ('blk_mig','doc_mig','pg_mig',0,0,0,'text','[0,0,1,1]',0,11,'legacy page',NULL,1)"
        )
        assert "block_type" not in {row[1] for row in con.execute("PRAGMA table_info(blocks)")}

    command.upgrade(config, "0008_add_block_type")

    with sqlite3.connect(db_path) as con:
        columns = {row[1]: row for row in con.execute("PRAGMA table_info(blocks)")}
        assert "block_type" in columns
        _cid, name, column_type, not_null, _default, _pk = columns["block_type"]
        assert name == "block_type"
        assert column_type == "VARCHAR(24)"
        assert not_null == 0, "legacy rows must be allowed to keep NULL"
        assert con.execute("SELECT block_type FROM blocks WHERE id='blk_mig'").fetchone()[0] is None
        assert con.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0008_add_block_type"

        con.execute(
            "INSERT INTO blocks (id,document_id,page_id,page_index,block_no,reading_order,kind,block_type,bbox_json,char_start,char_end,text,section,indexed) "
            "VALUES ('blk_new','doc_mig','pg_mig',0,1,1,'text','body','[0,0,1,1]',12,23,'typed block',NULL,1)"
        )
        assert con.execute("SELECT block_type FROM blocks WHERE id='blk_new'").fetchone()[0] == "body"
        # The additive migration never rewrites page text or the old block.
        assert con.execute("SELECT text FROM pages WHERE id='pg_mig'").fetchone()[0] == "legacy page"
        assert con.execute("SELECT text FROM blocks WHERE id='blk_mig'").fetchone()[0] == "legacy page"

    command.downgrade(config, "0007_ai_runtime_ledger")
    with sqlite3.connect(db_path) as con:
        assert "block_type" not in {row[1] for row in con.execute("PRAGMA table_info(blocks)")}
        assert con.execute("SELECT text FROM blocks WHERE id='blk_mig'").fetchone()[0] == "legacy page"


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
        return projects_service.create_project(session, name="迁移测试").id


def _document(db: Database, project_id: str, *, paper_no: str = "P1") -> str:
    document_id = new_id("doc")
    with db.session() as session:
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no=paper_no,
                title="Migration paper",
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


def _page_payload(
    texts: list[str],
    block_types: list[str | None],
    *,
    indexed: list[bool] | None = None,
    parser_version: str = PARSER_VERSION,
) -> dict[str, Any]:
    page_text = "\n".join(texts)
    flags = indexed or [True] * len(texts)
    blocks: list[dict[str, Any]] = []
    offset = 0
    for block_no, (text, block_type) in enumerate(zip(texts, block_types, strict=True)):
        block: dict[str, Any] = {
            "block_no": block_no,
            "reading_order": block_no,
            "kind": "text",
            "bbox": [0.1, 0.1 + block_no * 0.1, 0.9, 0.15 + block_no * 0.1],
            "text": text,
            "section": None,
            "indexed": flags[block_no],
            "char_start": offset,
            "char_end": offset + len(text),
        }
        if block_type is not None:
            block["block_type"] = block_type
        blocks.append(block)
        offset += len(text) + 1
    return {
        "title": "Migration paper",
        "authors": [],
        "year": 2026,
        "doi": None,
        "page_count": 1,
        "quality": "good",
        "text_layer_ratio": 1.0,
        "parser_name": "mineru",
        "parser_version": parser_version,
        "pages": [
            {
                "page_index": 0,
                "width": 612.0,
                "height": 792.0,
                "rotation": 0,
                "text": page_text,
                "text_source": "mineru_native",
                "blocks": blocks,
            }
        ],
    }


def _current_artifact(session: Any, document_id: str) -> Artifact:
    return session.execute(
        select(Artifact)
        .where(Artifact.kind == "parse", Artifact.key == document_id, Artifact.is_current.is_(True))
    ).scalars().one()


def test_persist_parse_round_trips_block_type_and_real_character_offsets(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    texts = ["Paper title", "Alpha body sentence.", "Beta body sentence."]
    parsed = _page_payload(texts, ["title", "body", "body"], indexed=[False, True, True])

    with db.session() as session:
        result = documents_service.persist_parse(session, settings, document_id, parsed, run_id="test-roundtrip")
    assert result["blocks"] == 3 and result["evidence"] == 2

    with db.session() as session:
        page = session.execute(select(Page).where(Page.document_id == document_id)).scalars().one()
        blocks = session.execute(select(Block).where(Block.document_id == document_id).order_by(Block.reading_order)).scalars().all()
        assert [block.block_type for block in blocks] == ["title", "body", "body"]
        assert [block.char_start for block in blocks] == [0, len(texts[0]) + 1, len(texts[0]) + len(texts[1]) + 2]
        for block in blocks:
            assert page.text[block.char_start : block.char_end] == block.text, block.block_no

        evidence = session.execute(select(Evidence).where(Evidence.document_id == document_id)).scalars().all()
        assert {row.id for row in evidence} == {
            build_evidence_id(project_id, document_id, 0, 1, texts[1], parser_major=PARSER_MAJOR),
            build_evidence_id(project_id, document_id, 0, 2, texts[2], parser_major=PARSER_MAJOR),
        }
        by_block = {row.block_id: row for row in evidence}
        assert by_block[blocks[1].id].char_start == blocks[1].char_start
        assert by_block[blocks[1].id].char_end == blocks[1].char_end

        payload = documents_query.page_payload(session, document_id, 0)
        assert [block["block_type"] for block in payload["blocks"]] == ["title", "body", "body"]
        assert payload["text_source"] == "mineru_native"


def test_restored_archive_blocks_keep_null_block_type(runtime) -> None:
    from tests.test_restore07_archive_restore import build_archive

    db, settings = runtime
    with db.session() as session:
        import_restore.restore_archive(session, settings, build_archive())

    with db.session() as session:
        blocks = session.execute(select(Block)).scalars().all()
        assert blocks
        assert all(block.block_type is None for block in blocks), "restored rows keep the legacy reader path"


def test_legacy_payload_persists_null_block_type_and_page_api_keeps_null(runtime) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    legacy = {
        "title": "Legacy paper",
        "authors": [],
        "year": None,
        "doi": None,
        "page_count": 1,
        "quality": "good",
        "text_layer_ratio": 1.0,
        "parser_name": "pdfplumber",
        "parser_version": "1.2",
        "pages": [
            {
                "page_index": 0,
                "width": 612.0,
                "height": 792.0,
                "rotation": 0,
                "text": "Legacy body sentence.",
                "text_source": "text_layer",
                "blocks": [
                    {
                        "block_no": 0,
                        "reading_order": 0,
                        "kind": "text",
                        "bbox": [0.1, 0.1, 0.9, 0.2],
                        "text": "Legacy body sentence.",
                        "section": None,
                        "indexed": True,
                    }
                ],
            }
        ],
    }
    with db.session() as session:
        documents_service.persist_parse(session, settings, document_id, legacy, run_id="test-legacy")

    with db.session() as session:
        block = session.execute(select(Block).where(Block.document_id == document_id)).scalars().one()
        assert block.block_type is None
        payload = documents_query.page_payload(session, document_id, 0)
        assert payload["blocks"][0]["block_type"] is None


def test_parser_version_has_one_source_and_checkpoint_identity_is_unchanged(runtime) -> None:
    import inspect
    import re

    from app.parsing import mineru_adapter, pdf

    assert pdf.PARSER_MAJOR == 3
    assert pdf.PARSER_VERSION == "4.2.3-adapter-6"
    assert mineru_adapter.PARSER_NAME == pdf.PARSER_NAME
    assert mineru_adapter.PARSER_VERSION == pdf.PARSER_VERSION
    adapter_source = inspect.getsource(mineru_adapter)
    assert re.search(r"\bPARSER_(?:MAJOR|VERSION|NAME)\s*=", adapter_source) is None, (
        "the adapter must import the parser constants instead of restating them"
    )

    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    parsed = _page_payload(["Versioned body sentence."], ["body"])
    with db.session() as session:
        documents_service.persist_parse(session, settings, document_id, parsed, run_id="test-version")

    with db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        run = session.execute(select(ParseRun).where(ParseRun.document_id == document_id)).scalars().one()
        assert run.parser_version == PARSER_VERSION
        artifact = _current_artifact(session, document_id)
        assert artifact.validity_key == hashlib.sha256(f"{document.file_sha256}:{PARSER_VERSION}".encode()).hexdigest()
        assert artifact.content_hash == artifact.validity_key
        evidence = session.execute(select(Evidence).where(Evidence.document_id == document_id)).scalars().one()
        assert f"-{PARSER_MAJOR}-0-0-" in evidence.id


@pytest.mark.parametrize(
    ("old_parser_name", "old_version", "old_major", "old_text_source"),
    [
        ("mineru", "4.2.3-adapter-3", 2, "mineru_hybrid"),
        ("pdfplumber", "1.2", 1, "text_layer"),
    ],
    ids=["mineru-adapter-3", "pdfplumber-legacy"],
)
def test_reparse_across_version_bump_preserves_history_and_human_decisions(
    runtime, old_parser_name: str, old_version: str, old_major: int, old_text_source: str
) -> None:
    db, settings = runtime
    project_id = _project(db)
    document_id = _document(db, project_id)
    alpha, beta = "Alpha quote stays.", "Beta quote disappears."
    alpha_id = build_evidence_id(project_id, document_id, 0, 0, alpha, parser_major=old_major)
    beta_id = build_evidence_id(project_id, document_id, 0, 1, beta, parser_major=old_major)

    with db.session() as session:
        session.add(
            ParseRun(
                id="pr_old",
                document_id=document_id,
                parser_name=old_parser_name,
                parser_version=old_version,
                quality="good",
                text_layer_ratio=1.0,
                status="succeeded",
            )
        )
        session.flush()
        session.add(
            Page(
                id="pg_old",
                document_id=document_id,
                parse_run_id="pr_old",
                pdf_page_index=0,
                width=612.0,
                height=792.0,
                rotation=0,
                text=f"{alpha}\n{beta}",
                text_source=old_text_source,
            )
        )
        session.flush()
        session.add_all(
            [
                Block(
                    id="blk_old_alpha",
                    document_id=document_id,
                    page_id="pg_old",
                    page_index=0,
                    block_no=0,
                    reading_order=0,
                    kind="text",
                    block_type=None,
                    bbox_json=[0.1, 0.1, 0.9, 0.2],
                    char_start=0,
                    char_end=len(alpha),
                    text=alpha,
                    indexed=True,
                ),
                Block(
                    id="blk_old_beta",
                    document_id=document_id,
                    page_id="pg_old",
                    page_index=0,
                    block_no=1,
                    reading_order=1,
                    kind="text",
                    block_type=None,
                    bbox_json=[0.1, 0.2, 0.9, 0.3],
                    char_start=len(alpha) + 1,
                    char_end=len(alpha) + 1 + len(beta),
                    text=beta,
                    indexed=True,
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                Evidence(
                    id=alpha_id,
                    project_id=project_id,
                    document_id=document_id,
                    block_id="blk_old_alpha",
                    page_id="pg_old",
                    page_index=0,
                    quote_raw=alpha,
                    quote_norm=alpha,
                    quote_hash=quote_hash(alpha),
                    bbox_json=[0.1, 0.1, 0.9, 0.2],
                    char_start=0,
                    char_end=len(alpha),
                    parser_version=old_version,
                    state="active",
                ),
                Evidence(
                    id=beta_id,
                    project_id=project_id,
                    document_id=document_id,
                    block_id="blk_old_beta",
                    page_id="pg_old",
                    page_index=0,
                    quote_raw=beta,
                    quote_norm=beta,
                    quote_hash=quote_hash(beta),
                    bbox_json=[0.1, 0.2, 0.9, 0.3],
                    char_start=len(alpha) + 1,
                    char_end=len(alpha) + 1 + len(beta),
                    parser_version=old_version,
                    state="invalid",
                    confidence="low_confidence",
                ),
            ]
        )
        session.add(
            Revision(
                id="rev_human_invalid",
                project_id=project_id,
                entity_type="evidence",
                entity_id=beta_id,
                actor="user",
                previous_json={"state": "active", "confidence": "high"},
                next_json={"state": "invalid", "confidence": "low_confidence"},
                reason="人工判定不可引用",
            )
        )
        session.add(
            PaperCard(
                id="card_old",
                project_id=project_id,
                document_id=document_id,
                artifact_version=1,
                fields_json={"problem": "old card"},
                is_current=True,
            )
        )
        session.add(
            Artifact(
                id="art_old",
                project_id=project_id,
                kind="parse",
                key=document_id,
                content_hash="c" * 64,
                validity_key="c" * 64,
                is_current=True,
                metadata_json={"pages": 1, "blocks": 2, "evidence": 1, "new_evidence": 1, "superseded": 0},
            )
        )

    with db.session() as session:
        before = documents_query.page_payload(session, document_id, 0)
        assert before["text_source"] == old_text_source, "the old parse stays readable before the reparse"

    new_alpha, new_gamma = "Alpha quote stays.", "Gamma quote is new."
    parsed = _page_payload([new_alpha, new_gamma], ["body", "body"])
    with db.session() as session:
        documents_service.persist_parse(session, settings, document_id, parsed, run_id="test-reparse")

    with db.session() as session:
        # Old evidence: the vanished active quote is superseded with a system
        # Revision; the human invalid decision stays frozen.
        old_alpha = session.get(Evidence, alpha_id)
        old_beta = session.get(Evidence, beta_id)
        assert old_alpha is not None and old_alpha.state == "superseded"
        assert old_beta is not None and old_beta.state == "invalid"
        assert old_beta.confidence == "low_confidence"
        revisions = session.execute(
            select(Revision).where(Revision.entity_id == alpha_id, Revision.actor == "system")
        ).scalars().all()
        assert any((revision.next_json or {}).get("state") == "superseded" for revision in revisions)
        assert old_beta.superseded_by is None

        # Old run, page and artifact rows are retained; only current flags move.
        old_run = session.get(ParseRun, "pr_old")
        assert old_run is not None
        assert old_run.parser_name == old_parser_name
        assert old_run.parser_version == old_version
        old_page = session.get(Page, "pg_old")
        assert old_page is not None and old_page.text_source == old_text_source
        old_blocks = session.execute(
            select(Block).where(Block.document_id == document_id, Block.id.in_(["blk_old_alpha", "blk_old_beta"]))
        ).scalars().all()
        assert len(old_blocks) == 2
        assert {block.block_type for block in old_blocks} == {None}
        assert all(block.char_start is not None and block.char_end is not None for block in old_blocks)
        old_artifact = session.get(Artifact, "art_old")
        assert old_artifact is not None
        assert old_artifact.is_current is False
        assert old_artifact.metadata_json == {"pages": 1, "blocks": 2, "evidence": 1, "new_evidence": 1, "superseded": 0}
        old_card = session.get(PaperCard, "card_old")
        assert old_card is not None and old_card.is_current is False

        runs = session.execute(select(ParseRun).where(ParseRun.document_id == document_id)).scalars().all()
        assert {run.parser_version for run in runs} == {old_version, PARSER_VERSION}
        new_run = next(run for run in runs if run.parser_version == PARSER_VERSION)
        assert new_run.parser_name == "mineru"
        assert old_alpha.id.startswith("EV-") and f"-{old_major}-0-" in old_alpha.id
        assert old_beta.id.startswith("EV-") and f"-{old_major}-0-" in old_beta.id
        new_evidence = session.execute(
            select(Evidence).where(Evidence.document_id == document_id, Evidence.state == "active")
        ).scalars().all()
        assert {row.quote_raw for row in new_evidence} == {new_alpha, new_gamma}
        assert all(f"-{PARSER_MAJOR}-0-" in row.id for row in new_evidence)
        assert all(row.parser_version == PARSER_VERSION for row in new_evidence)
        new_blocks = session.execute(
            select(Block).where(Block.document_id == document_id, Block.block_type.is_not(None))
        ).scalars().all()
        assert {block.block_type for block in new_blocks} == {"body"}

        document = session.get(Document, document_id)
        assert document is not None and document.status == "parsed"
