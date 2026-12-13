from __future__ import annotations

import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "fixtures/expected/original_fidelity_golden.json"


def test_golden_is_manual_fragments_not_full_text() -> None:
    payload = json.loads(GOLDEN.read_text(encoding="utf-8"))
    p1 = payload["documents"]["P1_delayed_sparse_feedback.pdf"]
    assert p1["pages"][1]["fragments"]
    assert p1["table_cells"][0]["rows"][0] == ["Model", "k", "RSS 1", "RSS 2", "AICc 1", "AICc 2"]
    assert len(p1["table_cells"][0]["rows"]) >= 3
    assert p1["table_cells"][0]["match"] == "row"
    p6 = payload["documents"]["P6_feedback_feedforward_scoping.pdf"]
    assert p6["table_cells"][0]["match"] == "tab"
    assert len(p6["table_cells"][0]["rows"]) >= 3
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "RESEARCH ARTICLE" in serialized
    assert "/Users/" not in serialized
    assert payload["provenance"]["reviewed"] is True


def test_check_mode_passes_without_rewriting_golden() -> None:
    before = GOLDEN.read_bytes()
    result = subprocess.run(
        [sys.executable, "scripts/original_fidelity.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert GOLDEN.read_bytes() == before


import sqlite3  # noqa: E402

import pytest  # noqa: E402

sys.path.insert(0, str(ROOT))
from scripts import original_fidelity  # noqa: E402


def _fake_parsed(status: str = "passed", *, word_boundary: float = 1.0, text_recall: float = 1.0) -> dict:
    return {
        "title": "Private paper",
        "page_count": 1,
        "parser_version": "4.2.3-adapter-6",
        "pages": [{"page_index": 0, "blocks": [{"text": "body"}]}],
        "routing": {
            "fidelity": {
                "status": status,
                "score": 1.0,
                "source_pages": 1,
                "failed_pages": [],
                "reason_counts": {},
                "metrics": [
                    {
                        "page_index": 0,
                        "word_boundary": word_boundary,
                        "text_recall": text_recall,
                        "table_recall": None,
                        "table_rows": [0, 0],
                        "table_columns": [0, 0],
                        "reasons": [],
                    }
                ],
            }
        },
    }


def _private_db(tmp_path: pathlib.Path, stored_path: pathlib.Path, *, deleted_at: str | None = None) -> pathlib.Path:
    data_dir = tmp_path / "data"
    (data_dir / "projects" / "prj" / "files").mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(data_dir / "coscience.sqlite3")
    connection.execute(
        "CREATE TABLE documents (id TEXT PRIMARY KEY, project_id TEXT, stored_path TEXT, deleted_at TEXT, merged_into TEXT)"
    )
    connection.execute(
        "INSERT INTO documents VALUES (?, ?, ?, ?, ?)",
        ("doc1", "prj", str(stored_path), deleted_at, None),
    )
    connection.commit()
    connection.close()
    return data_dir


def test_output_guard_rejects_golden_and_outside_artifacts(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(original_fidelity, "ARTIFACTS", tmp_path / "artifacts")
    with pytest.raises(SystemExit):
        original_fidelity.resolve_artifacts_output(GOLDEN)
    with pytest.raises(SystemExit):
        original_fidelity.resolve_artifacts_output(tmp_path / "outside.json")
    target = tmp_path / "artifacts" / "report.json"
    assert original_fidelity.resolve_artifacts_output(target) == target.resolve()


def test_write_golden_rejects_an_extra_output_argument() -> None:
    assert original_fidelity.main(["--write-golden", "--output", "somewhere.json"]) == 2


def test_private_document_path_comes_from_the_readonly_db(tmp_path) -> None:
    stored = tmp_path / "data" / "projects" / "prj" / "files" / "doc.pdf"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(b"%PDF-1.7")
    data_dir = _private_db(tmp_path, stored)
    assert original_fidelity.readonly_document_path(data_dir, "doc1") == stored.resolve()


def test_private_document_path_rejects_escape_and_deleted_rows(tmp_path) -> None:
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.7")
    data_dir = _private_db(tmp_path, outside)
    with pytest.raises(original_fidelity.PrivatePathError):
        original_fidelity.readonly_document_path(data_dir, "doc1")

    stored = tmp_path / "data" / "projects" / "prj" / "files" / "doc.pdf"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(b"%PDF-1.7")
    deleted_dir = _private_db(tmp_path / "deleted", stored, deleted_at="2026-01-01")
    with pytest.raises(original_fidelity.PrivatePathError):
        original_fidelity.readonly_document_path(deleted_dir, "doc1")


def test_private_db_is_read_only(tmp_path) -> None:
    stored = tmp_path / "data" / "projects" / "prj" / "files" / "doc.pdf"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(b"%PDF-1.7")
    data_dir = _private_db(tmp_path, stored)
    connection = original_fidelity.open_readonly_db(data_dir)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE should_fail (value TEXT)")
    finally:
        connection.close()


def test_private_report_exit_code_follows_fidelity(tmp_path, monkeypatch) -> None:
    stored = tmp_path / "data" / "projects" / "prj" / "files" / "doc.pdf"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(b"%PDF-1.7")
    data_dir = _private_db(tmp_path, stored)
    monkeypatch.setattr(original_fidelity, "ARTIFACTS", tmp_path / "artifacts")
    (tmp_path / "artifacts").mkdir()

    monkeypatch.setattr(original_fidelity, "parse_pdf_file", lambda path: _fake_parsed("passed"))
    passed = original_fidelity.main(
        ["--document-id", "doc1", "--data-dir", str(data_dir), "--output", str(tmp_path / "artifacts" / "pass.json")]
    )
    assert passed == 0
    report = json.loads((tmp_path / "artifacts" / "pass.json").read_text(encoding="utf-8"))
    assert report["ok"] is True and report["documents"]["doc1"]["fidelity"]["status"] == "passed"

    monkeypatch.setattr(original_fidelity, "parse_pdf_file", lambda path: _fake_parsed("failed"))
    failed = original_fidelity.main(
        ["--document-id", "doc1", "--data-dir", str(data_dir), "--output", str(tmp_path / "artifacts" / "fail.json")]
    )
    assert failed == 1
    report = json.loads((tmp_path / "artifacts" / "fail.json").read_text(encoding="utf-8"))
    assert report["ok"] is False


def test_private_output_cannot_target_the_public_golden(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(original_fidelity, "ARTIFACTS", tmp_path / "artifacts")
    with pytest.raises(SystemExit):
        original_fidelity.main(["--document-id", "doc1", "--data-dir", str(tmp_path), "--output", str(GOLDEN)])


def test_check_document_enforces_every_page_gate(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        original_fidelity,
        "parse_pdf_file",
        lambda path: _fake_parsed("passed", word_boundary=0.9, text_recall=0.9),
    )
    spec = {"pages": [], "table_cells": [], "gates": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98}}
    failures = original_fidelity._check_document(tmp_path / "doc.pdf", spec)
    assert any("word_boundary" in failure for failure in failures)
    assert any("text_recall" in failure for failure in failures)


def test_plain_header_row_can_span_following_blocks() -> None:
    table = "Model\nSpiking Neuron Network 1 4319.86\nBayes 0 6449.06\nk RSS 1 RSS 2 AICc 1"
    following = "AICc 2"
    header = ["Model", "k", "RSS 1", "RSS 2", "AICc 1", "AICc 2"]
    assert original_fidelity._match_plain_row(table, following, header)
    assert not original_fidelity._match_plain_row(table, following, header + ["Missing"])


def test_check_output_cannot_target_golden_via_main() -> None:
    with pytest.raises(SystemExit):
        original_fidelity.main(["--check", "--output", str(GOLDEN)])
