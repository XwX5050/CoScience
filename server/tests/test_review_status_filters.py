"""Clean ``not_reported`` claims are not review failures (FIDELITY37).

A model-declared not_reported field has no evidence by design; it needs review
only when it carries a verification note, a conflict, or an unverified marker.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base, Claim, Document, Project
from app.services.paper_cards import (
    CARD_FIELDS,
    _item_needs_review,
    _store_field_claims,
    _store_template_field_claims,
)


def test_clean_not_reported_does_not_need_review() -> None:
    assert not _item_needs_review({"text": "论文未报告样本量。", "statement_type": "not_reported"}, [])


def test_not_reported_conflict_needs_review() -> None:
    assert _item_needs_review({"text": "论文未报告样本量。", "statement_type": "not_reported_conflict"}, [])


def test_unverified_needs_review() -> None:
    assert _item_needs_review({"text": "样本量较大。", "statement_type": "unverified"}, [])


def test_direct_without_evidence_needs_review() -> None:
    assert _item_needs_review({"text": "样本为 96 人。", "statement_type": "direct"}, [])


def test_verification_note_needs_review() -> None:
    assert _item_needs_review(
        {"text": "论文未报告样本量。", "statement_type": "not_reported", "verification_note": "模型不确定"},
        [],
    )


@pytest.fixture()
def session() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as active:
        active.add(Project(id="p1", name="p1"))
        active.add(
            Document(
                id="d1",
                project_id="p1",
                paper_no="P1",
                title="P1",
                file_sha256="0" * 64,
                stored_path="/tmp/p1.pdf",
                page_count=1,
            )
        )
        active.flush()
        yield active
    engine.dispose()


def test_store_field_claims_keeps_clean_not_reported_status(session: Session) -> None:
    card = {field: [] for field in CARD_FIELDS}
    card["sample_and_data"] = [
        {"text": "论文未报告样本量。", "evidence_ids": [], "statement_type": "not_reported"}
    ]

    _store_field_claims(session, "p1", "d1", card, "art_1", "run_1", None)

    claim = session.execute(select(Claim).where(Claim.kind == "field")).scalars().one()
    assert claim.statement_type == "not_reported"
    assert claim.status == "not_reported"


def test_store_template_field_claims_keeps_clean_not_reported_status(session: Session) -> None:
    card = {
        "template_fields": {
            "sample": [{"text": "论文未报告样本量。", "evidence_ids": [], "statement_type": "not_reported"}]
        }
    }

    _store_template_field_claims(session, "p1", "d1", card, "art_1", "run_1", None)

    claim = session.execute(select(Claim).where(Claim.kind == "template_field")).scalars().one()
    assert claim.statement_type == "not_reported"
    assert claim.status == "not_reported"


def test_blank_text_with_evidence_needs_review_even_not_reported() -> None:
    assert _item_needs_review(
        {"text": "   ", "statement_type": "not_reported"},
        ["EV-1"],
    )


def test_store_field_claims_keeps_direct_without_evidence_review(session: Session) -> None:
    card = {field: [] for field in CARD_FIELDS}
    card["sample_and_data"] = [
        {"text": "样本为 96 人。", "evidence_ids": [], "statement_type": "direct"}
    ]

    _store_field_claims(session, "p1", "d1", card, "art_1", "run_1", None)

    claim = session.execute(select(Claim).where(Claim.kind == "field")).scalars().one()
    assert claim.statement_type == "not_reported"
    assert claim.status == "needs_review"


def test_store_field_claims_blank_not_reported_with_evidence_needs_review(session: Session) -> None:
    card = {field: [] for field in CARD_FIELDS}
    card["sample_and_data"] = [
        {"text": "   ", "evidence_ids": ["EV-1"], "statement_type": "not_reported"}
    ]

    _store_field_claims(session, "p1", "d1", card, "art_1", "run_1", None)

    claim = session.execute(select(Claim).where(Claim.kind == "field")).scalars().one()
    assert claim.status == "needs_review"


def test_store_template_field_claims_keeps_direct_without_evidence_review(session: Session) -> None:
    card = {
        "template_fields": {
            "sample": [{"text": "样本为 96 人。", "evidence_ids": [], "statement_type": "direct"}]
        }
    }

    _store_template_field_claims(session, "p1", "d1", card, "art_1", "run_1", None)

    claim = session.execute(select(Claim).where(Claim.kind == "template_field")).scalars().one()
    assert claim.statement_type == "not_reported"
    assert claim.status == "needs_review"


def test_store_template_field_claims_blank_not_reported_with_evidence_needs_review(
    session: Session,
) -> None:
    card = {
        "template_fields": {
            "sample": [{"text": "   ", "evidence_ids": ["EV-1"], "statement_type": "not_reported"}]
        }
    }

    _store_template_field_claims(session, "p1", "d1", card, "art_1", "run_1", None)

    claim = session.execute(select(Claim).where(Claim.kind == "template_field")).scalars().one()
    assert claim.status == "needs_review"
