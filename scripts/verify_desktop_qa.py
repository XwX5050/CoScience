#!/usr/bin/env python3
"""Validate real WKWebView QA probe reports for PDF render + auto-refresh."""
from __future__ import annotations
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
QA = ROOT / "artifacts/desktop-qa"

def main() -> int:
    initial = json.loads((QA / "initial.json").read_text(encoding="utf-8"))
    after = json.loads((QA / "after.json").read_text(encoding="utf-8"))
    checks = {
        "initial_unparsed": initial.get("hasNotParsed") is True and initial.get("hasBlocks") is False,
        "after_refreshed": after.get("hasNotParsed") is False and after.get("hasBlocks") is True,
        "pdf_rendered_initial": (initial.get("canvas") or {}).get("width", 0) > 300 and (initial.get("canvas") or {}).get("nonWhite", 0) > 1000,
        "pdf_rendered_after": (after.get("canvas") or {}).get("width", 0) > 300 and (after.get("canvas") or {}).get("nonWhite", 0) > 1000,
        "no_render_error": not initial.get("hasPdfError") and not after.get("hasPdfError"),
    }
    report = {"checks": checks, "status": "passed" if all(checks.values()) else "failed", "initial": initial, "after": after}
    (ROOT / "artifacts/desktop-qa.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": report["status"], "checks": checks}, ensure_ascii=False))
    return 0 if report["status"] == "passed" else 1

if __name__ == "__main__":
    raise SystemExit(main())
