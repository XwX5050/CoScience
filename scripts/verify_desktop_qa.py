#!/usr/bin/env python3
"""Validate real desktop QA probe reports for PDF render + auto-refresh or side-chat lifecycle."""
from __future__ import annotations

import argparse
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
QA = ROOT / "artifacts/desktop-qa"


def verify_pdf_qa() -> int:
    initial = json.loads((QA / "initial.json").read_text(encoding="utf-8"))
    after = json.loads((QA / "after.json").read_text(encoding="utf-8"))
    checks = {
        "initial_unparsed": initial.get("hasNotParsed") is True and initial.get("hasBlocks") is False,
        "after_refreshed": after.get("hasNotParsed") is False and after.get("hasBlocks") is True,
        "pdf_rendered_initial": (initial.get("canvas") or {}).get("width", 0) > 300
        and (initial.get("canvas") or {}).get("nonWhite", 0) > 1000,
        "pdf_rendered_after": (after.get("canvas") or {}).get("width", 0) > 300
        and (after.get("canvas") or {}).get("nonWhite", 0) > 1000,
        "no_render_error": not initial.get("hasPdfError") and not after.get("hasPdfError"),
    }
    report = {
        "mode": "pdf",
        "checks": checks,
        "status": "passed" if all(checks.values()) else "failed",
        "initial": initial,
        "after": after,
    }
    (ROOT / "artifacts/desktop-qa.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": report["status"], "checks": checks}, ensure_ascii=False))
    return 0 if report["status"] == "passed" else 1


def verify_side_chat_qa() -> int:
    opened = json.loads((QA / "side-chat-open.json").read_text(encoding="utf-8"))
    window = json.loads((QA / "side-chat-window.json").read_text(encoding="utf-8"))
    alive = json.loads((QA / "main-alive.json").read_text(encoding="utf-8"))
    checks = {
        "side_chat_button_clicked": opened.get("foundButton") is True,
        "side_chat_window_opened": str(window.get("label", "")).startswith("side-chat-")
        and bool(window.get("documentId"))
        and bool(window.get("conversationId"))
        and window.get("hasSideChatShell") is True
        and window.get("hasMainShell") is False,
        "sidecar_alive_after_side_close": alive.get("ready") is True
        and alive.get("processAlive") is True
        and alive.get("healthStatus") == 200,
        "main_conversation_unchanged": alive.get("conversationUnchanged") is True,
    }
    report = {
        "mode": "side-chat",
        "checks": checks,
        "status": "passed" if all(checks.values()) else "failed",
        "side_chat_open": opened,
        "side_chat_window": window,
        "main_alive": alive,
    }
    (ROOT / "artifacts/desktop-qa-side-chat.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps({"status": report["status"], "checks": checks}, ensure_ascii=False))
    return 0 if report["status"] == "passed" else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--side-chat", action="store_true", help="Verify independent side-chat desktop QA probe")
    args = parser.parse_args()
    return verify_side_chat_qa() if args.side_chat else verify_pdf_qa()


if __name__ == "__main__":
    raise SystemExit(main())
