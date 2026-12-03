"""Cross-module v1.1.0 integration smoke tests verifying merged features interoperate end-to-end."""

from __future__ import annotations

import base64
import errno
import gzip
import hashlib
import hmac
import json
import re
import stat
import threading
import time
import urllib
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from conftest import load_worker_symbols

from kaggle_mcp import __version__, attach, bridge, config, server
from kaggle_mcp.client import WorkerClient
from kaggle_mcp.config import ActiveSession


class _NoopPtyManager:
    def names(self) -> list[str]:
        return []

    def live_snapshot(self) -> None:
        return None

    def live_snapshots_by_session(self) -> dict[str, Any]:
        return {}

    def close_all(self) -> None:
        return None


class _RealWorkerServer:
    """In-process localhost HTTP server running actual WorkerHandler from worker_template.py."""

    def __init__(self, tmp_path: Path, *, attached: bool = True) -> None:
        self.wdir = tmp_path / "working"
        self.rdir = tmp_path / "runtime"
        self.log_dir = self.wdir / "mcp_logs"
        self.wdir.mkdir(parents=True, exist_ok=True)
        self.rdir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.token = "tok_v11_integration_secret_987654"
        self.session_id = "sess_v11_int"
        self.shutdown_event = threading.Event()

        extra: dict[str, Any] = {
            "WORKING_DIR": self.wdir,
            "TMP_DIR": self.rdir,
            "LOG_DIR": self.log_dir,
            "SESSION_ID": self.session_id,
            "WORKER_TOKEN": self.token,
            "ATTACHED": attached,
            "IDLE_TIMEOUT_SEC": 0,
            "MAX_LIFETIME_SEC": 10**9 if attached else 42000,
            "START_MONO": time.monotonic(),
            "START_WALL": time.time(),
            "SHUTDOWN_EVENT": self.shutdown_event,
            "BaseHTTPRequestHandler": BaseHTTPRequestHandler,
            "ThreadingHTTPServer": ThreadingHTTPServer,
            "base64": base64,
            "errno": errno,
            "gzip": gzip,
            "hashlib": hashlib,
            "hmac": hmac,
            "stat": stat,
            "urllib": urllib,
            "uuid": uuid,
            "query_gpus": lambda: [{"index": 0, "name": "Tesla T4", "util_pct": 12, "mem_used_mb": 512, "mem_total_mb": 15360, "temp_c": 41}],
            "query_gpu_processes": lambda: [],
            "query_tpu": lambda: None,
            "query_ram_gb": lambda: {"used_gb": 1.2, "total_gb": 16.0},
            "query_disk_gb": lambda _p: {"used_gb": 1.0, "free_gb": 15.0, "total_gb": 16.0},
            "PtyManager": _NoopPtyManager,
        }
        ns = load_worker_symbols(
            "clean_tqdm",
            "SecretsVault",
            "_SCRUBBED_SECRET_ENV_KEYS",
            "_scrubbed_child_env",
            "JobManager",
            "EventBus",
            "IdempotencyRegistry",
            "UploadConflictError",
            "PayloadTooLargeError",
            "InsufficientDiskError",
            "_nearest_existing_dir",
            "_atomic_move_file",
            "ChunkUploadManager",
            "ChunkDownloadManager",
            "_assert_no_symlink_parents",
            "safe_extract_tar",
            "safe_extract_tar_file",
            "safe_extract_zip",
            "_assert_writable_path",
            "build_tar_bytes",
            "WorkerState",
            "FastHTTPServer",
            "WorkerHandler",
            extra_globals=extra,
        )
        state = ns["WorkerState"]()
        state.uploads = ns["ChunkUploadManager"](
            uploads_dir=self.rdir / "uploads",
            max_chunk_bytes=32 * 1024 * 1024,
            max_total_bytes=19 * 1024 * 1024 * 1024,
            min_free_bytes=1024,
        )
        state.downloads = ns["ChunkDownloadManager"](
            downloads_dir=self.rdir / "downloads",
            min_free_bytes=1024,
        )
        ns["STATE"] = state
        self.state = state
        self.httpd = ns["FastHTTPServer"](("127.0.0.1", 0), ns["WorkerHandler"])
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _clear_local_kaggle_creds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure tests run without picking up developer .env or ~/.kaggle/kaggle.json."""
    for var in ("KAGGLE_USERNAME", "KAGGLE_KEY", "KAGGLE_API_TOKEN", "KAGGLE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "PROJECT_ROOT", empty_home)
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))
    monkeypatch.chdir(empty_home)


def test_cli_doctor_no_net_json_calls_real_onboarding(
    isolated_state_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`kgsh doctor --no-net --json` calls real `onboarding.run_doctor(settings=None)` cleanly without creds."""
    _clear_local_kaggle_creds(tmp_path, monkeypatch)

    server._run_cli(["doctor", "--no-net", "--json"])
    out = capsys.readouterr().out
    report = json.loads(out)

    assert report["check_network"] is False
    assert report["summary"]["total"] == 8
    checks_by_id = {c["id"]: c for c in report["checks"]}
    assert {
        "runtime",
        "credentials",
        "kaggle_api",
        "competition",
        "cloudflare",
        "github_releases",
        "tui_binary",
        "orphan_kernels",
    } <= set(checks_by_id)
    assert checks_by_id["runtime"]["status"] == "pass"
    assert checks_by_id["runtime"]["meta"]["kgsh"] == __version__
    assert checks_by_id["credentials"]["status"] == "fail"
    assert checks_by_id["cloudflare"]["status"] == "skip"


def test_attach_worker_client_and_bridge_detach_e2e(
    isolated_state_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`attach.py` + `worker_template.py` (`ATTACHED=True`) + `client.py` + `server.py` + `bridge.py` interoperate."""
    _clear_local_kaggle_creds(tmp_path, monkeypatch)

    # 1. Verify attach.py renders worker_template.py with attached=True and rpc_port=8765
    rendered = attach._render_attached_worker_code(
        session_id="sess_attach_render",
        slot="1",
        worker_token="tok_render_check",
    )
    assert "__BOOTSTRAP_CONFIG_B64__" not in rendered
    b64_match = re.search(r'BOOTSTRAP_CONFIG_B64\s*=\s*"([^"]+)"', rendered)
    assert b64_match is not None
    embedded_cfg = json.loads(base64.b64decode(b64_match.group(1)).decode("utf-8"))
    assert embedded_cfg["attached"] is True
    assert embedded_cfg["rpc_port"] == attach.ATTACH_WORKER_PORT
    assert embedded_cfg["session_id"] == "sess_attach_render"

    # 2. Spin up real WorkerHandler in ATTACHED=True mode and persist ActiveSession(attached=True)
    worker = _RealWorkerServer(tmp_path, attached=True)
    try:
        sess = ActiveSession(
            session_id=worker.session_id,
            worker_token=worker.token,
            kernel_ref="attached://kkb-production.jupyter-proxy.kaggle.net",
            state_dataset_ref="",
            tunnel_url=worker.base_url,
            slot="1",
            mode="live",
            accelerator="Tesla T4",
            status="ready",
            attached=True,
        )
        config.save_active_session(sess, slot="1")

        # 3. WorkerClient works via _load_settings_for_slot("1") even without Kaggle API credentials
        client = WorkerClient(server._load_settings_for_slot("1"), slot="1", caller="mcp")
        st = client.status()
        assert st["attached"] is True
        assert st["session_id"] == worker.session_id

        # 4. server.kaggle_status sees ATTACHED session + live worker without calling Kaggle API
        status_payload = json.loads(server.kaggle_status(slot="1"))
        assert status_payload["attached"] is True
        assert status_payload["kaggle_api_status"] == "ATTACHED"
        assert status_payload["worker_live"]["attached"] is True

        # 5. Chunked push + pull roundtrip against the real attached worker
        src_file = tmp_path / "weights.bin"
        raw_bytes = b"kgsh-v11-attached-chunk-" * 400
        src_file.write_bytes(raw_bytes)
        push_res = client.fs_push(str(src_file), str(worker.wdir), chunk_size=2048)
        assert push_res["chunked"] is True
        assert (worker.wdir / "weights.bin").read_bytes() == raw_bytes

        pull_dir = tmp_path / "pulled"
        pull_res = client.fs_pull(str(worker.wdir / "weights.bin"), str(pull_dir), chunk_size=2048)
        assert pull_res["chunked"] is True
        assert (pull_dir / "weights.bin").read_bytes() == raw_bytes

        # 6. Warm bridge actions for attached slot work without Kaggle API creds
        refresh_res = bridge.dispatch_bridge_action("refresh_endpoint", {"slot": "1"})
        assert refresh_res == {"stopped": False, "updated": False}

        down_res = bridge.dispatch_bridge_action("down", {"slot": "1"})
        assert down_res["detached"] is True
        assert down_res["shutdown_sent"] is True
        assert worker.shutdown_event.wait(timeout=2.0)
        assert config.load_active_session("1") is None
    finally:
        worker.close()


def test_cli_secret_set_list_clear_with_real_worker_vault(
    isolated_state_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`kgsh secret set/list/clear` integrates cleanly with `WorkerClient.secrets_*` & real `SecretsVault`."""
    _clear_local_kaggle_creds(tmp_path, monkeypatch)

    worker = _RealWorkerServer(tmp_path, attached=True)
    try:
        config.save_active_session(
            ActiveSession(
                session_id=worker.session_id,
                worker_token=worker.token,
                kernel_ref="attached://notebook.kaggle.net",
                tunnel_url=worker.base_url,
                slot="1",
                mode="live",
                status="ready",
                attached=True,
            ),
            slot="1",
        )

        secret_val = "hf_super_secret_v11_smoke_value_9999"
        monkeypatch.setenv("HF_TOKEN_V11_SMOKE", secret_val)

        # set via --from-env
        server._run_cli(["secret", "set", "--from-env", "HF_TOKEN_V11_SMOKE", "-s", "1"])
        set_out = capsys.readouterr().out
        assert secret_val not in set_out
        set_data = json.loads(set_out)
        assert "HF_TOKEN_V11_SMOKE" in set_data["keys"]
        assert set_data["total_count"] == 1

        # list never exposes values
        server._run_cli(["secret", "list", "-s", "1"])
        list_out = capsys.readouterr().out
        assert secret_val not in list_out
        assert json.loads(list_out)["keys"] == ["HF_TOKEN_V11_SMOKE"]

        # blocked env injection returns 403 and redacts attempted value in CLI error
        evil_val = "evil_preload_secret_777"
        with pytest.raises(RuntimeError) as exc_info:
            server._run_cli(["secret", "set", f"PYTHONBREAKPOINT={evil_val}", "-s", "1"])
        assert evil_val not in str(exc_info.value)

        # clear removes key cleanly
        server._run_cli(["secret", "clear", "HF_TOKEN_V11_SMOKE", "-s", "1"])
        clear_out = capsys.readouterr().out
        assert json.loads(clear_out)["remaining"] == 0

        server._run_cli(["secret", "list", "-s", "1"])
        assert json.loads(capsys.readouterr().out)["keys"] == []
    finally:
        worker.close()
