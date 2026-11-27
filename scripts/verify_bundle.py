#!/usr/bin/env python3
"""Verify the .app bundle: provenance, sidecar identity and a real offline workflow."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from provenance import sha256_artifact, sha256_file, verify_fingerprint  # noqa: E402

APP = ROOT / "apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app"
SIDECAR = ROOT / "dist-sidecar/coscience-sidecar/coscience-sidecar"
LOGS = ROOT / "artifacts" / "logs"
REAL_PAPER = ROOT / "fixtures/open-papers/P2_generic_feedback_children.pdf"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_ready(port: int, timeout: float = 45.0) -> bool:
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=2) as response:
                body = json.loads(response.read())
                if body.get("status") == "ready":
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    return False


def _http(base: str, token: str, method: str, path: str, data: bytes | None = None, content_type: str | None = None) -> tuple[int, dict]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(base + path, data=data, method=method)
    request.add_header("X-CoScience-Token", token)
    if content_type:
        request.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            body = response.read()
            return response.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as error:
        body = error.read()
        try:
            payload = json.loads(body)
        except Exception:  # noqa: BLE001
            payload = {}
        return error.code, payload


def _multipart(field: str, filename: str, content: bytes) -> tuple[bytes, str]:
    boundary = "----coscience-bundle-verify"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    return head + content + tail, f"multipart/form-data; boundary={boundary}"


def run_workflow(port: int, token: str, results: dict) -> None:
    base = f"http://127.0.0.1:{port}"
    status, project = _http(base, token, "POST", "/api/v1/projects", json.dumps({"name": "bundle-verify", "research_direction": "反馈"}).encode(), "application/json")
    results["project_created"] = status == 201 and bool(project.get("id"))
    body, content_type = _multipart("files", REAL_PAPER.name, REAL_PAPER.read_bytes())
    status, imported = _http(base, token, "POST", f"/api/v1/projects/{project['id']}/imports", body, content_type)
    files = imported.get("files", [])
    results["imported"] = status == 200 and bool(files and files[0].get("status") == "imported")
    document_id = files[0]["document_id"]

    status, before = _http(base, token, "GET", f"/api/v1/documents/{document_id}/pages/0")
    results["unparsed_status"] = status
    results["unparsed_code"] = before.get("code")
    results["unparsed_ok"] = status == 409 and before.get("code") == "NOT_PARSED"

    status, task = _http(base, token, "POST", f"/api/v1/projects/{project['id']}/analyze", json.dumps({"document_ids": [document_id]}).encode(), "application/json")
    deadline = time.time() + 180
    detail = {}
    while time.time() < deadline:
        _, detail = _http(base, token, "GET", f"/api/v1/tasks/{task['task_id']}")
        if detail.get("state") in {"complete", "partial", "failed", "cancelled"}:
            break
        time.sleep(0.3)
    results["task_state"] = detail.get("state")
    results["task_ok"] = detail.get("state") == "complete"

    status, page = _http(base, token, "GET", f"/api/v1/documents/{document_id}/pages/0")
    results["parsed_page_status"] = status
    blocks = page.get("blocks", []) if status == 200 else []
    text = " ".join(block.get("text", "") for block in blocks)
    results["page_text_ok"] = "Effects of Generic" in text
    results["page_text_sample"] = text[:120]

    status, document = _http(base, token, "GET", f"/api/v1/documents/{document_id}")
    results["summary_count"] = len(document.get("summary", []))
    results["summary_ok"] = results["summary_count"] == 5

    status, vector = _http(base, token, "GET", f"/api/v1/evidence?project_id={project['id']}&document_id={document_id}&query=participants&limit=5")
    results["vector_ready"] = vector.get("vector_ready")
    results["vector_ok"] = vector.get("vector_ready") is True and bool(vector.get("results"))
    results["vector_reason"] = vector.get("vector_reason")


def main() -> int:
    LOGS.mkdir(parents=True, exist_ok=True)
    app_sidecar = APP / "Contents/Resources/coscience-sidecar/coscience-sidecar"
    gui = APP / "Contents/MacOS/coscience-desktop"
    checks: list[dict] = []
    checks.append({"check": "app_exists", "ok": APP.is_dir(), "path": str(APP.relative_to(ROOT))})
    checks.append({"check": "gui_binary", "ok": gui.exists(), "sha256": sha256_file(gui) if gui.exists() else None})
    checks.append({"check": "bundled_sidecar", "ok": app_sidecar.exists(), "sha256": sha256_artifact(app_sidecar.parent) if app_sidecar.exists() else None})
    checks.append({"check": "dist_sidecar", "ok": SIDECAR.exists(), "sha256": sha256_artifact(SIDECAR.parent) if SIDECAR.exists() else None})
    checks.append({"check": "real_paper_fixture", "ok": REAL_PAPER.exists(), "path": str(REAL_PAPER.relative_to(ROOT))})

    provenance_problems = verify_fingerprint(ROOT)
    checks.append({"check": "source_fingerprint", "ok": not provenance_problems, "problems": provenance_problems})
    provenance = json.loads((ROOT / "artifacts/build-provenance.json").read_text()) if (ROOT / "artifacts/build-provenance.json").exists() else {}
    model_record = provenance.get("model_assets")
    model_ok = True
    if model_record:
        import hashlib

        model_dir = ROOT / model_record["path"]
        entries = [
            {"path": str(path.relative_to(ROOT)), "sha256": sha256_file(path)}
            for path in sorted(model_dir.rglob("*"))
            if path.is_file()
        ]
        model_ok = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest() == model_record.get("sha256")
    checks.append({"check": "model_assets", "ok": model_ok})

    bundled_sha = sha256_artifact(app_sidecar.parent) if app_sidecar.exists() else None
    dist_sha = sha256_artifact(SIDECAR.parent) if SIDECAR.exists() else None
    checks.append(
        {
            "check": "sidecar_identity",
            "ok": bool(bundled_sha and dist_sha and bundled_sha == dist_sha),
            "bundled_sha256": bundled_sha,
            "dist_sha256": dist_sha,
        }
    )

    workflow: dict = {}
    ready = False
    data_dir: pathlib.Path | None = None
    process = None
    stdout_path = LOGS / "bundle-sidecar.stdout.log"
    stderr_path = LOGS / "bundle-sidecar.stderr.log"
    if app_sidecar.exists() and REAL_PAPER.exists() and bundled_sha == dist_sha and not provenance_problems:
        data_dir = pathlib.Path(tempfile.mkdtemp(prefix="coscience-bundle-verify-"))
        port = free_port()
        token = "bundle-verify-token"
        with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
            process = subprocess.Popen(
                [str(app_sidecar), "--port", str(port), "--data-dir", str(data_dir)],
                env={
                    "COSCIENCE_TOKEN": token,
                    "COSCIENCE_DATA_DIR": str(data_dir),
                    "COSCIENCE_LOG_DIR": str(data_dir / "logs"),
                    "COSCIENCE_VECTOR_SEARCH": "1",
                    "PATH": "/usr/bin:/bin",
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        ready = wait_ready(port)
        workflow["ready"] = ready
        try:
            if ready:
                run_workflow(port, token, workflow)
        except Exception as exc:  # noqa: BLE001
            workflow["error"] = str(exc)[:400]
        finally:
            if process is not None:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
    checks.append({"check": "bundled_sidecar_ready", "ok": ready})
    workflow_ok = all(
        workflow.get(key) is True
        for key in ("project_created", "imported", "unparsed_ok", "task_ok", "page_text_ok", "summary_ok", "vector_ok")
    )
    checks.append({"check": "real_paper_workflow", "ok": workflow_ok, "detail": workflow})
    sidecar_errors = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""
    checks.append({
        "check": "frozen_multiprocessing",
        "ok": "unrecognized arguments" not in sidecar_errors and "--multiprocessing-fork" not in sidecar_errors,
        "note": "PyInstaller 子进程参数必须由 freeze_support 接管",
    })
    checks.append({"check": "signed", "ok": False, "note": "未进行 Apple Developer 分发签名与公证；本地开发签名不代表可分发"})

    if data_dir is not None and workflow_ok:
        shutil.rmtree(data_dir, ignore_errors=True)
    report = {
        "app": str(APP.relative_to(ROOT)),
        "app_size_bytes": sum(path.stat().st_size for path in APP.rglob("*") if path.is_file()) if APP.is_dir() else 0,
        "source_fingerprint": json.loads((ROOT / "artifacts/build-provenance.json").read_text())["source"]["fingerprint"]
        if (ROOT / "artifacts/build-provenance.json").exists()
        else None,
        "bundled_sidecar_sha256": bundled_sha,
        "dist_sidecar_sha256": dist_sha,
        "checks": checks,
        "workflow": workflow,
        "logs": {
            "stdout": str(stdout_path.relative_to(ROOT)),
            "stderr": str(stderr_path.relative_to(ROOT)),
            "temp_data_dir": str(data_dir) if data_dir is not None and not workflow_ok else None,
        },
        "status": "passed" if all(check["ok"] for check in checks if check["check"] != "signed") else "failed",
        "limitations": ["未进行 Apple Developer 分发签名与公证", "未生成 DMG", "未在干净机器上安装验证"],
    }
    out = ROOT / "artifacts" / "bundle-verification.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": report["status"], "workflow": workflow_ok, "checks": [c["check"] for c in checks if not c["ok"]]}, ensure_ascii=False))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
