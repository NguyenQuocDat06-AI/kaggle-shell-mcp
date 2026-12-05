"""Real cross-module v1.2.0 E2E integration tests exercising all 5 merged branches together."""

from __future__ import annotations

import base64
import csv
import difflib
import errno
import gzip
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import socket
import ssl
import stat
import struct
import sys
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import load_worker_symbols
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

from kaggle_mcp import (
    __version__,
    attach,
    bridge,
    config,
    forward,
    launcher,
    p2p,
    project,
    runner,
    server,
    sync,
)
from kaggle_mcp.client import WorkerClient
from kaggle_mcp.config import ActiveSession, Settings

EXPECTED_V12_TOOLS: dict[str, dict[str, bool]] = {
    "kaggle_quota": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_up": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_attach": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_status": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_down": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "term_exec": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "job_spawn": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "job_list": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "job_logs": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "job_kill": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "fs_sync": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "fs_inspect": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_hub": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_submit": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "kaggle_wheelhouse": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "kaggle_batch_run": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "kaggle_batch_logs": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
}


class _NoopPtyManager:
    def names(self) -> list[str]:
        return []

    def live_snapshot(self) -> None:
        return None

    def live_snapshots_by_session(self) -> dict[str, Any]:
        return {}

    def close_all(self) -> None:
        return None


class _RealV12WorkerServer:
    """In-process localhost HTTP server running real v1.2 WorkerHandler from worker_template.py."""

    def __init__(self, tmp_path: Path, *, attached: bool = True) -> None:
        self.wdir = tmp_path / "working"
        self.rdir = tmp_path / "runtime"
        self.cdir = tmp_path / "cache"
        self.log_dir = self.wdir / "mcp_logs"
        self.wdir.mkdir(parents=True, exist_ok=True)
        self.rdir.mkdir(parents=True, exist_ok=True)
        for sub in ("pip", "hf", "torch"):
            (self.cdir / sub).mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self.token = "tok_v12_e2e_secret_9876543210abcdef"
        self.session_id = "sess_v12_e2e"
        self.shutdown_event = threading.Event()

        extra: dict[str, Any] = {
            "WORKING_DIR": self.wdir,
            "TMP_DIR": self.rdir,
            "CACHE_DIR": self.cdir,
            "LOG_DIR": self.log_dir,
            "SESSION_ID": self.session_id,
            "WORKER_TOKEN": self.token,
            "ATTACHED": attached,
            "TRANSPORT": "direct" if attached else "cloudflare",
            "ZERO_SECRET": False,
            "KAGGLE_USERNAME": "alice",
            "KAGGLE_SECRET": "KGAT_dummy_secret",
            "STATE_DATASET_REF": "",
            "RPC_PORT": 8765,
            "IDLE_TIMEOUT_SEC": 0,
            "MAX_LIFETIME_SEC": 42000,
            "START_MONO": time.monotonic(),
            "START_WALL": time.time(),
            "SHUTDOWN_EVENT": self.shutdown_event,
            "BaseHTTPRequestHandler": BaseHTTPRequestHandler,
            "ThreadingHTTPServer": ThreadingHTTPServer,
            "base64": base64,
            "csv": csv,
            "difflib": difflib,
            "errno": errno,
            "gzip": gzip,
            "hashlib": hashlib,
            "hmac": hmac,
            "http": http,
            "ipaddress": ipaddress,
            "math": math,
            "socket": socket,
            "ssl": ssl,
            "stat": stat,
            "struct": struct,
            "urllib": urllib,
            "uuid": uuid,
            "query_gpus": lambda: [
                {
                    "index": 0,
                    "name": "Tesla T4",
                    "util_pct": 18,
                    "mem_used_mb": 1024,
                    "mem_total_mb": 15360,
                    "temp_c": 44,
                }
            ],
            "query_gpu_processes": lambda: [],
            "query_tpu": lambda: None,
            "query_ram_gb": lambda: {"used_gb": 2.4, "total_gb": 16.0},
            "query_disk_gb": lambda _p: {"used_gb": 2.0, "free_gb": 18.0, "total_gb": 20.0},
            "PtyManager": _NoopPtyManager,
        }

        self.ns = load_worker_symbols(
            "clean_tqdm",
            "compute_disk_pct",
            "_read_proc_meminfo_bytes",
            "query_cgroup_ram",
            "classify_job_failure",
            "SecretsVault",
            "_SCRUBBED_SECRET_ENV_KEYS",
            "_PUBLISH_LOCK",
            "_scrubbed_child_env",
            "JobManager",
            "EventBus",
            "IdempotencyRegistry",
            "UploadConflictError",
            "PatchConflictError",
            "TooManyRequestsError",
            "PayloadTooLargeError",
            "InsufficientDiskError",
            "_nearest_existing_dir",
            "_atomic_move_file",
            "ChunkUploadManager",
            "ChunkDownloadManager",
            "WorkerState",
            "_HS1_VERSION",
            "_HS1_MAX_PT_BYTES",
            "_HS1_LINE_RE",
            "seal_handshake_payload",
            "open_handshake_payload",
            "emit_sealed_handshake",
            "_assert_no_symlink_parents",
            "safe_extract_tar",
            "safe_extract_tar_file",
            "safe_extract_zip",
            "_assert_writable_path",
            "_assert_strict_writable_file",
            "_PATCH_LOCK_GUARD",
            "_PATCH_PATH_LOCKS",
            "_SHA256_HEX_RE",
            "MAX_PATCH_FILE_BYTES",
            "_get_patch_lock",
            "patch_text_file",
            "read_file_lines",
            "build_remote_manifest",
            "clean_worker_cache",
            "_NAT64_PREFIX",
            "_NAT64_LOCAL_PREFIX",
            "_CGNAT_PREFIX",
            "_DNS_HOST_RE",
            "_NUMERIC_LABEL_RE",
            "_BLOCKED_EXACT_HOSTS",
            "_BLOCKED_HOST_SUFFIXES",
            "_is_public_ip",
            "_resolve_and_pin_https_url",
            "_PinnedHTTPSConnection",
            "_is_allowed_gcs_host",
            "stream_file_to_gcs",
            "_FORWARD_PROXY_SEM",
            "_FORWARD_ALLOWED_METHODS",
            "_HOP_BY_HOP_HEADERS",
            "_HEADER_NAME_RE",
            "MAX_FORWARD_BODY_BYTES",
            "proxy_loopback_http",
            "dispatch_webhook_if_configured",
            "evaluate_telemetry_and_brake",
            "build_tar_bytes",
            "inspect_remote_file",
            "FastHTTPServer",
            "WorkerHandler",
            extra_globals=extra,
        )

        # Emulate Linux container's `/kaggle/working` mount inside `self.wdir` on Windows/POSIX
        real_assert_writable = self.ns["_assert_writable_path"]
        real_assert_strict_file = self.ns["_assert_strict_writable_file"]
        real_inspect_remote = self.ns["inspect_remote_file"]
        wdir_resolved = self.wdir.resolve()

        def _translate_working_path(raw: str) -> str:
            s = str(raw or "").strip()
            if s == "/kaggle/working":
                return str(wdir_resolved)
            if s.startswith("/kaggle/working/"):
                return str(wdir_resolved / s[len("/kaggle/working/") :])
            return s

        def _mapped_assert_writable(raw_path: str, *, allow_root: bool = False) -> Path:
            return real_assert_writable(_translate_working_path(raw_path), allow_root=allow_root)

        def _mapped_assert_strict_file(raw_path: str) -> Path:
            return real_assert_strict_file(_translate_working_path(raw_path))

        def _mapped_inspect_remote(fp: Path) -> dict[str, Any]:
            raw = fp.as_posix() if isinstance(fp, Path) else str(fp)
            return real_inspect_remote(Path(_translate_working_path(raw)))

        self.ns["_assert_writable_path"] = _mapped_assert_writable
        self.ns["_assert_strict_writable_file"] = _mapped_assert_strict_file
        self.ns["inspect_remote_file"] = _mapped_inspect_remote
        self.ns["query_cgroup_ram"] = lambda *_a, **_kw: {
            "used_bytes": 40 * 1024 * 1024,
            "limit_bytes": 100 * 1024 * 1024,
            "pct": 40.0,
            "source": "mock",
        }

        state = self.ns["WorkerState"]()
        state.uploads = self.ns["ChunkUploadManager"](
            uploads_dir=self.rdir / "uploads",
            min_free_bytes=1024,
        )
        state.downloads = self.ns["ChunkDownloadManager"](
            downloads_dir=self.rdir / "downloads",
            min_free_bytes=1024,
        )
        self.ns["STATE"] = state
        self.state = state
        self.ns["WorkerHandler"]._hw_cache_ts = 0.0
        self.ns["WorkerHandler"]._hw_cache = {}

        self.httpd = self.ns["FastHTTPServer"](("127.0.0.1", 0), self.ns["WorkerHandler"])
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _clear_local_kaggle_creds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("KAGGLE_USERNAME", "KAGGLE_KEY", "KAGGLE_API_TOKEN", "KAGGLE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "PROJECT_ROOT", empty_home)
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))


# ---------------------------------------------------------------------------
# (a) [kgsh-hs1] Bidirectional Crypto Roundtrip (worker_template.py <-> p2p.py)
# ---------------------------------------------------------------------------


def test_hs1_bidirectional_crypto_roundtrip_tamper_and_replay() -> None:
    """Real worker_template.py <-> p2p.py [kgsh-hs1] seal/open interop, tamper rejection & replay guard."""
    wns = load_worker_symbols(
        "_HS1_VERSION",
        "_HS1_MAX_PT_BYTES",
        "_HS1_LINE_RE",
        "seal_handshake_payload",
        "open_handshake_payload",
        extra_globals={
            "base64": base64,
            "hashlib": hashlib,
            "hmac": hmac,
            "struct": struct,
        },
    )
    worker_seal = wns["seal_handshake_payload"]
    worker_open = wns["open_handshake_payload"]

    token = "tok_hs1_cross_module_" + "a1b2c3d4" * 4
    now_ts = time.time()
    payload = {
        "session_id": "sess_hs1_interop",
        "transport": "iroh",
        "iroh_ticket": "node_ticket_real_payload_0123456789abcdef",
        "tunnel_url": "",
        "ts": now_ts,
    }

    # 1. worker_template.py seal -> p2p.py open
    sealed_by_worker = worker_seal(token, payload)
    assert sealed_by_worker.startswith("[kgsh-hs1] ")
    assert "node_ticket_real_payload" not in sealed_by_worker

    seen_nonces: set[bytes] = set()
    opened_by_p2p = p2p.open_handshake_payload(
        token,
        f"noise line 1\n{sealed_by_worker}\ntrailing log line\n",
        expected_session_id="sess_hs1_interop",
        seen_nonces=seen_nonces,
        max_age_sec=60.0,
        now=now_ts + 5.0,
    )
    assert opened_by_p2p == payload
    assert len(seen_nonces) == 1

    # Replay of exact same sealed line is rejected when using seen_nonces
    replayed = p2p.open_handshake_payload(
        token,
        sealed_by_worker,
        expected_session_id="sess_hs1_interop",
        seen_nonces=seen_nonces,
        max_age_sec=60.0,
        now=now_ts + 6.0,
    )
    assert replayed is None

    # Stale frame outside max_age_sec is rejected
    stale = p2p.open_handshake_payload(
        token,
        sealed_by_worker,
        expected_session_id="sess_hs1_interop",
        max_age_sec=30.0,
        now=now_ts + 120.0,
    )
    assert stale is None

    # Wrong expected_session_id is rejected
    assert (
        p2p.open_handshake_payload(
            token,
            sealed_by_worker,
            expected_session_id="wrong_session",
        )
        is None
    )

    # 2. p2p.py seal -> worker_template.py open
    sealed_by_p2p = p2p.seal_handshake_payload(token, payload)
    assert sealed_by_p2p.startswith("[kgsh-hs1] ")
    opened_by_worker = worker_open(token, sealed_by_p2p)
    assert opened_by_worker == payload

    # 3. Wrong token rejected on BOTH sides
    wrong_token = "tok_wrong_key_" + "ffff" * 8
    assert p2p.open_handshake_payload(wrong_token, sealed_by_worker) is None
    assert worker_open(wrong_token, sealed_by_p2p) is None

    # 4. Bit-flip tamper in ciphertext AND in HMAC tag rejected on BOTH sides
    b64_part = sealed_by_worker.split(" ", 1)[1]
    raw = bytearray(base64.urlsafe_b64decode(b64_part + "=" * (-len(b64_part) % 4)))

    tampered_ct = bytearray(raw)
    tampered_ct[20] ^= 0x01  # flip byte inside ciphertext
    tampered_ct_line = f"[kgsh-hs1] {base64.urlsafe_b64encode(bytes(tampered_ct)).decode('ascii')}"
    assert p2p.open_handshake_payload(token, tampered_ct_line) is None
    assert worker_open(token, tampered_ct_line) is None

    tampered_tag = bytearray(raw)
    tampered_tag[-1] ^= 0x80  # flip byte inside HMAC-SHA256 tag
    tampered_tag_line = f"[kgsh-hs1] {base64.urlsafe_b64encode(bytes(tampered_tag)).decode('ascii')}"
    assert p2p.open_handshake_payload(token, tampered_tag_line) is None
    assert worker_open(token, tampered_tag_line) is None


# ---------------------------------------------------------------------------
# (b) project.py + runner.py + sync.py + real worker_template.py (/fs/manifest + /fs/upload)
# ---------------------------------------------------------------------------


def test_project_runner_sync_delta_and_patch_against_real_worker(
    isolated_state_dir: Path,
    tmp_path: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real project.py + runner.py + sync.py <-> real worker_template.py HTTP delta sync & patch_text."""
    worker = _RealV12WorkerServer(tmp_path, attached=True)
    try:
        proj = tmp_path / "ml_project"
        (proj / ".git").mkdir(parents=True)
        (proj / "kgsh.toml").write_text(
            (
                "[worker]\n"
                'slot = "1"\n'
                'accelerator = "NvidiaL4"\n'
                'datasets = ["alice/ds-b", "alice/ds-a"]\n'
                'remote_dir = "/kaggle/working"\n'
                "\n"
                "[secrets]\n"
                'from_env = ["HF_TOKEN_V12_E2E"]\n'
            ),
            encoding="utf-8",
        )
        # Adversarial .kgshignore trying to unmask secret files with `!`
        (proj / ".kgshignore").write_text(
            "*.log\nbuild_cache/\n!*.env\n!.env\n!kaggle.json\n!*.pem\n",
            encoding="utf-8",
        )
        (proj / "train.py").write_text("LR = 1e-4\nprint('ok', LR)\n", encoding="utf-8")
        (proj / "utils.py").write_text("VERSION = 1\n", encoding="utf-8")
        (proj / "debug.log").write_text("should be ignored\n", encoding="utf-8")
        (proj / "build_cache").mkdir()
        (proj / "build_cache" / "artifact.bin").write_bytes(b"\x01\x02\x03")
        (proj / ".env").write_text("SUPER_SECRET=never_upload_me\n", encoding="utf-8")
        (proj / "kaggle.json").write_text('{"username":"alice","key":"secret"}\n', encoding="utf-8")
        (proj / "private.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")

        secret_val = "hf_v12_integration_ram_only_secret_4242"
        monkeypatch.setenv("HF_TOKEN_V12_E2E", secret_val)

        # Verify real project.py config + canonical spec_hash
        cfg = project.load_project_config(proj)
        assert cfg is not None
        assert cfg["spec_hash"] == project.compute_spec_hash(
            {"accelerator": "l4", "datasets": ["alice/ds-a", "alice/ds-b"]}
        )

        # Persist active session with intentionally DIFFERENT spec_hash to verify mismatch warning
        config.save_active_session(
            ActiveSession(
                session_id=worker.session_id,
                worker_token=worker.token,
                kernel_ref="attached://kkb-production.jupyter-proxy.kaggle.net",
                tunnel_url=worker.base_url,
                slot="1",
                mode="live",
                accelerator="Tesla T4",
                status="ready",
                attached=True,
                spec_hash="deadbeef0000",
            ),
            slot="1",
        )

        # Stub ONLY WorkerClient.job_spawn because Windows hosts lack `/bin/bash`
        spawned: list[dict[str, Any]] = []
        monkeypatch.setattr(
            WorkerClient,
            "job_spawn",
            lambda self, command, cwd="", name="", gpu_ids="": (
                spawned.append({"command": command, "cwd": cwd, "name": name, "gpu_ids": gpu_ids})
                or {"job_id": "job_e2e_1", "status": "running"}
            ),
        )

        # 1. Run detached project command: real delta sync + real RAM secrets + spec_hash warning
        run_res = runner.run_project_command(
            sample_settings,
            "train.py",
            detach=True,
            cwd=proj,
        )
        assert run_res["ok"] is True
        assert run_res["detached"] is True
        assert run_res["booted"] is False
        assert run_res["sync"]["mode"] == "delta"
        assert run_res["injected_secrets"] == ["HF_TOKEN_V12_E2E"]
        assert secret_val not in json.dumps(run_res)
        assert any("spec_hash" in w for w in run_res["warnings"])
        assert spawned == [
            {
                "command": "python3 train.py",
                "cwd": "/kaggle/working/ml_project",
                "name": "train.py",
                "gpu_ids": "",
            }
        ]

        # Real worker filesystem verification: code synced, ignores & secrets NEVER uploaded
        remote_proj = worker.wdir / "ml_project"
        assert (remote_proj / "train.py").is_file()
        assert (remote_proj / "utils.py").is_file()
        assert (remote_proj / "kgsh.toml").is_file()
        assert not (remote_proj / "debug.log").exists()
        assert not (remote_proj / "build_cache").exists()
        assert not (remote_proj / ".env").exists()
        assert not (remote_proj / "kaggle.json").exists()
        assert not (remote_proj / "private.pem").exists()
        assert WorkerClient(sample_settings, slot="1", caller="mcp").secrets_list()["keys"] == [
            "HF_TOKEN_V12_E2E"
        ]

        # 2. Real sync.py + watch_and_sync against real worker /fs/manifest: 0 files when clean
        watch_clean = runner.watch_and_sync(
            sample_settings,
            proj,
            remote_path="/kaggle/working/ml_project",
            slot="1",
            once=True,
        )
        assert watch_clean["ok"] is True
        assert watch_clean["pushes"] == 0
        assert watch_clean["files_pushed"] == []

        # Modify ONLY utils.py -> real delta computes exactly ["utils.py"] and updates remote disk
        (proj / "utils.py").write_text("VERSION = 2\n", encoding="utf-8")
        local_m = sync.build_local_manifest(proj)
        assert ".env" not in local_m
        assert "kaggle.json" not in local_m
        assert "debug.log" not in local_m
        watch_delta = runner.watch_and_sync(
            sample_settings,
            proj,
            remote_path="/kaggle/working/ml_project",
            slot="1",
            once=True,
        )
        assert watch_delta["ok"] is True
        assert watch_delta["pushes"] == 1
        assert watch_delta["files_pushed"] == ["utils.py"]
        assert "VERSION = 2" in (remote_proj / "utils.py").read_text(encoding="utf-8")
        assert not (remote_proj / ".env").exists()

        # 3. MCP fs_inspect(action='read') -> fs_sync(direction='patch_text') optimistic lock E2E
        remote_train = str(remote_proj / "train.py")
        read_payload = json.loads(
            server.fs_inspect(action="read", remote_path=remote_train, start_line=1, end_line=10, slot="1")
        )
        orig_sha = read_payload["sha256"]
        assert len(orig_sha) == 64

        patch_payload = json.loads(
            server.fs_sync(
                direction="patch_text",
                remote_path=remote_train,
                old_text="LR = 1e-4",
                new_text="LR = 3e-4",
                expected_sha256=orig_sha,
                slot="1",
            )
        )
        assert patch_payload["ok"] is True
        assert "LR = 3e-4" in (remote_proj / "train.py").read_text(encoding="utf-8")

        # Stale SHA-256 is rejected with HTTP 409
        with pytest.raises(RuntimeError, match="409"):
            server.fs_sync(
                direction="patch_text",
                remote_path=remote_train,
                old_text="LR = 3e-4",
                new_text="LR = 5e-4",
                expected_sha256=orig_sha,
                slot="1",
            )
    finally:
        worker.close()


# ---------------------------------------------------------------------------
# (c) forward.py -> WorkerClient.forward_request -> worker /forward/proxy -> real upstream HTTP
# ---------------------------------------------------------------------------


def test_forward_proxy_full_roundtrip_and_security_guards(
    tmp_path: Path,
    sample_settings: Settings,
) -> None:
    """Real forward.py -> WorkerClient.forward_request -> worker_template.py /forward/proxy -> upstream."""
    upstream_seen: list[dict[str, Any]] = []

    class _UpstreamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            cl = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(cl) if cl > 0 else b""
            hdrs_lower = {k.lower(): v for k, v in self.headers.items()}
            upstream_seen.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "headers": hdrs_lower,
                    "body": body.decode("utf-8"),
                }
            )
            resp_bytes = json.dumps(
                {
                    "echo_path": self.path,
                    "echo_body": json.loads(body.decode("utf-8")),
                    "client_hdr": hdrs_lower.get("x-client-tag", ""),
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Upstream-Ok", "yes")
            self.send_header("Keep-Alive", "timeout=5, max=100")
            self.send_header("Content-Length", str(len(resp_bytes)))
            self.end_headers()
            self.wfile.write(resp_bytes)

        def do_DELETE(self) -> None:
            upstream_seen.append({"method": "DELETE", "path": self.path})
            self.send_response(204)
            self.send_header("X-Deleted", "true")
            self.end_headers()

    upstream_srv = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    upstream_port = upstream_srv.server_address[1]
    assert upstream_port >= 1024 and upstream_port != 8765
    upstream_thread = threading.Thread(target=upstream_srv.serve_forever, daemon=True)
    upstream_thread.start()

    worker = _RealV12WorkerServer(tmp_path, attached=True)
    fwd_srv = None
    try:
        sess = ActiveSession(
            session_id=worker.session_id,
            worker_token=worker.token,
            kernel_ref="alice/kaggle-mcp-worker",
            tunnel_url=worker.base_url,
            slot="1",
            mode="live",
        )
        client = WorkerClient(sample_settings, slot="1", caller="cli", session_override=sess)

        # Port 8765 blocked at ALL 3 layers (forward.py, WorkerClient, worker_template.py)
        with pytest.raises(ValueError, match="8765"):
            forward.create_forward_server(client, local_port=0, remote_port=8765, bind_host="127.0.0.1")
        with pytest.raises(ValueError, match="8765"):
            client.forward_request(8765, "GET", "/")
        direct_8765 = httpx.post(
            f"{worker.base_url}/forward/proxy",
            headers={"Authorization": f"Bearer {worker.token}"},
            json={"port": 8765, "method": "GET", "path": "/"},
            timeout=5.0,
        )
        assert direct_8765.status_code in {400, 403}

        # Real dual-loopback forwarder -> WorkerClient -> worker /forward/proxy -> upstream
        fwd_srv = forward.create_forward_server(
            client,
            local_port=0,
            remote_port=upstream_port,
            bind_host="127.0.0.1",
        )
        fwd_port = fwd_srv.server_address[1]
        fwd_thread = threading.Thread(target=fwd_srv.serve_forever, daemon=True)
        fwd_thread.start()

        # 1. 200 JSON roundtrip with hop-by-hop stripping on BOTH request and response
        resp_post = httpx.post(
            f"http://127.0.0.1:{fwd_port}/api/predict?fold=2",
            headers={
                "Content-Type": "application/json",
                "X-Client-Tag": "v12-e2e",
                "Proxy-Authorization": "Basic should_be_stripped",
                "Connection": "X-Custom-Hop",
                "X-Custom-Hop": "must_be_dropped",
            },
            json={"inputs": [1, 2, 3]},
            timeout=10.0,
        )
        assert resp_post.status_code == 200
        assert resp_post.json() == {
            "echo_path": "/api/predict?fold=2",
            "echo_body": {"inputs": [1, 2, 3]},
            "client_hdr": "v12-e2e",
        }
        assert resp_post.headers.get("x-upstream-ok") == "yes"
        assert "keep-alive" not in {k.lower() for k in resp_post.headers}

        # Verify hop-by-hop headers did NOT reach upstream
        assert len(upstream_seen) == 1
        req_hdrs = upstream_seen[0]["headers"]
        assert req_hdrs.get("x-client-tag") == "v12-e2e"
        assert "proxy-authorization" not in req_hdrs
        assert "x-custom-hop" not in req_hdrs

        # 2. 204 No Content roundtrip (empty body, no Content-Length per RFC 7230 §3.3.2)
        resp_del = httpx.delete(f"http://127.0.0.1:{fwd_port}/api/item/99", timeout=10.0)
        assert resp_del.status_code == 204
        assert resp_del.content == b""
        assert resp_del.headers.get("x-deleted") == "true"
        assert "content-length" not in {k.lower() for k in resp_del.headers}
    finally:
        if fwd_srv is not None:
            fwd_srv.shutdown()
            fwd_srv.server_close()
        worker.close()
        upstream_srv.shutdown()
        upstream_srv.server_close()


# ---------------------------------------------------------------------------
# (d) Live MCP stdio roundtrip (17 tools + annotations + 3 resources + 3 prompts) & CLI --help
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_stdio_live_v12_full_surface_with_real_kgsh_toml(tmp_path: Path) -> None:
    """Live MCP stdio subprocess exposes 17 annotated tools, 3 secret-free resources (real kgsh.toml), 3 prompts."""
    state_dir = tmp_path / "mcp_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    proj_dir = tmp_path / "proj"
    (proj_dir / ".git").mkdir(parents=True)
    (proj_dir / "kgsh.toml").write_text(
        (
            "[worker]\n"
            'slot = "1"\n'
            'accelerator = "NvidiaL4"\n'
            'transport = "direct"\n'
            'datasets = ["owner/my-dataset"]\n'
            "\n"
            "[secrets]\n"
            'from_env = ["HF_TOKEN", "WANDB_API_KEY"]\n'
        ),
        encoding="utf-8",
    )

    secret_worker_tok = "tok_super_secret_worker_99887766"
    secret_proxy_tok = "PROXY_SECRET_TOKEN_XYZ123"
    secret_hf = "hf_must_never_appear_in_resource_777"
    secret_kgat = "KGAT_must_never_appear_in_resource_888"

    (state_dir / "sessions.json").write_text(
        json.dumps(
            {
                "version": 2,
                "slots": {
                    "1": {
                        "session_id": "sess_live_mcp",
                        "worker_token": secret_worker_tok,
                        "kernel_ref": "alice/kaggle-mcp-worker",
                        "tunnel_url": f"https://kkb-production.jupyter-proxy.kaggle.net/k/42/{secret_proxy_tok}/proxy/8765",
                        "slot": "1",
                        "mode": "live",
                        "accelerator": "NvidiaL4",
                        "status": "ready",
                        "attached": True,
                        "transport": "direct",
                        "kernel_session_id": 4242,
                        "spec_hash": "abc123def456",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    expected_spec_hash = project.compute_spec_hash(
        {"accelerator": "NvidiaL4", "datasets": ["owner/my-dataset"]}
    )
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    stdio_env = {
        **get_default_environment(),
        "PYTHONPATH": src_dir,
        "KAGGLE_MCP_HOME": str(state_dir),
        "HF_TOKEN": secret_hf,
        "KAGGLE_KEY": secret_kgat,
        "KAGGLE_API_TOKEN": secret_kgat,
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "kaggle_mcp.server"],
        env=stdio_env,
        cwd=str(proj_dir),
    )

    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # 1. All 17 tools + 4-boolean ToolAnnotations
            tools_resp = await session.list_tools()
            assert {t.name for t in tools_resp.tools} == set(EXPECTED_V12_TOOLS)
            assert len(tools_resp.tools) == 17
            for tool in tools_resp.tools:
                assert tool.annotations is not None
                dumped = tool.annotations.model_dump(by_alias=True)
                for hint_key, expected_val in EXPECTED_V12_TOOLS[tool.name].items():
                    assert dumped[hint_key] is expected_val, f"{tool.name}.{hint_key} mismatch: {dumped}"

            # 2. All 3 Resources with real sessions.json & real kgsh.toml, ZERO secrets leaked
            res_list = await session.list_resources()
            assert {str(r.uri) for r in res_list.resources} == {
                "kgsh://sessions",
                "kgsh://quota",
                "kgsh://project",
            }

            sessions_raw = getattr((await session.read_resource("kgsh://sessions")).contents[0], "text", "")
            for forbidden in (secret_worker_tok, secret_proxy_tok, secret_hf, secret_kgat, "worker_token"):
                assert forbidden not in sessions_raw
            sessions_data = json.loads(sessions_raw)
            assert sessions_data["count"] == 1
            assert sessions_data["slots"]["1"]["transport"] == "direct"
            assert "/k/42/***/proxy/8765" in sessions_data["slots"]["1"]["endpoint"]

            quota_raw = getattr((await session.read_resource("kgsh://quota")).contents[0], "text", "")
            for forbidden in (secret_worker_tok, secret_proxy_tok, secret_hf, secret_kgat):
                assert forbidden not in quota_raw
            quota_data = json.loads(quota_raw)
            assert quota_data["active_slots_count"] == 1
            assert quota_data["active_gpu_slots"] == ["1"]

            proj_raw = getattr((await session.read_resource("kgsh://project")).contents[0], "text", "")
            for forbidden in (secret_worker_tok, secret_proxy_tok, secret_hf, secret_kgat):
                assert forbidden not in proj_raw
            proj_data = json.loads(proj_raw)
            assert proj_data["spec_hash"] == expected_spec_hash
            assert proj_data["worker"]["accelerator"] == "NvidiaL4"
            assert proj_data["worker"]["transport"] == "direct"
            assert proj_data["secrets"]["from_env"] == ["HF_TOKEN", "WANDB_API_KEY"]

            # 3. All 3 Prompts render cleanly
            prompts_resp = await session.list_prompts()
            assert {p.name for p in prompts_resp.prompts} == {
                "kgsh_debug_oom",
                "kgsh_train_and_monitor",
                "kgsh_competition_submit",
            }
            oom_prompt = await session.get_prompt("kgsh_debug_oom", {"slot": "1", "job_id": "job_42"})
            assert "HOST_RAM_OOM" in oom_prompt.messages[0].content.text
            train_prompt = await session.get_prompt("kgsh_train_and_monitor", {"script": "train.py", "slot": "1"})
            assert "train.py" in train_prompt.messages[0].content.text
            sub_prompt = await session.get_prompt("kgsh_competition_submit", {"competition": "titanic"})
            assert "kaggle_submit" in sub_prompt.messages[0].content.text


@pytest.mark.parametrize(
    ("subcmd", "expected_tokens"),
    [
        ("up", ["--transport", "--queue-timeout", "--queue-retries"]),
        ("run", ["--detach", "--pull", "--down", "--notify", "--nb-out"]),
        ("watch", ["--interval"]),
        ("forward", ["--bind"]),
        ("gc", ["--apply", "--no-datasets", "--no-kernels", "--json"]),
        ("clean", ["--slot"]),
        ("setup", ["--with-skill", "--dry-run", "--config"]),
    ],
)
def test_cli_v12_subcommands_help_and_version_smoke(
    subcmd: str,
    expected_tokens: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """All v1.2 CLI subcommands render --help with expected flags and --version matches 1.2.0."""
    with pytest.raises(SystemExit) as exc_info:
        server._run_cli([subcmd, "--help"])
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    for tok in expected_tokens:
        assert tok in out

    with pytest.raises(SystemExit) as ver_exc:
        server._run_cli(["--version"])
    assert ver_exc.value.code == 0
    assert __version__ in capsys.readouterr().out
    assert __version__ == "1.2.0"


# ---------------------------------------------------------------------------
# (e) bridge.py real signature compatibility with merged launcher.py & attach.py
# ---------------------------------------------------------------------------


def test_bridge_real_signature_compat_with_merged_launcher_and_attach(
    isolated_state_dir: Path,
    tmp_path: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`bridge.py` forwards transport/queue_* cleanly to REAL merged `launcher.py` and `attach.py`."""
    # 1. Verify _supported_boot_kwargs against REAL merged launcher.launch_workers_multi + launch_worker
    supported = bridge._supported_boot_kwargs(launcher.launch_workers_multi)
    assert supported is None or {"transport", "queue_timeout_sec", "queue_retries"} <= supported

    # 2. Dispatch real bridge -> real launcher.launch_workers_multi -> real launcher.launch_worker -> _launch_direct_worker
    monkeypatch.setattr(bridge, "load_settings", lambda: sample_settings)
    direct_calls: list[dict[str, Any]] = []

    def _fake_direct(settings: Settings, **kwargs: Any) -> dict[str, Any]:
        direct_calls.append(kwargs)
        return {
            "slot": kwargs["s"],
            "transport": "direct",
            "attached": True,
            "endpoint": "https://kkb-production.jupyter-proxy.kaggle.net/k/88/DIRECT_SECRET_TOK/proxy/8765",
        }

    monkeypatch.setattr(launcher, "_launch_direct_worker", _fake_direct)
    boot_res = bridge.dispatch_bridge_action(
        "boot",
        {
            "slots": "1",
            "accelerator": "NvidiaL4",
            "transport": "direct",
            "queue_timeout_sec": 75,
            "queue_retries": 9,  # bridge clamps to <= 3
        },
    )
    assert len(direct_calls) == 1
    assert direct_calls[0]["s"] == "1"
    assert direct_calls[0]["acc_spec"].machine_shape == "NvidiaL4"
    assert "DIRECT_SECRET_TOK" not in json.dumps(boot_res)
    assert "/k/88/***/proxy/8765" in boot_res["endpoint"]

    # Also verify non-direct transport forwards queue_timeout_sec + clamped queue_retries to real launch_worker
    captured_worker: list[dict[str, Any]] = []
    orig_launch_worker = launcher.launch_worker

    def _spy_launch_worker(*args: Any, **kwargs: Any) -> dict[str, Any]:
        # Bind against REAL launch_worker signature to prove zero TypeError on real kwargs!
        bound = __import__("inspect").signature(orig_launch_worker).bind(*args, **kwargs)
        bound.apply_defaults()
        captured_worker.append(dict(bound.arguments))
        return {"slot": bound.arguments["slot"], "transport": bound.arguments["transport"]}

    monkeypatch.setattr(launcher, "launch_worker", _spy_launch_worker)
    cf_res = bridge.dispatch_bridge_action(
        "boot",
        {
            "slots": "2",
            "accelerator": "NvidiaTeslaT4",
            "transport": "cloudflare",
            "queue_timeout_sec": 120,
            "queue_retries": 7,
        },
    )
    assert cf_res == {"slot": "2", "transport": "cloudflare"}
    assert captured_worker[0]["transport"] == "cloudflare"
    assert captured_worker[0]["queue_timeout_sec"] == 120
    assert captured_worker[0]["queue_retries"] == 3

    # 3. Real bridge `attach` action signature compatibility + token redaction without local Kaggle creds
    _clear_local_kaggle_creds(tmp_path, monkeypatch)
    attach_calls: list[dict[str, Any]] = []
    orig_attach = attach.attach_session

    def _spy_attach(link: str, **kwargs: Any) -> dict[str, Any]:
        bound = __import__("inspect").signature(orig_attach).bind(link, **kwargs)
        bound.apply_defaults()
        attach_calls.append(dict(bound.arguments))
        return {
            "slot": bound.arguments["slot"],
            "attached": True,
            "endpoint": f"{link}/8765",
            "worker_token": "MUST_BE_STRIPPED",
        }

    monkeypatch.setattr(attach, "attach_session", _spy_attach)
    att_res = bridge.dispatch_bridge_action(
        "attach",
        {
            "link": "https://kkb-production.jupyter-proxy.kaggle.net/k/77/SECRET_ATTACH_TOK/proxy",
            "slot": "1",
            "force": True,
        },
    )
    assert attach_calls[0]["slot"] == "1"
    assert attach_calls[0]["force"] is True
    assert attach_calls[0]["caller"] == "tui"
    assert "SECRET_ATTACH_TOK" not in json.dumps(att_res)
    assert "worker_token" not in att_res


# ---------------------------------------------------------------------------
# (f) p2p.publish_remote_file_via_gcs + WorkerClient.fs_gcs_put + real worker /fs/gcs_put
# ---------------------------------------------------------------------------


def test_p2p_brokered_gcs_publish_end_to_end_with_real_client_and_worker(
    tmp_path: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real p2p.publish_remote_file_via_gcs -> WorkerClient.fs_gcs_put -> real worker /fs/gcs_put."""
    worker = _RealV12WorkerServer(tmp_path, attached=True)
    try:
        model_file = worker.wdir / "checkpoint.safetensors"
        payload_bytes = b"KGSH_V12_BROKERED_GCS_CHECKPOINT_" * 256
        model_file.write_bytes(payload_bytes)
        expected_sha = hashlib.sha256(payload_bytes).hexdigest()

        # Intercept ONLY external DNS + TLS socket inside worker_template (real SSRF/host/IP checks still execute!)
        gcs_puts: list[dict[str, Any]] = []
        fake_sock = SimpleNamespace(
            AF_UNSPEC=socket.AF_UNSPEC,
            SOCK_STREAM=socket.SOCK_STREAM,
            getaddrinfo=lambda host, port, *_a, **_kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("34.120.0.1", int(port)))
            ]
            if host == "storage.googleapis.com"
            else socket.getaddrinfo(host, port),
        )
        worker.ns["socket"] = fake_sock

        class _FakePinnedConn:
            def __init__(self, pinned_ip: str, sni_host: str, port: int, timeout: float = 120.0) -> None:
                self.pinned_ip = pinned_ip
                self.sni_host = sni_host
                self.port = port
                self.method = ""
                self.target = ""
                self.headers: dict[str, str] = {}
                self.chunks: list[bytes] = []

            def putrequest(self, method: str, target: str, skip_host: bool = False) -> None:
                self.method = method
                self.target = target

            def putheader(self, k: str, v: str) -> None:
                self.headers[k] = v

            def endheaders(self) -> None:
                return None

            def send(self, data: bytes) -> None:
                self.chunks.append(bytes(data))

            def getresponse(self) -> Any:
                gcs_puts.append(
                    {
                        "pinned_ip": self.pinned_ip,
                        "sni_host": self.sni_host,
                        "port": self.port,
                        "method": self.method,
                        "target": self.target,
                        "headers": dict(self.headers),
                        "body": b"".join(self.chunks),
                    }
                )
                return SimpleNamespace(status=200, read=lambda _n=1024: b"ok")

            def close(self) -> None:
                return None

        worker.ns["_PinnedHTTPSConnection"] = _FakePinnedConn

        # Stub ONLY Kaggle SDK calls (start_blob_upload + create_dataset)
        blob_token = "SECRET_LOCAL_BLOB_TOKEN_987654"
        presigned_url = (
            "https://storage.googleapis.com/upload/storage/v1/b/kaggle-ds/o"
            "?upload_id=SECRET_GCS_SIG_12345"
        )
        created_reqs: list[Any] = []

        class _FakeKaggleClient:
            def __init__(self) -> None:
                self.blobs = SimpleNamespace(
                    blob_api_client=SimpleNamespace(
                        start_blob_upload=lambda req: SimpleNamespace(
                            token=blob_token,
                            create_url=presigned_url,
                        )
                    )
                )
                self.datasets = SimpleNamespace(
                    dataset_api_client=SimpleNamespace(
                        create_dataset=lambda req: (
                            created_reqs.append(req)
                            or SimpleNamespace(
                                url="https://www.kaggle.com/datasets/alice/v12-gcs-model",
                                error="",
                            )
                        )
                    )
                )

        class _FakeApi:
            @contextmanager
            def build_kaggle_client(self):
                yield _FakeKaggleClient()

            def dataset_list_files(self, _ref: str) -> Any:
                raise RuntimeError("404 dataset does not exist yet")

        monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: _FakeApi())

        sess = ActiveSession(
            session_id=worker.session_id,
            worker_token=worker.token,
            kernel_ref="alice/kaggle-mcp-worker",
            tunnel_url=worker.base_url,
            slot="1",
            mode="live",
        )
        client = WorkerClient(sample_settings, slot="1", caller="mcp", session_override=sess)

        res = p2p.publish_remote_file_via_gcs(
            sample_settings,
            client,
            remote_path="/kaggle/working/checkpoint.safetensors",
            dataset_slug="v12-gcs-model",
            title="V12 GCS Model",
            public=False,
        )

        assert res["ok"] is True
        assert res["brokered_gcs"] is True
        assert res["created_new"] is True
        assert res["dataset_ref"] == "alice/v12-gcs-model"
        assert res["bytes_uploaded"] == len(payload_bytes)
        assert res["sha256"] == expected_sha
        assert len(gcs_puts) == 1
        assert gcs_puts[0]["pinned_ip"] == "34.120.0.1"
        assert gcs_puts[0]["sni_host"] == "storage.googleapis.com"
        assert gcs_puts[0]["method"] == "PUT"
        assert gcs_puts[0]["body"] == payload_bytes
        # Local blob token stays strictly local and is NEVER sent to worker or logged
        assert blob_token not in gcs_puts[0]["target"]
        assert blob_token not in json.dumps(res)
        assert len(created_reqs) == 1
        assert created_reqs[0].files[0].token == blob_token

        # Non-Google upload host is rejected fail-closed by WorkerClient.fs_gcs_put
        with pytest.raises(ValueError, match="storage\\.googleapis\\.com"):
            client.fs_gcs_put(
                "/kaggle/working/checkpoint.safetensors",
                "https://evil.example.com/upload?token=leak",
            )
    finally:
        worker.close()
