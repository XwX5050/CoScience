from app.parsing.mineru_adapter import _block_records


def _image(body: str, caption: str) -> dict:
    return {
        "type": "image",
        "bbox": [0.05, 0.1, 0.95, 0.3],
        "content": [
            {"type": "image_caption", "bbox": [0.05, 0.09, 0.4, 0.1], "content": [{"type": "text", "content": caption}]},
            {"type": "image_body", "bbox": [0.05, 0.1, 0.95, 0.3], "content": body},
        ],
    }


def test_table_caption_image_body_becomes_table_body() -> None:
    records = _block_records(_image("Model\nSpiking Neuron Network 1 4319.86", "Table 1. Model Fit Summaries."))
    assert [record.native_type for record in records] == ["image_caption", "table_body"]
    assert "Spiking Neuron Network" in records[1].text
    assert "\n" in records[1].text


def test_non_table_image_body_is_not_promoted() -> None:
    records = _block_records(_image("a photograph of a maze with labels", "Figure 1. Maze."))
    assert [record.native_type for record in records] == ["image_caption"]


def test_numeric_figure_body_is_promoted_only_when_it_looks_like_a_table() -> None:
    body = "k 1 0 1\nRSS 27.13 28.94 28.98\nAICc 8.32 7.39 9.64"
    records = _block_records(_image(body, "Figure 4. Fitting results."))
    assert [record.native_type for record in records] == ["image_caption", "table_body"]


def test_table_html_keeps_rows_and_columns() -> None:
    block = {
        "type": "table",
        "bbox": [0.05, 0.1, 0.95, 0.3],
        "content": [
            {"type": "table_caption", "content": [{"type": "text", "content": "Table 1. Fit."}]},
            {
                "type": "table_body",
                "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>",
            },
        ],
    }
    table = next(record for record in _block_records(block) if record.native_type == "table_body")
    assert table.text == "Model\tk\nSpiking\t1"


def test_direct_parent_table_html_keeps_rows_and_columns() -> None:
    block = {
        "type": "table",
        "bbox": [0.05, 0.1, 0.95, 0.3],
        "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>",
    }
    records = _block_records(block)
    assert [record.native_type for record in records] == ["table_body"]
    assert records[0].text == "Model\tk\nSpiking\t1"


def test_long_table_chunks_keep_complete_rows_and_tabs() -> None:
    from app.parsing.mineru_adapter import _chunk_record

    rows = [f"{index}. Question text {index}\tAnswer {index}" for index in range(40)]
    html = "<table>" + "".join(
        f"<tr><td>{index}. Question text {index}</td><td>Answer {index}</td></tr>" for index in range(40)
    ) + "</table>"
    record = _block_records(
        {"type": "table", "bbox": [0.05, 0.1, 0.95, 0.9], "content": [{"type": "table_body", "content": html}]}
    )[0]
    chunks = _chunk_record(record)
    assert len(chunks) > 1
    lines = [line for chunk in chunks for line in chunk.text.splitlines() if line.strip()]
    assert lines == rows
    assert all("\t" in line for line in lines)
