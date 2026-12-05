"""Comprehensive v1.2 tests for worker_template.py, WorkerClient, and delta sync helpers."""

from __future__ import annotations

import base64
import difflib
import errno
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import socket
import ssl
import stat
import struct
import tarfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import WORKER_TEMPLATE_PATH, load_worker_symbols

from kaggle_mcp.client import WorkerClient
from kaggle_mcp.config import ActiveSession, Settings
from kaggle_mcp.sync import (
    build_local_manifest,
    compute_delta_files,
    load_kgshignore,
    pack_selected_files_tar_gz,
)


class _DummyPtyMgr:
    def names(self) -> list[str]:
        return []

    def live_snapshot(self) -> None:
        return None

    def live_snapshots_by_session(self) -> dict[str, Any]:
        return {}

    def close_all(self) -> None:
        pass


class _V12WorkerHarness:
    """Real localhost HTTP server executing WorkerHandler + all v1.2 worker_template symbols."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        cgroup_pct: float = 42.0,
        disk_used_gb: float = 4.0,
        disk_total_gb: float = 20.0,
        rpc_port: int = 8765,
        transport: str = "cloudflare",
        zero_secret: bool = False,
    ) -> None:
        self.wdir = tmp_path / "working"
        self.rdir = tmp_path / "runtime"
        self.cdir = tmp_path / "cache"
        self.log_dir = self.wdir / "mcp_logs"
        self.wdir.mkdir(parents=True, exist_ok=True)
        self.rdir.mkdir(parents=True, exist_ok=True)
        for sub in ("pip", "hf", "torch"):
            (self.cdir / sub).mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self.token = "tok_v12_secret_abcdef123456"
        self.session_id = "sess_v12_test"
        self.telemetry = {
            "cgroup_pct": cgroup_pct,
            "disk_used_gb": disk_used_gb,
            "disk_total_gb": disk_total_gb,
        }

        extra: dict[str, Any] = {
            "WORKING_DIR": self.wdir,
            "TMP_DIR": self.rdir,
            "CACHE_DIR": self.cdir,
            "LOG_DIR": self.log_dir,
            "SESSION_ID": self.session_id,
            "WORKER_TOKEN": self.token,
            "ATTACHED": False,
            "TRANSPORT": transport,
            "ZERO_SECRET": zero_secret,
            "KAGGLE_USERNAME": "alice",
            "KAGGLE_SECRET": "" if zero_secret else "KGAT_dummy_secret",
            "STATE_DATASET_REF": "" if zero_secret else "alice/kaggle-mcp-state",
            "RPC_PORT": rpc_port,
            "IDLE_TIMEOUT_SEC": 0,
            "MAX_LIFETIME_SEC": 42000,
            "START_MONO": time.monotonic(),
            "START_WALL": time.time(),
            "SHUTDOWN_EVENT": threading.Event(),
            "BaseHTTPRequestHandler": BaseHTTPRequestHandler,
            "ThreadingHTTPServer": ThreadingHTTPServer,
            "base64": base64,
            "difflib": difflib,
            "errno": errno,
            "gzip": __import__("gzip"),
            "hashlib": hashlib,
            "hmac": hmac,
            "http": __import__("http.client"),
            "ipaddress": ipaddress,
            "math": math,
            "socket": socket,
            "ssl": ssl,
            "stat": stat,
            "struct": struct,
            "urllib": __import__("urllib.parse"),
            "uuid": uuid,
            "query_gpus": lambda: [],
            "query_gpu_processes": lambda: [],
            "query_tpu": lambda: None,
            "query_ram_gb": lambda: {"used_gb": 4.0, "total_gb": 16.0},
            "query_disk_gb": lambda _p: {
                "used_gb": self.telemetry["disk_used_gb"],
                "free_gb": max(0.0, self.telemetry["disk_total_gb"] - self.telemetry["disk_used_gb"]),
                "total_gb": self.telemetry["disk_total_gb"],
            },
            "PtyManager": _DummyPtyMgr,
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
            "ensure_kaggle_sdk_for_publish",
            "_with_ephemeral_kaggle_auth",
            "publish_state",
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
            "FastHTTPServer",
            "WorkerHandler",
            extra_globals=extra,
        )
        # Override query_cgroup_ram with controllable stub by default (real fn kept as orig_query_cgroup_ram)
        self.orig_query_cgroup_ram = self.ns["query_cgroup_ram"]
        self.ns["query_cgroup_ram"] = lambda *_a, **_kw: {
            "used_bytes": int(self.telemetry["cgroup_pct"] * 1024 * 1024),
            "limit_bytes": 100 * 1024 * 1024,
            "pct": self.telemetry["cgroup_pct"],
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
        # Reset hardware cache across tests
        self.ns["WorkerHandler"]._hw_cache_ts = 0.0
        self.ns["WorkerHandler"]._hw_cache = {}

        self.httpd = self.ns["FastHTTPServer"](("127.0.0.1", 0), self.ns["WorkerHandler"])
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def make_client(self, settings: Settings) -> WorkerClient:
        sess = ActiveSession(
            session_id=self.session_id,
            worker_token=self.token,
            kernel_ref="alice/kaggle-mcp-worker",
            tunnel_url=self.base_url,
            slot="1",
            mode="live",
        )
        return WorkerClient(settings, slot="1", caller="mcp", session_override=sess)

    def auth_headers(self, **extra: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "X-Kgsh-Caller": "test", **extra}

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


# ---------------------------------------------------------------------------
# 1. Auto /tmp Scratch Cache & POST /fs/clean_cache
# ---------------------------------------------------------------------------


def test_tmp_scratch_cache_env_and_clean_cache_endpoint(
    tmp_path: Path, sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _V12WorkerHarness(tmp_path)
    try:
        monkeypatch.delenv("PIP_CACHE_DIR", raising=False)
        monkeypatch.delenv("HF_HOME", raising=False)
        monkeypatch.delenv("TORCH_HOME", raising=False)
        monkeypatch.setenv("KAGGLE_API_TOKEN", "KGAT_secret_scrub")

        env = harness.ns["_scrubbed_child_env"]()
        assert env["PIP_CACHE_DIR"] == "/tmp/kgsh_cache/pip"
        assert env["HF_HOME"] == "/tmp/kgsh_cache/hf"
        assert env["TORCH_HOME"] == "/tmp/kgsh_cache/torch"
        assert "KAGGLE_API_TOKEN" not in env

        # Respect explicit user override
        monkeypatch.setenv("HF_HOME", "/tmp/custom_hf")
        env2 = harness.ns["_scrubbed_child_env"]()
        assert env2["HF_HOME"] == "/tmp/custom_hf"

        # Populate cache files + finished old log + fresh log + running job log + jobs_index.json
        (harness.cdir / "pip" / "wheel.whl").write_bytes(b"X" * 4096)
        (harness.cdir / "hf" / "hub").mkdir(parents=True, exist_ok=True)
        (harness.cdir / "hf" / "hub" / "model.bin").write_bytes(b"Y" * 2048)

        # Outside file pointed to by symlink inside cache (if OS permits symlinks)
        outside_keep = harness.wdir / "precious.txt"
        outside_keep.write_text("do not delete", encoding="utf-8")
        sym_in_cache = harness.cdir / "escape_link"
        try:
            os.symlink(outside_keep, sym_in_cache)
        except OSError:
            pass

        old_log = harness.log_dir / "job_old_001.log"
        old_log.write_text("old finished output\n", encoding="utf-8")
        old_mtime = time.time() - 7200
        os.utime(old_log, (old_mtime, old_mtime))

        fresh_log = harness.log_dir / "job_fresh_002.log"
        fresh_log.write_text("recent log\n", encoding="utf-8")

        running_log = harness.log_dir / "job_running_003.log"
        running_log.write_text("active training\n", encoding="utf-8")
        os.utime(running_log, (old_mtime, old_mtime))
        # Register running job in JobManager so active_log_paths protects it
        harness.state.job_mgr._jobs["job_running_003"] = {
            "job_id": "job_running_003",
            "status": "running",
            "log_path": str(running_log),
        }

        idx_json = harness.log_dir / "jobs_index.json"
        idx_json.write_text("[]", encoding="utf-8")

        client = harness.make_client(sample_settings)
        res = client.clean_cache(max_log_age_sec=300.0, clear_old_logs=True)
        assert res["ok"] is True
        assert res["freed_bytes"] >= 6144
        assert res["cleaned_logs"] == 1
        assert not (harness.cdir / "pip" / "wheel.whl").exists()
        assert (harness.cdir / "pip").is_dir()
        assert (harness.cdir / "hf").is_dir()
        assert (harness.cdir / "torch").is_dir()
        assert not old_log.exists()
        assert fresh_log.is_file()
        assert running_log.is_file()
        assert idx_json.is_file()
        assert outside_keep.read_text(encoding="utf-8") == "do not delete"
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# 2. Atomic POST /fs/patch_text + POST /fs/read_lines + 409 Optimistic Lock
# ---------------------------------------------------------------------------


def test_patch_text_read_lines_optimistic_lock_and_concurrency(
    tmp_path: Path, sample_settings: Settings
) -> None:
    harness = _V12WorkerHarness(tmp_path)
    try:
        target = harness.wdir / "train.py"
        original = "lr = 1e-3\nepochs = 5\nprint('start')\nlr_backup = 1e-3\nprint('done')\n"
        target.write_bytes(original.encode("utf-8"))
        orig_sha = hashlib.sha256(original.encode("utf-8")).hexdigest()

        client = harness.make_client(sample_settings)

        # Read lines returns 1-indexed slice + full-file SHA-256
        rl = client.fs_read_lines(str(target), start_line=2, end_line=4)
        assert rl["sha256"] == orig_sha
        assert rl["total_lines"] == 5
        assert rl["start_line"] == 2
        assert rl["end_line"] == 4
        assert rl["truncated"] is True
        assert rl["content"] == "epochs = 5\nprint('start')\nlr_backup = 1e-3"

        # Mandatory expected_sha256: empty or malformed rejected with HTTP 400 (cannot bypass lock!)
        for bad_sha in ("", "not-a-sha", "abc123"):
            r_bad = httpx.post(
                f"{harness.base_url}/fs/patch_text",
                json={
                    "path": str(target),
                    "old_text": "epochs = 5",
                    "new_text": "epochs = 10",
                    "expected_sha256": bad_sha,
                },
                headers=harness.auth_headers(),
            )
            assert r_bad.status_code == 400

        # Non-unique match rejected unless replace_all=True
        r_ambig = httpx.post(
            f"{harness.base_url}/fs/patch_text",
            json={
                "path": str(target),
                "old_text": "1e-3",
                "new_text": "5e-4",
                "expected_sha256": orig_sha,
                "replace_all": False,
            },
            headers=harness.auth_headers(),
        )
        assert r_ambig.status_code == 400

        # Valid unique patch succeeds atomically
        patched = client.fs_patch_text(
            str(target),
            "epochs = 5",
            "epochs = 12",
            expected_sha256=orig_sha,
        )
        assert patched["ok"] is True
        assert patched["old_sha256"] == orig_sha
        assert patched["new_sha256"] != orig_sha
        assert patched["replacements"] == 1
        assert "-epochs = 5" in patched["diff_preview"]
        assert "+epochs = 12" in patched["diff_preview"]
        assert "epochs = 12" in target.read_text(encoding="utf-8")
        assert not list(harness.wdir.glob(".*.tmp"))

        # Stale expected_sha256 returns HTTP 409 Conflict with current_sha256
        r_stale = httpx.post(
            f"{harness.base_url}/fs/patch_text",
            json={
                "path": str(target),
                "old_text": "epochs = 12",
                "new_text": "epochs = 20",
                "expected_sha256": orig_sha,
            },
            headers=harness.auth_headers(),
        )
        assert r_stale.status_code == 409
        stale_body = r_stale.json()
        assert stale_body["current_sha256"] == patched["new_sha256"]
        assert stale_body["expected_sha256"] == orig_sha

        # replace_all=True replaces both occurrences
        res_all = client.fs_patch_text(
            str(target),
            "1e-3",
            "3e-4",
            expected_sha256=patched["new_sha256"],
            replace_all=True,
        )
        assert res_all["replacements"] == 2
        assert "1e-3" not in target.read_text(encoding="utf-8")

        # Sandbox guard rejects protected runtime dir & outside path
        for forbidden in (str(harness.rdir / "evil.txt"), "/etc/hosts"):
            r_forb = httpx.post(
                f"{harness.base_url}/fs/patch_text",
                json={
                    "path": forbidden,
                    "old_text": "a",
                    "new_text": "b",
                    "expected_sha256": "0" * 64,
                },
                headers=harness.auth_headers(),
            )
            assert r_forb.status_code == 403

        # Concurrent patch race with identical expected_sha256: strictly 1 succeeds, 1 hits 409
        race_sha = res_all["new_sha256"]

        def _do_patch(new_val: str) -> int:
            r = httpx.post(
                f"{harness.base_url}/fs/patch_text",
                json={
                    "path": str(target),
                    "old_text": "epochs = 12",
                    "new_text": new_val,
                    "expected_sha256": race_sha,
                },
                headers=harness.auth_headers(),
            )
            return r.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = sorted([f.result() for f in [pool.submit(_do_patch, "epochs = 99"), pool.submit(_do_patch, "epochs = 77")]])
        assert codes == [200, 409]
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# 3. Delta Manifest POST /fs/manifest + sync.py Secret-Safe Delta Pipeline
# ---------------------------------------------------------------------------


def test_delta_manifest_kgshignore_and_secret_exclusion(
    tmp_path: Path, sample_settings: Settings
) -> None:
    harness = _V12WorkerHarness(tmp_path)
    try:
        local_proj = tmp_path / "local_proj"
        (local_proj / "src").mkdir(parents=True)
        (local_proj / "data" / "raw").mkdir(parents=True)
        (local_proj / "__pycache__").mkdir()
        (local_proj / ".git").mkdir()

        # Adversarial .kgshignore trying to un-ignore secrets via `!` negations
        (local_proj / ".kgshignore").write_text(
            "# comment line\n*.ckpt\ndata/raw/\n!*.env\n!.env\n!kaggle.json\n",
            encoding="utf-8",
        )
        (local_proj / "train.py").write_text("print('v1')\n", encoding="utf-8")
        (local_proj / "src" / "model.py").write_text("class M: pass\n", encoding="utf-8")
        (local_proj / ".env.example").write_text("HF_TOKEN=\n", encoding="utf-8")
        (local_proj / "weights.ckpt").write_bytes(b"ignored-checkpoint")
        (local_proj / "data" / "raw" / "huge.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        (local_proj / "__pycache__" / "train.pyc").write_bytes(b"\x00\x01")
        (local_proj / ".git" / "HEAD").write_text("ref: main\n", encoding="utf-8")

        # Secret files MUST NEVER enter manifest or delta tar even with `!*.env` in .kgshignore
        (local_proj / ".env").write_text("OPENAI_API_KEY=sk-secret\n", encoding="utf-8")
        (local_proj / ".env.local").write_text("HF_TOKEN=hf_secret\n", encoding="utf-8")
        (local_proj / "kaggle.json").write_text('{"key":"secret"}', encoding="utf-8")
        (local_proj / "private.pem").write_text("PRIVATE KEY", encoding="utf-8")

        patterns = load_kgshignore(local_proj)
        assert patterns == ["*.ckpt", "data/raw/"]

        local_m = build_local_manifest(local_proj, extra_ignores=["!.env", "!*.pem"])
        assert set(local_m.keys()) == {".kgshignore", ".env.example", "train.py", "src/model.py"}

        # pack_selected_files_tar_gz refuses explicit secret files and path traversal
        with pytest.raises(PermissionError, match="credential file"):
            pack_selected_files_tar_gz(local_proj, [".env"])
        with pytest.raises(ValueError, match="traversal"):
            pack_selected_files_tar_gz(local_proj, ["../outside.txt"])

        client = harness.make_client(sample_settings)
        remote_dir = harness.wdir / "proj_sync"

        # Non-existent remote dir returns empty manifest
        rem_empty = client.fs_manifest(str(remote_dir))
        assert rem_empty["files"] == {}
        assert rem_empty["truncated"] is False

        # First delta push uploads all 4 files
        delta1 = compute_delta_files(local_m, rem_empty)
        assert delta1 == sorted(local_m.keys())
        tar1 = pack_selected_files_tar_gz(local_proj, delta1)
        push_res = client.fs_push_tar_bytes(tar1, str(remote_dir))
        assert push_res["ok"] is True

        # Remote manifest matches local -> delta is empty
        rem_m1 = client.fs_manifest(str(remote_dir))
        assert set(rem_m1["files"].keys()) == set(local_m.keys())
        assert compute_delta_files(local_m, rem_m1) == []

        # Modify 1 file and add 1 file -> delta contains ONLY those 2
        (local_proj / "train.py").write_text("print('v2-updated')\n", encoding="utf-8")
        (local_proj / "src" / "utils.py").write_text("def f(): return 1\n", encoding="utf-8")
        local_m2 = build_local_manifest(local_proj)
        delta2 = compute_delta_files(local_m2, rem_m1)
        assert delta2 == ["src/utils.py", "train.py"]

        tar2 = pack_selected_files_tar_gz(local_proj, delta2)
        with tarfile.open(fileobj=io.BytesIO(tar2), mode="r:gz") as tf:
            assert sorted(tf.getnames()) == ["src/utils.py", "train.py"]

        # Budget enforcement: max_entries truncates cleanly, large file skips hashing without stalling
        (remote_dir / "big.bin").write_bytes(b"Z" * 1024)
        bounded = harness.ns["build_remote_manifest"](
            str(remote_dir),
            max_entries=2,
            max_file_hash_bytes=512,
        )
        assert bounded["truncated"] is True
        assert len(bounded["files"]) == 2
        unhashed = harness.ns["build_remote_manifest"](
            str(remote_dir),
            max_file_hash_bytes=512,
        )
        assert unhashed["files"]["big.bin"]["sha256"] == ""
        assert unhashed["files"]["big.bin"]["size"] == 1024
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# 4. Brokered Presigned GCS Upload POST /fs/gcs_put (SSRF + DNS Pin + Stream)
# ---------------------------------------------------------------------------


def test_gcs_put_streams_via_pinned_ip_blocks_ssrf_and_redacts_url(
    tmp_path: Path, sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _V12WorkerHarness(tmp_path)
    try:
        artifact = harness.wdir / "model.bin"
        payload = b"GCS-CHUNK-DATA-" * 25_000  # ~375 KiB -> multiple 256 KiB read/send chunks
        artifact.write_bytes(payload)
        expected_sha = hashlib.sha256(payload).hexdigest()

        captured: dict[str, Any] = {"chunks": [], "status": 200}

        class _FakePinnedConn:
            def __init__(self, pinned_ip: str, sni_host: str, port: int = 443, **_kw: Any) -> None:
                captured["pinned_ip"] = pinned_ip
                captured["sni_host"] = sni_host
                captured["port"] = port
                captured["headers"] = {}
                captured["chunks"] = []

            def putrequest(self, method: str, target: str, **_kw: Any) -> None:
                captured["method"] = method
                captured["target"] = target

            def putheader(self, k: str, v: str) -> None:
                captured["headers"][k] = v

            def endheaders(self) -> None:
                pass

            def send(self, data: bytes) -> None:
                captured["chunks"].append(bytes(data))

            def getresponse(self) -> Any:
                class _Resp:
                    status = captured["status"]

                    def read(self, _n: int = 0) -> bytes:
                        return b"ok"

                return _Resp()

            def close(self) -> None:
                pass

        harness.ns["_PinnedHTTPSConnection"] = _FakePinnedConn

        # Mock DNS ONLY for external hosts (preserve 127.0.0.1 for localhost httpx client!)
        real_getaddrinfo = socket.getaddrinfo

        def _make_dns(ip_val: str):
            def _fake_gai(host: Any, port: Any, *args: Any, **kwargs: Any):
                if str(host) in {"127.0.0.1", "localhost", "::1"}:
                    return real_getaddrinfo(host, port, *args, **kwargs)
                fam = socket.AF_INET6 if ":" in ip_val else socket.AF_INET
                return [(fam, socket.SOCK_STREAM, 6, "", (ip_val, int(port or 443)))]

            return _fake_gai

        monkeypatch.setattr(socket, "getaddrinfo", _make_dns("142.250.190.16"))

        signed_url = "https://storage.googleapis.com/upload/storage/v1/b/kaggle/o?upload_id=SUPER_SECRET_SIG_999"
        client = harness.make_client(sample_settings)
        res = client.fs_gcs_put(str(artifact), signed_url)
        assert res["ok"] is True
        assert res["bytes_uploaded"] == len(payload)
        assert res["sha256"] == expected_sha
        assert captured["pinned_ip"] == "142.250.190.16"
        assert captured["sni_host"] == "storage.googleapis.com"
        assert captured["method"] == "PUT"
        assert len(captured["chunks"]) >= 2
        assert b"".join(captured["chunks"]) == payload

        # EventBus MUST NEVER contain the signed URL or signature query token
        _, evs = harness.state.events.since(0)
        for ev in evs:
            assert "SUPER_SECRET_SIG_999" not in ev["summary"]
            assert "SUPER_SECRET_SIG_999" not in ev["detail"]

        # Redirects (302) MUST be blocked and NEVER leak signed query token
        captured["status"] = 302
        r_redir = httpx.post(
            f"{harness.base_url}/fs/gcs_put",
            json={"remote_path": str(artifact), "create_url": signed_url},
            headers=harness.auth_headers(),
        )
        assert r_redir.status_code == 403
        assert "SUPER_SECRET_SIG_999" not in r_redir.text

        # Non-2xx failure NEVER leaks signed token
        captured["status"] = 500
        with pytest.raises(RuntimeError) as exc_info:
            client.fs_gcs_put(str(artifact), signed_url)
        assert "SUPER_SECRET_SIG_999" not in str(exc_info.value)

        # SSRF URL matrix blocked with HTTP 403
        captured["status"] = 200
        ssrf_urls = [
            "http://storage.googleapis.com/upload",
            "https://evil.example.com/upload",
            "https://storage.googleapis.com.evil.com/upload",
            "https://storage.googleapis.com@evil.com/upload",
            "https://evil.com\\@storage.googleapis.com/upload",
            "https://storage.googleapis.com:8443/upload",
            "https://storage.googleapis.com:abc/upload?sig=SECRET_BAD_PORT",
            "https://[bad/upload?sig=SECRET_BRACKET",
            "https://169.254.169.254/latest/meta-data",
            "https://metadata/computeMetadata/v1/",
            "https://metadata.goog/computeMetadata/v1/",
            "https://2130706433/upload",
            "https://0x7f000001/upload",
            "https://0177.0.0.1/upload",
            "https://storage.googleapis.com/a\r\nX-Injected: 1",
        ]
        for bad_url in ssrf_urls:
            r_bad = httpx.post(
                f"{harness.base_url}/fs/gcs_put",
                json={"remote_path": str(artifact), "create_url": bad_url},
                headers=harness.auth_headers(),
            )
            assert r_bad.status_code == 403, f"Expected 403 for {bad_url}, got {r_bad.status_code}"
            assert "SECRET_BAD_PORT" not in r_bad.text
            assert "SECRET_BRACKET" not in r_bad.text

        # Direct _resolve_and_pin_https_url & _is_public_ip checks (webhook mode, no allowed_host_check)
        resolve_pin = harness.ns["_resolve_and_pin_https_url"]
        for bad_wh in (
            "https://metadata/computeMetadata/v1/",
            "https://metadata.goog/computeMetadata/v1/",
            "https://metadata.google.internal/v1/",
            "https://instance-data/latest/",
            "https://2130706433/hook",
            "https://0x7f000001/hook",
            "https://0177.0.0.1/hook",
            "https://127.1/hook",
            "https://foo.home.arpa/hook",
            "https://foo.localdomain/hook",
            "https://foo.arpa/hook",
            "https://hooks.example.com:abc/hook",
            "https://[bad/hook",
        ):
            with pytest.raises(PermissionError):
                resolve_pin(bad_wh)

        is_pub = harness.ns["_is_public_ip"]
        assert is_pub("64:ff9b:1::1") is False  # local NAT64
        # Teredo 2001:0000:<server=10.0.0.1>:<flags>:<port>:<~client=8.8.8.8> -> private server IP
        assert is_pub("2001:0000:0a00:0001:0000:0000:f7f7:f7f7") is False
        assert is_pub("142.250.190.16") is True

        # DNS rebinding / non-public IP resolution matrix blocked (private, loopback, CGNAT, IPv6-mapped, NAT64)
        for bad_ip in (
            "127.0.0.1",
            "10.0.0.5",
            "169.254.169.254",
            "100.64.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "64:ff9b::169.254.169.254",
            "64:ff9b:1::1",
        ):
            monkeypatch.setattr(socket, "getaddrinfo", _make_dns(bad_ip))
            r_ip = httpx.post(
                f"{harness.base_url}/fs/gcs_put",
                json={"remote_path": str(artifact), "create_url": signed_url},
                headers=harness.auth_headers(),
            )
            assert r_ip.status_code == 403, f"Expected 403 for resolved IP {bad_ip}"

        # Protected path outside sandbox blocked
        monkeypatch.setattr(socket, "getaddrinfo", _make_dns("142.250.190.16"))
        r_path = httpx.post(
            f"{harness.base_url}/fs/gcs_put",
            json={"remote_path": str(harness.rdir / "secret"), "create_url": signed_url},
            headers=harness.auth_headers(),
        )
        assert r_path.status_code == 403
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# 5. Strict Dual-Loopback Forward Proxy POST /forward/proxy
# ---------------------------------------------------------------------------


def test_forward_proxy_roundtrip_guards_and_concurrency_cap(
    tmp_path: Path, sample_settings: Settings
) -> None:
    # Real local upstream HTTP server (simulating TensorBoard / Gradio on 127.0.0.1:<port>)
    upstream_seen: dict[str, Any] = {}

    class _UpstreamHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/huge":
                big = b"A" * 4096
                self.send_response(200)
                self.send_header("Content-Length", str(len(big)))
                self.end_headers()
                self.wfile.write(big)
                return
            upstream_seen["method"] = self.command
            upstream_seen["path"] = self.path
            upstream_seen["host"] = self.headers.get("Host")
            upstream_seen["x_test"] = self.headers.get("X-Test")
            upstream_seen["x_hop"] = self.headers.get("X-Hop")
            upstream_seen["body"] = body
            out = json.dumps({"echo": body.decode("utf-8"), "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Upstream", "tensorboard")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_GET = _handle
        do_POST = _handle

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    harness = _V12WorkerHarness(tmp_path, rpc_port=8765)
    try:
        client = harness.make_client(sample_settings)
        # Age idle timer artificially to confirm /forward/proxy refreshes touch_rpc()
        harness.state.last_rpc_mono = time.monotonic() - 120.0

        resp = client.forward_request(
            up_port,
            "POST",
            "/api/echo?run=1",
            headers={"X-Test": "ok", "Connection": "keep-alive, X-Hop", "X-Hop": "must-strip", "Host": "evil.com"},
            body=b"hello-tb",
        )
        assert resp["status"] == 200
        assert resp["headers"].get("X-Upstream") == "tensorboard"
        assert json.loads(resp["body"].decode("utf-8")) == {"echo": "hello-tb", "path": "/api/echo?run=1"}
        assert upstream_seen["host"] == f"127.0.0.1:{up_port}"
        assert upstream_seen["x_test"] == "ok"
        assert upstream_seen["x_hop"] is None
        assert harness.state.idle_sec() < 5.0

        # Redirect is returned verbatim (not followed by worker!)
        redir = client.forward_request(up_port, "GET", "/redirect")
        assert redir["status"] == 302
        assert redir["headers"].get("Location") == "http://169.254.169.254/latest/meta-data"

        # Unreachable loopback port returns clean proxied status=502 without HTTP 500
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tmp_sock:
            tmp_sock.bind(("127.0.0.1", 0))
            closed_port = tmp_sock.getsockname()[1]
        unreach = client.forward_request(closed_port, "GET", "/")
        assert unreach["status"] == 502
        assert b"unreachable" in unreach["body"]

        # Disallowed ports (privileged, RPC_PORT=8765, >65535, bool)
        for bad_port, expected_status in [(80, 403), (8765, 403), (70000, 403), (True, 400)]:
            r_p = httpx.post(
                f"{harness.base_url}/forward/proxy",
                json={"port": bad_port, "method": "GET", "path": "/"},
                headers=harness.auth_headers(),
            )
            assert r_p.status_code == expected_status

        # SSRF path & CRLF header injection blocked
        for bad_payload in (
            {"port": up_port, "method": "GET", "path": "http://169.254.169.254/"},
            {"port": up_port, "method": "GET", "path": "//evil.com/x"},
            {"port": up_port, "method": "GET", "path": "/a\r\nX-Inject: 1"},
            {"port": up_port, "method": "GET", "path": "/", "headers": {"X-Foo": "bar\r\nEvil: 1"}},
            {"port": up_port, "method": "TRACE", "path": "/"},
        ):
            r_bad = httpx.post(
                f"{harness.base_url}/forward/proxy",
                json=bad_payload,
                headers=harness.auth_headers(),
            )
            assert r_bad.status_code == 400

        # Response body cap returns HTTP 413
        old_cap = harness.ns["MAX_FORWARD_BODY_BYTES"]
        harness.ns["MAX_FORWARD_BODY_BYTES"] = 1024
        try:
            r_big = httpx.post(
                f"{harness.base_url}/forward/proxy",
                json={"port": up_port, "method": "GET", "path": "/huge"},
                headers=harness.auth_headers(),
            )
            assert r_big.status_code == 413
        finally:
            harness.ns["MAX_FORWARD_BODY_BYTES"] = old_cap

        # BoundedSemaphore saturation returns HTTP 429
        sem = threading.BoundedSemaphore(1)
        sem.acquire()
        harness.ns["_FORWARD_PROXY_SEM"] = sem
        r_429 = httpx.post(
            f"{harness.base_url}/forward/proxy",
            json={"port": up_port, "method": "GET", "path": "/api/echo"},
            headers=harness.auth_headers(),
        )
        assert r_429.status_code == 429
        sem.release()
    finally:
        harness.close()
        upstream.shutdown()
        upstream.server_close()


# ---------------------------------------------------------------------------
# 6. Cgroup RAM v2/v1, OOM Diagnostics, 88% RAM Brake & Webhook SSRF/Cooldown
# ---------------------------------------------------------------------------


def test_cgroup_ram_parser_oom_diagnostics_and_webhook_brake(
    tmp_path: Path, sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _V12WorkerHarness(tmp_path, cgroup_pct=91.5, disk_used_gb=10.0, disk_total_gb=20.0)
    try:
        # 1. Real cgroup v2 / v1 / max / sentinel parsing
        real_cgroup = harness.orig_query_cgroup_ram
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemTotal:       16000000 kB\nMemAvailable:    4000000 kB\n", encoding="utf-8")

        cg_v2 = tmp_path / "cg_v2"
        cg_v2.mkdir()
        (cg_v2 / "memory.current").write_text(str(9 * 1024**3), encoding="utf-8")
        (cg_v2 / "memory.max").write_text(str(10 * 1024**3), encoding="utf-8")
        r_v2 = real_cgroup(cg_v2, meminfo)
        assert r_v2["source"] == "cgroup_v2"
        assert r_v2["pct"] == 90.0

        # cgroup v2 `memory.max == "max"` falls back cleanly to /proc/meminfo (75.0%)
        (cg_v2 / "memory.max").write_text("max\n", encoding="utf-8")
        r_max = real_cgroup(cg_v2, meminfo)
        assert r_max["source"] == "proc_meminfo"
        assert r_max["pct"] == 75.0

        # cgroup v1 finite limit & unlimited sentinel
        cg_v1 = tmp_path / "cg_v1"
        (cg_v1 / "memory").mkdir(parents=True)
        (cg_v1 / "memory" / "memory.usage_in_bytes").write_text(str(880_000_000), encoding="utf-8")
        (cg_v1 / "memory" / "memory.limit_in_bytes").write_text(str(1_000_000_000), encoding="utf-8")
        r_v1 = real_cgroup(cg_v1, meminfo)
        assert r_v1["source"] == "cgroup_v1"
        assert r_v1["pct"] == 88.0

        (cg_v1 / "memory" / "memory.limit_in_bytes").write_text("9223372036854771712", encoding="utf-8")
        r_sent = real_cgroup(cg_v1, meminfo)
        assert r_sent["source"] == "proc_meminfo"
        assert r_sent["pct"] == 75.0

        # 2. Job failure classifier
        clf = harness.ns["classify_job_failure"]
        assert clf(0, "CUDA out of memory") is None
        assert clf(1, "RuntimeError: CUDA out of memory. Tried to allocate 2.00 GiB")["code"] == "CUDA_VRAM_OOM"
        assert clf(1, "OSError: [Errno 28] No space left on device", disk_working_pct=99.0)["code"] == "WORKING_DISK_FULL"
        assert clf(137, "", cgroup_ram_pct=92.0)["code"] == "HOST_RAM_OOM"
        assert clf(-9, "", cgroup_ram_pct=95.0, killed_by_user=True) is None

        # 3. 88% RAM Brake + Webhook dispatch (pinned public HTTPS + 300s cooldown + never logged)
        webhook_calls: list[dict[str, Any]] = []
        done_ev = threading.Event()

        class _FakeWebhookConn:
            def __init__(self, pinned_ip: str, sni_host: str, port: int = 443, **_kw: Any) -> None:
                self.info: dict[str, Any] = {"ip": pinned_ip, "host": sni_host}

            def putrequest(self, method: str, target: str, **_kw: Any) -> None:
                self.info["method"] = method
                self.info["target"] = target

            def putheader(self, k: str, v: str) -> None:
                pass

            def endheaders(self) -> None:
                pass

            def send(self, body: bytes) -> None:
                self.info["payload"] = json.loads(body.decode("utf-8"))
                webhook_calls.append(self.info)
                done_ev.set()

            def getresponse(self) -> Any:
                return type("_R", (), {"status": 204, "read": lambda self, n=0: b""})()

            def close(self) -> None:
                pass

        harness.ns["_PinnedHTTPSConnection"] = _FakeWebhookConn
        real_gai = socket.getaddrinfo

        def _fake_wh_gai(host: Any, port: Any, *args: Any, **kwargs: Any):
            if str(host) in {"127.0.0.1", "localhost", "::1"}:
                return real_gai(host, port, *args, **kwargs)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]

        monkeypatch.setattr(socket, "getaddrinfo", _fake_wh_gai)

        secret_wh = "https://hooks.example.com/services/SECRET_WEBHOOK_TOKEN_777"
        client = harness.make_client(sample_settings)
        client.secrets_set({"KGSH_WEBHOOK_URL": secret_wh})

        st = client.status()
        assert st["cgroup_ram_pct"] == 91.5
        assert st["disk_working_pct"] == 50.0
        assert st["diagnostics"]["code"] == "RAM_BRAKE_WARNING"
        assert st["diagnostics"]["severity"] == "warning"
        assert done_ev.wait(timeout=3.0)
        assert len(webhook_calls) == 1
        assert webhook_calls[0]["ip"] == "93.184.216.34"
        assert webhook_calls[0]["payload"]["event"] == "RAM_BRAKE_WARNING"

        # Second /monitor poll immediately after must obey cooldown (no duplicate webhook or event spam)
        mon = client.monitor(since_seq=0)
        assert mon["status"]["diagnostics"]["code"] == "RAM_BRAKE_WARNING"
        time.sleep(0.1)
        assert len(webhook_calls) == 1
        for ev in mon["events"]:
            assert "SECRET_WEBHOOK_TOKEN_777" not in ev["summary"]
            assert "SECRET_WEBHOOK_TOKEN_777" not in ev["detail"]

        # Private/HTTP webhook URL is silently rejected (SSRF protection)
        harness.state._webhook_last_sent.clear()
        client.secrets_set({"KGSH_WEBHOOK_URL": "http://127.0.0.1:9999/hook"})
        assert harness.ns["dispatch_webhook_if_configured"]("TEST_CODE", {"ok": True}) is False

        # Disk >= 85% and >= 98% warnings when RAM is healthy
        harness.telemetry["cgroup_pct"] = 40.0
        harness.telemetry["disk_used_gb"] = 17.5  # 87.5%
        harness.ns["WorkerHandler"]._hw_cache_ts = 0.0
        st_disk = client.status()
        assert st_disk["disk_working_pct"] == 87.5
        assert st_disk["diagnostics"]["code"] == "DISK_HIGH_WARNING"

        harness.telemetry["disk_used_gb"] = 19.7  # 98.5%
        harness.ns["WorkerHandler"]._hw_cache_ts = 0.0
        st_full = client.status()
        assert st_full["diagnostics"]["code"] == "WORKING_DISK_FULL"
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# 7. Sealed [kgsh-hs1] Handshake & Zero-Secret / Transport Controls
# ---------------------------------------------------------------------------


def test_sealed_hs1_handshake_crypto_tamper_and_zero_secret_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _V12WorkerHarness(tmp_path, transport="iroh", zero_secret=True)
    try:
        seal = harness.ns["seal_handshake_payload"]
        open_hs = harness.ns["open_handshake_payload"]
        tok = "tok_handshake_secret_987654"
        payload = {
            "session_id": "sess_1",
            "transport": "iroh",
            "tunnel_url": "",
            "ts_url": "",
            "iroh_ticket": "nodeabcdef0123456789abcdef0123456789",
            "ts": 1760000000,
        }

        line1 = seal(tok, payload)
        line2 = seal(tok, payload)
        assert line1.startswith("[kgsh-hs1] ")
        assert line1 != line2  # fresh random 16-byte nonce per message

        # Roundtrip with noisy surrounding logs and with stripped padding
        noisy = f"booting...\n{line1}\nready!"
        assert open_hs(tok, noisy) == payload
        unpadded = line1.rstrip("=")
        assert open_hs(tok, unpadded) == payload

        # Wrong token & tampered bytes fail closed (return None)
        assert open_hs("wrong_token", line1) is None
        raw_b64 = line1.split(" ", 1)[1]
        raw_bytes = bytearray(base64.urlsafe_b64decode(raw_b64.encode("ascii")))
        for flip_idx in (0, 1, 17, len(raw_bytes) - 1):
            tampered = bytearray(raw_bytes)
            tampered[flip_idx] ^= 0x01
            bad_line = f"[kgsh-hs1] {base64.urlsafe_b64encode(bytes(tampered)).decode('ascii')}"
            assert open_hs(tok, bad_line) is None

        # Empty token & oversized payload raise ValueError
        with pytest.raises(ValueError):
            seal("", payload)
        with pytest.raises(ValueError):
            seal(tok, {"blob": "A" * 20000})

        # zero_secret mode skips Kaggle SDK publish and emits sealed [kgsh-hs1] on stdout
        harness.ns["ensure_kaggle_sdk_for_publish"]()
        assert harness.state.kaggle_sdk_ready is False
        with pytest.raises(PermissionError, match="zero_secret"):
            harness.ns["_with_ephemeral_kaggle_auth"](lambda: None)

        harness.state.iroh_ticket = "nodeabcdef0123456789abcdef0123456789"
        harness.ns["publish_state"]("running")
        out = capsys.readouterr().out
        assert "[kgsh-hs1] " in out
        opened = open_hs(harness.token, out)
        assert opened is not None
        assert opened["session_id"] == harness.session_id
        assert opened["iroh_ticket"] == "nodeabcdef0123456789abcdef0123456789"
        assert opened["transport"] == "iroh"
    finally:
        harness.close()


def test_worker_template_compiles_for_all_v12_transports() -> None:
    src = WORKER_TEMPLATE_PATH.read_text(encoding="utf-8")
    for transport, zero_secret in (
        ("cloudflare", False),
        ("cloudflare", True),
        ("tailscale", False),
        ("iroh", True),
        ("direct", True),
    ):
        cfg = {
            "session_id": f"sess_{transport}",
            "worker_token": "tok_test_1234",
            "transport": transport,
            "zero_secret": zero_secret,
        }
        b64 = base64.b64encode(json.dumps(cfg).encode("utf-8")).decode("ascii")
        rendered = src.replace("__BOOTSTRAP_CONFIG_B64__", b64)
        compile(rendered, str(WORKER_TEMPLATE_PATH), "exec")

    for route in (
        '"/fs/clean_cache"',
        '"/fs/patch_text"',
        '"/fs/read_lines"',
        '"/fs/manifest"',
        '"/fs/gcs_put"',
        '"/forward/proxy"',
    ):
        assert route in src
    assert '"listen-tcp", "--host", f"127.0.0.1:{RPC_PORT}"' in src
