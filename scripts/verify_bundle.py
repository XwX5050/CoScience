#!/usr/bin/env python3
"""Verify the .app bundle: provenance, sidecar identity and a real offline workflow."""

from __future__ import annotations

import argparse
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

from provenance import (  # noqa: E402
    ai_runtime_binary,
    ai_runtime_dir,
    read_ai_runtime_build,
    sha256_artifact,
    sha256_file,
    sidecar_binary_name,
    verify_ai_runtime,
    verify_fingerprint,
)

IS_WINDOWS = sys.platform == "win32"
APP = ROOT / "apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app"
NSIS_DIR = ROOT / "apps/desktop/src-tauri/target/release/bundle/nsis"
SIDECAR = ROOT / "dist-sidecar/coscience-sidecar" / sidecar_binary_name()
DIST_AI_RUNTIME = ai_runtime_binary(ROOT)
LOGS = ROOT / "artifacts" / "logs"
REAL_PAPER = ROOT / "fixtures/open-papers/P2_generic_feedback_children.pdf"


def scrubbed_env(extra: dict[str, str]) -> dict[str, str]:
    if IS_WINDOWS:
        base = {
            name: os.environ[name]
            for name in (
                "PATH",
                "SYSTEMROOT",
                "WINDIR",
                "COMSPEC",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
                "PATHEXT",
            )
            if name in os.environ
        }
        base.setdefault("NO_PROXY", "127.0.0.1,localhost")
        base.update(extra)
        return base
    return {"PATH": "/usr/bin:/bin", "NO_PROXY": "127.0.0.1,localhost", **extra}


def popen_kwargs() -> dict[str, object]:
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def terminate_process(process: subprocess.Popen, *, timeout: float = 5.0) -> bool:
    try:
        if IS_WINDOWS:
            process.terminate()
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except OSError:
        pass
    try:
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        try:
            if IS_WINDOWS:
                process.kill()
            else:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except OSError:
            pass
        return False


def find_windows_installer() -> pathlib.Path | None:
    if not NSIS_DIR.is_dir():
        return None
    candidates = sorted(NSIS_DIR.glob("*-setup.exe"), key=lambda item: item.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def ai_runtime_self_check(binary: pathlib.Path) -> dict:
    """Runs `--self-check` with a scrubbed environment: no key, no network."""
    env = scrubbed_env({"HOME": os.environ.get("USERPROFILE", str(binary.parent)) if IS_WINDOWS else str(binary.parent)})
    try:
        process = subprocess.run([str(binary), "--self-check"], capture_output=True, text=True, env=env, timeout=60)
    except OSError as error:
        return {"ok": False, "reason": str(error)[:300]}
    payload: dict = {}
    try:
        payload = json.loads(process.stdout.strip().splitlines()[-1]) if process.stdout.strip() else {}
    except ValueError:
        payload = {}
    return {"ok": process.returncode == 0 and payload.get("protocol_version") == 1, "exit_code": process.returncode, "payload": payload, "stderr": process.stderr.strip()[:300]}


def codesign_authority(path: pathlib.Path) -> str | None:
    process = subprocess.run(["codesign", "-dv", "--verbose=4", str(path)], capture_output=True, text=True)
    output = f"{process.stdout}\n{process.stderr}"
    for line in output.splitlines():
        if line.startswith("Authority="):
            return line.split("=", 1)[1].strip()
    return None


def nested_runtime_signing_check(binary: pathlib.Path, app: pathlib.Path) -> dict:
    """The nested runtime must carry the same non-adhoc authority as the app."""
    if sys.platform != "darwin":
        return {"ok": True, "skipped": "非 macOS"}
    if not binary.is_file():
        return {"ok": False, "problem": "缺少内嵌 AI runtime"}
    verified = subprocess.run(["codesign", "--verify", "--strict", str(binary)], capture_output=True, text=True)
    authority = codesign_authority(binary)
    app_authority = codesign_authority(app)
    ok = (
        verified.returncode == 0
        and bool(authority)
        and authority.lower() != "adhoc"
        and bool(app_authority)
        and authority == app_authority
    )
    return {
        "ok": ok,
        "verified": verified.returncode == 0,
        "authority": authority,
        "app_authority": app_authority,
        "stderr": verified.stderr.strip()[-300:],
    }


def wait_ai_health(port: int, timeout: float = 15.0) -> dict | None:
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                body = json.loads(response.read())
                if response.status == 200 and body.get("protocol_version") == 1:
                    return body
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return None


def ai_runtime_loopback_check(binary: pathlib.Path, data_dir: pathlib.Path) -> dict:
    """Starts the real runtime and exercises health + admin config + redaction."""
    import urllib.error
    import urllib.request

    port = free_port()
    token = "bundle-verify-ai-token"
    admin = "bundle-verify-ai-admin-token"
    canary_key = "sk-bundle-verify-canary"
    canary_header = "bundle-verify-header-canary"
    log = data_dir / "ai-runtime.log"
    result: dict = {}
    process = None
    with log.open("wb") as handle:
        process = subprocess.Popen(
            [str(binary)],
            env=scrubbed_env(
                {
                    "COSCIENCE_AI_PORT": str(port),
                    "COSCIENCE_AI_TOKEN": token,
                    "COSCIENCE_AI_ADMIN_TOKEN": admin,
                    "COSCIENCE_AI_LOG": "info",
                    "HOME": str(data_dir),
                }
            ),
            stdout=handle,
            stderr=handle,
            **popen_kwargs(),
        )
    try:
        health = wait_ai_health(port)
        result["health"] = health is not None
        result["protocol_version"] = (health or {}).get("protocol_version")
        if health is None:
            return result

        config = {
            "protocol_version": 1,
            "provider_profile_id": "bundle-verify",
            "protocol": "openai-chat",
            "base_url": "http://127.0.0.1:9/v1",
            "model": "bundle-verify-model",
            "models": [
                {
                    "id": "bundle-verify-model",
                    "display_name": "Bundle Verify",
                    "context_window": 128000,
                    "max_output_tokens": 4096,
                    "reasoning": False,
                    "supports_tools": True,
                    "supports_strict_schema": False,
                    "input": ["text"],
                }
            ],
            "api_key": canary_key,
            "headers": {"X-Canary": canary_header},
            "reasoning_effort": "",
            "timeouts": {"request_ms": 5000, "idle_timeout_ms": 5000, "max_retries": 0, "max_retry_delay_ms": 100},
            "previous_revision": None,
        }

        def call(method: str, path: str, headers: dict[str, str], body: dict | None = None) -> tuple[int, dict]:
            data = json.dumps(body).encode() if body is not None else None
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
            for name, value in headers.items():
                request.add_header(name, value)
            if data is not None:
                request.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, json.loads(response.read() or b"{}")
            except urllib.error.HTTPError as error:
                try:
                    return error.code, json.loads(error.read() or b"{}")
                except ValueError:
                    return error.code, {}

        status, installed = call("PUT", "/v1/config", {"X-CoScience-AI-Admin-Token": admin}, config)
        result["config_installed"] = status == 200 and bool(installed.get("revision"))
        result["revision"] = installed.get("revision")
        status, public = call("GET", "/v1/config", {"X-CoScience-AI-Admin-Token": admin})
        text = json.dumps(public, ensure_ascii=False)
        result["config_redacted"] = (
            status == 200
            and canary_key not in text
            and canary_header not in text
            and public.get("headers", {}).get("X-Canary") == "[redacted]"
            and public.get("key_configured") is True
        )
        unauthenticated, _ = call("GET", "/v1/config", {"X-CoScience-AI-Token": token})
        result["admin_token_enforced"] = unauthenticated == 403
    finally:
        if process is not None:
            result["stopped"] = terminate_process(process, timeout=5.0)
    result["log_clean"] = not any(needle in log.read_text(encoding="utf-8", errors="replace") for needle in (canary_key, canary_header)) if log.exists() else False
    result["ok"] = all(result.get(key) is True for key in ("health", "config_installed", "config_redacted", "admin_token_enforced", "stopped", "log_clean"))
    return result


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


def workflow_environment(
    *,
    data_dir: pathlib.Path,
    token: str,
    ai_port: int,
    ai_token: str,
    revision: str,
) -> dict[str, str]:
    """The sidecar environment for the real-paper bundle workflow.

    The Python Settings fields are ``ai_runtime_*`` and pydantic reads the
    ``COSCIENCE_AI_RUNTIME_*`` names. The short names remain for compatibility
    with the design/bundle tooling; both point at the same loopback runtime.
    """
    return scrubbed_env(
        {
            "COSCIENCE_TOKEN": token,
            "COSCIENCE_DATA_DIR": str(data_dir),
            "COSCIENCE_LOG_DIR": str(data_dir / "logs"),
            "COSCIENCE_VECTOR_SEARCH": "1",
            "COSCIENCE_AI_BASE_URL": f"http://127.0.0.1:{ai_port}",
            "COSCIENCE_AI_RUNTIME_BASE_URL": f"http://127.0.0.1:{ai_port}",
            "COSCIENCE_AI_TOKEN": ai_token,
            "COSCIENCE_AI_RUNTIME_TOKEN": ai_token,
            "COSCIENCE_AI_CONFIG_REVISION": revision,
            "COSCIENCE_AI_RUNTIME_CONFIG_REVISION": revision,
            "COSCIENCE_LLM_PROVIDER": "bundle-verify",
            "COSCIENCE_LLM_PROTOCOL": "openai-chat",
            "COSCIENCE_LLM_MODEL": "bundle-verify-model",
            "COSCIENCE_LLM_BASE_URL": "http://127.0.0.1:9/v1",
            "COSCIENCE_LLM_REASONING_EFFORT": "",
        }
    )


WORKFLOW_REQUIRED = (
    "workflow_executed",
    "project_created",
    "imported",
    "unparsed_ok",
    "task_ok",
    "page_text_ok",
    "summary_ok",
    "vector_ok",
)

WORKFLOW_REQUIRED_SLIM = (
    "workflow_executed",
    "project_created",
    "imported",
    "unparsed_ok",
    "annotation_ok",
    "side_chat_ok",
)


def workflow_passed(results: dict, *, models_bundled: bool = True) -> bool:
    """A started sidecar is not enough: every real workflow step must pass."""
    required = WORKFLOW_REQUIRED if models_bundled else WORKFLOW_REQUIRED_SLIM
    return all(results.get(key) is True for key in required)


def run_workflow(port: int, token: str, results: dict, *, models_bundled: bool = True) -> None:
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

    status, note = _http(
        base,
        token,
        "POST",
        f"/api/v1/documents/{document_id}/annotations",
        json.dumps({"kind": "support", "comment": "bundle smoke note", "quote": ""}).encode(),
        "application/json",
    )
    results["annotation_ok"] = status == 201 and bool(note.get("id"))

    status, side_conv = _http(
        base,
        token,
        "POST",
        f"/api/v1/documents/{document_id}/side-conversation",
        b"{}",
        "application/json",
    )
    results["side_chat_ok"] = status == 200 and side_conv.get("document_id") == document_id

    if not models_bundled:
        results["models_install_time"] = True
        results["workflow_executed"] = True
        return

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
    results["workflow_executed"] = True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-app", action="store_true", help="只验证 dist 产物 + 双 sidecar 工作流（无需 .app 打包）")
    parser.add_argument("--skip-provenance", action="store_true", help="跳过构建记录校验（仅用于未运行完整发布流水线的包内 smoke）")
    args = parser.parse_args()
    LOGS.mkdir(parents=True, exist_ok=True)
    app_sidecar = APP / "Contents/Resources/coscience-sidecar/coscience-sidecar"
    app_ai_runtime = APP / "Contents/Resources/coscience-ai-runtime" / DIST_AI_RUNTIME.name
    gui = APP / "Contents/MacOS/coscience-desktop"
    win_gui = ROOT / "apps/desktop/src-tauri/target/release/coscience-desktop.exe"
    win_installer = find_windows_installer() if IS_WINDOWS else None
    provenance = json.loads((ROOT / "artifacts/build-provenance.json").read_text(encoding="utf-8")) if (ROOT / "artifacts/build-provenance.json").exists() else {}
    models_bundled = bool(provenance.get("models_bundled", not IS_WINDOWS))

    checks: list[dict] = []
    if not args.skip_app:
        if IS_WINDOWS:
            checks.append({"check": "windows_installer_exists", "ok": bool(win_installer and win_installer.is_file()), "path": win_installer.relative_to(ROOT).as_posix() if win_installer else None})
            checks.append({"check": "windows_installer_size_limit", "ok": bool(win_installer and 0 < win_installer.stat().st_size < 2_000_000_000), "size_bytes": win_installer.stat().st_size if win_installer else 0})
            recorded_installer_sha = provenance.get("app", {}).get("installer_sha256")
            checks.append({"check": "windows_installer_sha256", "ok": bool(win_installer and (not recorded_installer_sha or sha256_file(win_installer) == recorded_installer_sha))})
            checks.append({"check": "gui_binary", "ok": win_gui.is_file(), "sha256": sha256_file(win_gui) if win_gui.is_file() else None})
        else:
            checks.append({"check": "app_exists", "ok": APP.is_dir(), "path": str(APP.relative_to(ROOT))})
            checks.append({"check": "gui_binary", "ok": gui.exists(), "sha256": sha256_file(gui) if gui.exists() else None})
            checks.append({"check": "bundled_sidecar", "ok": app_sidecar.exists(), "sha256": sha256_artifact(app_sidecar.parent) if app_sidecar.exists() else None})
            checks.append({"check": "bundled_ai_runtime", "ok": app_ai_runtime.exists(), "path": str(app_ai_runtime.relative_to(ROOT)) if app_ai_runtime.exists() else None})
    checks.append({"check": "dist_sidecar", "ok": SIDECAR.exists(), "sha256": sha256_artifact(SIDECAR.parent) if SIDECAR.exists() else None})
    checks.append({"check": "dist_ai_runtime", "ok": DIST_AI_RUNTIME.exists(), "sha256": sha256_artifact(ai_runtime_dir(ROOT)) if ai_runtime_dir(ROOT).is_dir() else None})
    checks.append({"check": "real_paper_fixture", "ok": REAL_PAPER.exists(), "path": REAL_PAPER.relative_to(ROOT).as_posix()})

    if args.skip_provenance:
        provenance_problems = []
        checks.append(
            {
                "check": "source_fingerprint",
                "ok": True,
                "skipped": True,
                "mode": "skipped",
                "note": "未校验构建记录：--skip-provenance（需要 scripts/build_release.py 完整运行才有记录）",
            }
        )
    else:
        provenance_problems = verify_ai_runtime(ROOT) if args.skip_app else verify_fingerprint(ROOT)
        checks.append(
            {
                "check": "source_fingerprint",
                "ok": not provenance_problems,
                "problems": provenance_problems,
                "mode": "ai-runtime-only" if args.skip_app else "full",
            }
        )
    model_record = provenance.get("model_assets")
    model_ok = True
    if model_record:
        import hashlib

        model_dir = ROOT / model_record["path"]
        entries = [
            {"path": path.relative_to(ROOT).as_posix(), "sha256": sha256_file(path)}
            for path in sorted(model_dir.rglob("*"))
            if path.is_file()
        ]
        model_ok = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest() == model_record.get("sha256")
    checks.append({"check": "model_assets", "ok": model_ok, "bundled": models_bundled})

    bundled_sha = sha256_artifact(app_sidecar.parent) if app_sidecar.exists() else None
    dist_sha = sha256_artifact(SIDECAR.parent) if SIDECAR.exists() else None
    if not args.skip_app and not IS_WINDOWS:
        checks.append(
            {
                "check": "sidecar_identity",
                "ok": bool(bundled_sha and dist_sha and bundled_sha == dist_sha),
                "bundled_sha256": bundled_sha,
                "dist_sha256": dist_sha,
            }
        )

    runtime_sha = sha256_artifact(ai_runtime_dir(ROOT)) if ai_runtime_dir(ROOT).is_dir() else None
    bundled_runtime_sha = sha256_artifact(app_ai_runtime.parent) if app_ai_runtime.exists() else None
    runtime_build = read_ai_runtime_build(ROOT) or {}
    if not args.skip_app and not IS_WINDOWS:
        checks.append(
            {
                "check": "ai_runtime_identity",
                "ok": bool(runtime_sha and bundled_runtime_sha and runtime_sha == bundled_runtime_sha),
                "bundled_sha256": bundled_runtime_sha,
                "dist_sha256": runtime_sha,
            }
        )
    runtime_binary = DIST_AI_RUNTIME if (args.skip_app or IS_WINDOWS) else (app_ai_runtime if app_ai_runtime.exists() else DIST_AI_RUNTIME)
    self_check = ai_runtime_self_check(runtime_binary) if runtime_binary.exists() else {"ok": False, "reason": "runtime 缺失"}
    checks.append({"check": "ai_runtime_self_check", "ok": self_check.get("ok") is True, "detail": self_check, "binary": runtime_binary.relative_to(ROOT).as_posix() if runtime_binary.exists() else None})
    runtime_probe: dict = {}
    if runtime_binary.exists() and self_check.get("ok"):
        probe_dir = pathlib.Path(tempfile.mkdtemp(prefix="coscience-runtime-probe-"))
        try:
            runtime_probe = ai_runtime_loopback_check(runtime_binary, probe_dir)
        finally:
            if runtime_probe.get("ok"):
                shutil.rmtree(probe_dir, ignore_errors=True)
    checks.append({"check": "ai_runtime_loopback", "ok": runtime_probe.get("ok") is True, "detail": runtime_probe})
    if args.skip_app or IS_WINDOWS:
        checks.append(
            {
                "check": "ai_runtime_nested_signing",
                "ok": True,
                "skipped": True,
                "note": "非 macOS .app：跳过 Apple codesign authority 校验",
            }
        )
    else:
        nested_signing = nested_runtime_signing_check(runtime_binary, APP)
        checks.append({"check": "ai_runtime_nested_signing", "ok": nested_signing.get("ok") is True, "detail": nested_signing})

    if SIDECAR.exists():
        dl_help = subprocess.run([str(SIDECAR), "--download-models", "--help"], capture_output=True, text=True, env=scrubbed_env({}), timeout=30)
        checks.append(
            {
                "check": "sidecar_download_cli",
                "ok": dl_help.returncode == 0 and "--mirror" in dl_help.stdout,
                "exit_code": dl_help.returncode,
            }
        )

    workflow: dict = {}
    ready = False
    data_dir: pathlib.Path | None = None
    process = None
    stdout_path = LOGS / "bundle-sidecar.stdout.log"
    stderr_path = LOGS / "bundle-sidecar.stderr.log"
    packaged_ok = (SIDECAR.exists() if IS_WINDOWS else (app_sidecar.exists() and bundled_sha == dist_sha))
    workflow_sidecar = SIDECAR if (IS_WINDOWS or args.skip_app) else app_sidecar
    if workflow_sidecar.exists() and REAL_PAPER.exists() and (packaged_ok or args.skip_app):
        data_dir = pathlib.Path(tempfile.mkdtemp(prefix="coscience-bundle-verify-"))
        port = free_port()
        ai_port = free_port()
        token = "bundle-verify-token"
        ai_token = "bundle-verify-ai-token"
        revision = runtime_probe.get("revision") or "cfg_bundle_verify"
        with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
            process = subprocess.Popen(
                [str(workflow_sidecar), "--port", str(port), "--data-dir", str(data_dir)],
                env=workflow_environment(
                    data_dir=data_dir,
                    ai_port=ai_port,
                    ai_token=ai_token,
                    revision=revision,
                    token=token,
                ),
                stdout=out,
                stderr=err,
                **popen_kwargs(),
            )
        ready = wait_ready(port)
        workflow["ready"] = ready
        try:
            if ready:
                run_workflow(port, token, workflow, models_bundled=models_bundled)
        except Exception as exc:  # noqa: BLE001
            workflow["error"] = str(exc)[:400]
        finally:
            if process is not None:
                terminate_process(process, timeout=10.0)
    checks.append({"check": "bundled_sidecar_ready", "ok": ready})
    checks.append(
        {
            "check": "workflow_executed",
            "ok": workflow.get("workflow_executed") is True,
            "detail": {
                "task_state": workflow.get("task_state"),
                "summary_count": workflow.get("summary_count"),
                "page_text_sample": workflow.get("page_text_sample"),
                "models_install_time": workflow.get("models_install_time"),
            },
        }
    )
    workflow_ok = workflow_passed(workflow, models_bundled=models_bundled)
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
        "app": (win_installer.relative_to(ROOT).as_posix() if win_installer else None) if IS_WINDOWS else (str(APP.relative_to(ROOT)) if not args.skip_app else None),
        "skip_app": args.skip_app,
        "skip_provenance": args.skip_provenance,
        "app_size_bytes": (win_installer.stat().st_size if win_installer else 0) if IS_WINDOWS else (sum(path.stat().st_size for path in APP.rglob("*") if path.is_file()) if (APP.is_dir() and not args.skip_app) else 0),
        "source_fingerprint": json.loads((ROOT / "artifacts/build-provenance.json").read_text())["source"]["fingerprint"]
        if (ROOT / "artifacts/build-provenance.json").exists()
        else None,
        "bundled_sidecar_sha256": bundled_sha,
        "dist_sidecar_sha256": dist_sha,
        "bundled_ai_runtime_sha256": bundled_runtime_sha,
        "dist_ai_runtime_sha256": runtime_sha,
        "ai_runtime": {
            "version": runtime_build.get("runtime_version"),
            "protocol_version": runtime_build.get("protocol_version"),
            "target": runtime_build.get("target"),
            "binary_sha256": runtime_build.get("sha256"),
            "unsigned_sha256": runtime_build.get("unsigned_sha256"),
            "signing": runtime_build.get("signing"),
        },
        "checks": checks,
        "workflow": workflow,
        "logs": {
            "stdout": str(stdout_path.relative_to(ROOT)),
            "stderr": str(stderr_path.relative_to(ROOT)),
            "temp_data_dir": str(data_dir) if data_dir is not None and not workflow_ok else None,
        },
        "status": "passed" if all(check["ok"] for check in checks if check["check"] != "signed") else "failed",
        "limitations": [
            "未进行 Apple Developer 分发签名与公证",
            "未生成 DMG",
            "未在干净机器上安装验证",
        ]
        + (["--skip-app：未验证 .app bundle 与内置 runtime"] if args.skip_app else [])
        + (["--skip-provenance：构建记录未校验"] if args.skip_provenance else []),
    }
    out = ROOT / "artifacts" / "bundle-verification.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": report["status"], "workflow": workflow_ok, "checks": [c["check"] for c in checks if not c["ok"]]}, ensure_ascii=False))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
