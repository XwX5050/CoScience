"""Final read-model isolation: evidence document/claim scope and empty groups.

Two last read-model gaps are pinned here:

* ``evidence_view`` resolved the evidence's document and its claim backlinks
  without an evidence-project scope, so a forged ``document_id`` rendered
  another project's paper metadata and a forged ``EvidenceLink`` rendered
  another project's claim id.
* ``matrix_view`` already filtered cross-project difference sides but still
  rendered a difference group whose sides were all filtered out.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    Base,
    Claim,
    DifferenceGroup,
    DifferenceSide,
    Document,
    Evidence,
    EvidenceLink,
    Matrix,
    Project,
)
from app.services.views import evidence_view, matrix_view

PROJECT_A = "prj_final_views_a"
PROJECT_B = "prj_final_views_b"
DOC_A = "doc_final_views_a"
DOC_B = "doc_final_views_b"
EXTERNAL_TITLE = "外部项目论文标题"
EXTERNAL_PAPER_NO = "P-EXT-7"
EXTERNAL_CLAIM_TEXT = "外部项目主张"


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as active:
        active.add_all(
            [
                Project(id=PROJECT_A, name="本项目"),
                Project(id=PROJECT_B, name="外部项目"),
                Document(
                    id=DOC_A,
                    project_id=PROJECT_A,
                    paper_no="P1",
                    title="本项目论文标题",
                    file_sha256="hash-final-views-a",
                    stored_path="/tmp/final-views-a.pdf",
                ),
                Document(
                    id=DOC_B,
                    project_id=PROJECT_B,
                    paper_no=EXTERNAL_PAPER_NO,
                    title=EXTERNAL_TITLE,
                    file_sha256="hash-final-views-b",
                    stored_path="/tmp/final-views-b.pdf",
                ),
            ]
        )
        active.commit()
        yield active
    engine.dispose()


def _evidence(session: Session, *, evidence_id: str = "ev_final_views", document_id: str = DOC_A) -> Evidence:
    evidence = Evidence(
        id=evidence_id,
        project_id=PROJECT_A,
        document_id=document_id,
        block_id=f"blk_{evidence_id}",
        page_id=f"pg_{evidence_id}",
        page_index=0,
        quote_raw="本项目证据引文",
        quote_norm="本项目证据引文",
        quote_hash="hash-final-views-evidence",
        bbox_json=[0.0, 0.0, 1.0, 1.0],
        char_start=0,
        char_end=6,
    )
    session.add(evidence)
    session.commit()
    return evidence


def test_evidence_view_never_renders_another_projects_document(session: Session) -> None:
    evidence = _evidence(session)
    # A forged/corrupt row: project A evidence pointing at project B's paper.
    evidence.document_id = DOC_B
    session.commit()

    view = evidence_view(session, evidence.id)

    assert view["document_id"] == ""
    assert view["title"] == ""
    assert view["paper_no"] == ""
    serialized = json.dumps(view, ensure_ascii=False)
    assert DOC_B not in serialized
    assert EXTERNAL_TITLE not in serialized
    assert EXTERNAL_PAPER_NO not in serialized


def test_evidence_view_drops_cross_project_claim_backlinks_and_keeps_legit_ones(session: Session) -> None:
    evidence = _evidence(session)
    claim_a = Claim(
        id="clm_final_views_a",
        project_id=PROJECT_A,
        document_id=DOC_A,
        kind="matrix_cell",
        ordinal=1,
        text="本项目主张",
    )
    claim_b = Claim(
        id="clm_final_views_b",
        project_id=PROJECT_B,
        document_id=DOC_B,
        kind="matrix_cell",
        ordinal=1,
        text=EXTERNAL_CLAIM_TEXT,
    )
    session.add_all([claim_a, claim_b])
    session.flush()
    session.add_all(
        [
            EvidenceLink(
                id="el_final_views_a",
                claim_id=claim_a.id,
                evidence_id=evidence.id,
                relation="supports",
                origin="user",
            ),
            EvidenceLink(
                id="el_final_views_b",
                claim_id=claim_b.id,
                evidence_id=evidence.id,
                relation="refutes_ext",
                origin="alien_origin",
            ),
        ]
    )
    session.commit()

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001, ARG001
        statements.append(statement.lower())

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        view = evidence_view(session, evidence.id)
    finally:
        event.remove(bind, "before_cursor_execute", record)

    claim_backlinks = [link for link in view["backlinks"] if link["type"] == "claim"]
    assert claim_backlinks == [{"type": "claim", "claim_id": claim_a.id, "relation": "supports", "origin": "user"}]
    serialized = json.dumps(view, ensure_ascii=False)
    assert claim_b.id not in serialized
    assert EXTERNAL_CLAIM_TEXT not in serialized
    assert "refutes_ext" not in serialized
    assert "alien_origin" not in serialized
    # Claim backlinks stay one batched query, not one query per link.
    assert sum("from evidence_links" in statement for statement in statements) == 1, statements


def test_matrix_view_drops_groups_whose_sides_are_all_cross_project(session: Session) -> None:
    matrix = Matrix(id="mtx_final_views", project_id=PROJECT_A, status="complete", is_current=True)
    session.add(matrix)
    session.flush()
    kept = DifferenceGroup(
        id="dg_final_kept",
        matrix_id=matrix.id,
        project_id=PROJECT_A,
        dimension_key="core_claim",
        relation="insufficient_evidence",
        comparability="limited",
        rationale="本项目单边差异",
    )
    mixed = DifferenceGroup(
        id="dg_final_mixed",
        matrix_id=matrix.id,
        project_id=PROJECT_A,
        dimension_key="limitation",
        relation="genuine_difference",
        comparability="comparable",
        rationale="本项目混合差异",
    )
    external = DifferenceGroup(
        id="dg_final_external",
        matrix_id=matrix.id,
        project_id=PROJECT_A,
        dimension_key="method",
        relation="genuine_difference",
        comparability="comparable",
        rationale="仅含外部项目立场",
    )
    session.add_all([kept, mixed, external])
    session.flush()
    session.add_all(
        [
            DifferenceSide(
                id="ds_final_kept",
                group_id=kept.id,
                document_id=DOC_A,
                side=1,
                position="本项目单边立场",
                evidence_ids_json=[],
            ),
            DifferenceSide(
                id="ds_final_mixed_a",
                group_id=mixed.id,
                document_id=DOC_A,
                side=1,
                position="本项目混合立场",
                evidence_ids_json=[],
            ),
            DifferenceSide(
                id="ds_final_mixed_b",
                group_id=mixed.id,
                document_id=DOC_B,
                side=2,
                position="外部项目混合立场",
                evidence_ids_json=[],
            ),
            DifferenceSide(
                id="ds_final_external",
                group_id=external.id,
                document_id=DOC_B,
                side=1,
                position="外部项目独有立场",
                evidence_ids_json=[],
            ),
        ]
    )
    session.commit()

    view = matrix_view(session, matrix.id)

    groups = {group["id"]: group for group in view["difference_groups"]}
    assert set(groups) == {kept.id, mixed.id}
    assert [side["document_id"] for side in groups[kept.id]["sides"]] == [DOC_A]
    assert [side["document_id"] for side in groups[mixed.id]["sides"]] == [DOC_A]
    serialized = json.dumps(view, ensure_ascii=False)
    assert external.id not in serialized
    assert "仅含外部项目立场" not in serialized
    assert "外部项目独有立场" not in serialized
    assert "外部项目混合立场" not in serialized
