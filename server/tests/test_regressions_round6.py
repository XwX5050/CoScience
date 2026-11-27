"""Round-6 regressions: metadata fallback, numeric local syntax, parser cache version."""

from __future__ import annotations

import json
import pathlib

from app.parsing.pdf import PARSER_VERSION, parse_pdf_file

ROOT = pathlib.Path(__file__).resolve().parents[2]
OPEN = ROOT / "fixtures" / "open-papers"
SOURCES = json.loads((OPEN / "sources.json").read_text(encoding="utf-8"))["papers"]


def _normalise(value: str) -> str:
    return "".join(ch.lower() for ch in value if ch.isalnum())


def test_real_paper_metadata_matches_sources_baseline() -> None:
    for entry in SOURCES:
        parsed = parse_pdf_file(str(OPEN / entry["file"]))
        assert _normalise(parsed["title"]) == _normalise(entry["title"]), (entry["paper_no"], parsed["title"], entry["title"])
        assert parsed["authors"], entry["paper_no"]
        joined = _normalise(" ".join(parsed["authors"]))
        for author in entry["authors"]:
            surname = author.split()[-1]
            assert _normalise(surname) in joined, (entry["paper_no"], author, parsed["authors"])
        assert parsed["doi"] == entry["doi"], (entry["paper_no"], parsed["doi"], entry["doi"])


def test_p2_metadata_specific_values() -> None:
    parsed = parse_pdf_file(str(OPEN / "P2_generic_feedback_children.pdf"))
    assert parsed["title"] == "Effects of Generic versus Non-Generic Feedback on Motor Learning in Children"
    assert parsed["authors"] == ["Suzete Chiviacowsky", "Ricardo Drews"]
    assert parsed["doi"] == "10.1371/journal.pone.0088989"


def test_parser_version_was_bumped_and_old_parse_not_reused(client, live_server, corpus) -> None:
    from sqlalchemy import select

    from app.models import ParseRun
    from tests.conftest import wait_task

    assert PARSER_VERSION != "1.1"
    project = client.post("/api/v1/projects", json={"name": "解析版本缓存"}).json()
    imported = client.post(
        f"/api/v1/projects/{project['id']}/imports",
        files=[("files", (corpus[0].name, corpus[0].read_bytes(), "application/pdf"))],
    ).json()
    document_id = imported["files"][0]["document_id"]
    first = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": [document_id]}).json()
    wait_task(client, first["task_id"])
    with live_server["app"].state.db.session() as session:
        latest = session.execute(
            select(ParseRun).where(ParseRun.document_id == document_id).order_by(ParseRun.started_at.desc())
        ).scalars().first()
        assert latest is not None
        assert latest.parser_version == PARSER_VERSION
        # Simulate a database created by the previous parser version.
        latest.parser_version = "1.1"

    second = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": [document_id]}).json()
    task = wait_task(client, second["task_id"])
    assert task["state"] == "complete", task
    with live_server["app"].state.db.session() as session:
        runs = session.execute(select(ParseRun).where(ParseRun.document_id == document_id)).scalars().all()
    assert len(runs) >= 2
    assert any(run.parser_version == PARSER_VERSION for run in runs)


def test_numeric_rejects_local_counterexamples() -> None:
    from app.services.numeric import verify_numbers

    assert not verify_numbers(
        "DOI 10.1371/journal.pone.0088989；该研究样本为999名儿童",
        ["Participants were 96 children"],
    ).ok
    assert not verify_numbers("Effect size was (0.99)", ["effect size d = 0.42"]).ok
    assert not verify_numbers("结果为97", ["结果为96"]).ok
    # Equivalent rewrites still pass.
    assert verify_numbers("样本为96.0名", ["样本为96名"]).ok
    assert verify_numbers("比例为42%", ["the proportion was 0.42"]).ok


def test_numeric_metadata_examples_remain_ok() -> None:
    from app.services.numeric import verify_numbers

    for text in (
        "PLoS ONE 9(2): e88989. doi:10.1371/journal.pone.0088989",
        "pone.0088989 1..6",
        "Published 2014, pages 1-6, version 6.0",
        "Figure 1. Schematic overview",
        "第 2 页 2019 年",
    ):
        assert verify_numbers(text, []).ok, text


def test_dimensional_abbreviation_is_not_a_measurement() -> None:
    from app.services.numeric import verify_numbers

    assert verify_numbers("The effect of 3D stereopsis on learning 关注：Abstract", ["Abstract"]).ok
    assert not verify_numbers("样本为999名儿童", ["Participants were 96 children"]).ok
