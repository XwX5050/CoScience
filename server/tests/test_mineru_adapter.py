from __future__ import annotations

from types import SimpleNamespace

import pytest
from mineru.errors import InvalidRequestError

from app.parsing.mineru_adapter import adapt_pages, parse_pdf_file, records_from_middle_page
from app.parsing.pdf_probe import PageProbe
from app.services.evidence import build_evidence_id


def _span(text: str) -> dict:
    return {"type": "text", "content": text}


def _middle(*, title: str = "Layout title", text_layer: bool = True) -> dict:
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "metadata": {
            "file_suffix": "pdf",
            "producer": {"name": "mineru", "version": "4.2.3"},
            "document": {
                "title": title,
                "authors": [],
                "created_at": "2025-01-01T00:00:00+08:00",
                "page_count": 2,
                "page_count_kind": "physical",
            },
        },
        "pages": [
            {
                "page_idx": 0,
                "blocks": [
                    {"type": "header", "bbox": [0.1, 0.02, 0.3, 0.04], "content": [_span("Repeated header")]},
                    {"type": "doc_title", "bbox": [0.1, 0.06, 0.9, 0.12], "level": 1, "content": [_span("Effects of Generic Feedback")]},
                    {"type": "text", "bbox": [0.1, 0.13, 0.5, 0.16], "content": [_span("Suzete Chiviacowsky, Ricardo Drews")]},
                    {"type": "paragraph_title", "bbox": [0.1, 0.2, 0.3, 0.23], "level": 2, "content": [_span("Methods")]},
                    {
                        "type": "text",
                        "bbox": [0.1, 0.25, 0.48, 0.5],
                        "content": [_span("Ninety-six children participated. DOI: 10.1371/journal.pone.0088989")],
                    },
                    {
                        "type": "image",
                        "bbox": [0.55, 0.25, 0.88, 0.5],
                        "content": [
                            {"type": "image_body", "bbox": [0.55, 0.25, 0.88, 0.42], "content": "", "image_base64": "not-text"},
                            {"type": "image_caption", "bbox": [0.55, 0.43, 0.88, 0.5], "content": [_span("Figure 1: Practice setup")]},
                        ],
                    },
                    {
                        "type": "table",
                        "bbox": [0.1, 0.55, 0.48, 0.75],
                        "content": [
                            {"type": "table_body", "bbox": [0.1, 0.55, 0.48, 0.68], "content": "<table><tr><td>Group</td><td>N</td></tr><tr><td>Immediate</td><td>96</td></tr></table>"},
                            {"type": "table_caption", "bbox": [0.1, 0.7, 0.48, 0.75], "content": [_span("Table 1: Participant counts")]},
                        ],
                    },
                    {"type": "ref_text", "bbox": [0.1, 0.8, 0.5, 0.9], "content": [_span("A cited reference entry")]},
                ],
            },
            {
                "page_idx": 1,
                "blocks": [
                    {
                        "type": "text",
                        "bbox": [0.1, 0.1, 0.48, 0.3],
                        "content": [_span("Second column starts here with enough words for the readable threshold.")],
                    },
                    {
                        "type": "text",
                        "bbox": [0.55, 0.1, 0.88, 0.3],
                        "content": [_span("Right column follows it with additional body text.")],
                    },
                ],
            },
        ],
        "is_full_document": True,
    }


class _FakeReader:
    def __init__(self, *, text_layer: bool = True, encrypted: bool = False) -> None:
        self.is_encrypted = encrypted
        self.metadata = {"/Title": "Filename looking title", "/CreationDate": "D:20250101000000Z"}
        self.pages = [SimpleNamespace(mediabox=SimpleNamespace(width=612.0, height=792.0)) for _ in range(2)]
        for page in self.pages:
            page.rotation = 0
            page.extract_text = lambda: "Enough text in the source layer for this page to pass the minimum threshold" if text_layer else ""
            page.get = lambda key, default=None: 0


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    pdf = tmp_path / "paper.pdf"
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)
    with pdf.open("wb") as handle:
        writer.write(handle)
    monkeypatch.setenv("MINERU_HOME", str(tmp_path / "models"))
    monkeypatch.setattr("app.parsing.mineru_adapter.PdfReader", lambda path: _FakeReader())
    monkeypatch.setattr(
        "app.parsing.mineru_adapter.probe_pdf",
        lambda path: [
            PageProbe(0, 612.0, 792.0, 0, 500, 0.0, 0, ""),
            PageProbe(1, 612.0, 792.0, 0, 500, 0.0, 0, ""),
        ],
    )
    parser = SimpleNamespace(parse=lambda path, page_range="": SimpleNamespace(to_dict=lambda: _middle()))
    monkeypatch.setattr("app.parsing.mineru_adapter.MinerUParser", lambda **kwargs: parser)
    return pdf, parser


def test_mineru_blocks_preserve_structure_and_metadata(runtime) -> None:
    pdf, parser = runtime

    result = parse_pdf_file(str(pdf))

    assert result["parser_name"] == "mineru"
    assert result["parser_version"] == "4.2.3-adapter-6"
    assert result["title"] == "Effects of Generic Feedback"
    assert result["authors"] == ["Suzete Chiviacowsky", "Ricardo Drews"]
    assert result["year"] == 2025
    assert result["doi"] == "10.1371/journal.pone.0088989"
    assert result["page_count"] == 2
    assert result["quality"] == "good"
    assert result["text_layer_ratio"] == 1.0

    blocks = result["pages"][0]["blocks"]
    by_text = {block["text"]: block for block in blocks}
    assert by_text["Repeated header"]["indexed"] is False
    assert by_text["A cited reference entry"]["indexed"] is False
    assert by_text["Figure 1: Practice setup"]["kind"] == "figure_caption"
    assert by_text["Table 1: Participant counts"]["kind"] == "table"
    table_text = next(text for text in by_text if text.startswith("Group\tN"))
    assert by_text[table_text]["kind"] == "table"
    assert table_text.splitlines() == ["Group\tN", "Immediate\t96"]
    assert by_text["Figure 1: Practice setup"]["bbox"] == [0.55, 0.43, 0.88, 0.5]
    assert by_text["Ninety-six children participated. DOI: 10.1371/journal.pone.0088989"]["section"] == "methods"
    assert all("not-text" not in block["text"] for block in blocks)
    assert [block["block_no"] for block in blocks] == list(range(len(blocks)))
    assert [block["reading_order"] for block in blocks] == list(range(len(blocks)))
    assert result["pages"][0]["text_source"] == "mineru_native"
    assert result["pages"][1]["text"].splitlines() == [
        "Second column starts here with enough words for the readable threshold.",
        "Right column follows it with additional body text.",
    ]
    assert parser.parse is not None


def test_ocr_output_is_not_misreported_as_missing_text(tmp_path, monkeypatch) -> None:
    pdf = tmp_path / "scanned.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    monkeypatch.setattr("app.parsing.mineru_adapter.PdfReader", lambda path: _FakeReader(text_layer=False))
    monkeypatch.setattr(
        "app.parsing.mineru_adapter.probe_pdf",
        lambda path: [
            PageProbe(0, 612.0, 792.0, 0, 0, 0.92, 1, ""),
            PageProbe(1, 612.0, 792.0, 0, 0, 0.92, 1, ""),
        ],
    )
    parser = SimpleNamespace(parse=lambda path, page_range="": SimpleNamespace(to_dict=lambda: _middle()))
    monkeypatch.setattr("app.parsing.mineru_adapter.MinerUParser", lambda **kwargs: parser)

    result = parse_pdf_file(str(pdf))

    assert result["quality"] == "good"
    assert result["text_layer_ratio"] == 0.0
    assert result["pages"][0]["text_source"] == "mineru_ocr"
    assert result["pages"][0]["blocks"]


def test_mineru_parser_major_separates_new_evidence_ids() -> None:
    from app.parsing.pdf import PARSER_MAJOR, PARSER_VERSION

    assert PARSER_MAJOR == 3
    assert PARSER_VERSION == "4.2.3-adapter-6"
    evidence_id = build_evidence_id("prj", "doc", 0, 3, "quote", parser_major=PARSER_MAJOR)
    assert evidence_id.startswith("EV-PRJ-DOC-3-0-3-")
    previous_major_id = build_evidence_id("prj", "doc", 0, 3, "quote", parser_major=2)
    assert evidence_id != previous_major_id
    assert previous_major_id.startswith("EV-PRJ-DOC-2-0-3-")


def test_public_entry_delegates_to_mineru(monkeypatch) -> None:
    import app.parsing.pdf as pdf_module

    expected = {"title": "from-mineru", "pages": []}
    monkeypatch.setattr("app.parsing.mineru_adapter.parse_pdf_file", lambda path: expected)
    assert pdf_module.parse_pdf_file("paper.pdf") is expected
    assert callable(pdf_module._parse_pdf_file_legacy)


def _adapt_blocks(blocks: list[dict], *, page_index: int = 0) -> list[dict]:
    records = {page_index: records_from_middle_page({"page_idx": page_index, "blocks": blocks}, page_index, 612.0, 792.0)}
    pages, _ = adapt_pages(records, page_sizes={page_index: (612.0, 792.0)}, page_routes={page_index: "native"})
    return pages[0]["blocks"]


def test_native_block_order_is_preserved() -> None:
    blocks = [
        {"type": "header", "bbox": [0.1, 0.02, 0.3, 0.04], "content": [_span("RUNNING HEADER")]},
        {"type": "text", "bbox": [0.1, 0.1, 0.48, 0.3], "content": [_span("LEFT")]},
        {"type": "text", "bbox": [0.55, 0.1, 0.9, 0.3], "content": [_span("RIGHT")]},
        {"type": "footer", "bbox": [0.1, 0.95, 0.5, 0.97], "content": [_span("Footer")]},
        {"type": "page_number", "bbox": [0.5, 0.95, 0.52, 0.97], "content": [_span("42")]},
    ]

    adapted = _adapt_blocks(blocks)

    assert [block["text"] for block in adapted] == ["RUNNING HEADER", "LEFT", "RIGHT", "Footer", "42"]


def test_furniture_is_stabilised_without_moving_body() -> None:
    blocks = [
        {"type": "text", "bbox": [0.1, 0.1, 0.48, 0.3], "content": [_span("FIRST BODY")]},
        {"type": "header", "bbox": [0.1, 0.02, 0.3, 0.04], "content": [_span("Header")]},
        {"type": "page_number", "bbox": [0.5, 0.5, 0.52, 0.52], "content": [_span("7")]},
        {"type": "text", "bbox": [0.55, 0.1, 0.9, 0.3], "content": [_span("SECOND BODY")]},
        {"type": "footer", "bbox": [0.1, 0.95, 0.5, 0.97], "content": [_span("Footer")]},
    ]

    adapted = _adapt_blocks(blocks)

    assert [block["text"] for block in adapted] == ["Header", "FIRST BODY", "SECOND BODY", "7", "Footer"]


def test_body_order_is_never_resorted() -> None:
    blocks = [
        {"type": "text", "bbox": [0.55, 0.1, 0.9, 0.3], "content": [_span("RIGHT FIRST")]},
        {"type": "text", "bbox": [0.1, 0.1, 0.48, 0.3], "content": [_span("LEFT SECOND")]},
    ]

    adapted = _adapt_blocks(blocks)

    assert [block["text"] for block in adapted] == ["RIGHT FIRST", "LEFT SECOND"]


def test_local_models_do_not_require_remote_downloads(tmp_path, monkeypatch) -> None:
    from app.parsing.mineru_adapter import _configure_mineru_home

    monkeypatch.delenv("MINERU_MODEL_SOURCE", raising=False)
    monkeypatch.delenv("MINERU_TELEMETRY_DISABLED", raising=False)
    monkeypatch.setenv("MINERU_HOME", str(tmp_path))

    _configure_mineru_home()

    import os

    assert os.environ["MINERU_MODEL_SOURCE"] == "local"
    assert os.environ["MINERU_TELEMETRY_DISABLED"] == "1"


def test_release_build_collects_the_actual_llama_backend(monkeypatch, tmp_path) -> None:
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "build_release.py"
    spec = importlib.util.spec_from_file_location("coscience_build_release_test", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    output = tmp_path / "dist" / "coscience-sidecar"
    output.mkdir(parents=True)
    previous = output / "previous.txt"
    previous.write_text("keep until the build succeeds", encoding="utf-8")
    monkeypatch.setattr(module, "SIDECAR", output / "coscience-sidecar")
    commands = []

    def fake_run(command, log_path, cwd=None) -> None:
        commands.append(command)
        assert previous.exists(), "旧产物必须在构建成功前保留"
        staged = Path(command[command.index("--distpath") + 1]) / "coscience-sidecar" / "coscience-sidecar"
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(b"new-launcher")

    monkeypatch.setattr(module, "run", fake_run)
    module.build_sidecar()

    command = commands[0]
    assert "mineru_llama_cpp" in command
    assert command[command.index("mineru_llama_cpp") - 1] == "--collect-all"
    assert "llama_cpp" not in command
    assert (output / "coscience-sidecar").read_bytes() == b"new-launcher"
    assert not previous.exists()


def test_incomplete_pdf_author_metadata_does_not_hide_coauthors(runtime, monkeypatch) -> None:
    pdf, _ = runtime
    reader = _FakeReader()
    reader.metadata["/Author"] = "Charlotte E. R. Edmunds"
    monkeypatch.setattr("app.parsing.mineru_adapter.PdfReader", lambda path: reader)
    monkeypatch.setattr(
        "app.parsing.mineru_adapter._extract_layout_metadata",
        lambda *args, **kwargs: (
            "The effect of deferring feedback on category learning",
            ["Charlotte E. R. Edmunds", "Kathryn Carpenter", "Andy J.Wills", "Fraser Milton"],
        ),
    )

    result = parse_pdf_file(str(pdf))

    assert result["authors"] == ["Charlotte E. R. Edmunds", "Kathryn Carpenter", "Andy J.Wills", "Fraser Milton"]


@pytest.mark.parametrize(
    ("account", "title", "author_line", "expected"),
    [
        (
            "Administrator",
            "大数据时代航天遥感系统的挑战和机遇",
            "王治中1,2，张庆君1，吕  科3",
            ["王治中", "张庆君", "吕科"],
        ),
        (
            "Microsoft xymen",
            "基于内容的遥感图像变化信息检索概念模型设计",
            "马彩虹1，2，关琳琳2，陈甫2，王大成3，刘建波2",
            ["马彩虹", "关琳琳", "陈甫", "王大成", "刘建波"],
        ),
    ],
)
def test_office_account_metadata_is_replaced_by_printed_cjk_authors(
    runtime, monkeypatch, account, title, author_line, expected
) -> None:
    pdf, _ = runtime
    reader = _FakeReader()
    reader.metadata["/Author"] = account
    monkeypatch.setattr("app.parsing.mineru_adapter.PdfReader", lambda path: reader)
    monkeypatch.setattr("app.parsing.mineru_adapter._extract_layout_metadata", lambda *args, **kwargs: (title, []))
    monkeypatch.setattr(
        "app.parsing.mineru_adapter._lines_from_chars",
        lambda page: [{"text": title}, {"text": author_line}, {"text": "（1. 某研究机构，北京 100000）"}],
    )

    result = parse_pdf_file(str(pdf))

    assert result["authors"] == expected


def test_mineru_title_locates_cjk_authors_when_layout_title_is_missing(runtime, monkeypatch) -> None:
    pdf, parser = runtime
    title = "全天候地表温度遥感获取进展与挑战"
    data = _middle()
    data["pages"][0]["blocks"][1]["content"] = [_span(title)]
    parser.parse = lambda path, page_range="": SimpleNamespace(to_dict=lambda: data)
    monkeypatch.setattr("app.parsing.mineru_adapter._extract_layout_metadata", lambda *args, **kwargs: ("", []))
    monkeypatch.setattr(
        "app.parsing.mineru_adapter._lines_from_chars",
        lambda page: [
            {"text": title},
            {"text": "Estimation of all-weather land surface temperature with remote sensing: Progress and challenges"},
            {"text": "丁利荣;周纪;张晓东;王韶飞;唐文彬;王子卫;马晋;艾丽皎;李明松;王伟"},
        ],
    )

    result = parse_pdf_file(str(pdf))

    assert result["authors"] == ["丁利荣", "周纪", "张晓东", "王韶飞", "唐文彬", "王子卫", "马晋", "艾丽皎", "李明松", "王伟"]


def test_office_accounts_are_not_authors() -> None:
    from app.parsing.mineru_adapter import _sanitize_authors

    assert _sanitize_authors(["Administrator", "Microsoft xymen"]) == []


def test_author_fallback_rejects_sentence_body(runtime) -> None:
    pdf, parser = runtime
    long_body = "地理大语言模型（Geo-LLM）的出现标志着AI与GIS融合的新阶段。这些模型能够理解复杂的地理查询、生成专业的地理描述，甚至进行空间推理。"
    data = _middle()
    data["pages"][0]["blocks"].insert(
        3,
        {"type": "text", "bbox": [0.1, 0.17, 0.8, 0.19], "content": [_span(long_body)]},
    )
    parser.parse = lambda path, page_range="": SimpleNamespace(to_dict=lambda: data)

    result = parse_pdf_file(str(pdf))

    assert result["authors"] == ["Suzete Chiviacowsky", "Ricardo Drews"]
    assert all("空间推理" not in author for author in result["authors"])


def _equation_block(text: str, index: int) -> dict:
    top = 0.30 + index * 0.06
    return {"type": "equation", "bbox": [0.1, top, 0.6, top + 0.04], "content": text}


def _equation_middle(equations: list[str]) -> dict:
    data = _middle()
    data["pages"][0]["blocks"] = [
        {
            "type": "text",
            "bbox": [0.1, 0.1, 0.9, 0.22],
            "content": [_span("Body text for the accepted page with enough content to remain readable.")],
        },
        *[_equation_block(text, index) for index, text in enumerate(equations)],
    ]
    data["pages"][1]["blocks"] = [
        {
            "type": "text",
            "bbox": [0.1, 0.1, 0.9, 0.3],
            "content": [_span("Second page body text with enough words to remain readable content.")],
        }
    ]
    return data


class _ScriptedParser:
    def __init__(self, tier: str, parse_mode: str, script, calls: list[tuple[str, str, str]]) -> None:
        self.tier = tier
        self.parse_mode = parse_mode
        self.script = script
        self.calls = calls

    def parse(self, path, page_range: str = ""):
        self.calls.append((self.tier, self.parse_mode, page_range))
        outcome = self.script(self.tier, self.parse_mode, page_range)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(to_dict=lambda: outcome)

    def close(self) -> None:
        return None


def _install_script(monkeypatch, script) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []

    def factory(**kwargs):
        return _ScriptedParser(kwargs["tier"], kwargs["parse_mode"], script, calls)

    monkeypatch.setattr("app.parsing.mineru_adapter.MinerUParser", factory)
    return calls


def test_partially_recovered_equations_stay_unverified_and_partial(runtime, monkeypatch) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            return _equation_middle(["", ""])
        if (tier, parse_mode) == ("basic", "txt"):
            return _equation_middle(["", "x = 1"])
        if (tier, parse_mode) == ("standard", "auto"):
            return _equation_middle(["", "x = 1", "y = 2"])
        raise AssertionError((tier, parse_mode, page_range))

    _install_script(monkeypatch, script)

    result = parse_pdf_file(str(pdf))

    page_zero = result["pages"][0]
    route = next(entry for entry in result["routing"]["pages"] if entry["page_index"] == 0)
    assert page_zero["text_source"] == "mineru_standard"
    assert route["route"] == "standard"
    assert "empty_equation_unverified" in route["reasons"]
    assert result["quality"] == "partial"
    assert sum(1 for block in page_zero["blocks"] if block["block_type"] == "equation" and not block["text"].strip()) == 1


def test_standard_success_clears_transient_escalation_failure(runtime, monkeypatch) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            return _equation_middle([""])
        if (tier, parse_mode) == ("basic", "txt"):
            return _equation_middle([""])
        if (tier, parse_mode) == ("standard", "auto"):
            return _equation_middle(["x = 1"])
        raise AssertionError((tier, parse_mode, page_range))

    _install_script(monkeypatch, script)

    result = parse_pdf_file(str(pdf))

    page_zero = result["pages"][0]
    route = next(entry for entry in result["routing"]["pages"] if entry["page_index"] == 0)
    assert page_zero["text_source"] == "mineru_standard"
    assert route["route"] == "standard"
    assert "escalation_failed" not in route["reasons"]
    assert not any(reason.endswith("_unverified") for reason in route["reasons"])
    assert result["quality"] == "good"


def test_single_group_standard_retry_reports_standard_source(runtime, monkeypatch) -> None:
    pdf, _ = runtime
    calls = _install_script(
        monkeypatch,
        lambda tier, parse_mode, page_range: (
            RuntimeError("flash engine failed") if tier == "flash" else _middle()
        ),
    )

    result = parse_pdf_file(str(pdf))

    assert result["routing"]["page_routes"] == ["standard", "standard"]
    assert [page["text_source"] for page in result["pages"]] == ["mineru_standard", "mineru_standard"]
    assert all(entry["route"] == "standard" for entry in result["routing"]["pages"])
    assert all("chunk_retry" in entry["reasons"] for entry in result["routing"]["pages"])
    assert result["routing"]["chunks"][0]["tier"] == "standard"
    assert result["quality"] == "good"
    assert any(call[:2] == ("standard", "auto") for call in calls)


def test_whole_document_standard_fallback_stops_remaining_groups(runtime, monkeypatch) -> None:
    pdf, _ = runtime
    monkeypatch.setattr(
        "app.parsing.mineru_adapter.probe_pdf",
        lambda path: [
            PageProbe(0, 612.0, 792.0, 0, 200, 0.0, 0, ""),
            PageProbe(1, 612.0, 792.0, 0, 0, 0.92, 1, ""),
        ],
    )

    def fallback_middle() -> dict:
        data = _middle()
        data["pages"][0]["blocks"] = [
            {
                "type": "text",
                "bbox": [0.1, 0.1, 0.9, 0.3],
                "content": [_span("Recovered page zero body text with enough words to stay readable.")],
            }
        ]
        data["pages"][1]["blocks"] = [
            {
                "type": "text",
                "bbox": [0.1, 0.1, 0.9, 0.3],
                "content": [_span("Recovered page one body text with enough words to stay readable.")],
            }
        ]
        return data

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            return InvalidRequestError("file_corrupted", "flash group corrupted")
        if (tier, parse_mode) == ("standard", "auto"):
            if page_range == "1":
                return InvalidRequestError("file_corrupted", "single-page retry corrupted")
            if page_range == "1-2":
                return fallback_middle()
        raise AssertionError((tier, parse_mode, page_range))

    calls = _install_script(monkeypatch, script)

    result = parse_pdf_file(str(pdf))

    assert result["routing"]["page_routes"] == ["standard", "standard"]
    assert [page["text_source"] for page in result["pages"]] == ["mineru_standard", "mineru_standard"]
    assert result["quality"] == "good"
    assert not any(call[:2] == ("basic", "auto") for call in calls), calls
    assert any(call == ("standard", "auto", "1-2") for call in calls)


def test_document_year_prefers_pdf_metadata_over_mineru(runtime, monkeypatch) -> None:
    pdf, _ = runtime
    reader = _FakeReader()
    reader.metadata = {
        "/Title": "Filename looking title",
        "/CreationDate": "D:20200101000000Z",
        "/ModDate": "D:20210101000000Z",
    }
    monkeypatch.setattr("app.parsing.mineru_adapter.PdfReader", lambda path: reader)

    result = parse_pdf_file(str(pdf))

    assert result["year"] == 2020


def test_document_year_falls_back_to_mineru_when_pdf_metadata_is_missing(runtime, monkeypatch) -> None:
    pdf, _ = runtime
    reader = _FakeReader()
    reader.metadata = {"/Title": "Filename looking title"}
    monkeypatch.setattr("app.parsing.mineru_adapter.PdfReader", lambda path: reader)

    result = parse_pdf_file(str(pdf))

    assert result["year"] == 2025


def _table_gate_middle(*, has_table: bool) -> dict:
    data = _middle()
    blocks = [
        {
            "type": "text",
            "bbox": [0.1, 0.1, 0.9, 0.22],
            "content": [_span("Body text around the table with enough readable words for this page.")],
        }
    ]
    if has_table:
        blocks.append(
            {
                "type": "table",
                "bbox": [0.1, 0.4, 0.9, 0.6],
                "content": [
                    {"type": "table_body", "bbox": [0.1, 0.4, 0.9, 0.58], "content": ""},
                    {"type": "table_caption", "bbox": [0.1, 0.58, 0.9, 0.6], "content": [_span("Table 1: Counts")]},
                ],
            }
        )
    else:
        blocks.append(
            {"type": "table_caption", "bbox": [0.1, 0.4, 0.9, 0.42], "content": [_span("Table 1: Counts")]}
        )
    data["pages"][0]["blocks"] = blocks
    data["pages"][1]["blocks"] = [
        {
            "type": "text",
            "bbox": [0.1, 0.1, 0.9, 0.3],
            "content": [_span("Second page body text with enough words to remain readable content.")],
        }
    ]
    return data


def test_unresolved_table_gate_is_reported_as_table_unverified(runtime, monkeypatch) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            return _table_gate_middle(has_table=False)
        if (tier, parse_mode) in {("basic", "txt"), ("standard", "auto")}:
            return _table_gate_middle(has_table=True)
        raise AssertionError((tier, parse_mode, page_range))

    _install_script(monkeypatch, script)

    result = parse_pdf_file(str(pdf))

    page_zero = result["pages"][0]
    route = next(entry for entry in result["routing"]["pages"] if entry["page_index"] == 0)
    assert route["route"] == "native"
    assert page_zero["text_source"] == "mineru_native"
    assert "table_unverified" in route["reasons"]
    assert not any(block["block_type"] == "table" and block["text"].strip() for block in page_zero["blocks"])
    assert result["quality"] == "partial"


def test_basic_escalation_standard_retry_reports_standard_source(runtime, monkeypatch) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            return _equation_middle([""])
        if (tier, parse_mode) == ("basic", "txt"):
            return RuntimeError("basic engine unavailable")
        if (tier, parse_mode) == ("standard", "auto"):
            return _equation_middle(["x = 1"])
        raise AssertionError((tier, parse_mode, page_range))

    calls = _install_script(monkeypatch, script)

    result = parse_pdf_file(str(pdf))

    page_zero = result["pages"][0]
    routes = {entry["page_index"]: entry for entry in result["routing"]["pages"]}
    assert page_zero["text_source"] == "mineru_standard"
    assert routes[0]["route"] == "standard"
    assert "chunk_retry" in routes[0]["reasons"]
    assert result["pages"][1]["text_source"] == "mineru_native"
    assert result["quality"] == "good"
    assert ("basic", "txt") in {call[:2] for call in calls}
    assert any(chunk["tier"] == "standard" for chunk in result["routing"]["chunks"])


def test_standard_exception_keeps_low_tier_candidate_with_unverified(runtime, monkeypatch) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            return _equation_middle([""])
        if (tier, parse_mode) == ("basic", "txt"):
            return _equation_middle([""])
        if (tier, parse_mode) == ("standard", "auto"):
            return RuntimeError("standard engine unavailable")
        raise AssertionError((tier, parse_mode, page_range))

    _install_script(monkeypatch, script)

    result = parse_pdf_file(str(pdf))

    page_zero = result["pages"][0]
    route = next(entry for entry in result["routing"]["pages"] if entry["page_index"] == 0)
    assert page_zero["text_source"] == "mineru_native"
    assert route["route"] == "native"
    assert "empty_equation_unverified" in route["reasons"]
    assert "escalation_failed" not in route["reasons"]
    assert result["quality"] == "partial"


def test_missing_page_standard_failure_marks_page_unavailable(runtime, monkeypatch) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            data = _equation_middle(["x = 1"])
            data["pages"] = data["pages"][:1]
            return data
        if (tier, parse_mode) == ("standard", "auto"):
            return RuntimeError("missing-page fallback unavailable")
        raise AssertionError((tier, parse_mode, page_range))

    _install_script(monkeypatch, script)

    result = parse_pdf_file(str(pdf))

    page_one = result["pages"][1]
    route = next(entry for entry in result["routing"]["pages"] if entry["page_index"] == 1)
    assert page_one["text_source"] == "unavailable"
    assert route["route"] == "unavailable"
    assert "page_unreadable" in route["reasons"]
    assert result["routing"]["page_routes"] == ["native", "unavailable"]
    assert result["quality"] == "partial"


def test_whole_document_standard_from_basic_escalation_handles_only_targets(runtime, monkeypatch) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            return _equation_middle([""])
        if (tier, parse_mode) == ("basic", "txt"):
            return InvalidRequestError("file_corrupted", "basic group corrupted")
        if (tier, parse_mode) == ("standard", "auto"):
            if page_range == "1":
                return InvalidRequestError("file_corrupted", "single-page retry corrupted")
            if page_range == "1-2":
                return _equation_middle(["x = 1"])
        raise AssertionError((tier, parse_mode, page_range))

    calls = _install_script(monkeypatch, script)

    result = parse_pdf_file(str(pdf))

    assert result["pages"][0]["text_source"] == "mineru_standard"
    assert result["pages"][1]["text_source"] == "mineru_native"
    assert result["routing"]["page_routes"] == ["standard", "native"]
    assert any(call == ("standard", "auto", "1-2") for call in calls)
    assert result["quality"] == "good"


@pytest.mark.parametrize(
    ("engine_error", "expected"),
    [
        (PermissionError("encrypted"), PermissionError),
        (InvalidRequestError("page_range_invalid", "bad generated range"), RuntimeError),
    ],
)
def test_standard_gate_fallback_propagates_spec_errors(runtime, monkeypatch, engine_error, expected) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            return _equation_middle([""])
        if (tier, parse_mode) == ("basic", "txt"):
            return _equation_middle([""])
        if (tier, parse_mode) == ("standard", "auto"):
            return engine_error
        raise AssertionError((tier, parse_mode, page_range))

    _install_script(monkeypatch, script)

    with pytest.raises(expected):
        parse_pdf_file(str(pdf))


@pytest.mark.parametrize(
    ("engine_error", "expected"),
    [
        (PermissionError("encrypted"), PermissionError),
        (InvalidRequestError("page_range_invalid", "bad generated range"), RuntimeError),
    ],
)
def test_missing_page_fallback_propagates_spec_errors(runtime, monkeypatch, engine_error, expected) -> None:
    pdf, _ = runtime

    def script(tier: str, parse_mode: str, page_range: str) -> dict | Exception:
        if tier == "flash":
            data = _equation_middle(["x = 1"])
            data["pages"] = data["pages"][:1]
            return data
        if (tier, parse_mode) == ("standard", "auto"):
            return engine_error
        raise AssertionError((tier, parse_mode, page_range))

    _install_script(monkeypatch, script)

    with pytest.raises(expected):
        parse_pdf_file(str(pdf))
