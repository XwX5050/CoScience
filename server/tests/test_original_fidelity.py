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
    assert p1["table_cells"][0]["rows"][0][0] == "Spiking Neuron Network"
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
