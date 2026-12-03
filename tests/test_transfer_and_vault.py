"""End-to-end and adversarial tests for chunked transfer, SecretsVault, and ATTACHED mode."""

from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import os
import stat
import tarfile
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import WORKER_TEMPLATE_PATH, load_worker_symbols

from kaggle_mcp.client import (
    WorkerClient,
    _redact_proxy_url,
    _validate_downloaded_filename,
)
from kaggle_mcp.config import ActiveSession, Settings
from kaggle_mcp.sync import pack_tar_gz, pack_tar_gz_to_file, unpack_tar_gz_file


class _DummyPtyMgr:
    def names(self) -> list[str]:
        return []

    def live_snapshot(self) -> None:
        return None

    def live_snapshots_by_session(self) -> dict[str, Any]:
        return {}

    def close_all(self) -> None:
        pass


class _TestWorkerHarness:
    """Real localhost HTTP server executing the actual WorkerHandler from worker_template.py."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        attached: bool = False,
        max_chunk_bytes: int = 32 * 1024 * 1024,
        max_total_bytes: int = 19 * 1024 * 1024 * 1024,
        min_free_bytes: int = 1024,
    ) -> None:
        self.wdir = tmp_path / "working"
        self.rdir = tmp_path / "runtime"
        self.log_dir = self.wdir / "mcp_logs"
        self.wdir.mkdir(parents=True, exist_ok=True)
        self.rdir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.token = "tok_e2e_secret_12345"
        self.session_id = "sess_e2e_test"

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
            "SHUTDOWN_EVENT": threading.Event(),
            "BaseHTTPRequestHandler": BaseHTTPRequestHandler,
            "ThreadingHTTPServer": ThreadingHTTPServer,
            "base64": base64,
            "errno": errno,
            "gzip": __import__("gzip"),
            "hashlib": hashlib,
            "hmac": __import__("hmac"),
            "stat": stat,
            "urllib": __import__("urllib.parse"),
            "uuid": uuid,
            "query_gpus": lambda: [],
            "query_gpu_processes": lambda: [],
            "query_tpu": lambda: None,
            "query_ram_gb": lambda: {"used_gb": 1.0, "total_gb": 16.0},
            "query_disk_gb": lambda _p: {"used_gb": 1.0, "free_gb": 15.0, "total_gb": 16.0},
            "PtyManager": _DummyPtyMgr,
        }
        self.ns = load_worker_symbols(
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
        state = self.ns["WorkerState"]()
        state.uploads = self.ns["ChunkUploadManager"](
            uploads_dir=self.rdir / "uploads",
            max_chunk_bytes=max_chunk_bytes,
            max_total_bytes=max_total_bytes,
            min_free_bytes=min_free_bytes,
        )
        state.downloads = self.ns["ChunkDownloadManager"](
            downloads_dir=self.rdir / "downloads",
            min_free_bytes=min_free_bytes,
        )
        self.ns["STATE"] = state
        self.state = state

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

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _auth_headers(token: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Kgsh-Caller": "test", **extra}


# ---------------------------------------------------------------------------
# 1. Chunked Upload & Ranged Download End-to-End Tests (Real HTTP Worker)
# ---------------------------------------------------------------------------


def test_chunked_file_push_and_pull_roundtrip_with_progress(
    tmp_path: Path, sample_settings: Settings
) -> None:
    harness = _TestWorkerHarness(tmp_path)
    try:
        client = harness.make_client(sample_settings)
        # 25 KiB random-ish binary file split across 4 KiB chunks (7 chunks)
        src_file = tmp_path / "model_weights.safetensors"
        payload = bytes((i * 37 + 13) % 256 for i in range(25_000))
        src_file.write_bytes(payload)

        push_progress: list[tuple[int, int]] = []
        push_res = client.fs_push(
            str(src_file),
            str(harness.wdir / "checkpoints"),
            chunk_size=4096,
            progress_cb=lambda done, total: push_progress.append((done, total)),
        )
        assert push_res["ok"] is True
        assert push_res["completed"] is True
        assert push_res["chunked"] is True
        assert push_res["mode"] == "file"
        assert push_res["size_bytes"] == len(payload)
        assert push_res["sha256"] == hashlib.sha256(payload).hexdigest()
        assert len(push_progress) == 7
        assert push_progress[-1] == (len(payload), len(payload))
        assert [d for d, _ in push_progress] == sorted(d for d, _ in push_progress)

        remote_file = harness.wdir / "checkpoints" / "model_weights.safetensors"
        assert remote_file.read_bytes() == payload
        # Ensure temp partial was cleaned up
        uploads_dir = harness.rdir / "uploads"
        assert not list(uploads_dir.glob("*.part"))

        # Now pull back in 4 KiB ranges
        pull_dest = tmp_path / "pulled_single"
        pull_progress: list[tuple[int, int]] = []
        pull_res = client.fs_pull(
            str(remote_file),
            str(pull_dest),
            chunk_size=4096,
            progress_cb=lambda done, total: pull_progress.append((done, total)),
        )
        assert pull_res["ok"] is True
        assert pull_res["chunked"] is True
        assert pull_res["extracted_count"] == 1
        assert pull_res["sample_files"] == ["model_weights.safetensors"]
        assert (pull_dest / "model_weights.safetensors").read_bytes() == payload
        assert len(pull_progress) == 7
        assert pull_progress[-1] == (len(payload), len(payload))
        assert not list(pull_dest.glob("*.part"))
    finally:
        harness.close()


def test_chunked_directory_push_and_pull_filters_secrets_and_releases_temp_tar(
    tmp_path: Path, sample_settings: Settings
) -> None:
    harness = _TestWorkerHarness(tmp_path)
    try:
        client = harness.make_client(sample_settings)
        proj = tmp_path / "train_bundle"
        (proj / "data").mkdir(parents=True)
        # Incompressible-ish data so compressed tar exceeds chunk_size=2048
        blob_a = os.urandom(5000)
        blob_b = os.urandom(5000)
        (proj / "data" / "a.bin").write_bytes(blob_a)
        (proj / "data" / "b.bin").write_bytes(blob_b)
        (proj / "train.py").write_text("print('ok')\n", encoding="utf-8")
        (proj / ".env").write_text("SECRET=must_not_upload\n", encoding="utf-8")

        push_progress: list[tuple[int, int]] = []
        res = client.fs_push(
            str(proj),
            str(harness.wdir),
            chunk_size=2048,
            progress_cb=lambda d, t: push_progress.append((d, t)),
        )
        assert res["ok"] is True
        assert res["chunked"] is True
        assert res["mode"] == "tar"
        assert len(push_progress) >= 3
        assert (harness.wdir / "train_bundle" / "data" / "a.bin").read_bytes() == blob_a
        assert (harness.wdir / "train_bundle" / "data" / "b.bin").read_bytes() == blob_b
        assert not (harness.wdir / "train_bundle" / ".env").exists()

        # Pull entire remote directory via /fs/download_range (mode=tar)
        out_dir = tmp_path / "pulled_dir"
        pull_progress: list[tuple[int, int]] = []
        pull_res = client.fs_pull(
            str(harness.wdir / "train_bundle"),
            str(out_dir),
            chunk_size=2048,
            progress_cb=lambda d, t: pull_progress.append((d, t)),
        )
        assert pull_res["ok"] is True
        assert pull_res["chunked"] is True
        assert len(pull_progress) >= 3
        assert (out_dir / "train_bundle" / "data" / "a.bin").read_bytes() == blob_a
        assert (out_dir / "train_bundle" / "data" / "b.bin").read_bytes() == blob_b
        assert (out_dir / "train_bundle" / "train.py").read_text(encoding="utf-8") == "print('ok')\n"
        # Client calls release=True after EOF -> temp archive removed immediately from TMP_DIR/downloads
        assert not list((harness.rdir / "downloads").glob("*.tar.gz"))
    finally:
        harness.close()


def test_chunked_unicode_filename_query_params_and_zero_byte_file(
    tmp_path: Path, sample_settings: Settings
) -> None:
    harness = _TestWorkerHarness(tmp_path)
    try:
        client = harness.make_client(sample_settings)
        # Unicode filename push & pull (uses X-Upload-Filename-B64 and percent-encoded X-Filename)
        uni_name = "báo_cáo_mô_hình.bin"
        src = tmp_path / uni_name
        data = b"vietnamese-data-" * 400
        src.write_bytes(data)

        push_res = client.fs_push(str(src), str(harness.wdir), chunk_size=2048)
        assert push_res["ok"] is True
        assert (harness.wdir / uni_name).read_bytes() == data

        dl_dir = tmp_path / "dl_uni"
        pull_res = client.fs_pull(str(harness.wdir / uni_name), str(dl_dir), chunk_size=2048)
        assert pull_res["ok"] is True
        assert (dl_dir / uni_name).read_bytes() == data

        # Query-param upload + 0-byte single-chunk file over raw HTTP
        empty_sha = hashlib.sha256(b"").hexdigest()
        qs = urllib.parse.urlencode(
            {
                "upload_id": "upload_zero_0001",
                "chunk_index": 0,
                "total_chunks": 1,
                "chunk_sha256": empty_sha,
                "remote_path": str(harness.wdir),
                "mode": "file",
                "filename": "empty.bin",
                "total_size": 0,
            }
        )
        r = httpx.post(
            f"{harness.base_url}/fs/upload_chunk?{qs}",
            content=b"",
            headers=_auth_headers(harness.token),
        )
        assert r.status_code == 200, r.text
        assert (harness.wdir / "empty.bin").read_bytes() == b""

        # Download 0-byte file and offset >= total_size boundary
        r_dl = httpx.post(
            f"{harness.base_url}/fs/download_range",
            json={"remote_path": str(harness.wdir / "empty.bin"), "offset": 0, "length": 4096},
            headers=_auth_headers(harness.token),
        )
        assert r_dl.status_code == 200
        assert r_dl.content == b""
        assert r_dl.headers["X-EOF"] == "true"
        assert r_dl.headers["X-Total-Size"] == "0"
        assert r_dl.headers["X-Chunk-Sha256"] == empty_sha

        r_past = httpx.post(
            f"{harness.base_url}/fs/download_range",
            json={"remote_path": str(harness.wdir / "empty.bin"), "offset": 999, "length": 4096},
            headers=_auth_headers(harness.token),
        )
        assert r_past.status_code == 200
        assert r_past.content == b""
        assert r_past.headers["X-EOF"] == "true"
        assert r_past.headers["X-Chunk-Sha256"] == empty_sha
    finally:
        harness.close()


def test_chunked_idempotent_retries_and_client_retry_recovery(
    tmp_path: Path, sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _TestWorkerHarness(tmp_path)
    try:
        # 1. Server-side idempotent retry of chunk 0 and final chunk 1 + concurrent retries
        uid = "retry_uid_000001"
        c0 = b"A" * 1024
        c1 = b"B" * 1024
        sha0 = hashlib.sha256(c0).hexdigest()
        sha1 = hashlib.sha256(c1).hexdigest()

        def _send(idx: int, body: bytes, sha: str) -> httpx.Response:
            return httpx.post(
                f"{harness.base_url}/fs/upload_chunk",
                content=body,
                headers=_auth_headers(
                    harness.token,
                    **{
                        "X-Upload-Id": uid,
                        "X-Chunk-Index": str(idx),
                        "X-Total-Chunks": "2",
                        "X-Chunk-Sha256": sha,
                        "X-Remote-Path": str(harness.wdir),
                        "X-Upload-Mode": "file",
                        "X-Upload-Filename": "retried.bin",
                    },
                ),
            )

        assert _send(0, c0, sha0).status_code == 200
        dup0 = _send(0, c0, sha0)
        assert dup0.status_code == 200 and dup0.json()["duplicate"] is True

        # Concurrent final chunk submissions on same upload_id must serialize cleanly
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_send, 1, c1, sha1)
            f2 = pool.submit(_send, 1, c1, sha1)
            r1, r2 = f1.result(), f2.result()
        assert r1.status_code == 200 and r2.status_code == 200
        assert (harness.wdir / "retried.bin").read_bytes() == c0 + c1

        # 2. Client-side retry on transient 524 during fs_push and corrupted SHA-256 during fs_pull
        monkeypatch.setattr("kaggle_mcp.client.time.sleep", lambda _s: None)
        client = harness.make_client(sample_settings)
        orig_req = client._request
        push_fails = {"done": False}

        def _flaky_push_req(method: str, path: str, **kwargs: Any) -> httpx.Response:
            hdrs = kwargs.get("extra_headers") or {}
            if path == "/fs/upload_chunk" and hdrs.get("X-Chunk-Index") == "1" and not push_fails["done"]:
                push_fails["done"] = True
                raise RuntimeError("Worker [slot=1] HTTP 524: Cloudflare 100s origin timeout exceeded.")
            return orig_req(method, path, **kwargs)

        monkeypatch.setattr(client, "_request", _flaky_push_req)
        fsrc = tmp_path / "flaky.bin"
        fpayload = b"X" * 5000
        fsrc.write_bytes(fpayload)
        res = client.fs_push(str(fsrc), str(harness.wdir), chunk_size=2048)
        assert res["ok"] is True and push_fails["done"] is True
        assert (harness.wdir / "flaky.bin").read_bytes() == fpayload

        pull_corrupt = {"done": False}

        def _flaky_pull_req(method: str, path: str, **kwargs: Any) -> httpx.Response:
            resp = orig_req(method, path, **kwargs)
            jb = kwargs.get("json_body") or {}
            if path == "/fs/download_range" and jb.get("offset", 0) > 0 and not pull_corrupt["done"]:
                pull_corrupt["done"] = True
                # Return a response with tampered body so SHA-256 verification fails and triggers retry
                return httpx.Response(200, content=b"CORRUPTED_WIRE", headers=resp.headers)
            return resp

        monkeypatch.setattr(client, "_request", _flaky_pull_req)
        out_dir = tmp_path / "flaky_pull_out"
        pres = client.fs_pull(str(harness.wdir / "flaky.bin"), str(out_dir), chunk_size=2048)
        assert pres["ok"] is True and pull_corrupt["done"] is True
        assert (out_dir / "flaky.bin").read_bytes() == fpayload
    finally:
        harness.close()


def test_chunked_transfer_404_legacy_fallback_and_real_missing_file(
    tmp_path: Path, sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    sess = ActiveSession(
        session_id="s_legacy",
        worker_token="tok",
        kernel_ref="alice/k",
        tunnel_url="https://legacy.trycloudflare.com",
        slot="1",
    )
    client = WorkerClient(sample_settings, slot="1", session_override=sess)
    calls: list[str] = []

    sample_file = tmp_path / "big_legacy.bin"
    sample_data = b"L" * 5000
    sample_file.write_bytes(sample_data)
    tar_payload = pack_tar_gz(sample_file)

    def _legacy_worker(method: str, path: str, **kwargs: Any) -> httpx.Response:
        calls.append(path)
        if path in {"/fs/upload_chunk", "/fs/download_range"}:
            raise RuntimeError(f"Worker [slot=1] HTTP 404: Unknown path: {path}")
        if path == "/fs/upload":
            return httpx.Response(200, json={"ok": True, "extracted_entries": 1, "remote_path": "/kaggle/working"})
        if path == "/fs/download":
            return httpx.Response(200, content=tar_payload)
        raise AssertionError(f"Unexpected path {path}")

    monkeypatch.setattr(client, "_request", _legacy_worker)
    up_res = client.fs_push(str(sample_file), "/kaggle/working", chunk_size=2048)
    assert up_res["ok"] is True and up_res["chunked"] is False
    assert calls == ["/fs/upload_chunk", "/fs/upload"]

    calls.clear()
    dl_dest = tmp_path / "legacy_dl"
    dn_res = client.fs_pull("/kaggle/working/big_legacy.bin", str(dl_dest), chunk_size=2048)
    assert dn_res["ok"] is True and dn_res["chunked"] is False
    assert (dl_dest / "big_legacy.bin").read_bytes() == sample_data
    assert calls == ["/fs/download_range", "/fs/download"]

    # Genuine missing file 404 from new worker must NOT waste a fallback call to /fs/download
    calls.clear()

    def _missing_file_worker(method: str, path: str, **kwargs: Any) -> httpx.Response:
        calls.append(path)
        raise RuntimeError('Worker [slot=1] HTTP 404: {"error":"Remote path not found: /kaggle/working/nope.bin"}')

    monkeypatch.setattr(client, "_request", _missing_file_worker)
    with pytest.raises(RuntimeError, match="Remote path not found"):
        client.fs_pull("/kaggle/working/nope.bin", str(tmp_path / "nope_out"))
    assert calls == ["/fs/download_range"]


def test_chunked_upload_and_download_security_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _TestWorkerHarness(
        tmp_path,
        max_chunk_bytes=4096,
        max_total_bytes=8192,
        min_free_bytes=1024,
    )
    try:
        good_data = b"hello123"

        def _post_chunk(body: bytes = good_data, **hdrs: str) -> httpx.Response:
            base = {
                "X-Upload-Id": "valid_id_00001",
                "X-Chunk-Index": "0",
                "X-Total-Chunks": "1",
                "X-Chunk-Sha256": hashlib.sha256(body).hexdigest(),
                "X-Remote-Path": str(harness.wdir),
                "X-Upload-Mode": "file",
                "X-Upload-Filename": "ok.bin",
            }
            base.update(hdrs)
            return httpx.post(
                f"{harness.base_url}/fs/upload_chunk",
                content=body,
                headers=_auth_headers(harness.token, **base),
            )

        # 1. Invalid upload_id traversal / short / bad chars -> 400
        for bad_id in ("../../evil", "../abc12345", "a/b/c12345", "short", "bad.dot.id"):
            assert _post_chunk(**{"X-Upload-Id": bad_id}).status_code == 400

        # 2. Invalid filename traversal -> 400
        for bad_fn in ("../evil.bin", "sub/evil.bin", r"sub\evil.bin", "..", "C:evil.bin"):
            assert _post_chunk(**{"X-Upload-Filename": bad_fn}).status_code == 400

        # 3. Unwritable remote_path (outside sandbox or TMP_DIR) -> 403
        assert _post_chunk(**{"X-Remote-Path": str(harness.rdir)}).status_code == 403
        assert _post_chunk(**{"X-Remote-Path": "/kaggle/input/secret"}).status_code == 403

        # 4. SHA-256 mismatch -> 400
        assert _post_chunk(**{"X-Chunk-Sha256": "0" * 64}).status_code == 400

        # 5. Out-of-order chunk -> 409 with expected_chunk_index
        ooo = _post_chunk(**{"X-Upload-Id": "ooo_test_00001", "X-Chunk-Index": "1", "X-Total-Chunks": "2"})
        assert ooo.status_code == 409
        assert ooo.json()["expected_chunk_index"] == 0

        # 6. Mid-upload parameter tampering -> 409
        assert _post_chunk(
            **{"X-Upload-Id": "tamper_id_0001", "X-Chunk-Index": "0", "X-Total-Chunks": "2"}
        ).status_code == 200
        tamper = _post_chunk(
            **{
                "X-Upload-Id": "tamper_id_0001",
                "X-Chunk-Index": "1",
                "X-Total-Chunks": "2",
                "X-Upload-Filename": "other.bin",
            }
        )
        assert tamper.status_code == 409

        # 7. Conflicting duplicate retry SHA-256 -> 409
        conflict = _post_chunk(
            body=b"DIFFERENT",
            **{"X-Upload-Id": "tamper_id_0001", "X-Chunk-Index": "0", "X-Total-Chunks": "2"},
        )
        assert conflict.status_code == 409

        # 8. Oversized chunk (> max_chunk_bytes=4096) -> 413
        big_chunk = b"Z" * 5000
        assert _post_chunk(body=big_chunk, **{"X-Upload-Id": "oversize_00001"}).status_code == 413

        # 9. Total size cap exceeded (> max_total_bytes=8192) -> 413
        c4k = b"Q" * 3500
        assert _post_chunk(
            body=c4k,
            **{"X-Upload-Id": "cap_test_00001", "X-Chunk-Index": "0", "X-Total-Chunks": "3"},
        ).status_code == 200
        assert _post_chunk(
            body=c4k,
            **{"X-Upload-Id": "cap_test_00001", "X-Chunk-Index": "1", "X-Total-Chunks": "3"},
        ).status_code == 200
        assert _post_chunk(
            body=c4k,
            **{"X-Upload-Id": "cap_test_00001", "X-Chunk-Index": "2", "X-Total-Chunks": "3"},
        ).status_code == 413

        # 10. Tar traversal inside chunked tar upload -> 400 and .part cleaned up
        bad_tar_buf = io.BytesIO()
        with tarfile.open(fileobj=bad_tar_buf, mode="w:gz") as tf:
            info = tarfile.TarInfo(name="../escaped.txt")
            info.size = 4
            tf.addfile(info, io.BytesIO(b"pwn!"))
        bad_tar = bad_tar_buf.getvalue()
        r_bad_tar = _post_chunk(
            body=bad_tar,
            **{
                "X-Upload-Id": "evil_tar_00001",
                "X-Upload-Mode": "tar",
                "X-Upload-Filename": "",
            },
        )
        assert r_bad_tar.status_code == 400
        assert not (harness.rdir / "uploads" / "evil_tar_00001.part").exists()

        # 11. Tar bomb (decompressed size > max_total_bytes=8192) -> 400
        bomb_buf = io.BytesIO()
        with tarfile.open(fileobj=bomb_buf, mode="w:gz") as tf:
            info = tarfile.TarInfo(name="bomb.bin")
            bomb_raw = b"\x00" * 20000
            info.size = len(bomb_raw)
            tf.addfile(info, io.BytesIO(bomb_raw))
        bomb_tar = bomb_buf.getvalue()
        assert len(bomb_tar) < 4096  # Highly compressible!
        r_bomb = _post_chunk(
            body=bomb_tar,
            **{
                "X-Upload-Id": "bomb_tar_00001",
                "X-Upload-Mode": "tar",
                "X-Upload-Filename": "",
            },
        )
        assert r_bomb.status_code == 400
        assert not (harness.wdir / "bomb.bin").exists()

        # 12. Low free disk -> 507
        orig_min = harness.state.uploads._min_free_bytes
        harness.state.uploads._min_free_bytes = 10**18
        try:
            r_disk = _post_chunk(**{"X-Upload-Id": "low_disk_00001"})
            assert r_disk.status_code == 507
        finally:
            harness.state.uploads._min_free_bytes = orig_min

        # 13. Stale partial cleanup (>30 min) cleans both in-memory sessions & orphan .part files
        orphan = harness.rdir / "uploads" / "orphan_stale_01.part"
        orphan.write_bytes(b"stale")
        old_wall = time.time() - 3600
        os.utime(orphan, (old_wall, old_wall))
        removed = harness.state.uploads.cleanup_stale(
            now_mono=time.monotonic() + 3600,
            now_wall=time.time(),
        )
        assert removed >= 2
        assert not orphan.exists()

        # 14. Download security: block TMP_DIR reads (403) and bad download_id traversal (400)
        secret_rt_file = harness.rdir / "internal_token.txt"
        secret_rt_file.write_text("internal", encoding="utf-8")
        r_rt = httpx.post(
            f"{harness.base_url}/fs/download_range",
            json={"remote_path": str(secret_rt_file), "offset": 0, "length": 1024},
            headers=_auth_headers(harness.token),
        )
        assert r_rt.status_code == 403

        r_bad_did = httpx.post(
            f"{harness.base_url}/fs/download_range",
            json={"download_id": "../../etc/passwd", "offset": 0, "length": 1024},
            headers=_auth_headers(harness.token),
        )
        assert r_bad_did.status_code == 400

        # 15. Client filename traversal validation
        for evil_hdr in ("../../pwn.txt", "a%2Fb.txt", "..", "C:evil.txt"):
            with pytest.raises(ValueError, match="unsafe downloaded filename"):
                _validate_downloaded_filename(evil_hdr, "/kaggle/working/safe.txt")

        # 16. Cross-device EXDEV fallback in _atomic_move_file
        src_exdev = tmp_path / "exdev_src.bin"
        dst_exdev = tmp_path / "exdev_dst.bin"
        src_exdev.write_bytes(b"cross-device-payload")
        real_replace = os.replace
        state_exdev = {"raised": False}

        def _fake_replace(src_p: Any, dst_p: Any) -> None:
            if not state_exdev["raised"]:
                state_exdev["raised"] = True
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real_replace(src_p, dst_p)

        monkeypatch.setattr(os, "replace", _fake_replace)
        harness.ns["_atomic_move_file"](src_exdev, dst_exdev, tag="exdev1")
        assert state_exdev["raised"] is True
        assert dst_exdev.read_bytes() == b"cross-device-payload"
        assert not src_exdev.exists()
    finally:
        harness.close()


def test_download_range_multi_file_and_stale_ttl_cleanup(tmp_path: Path) -> None:
    harness = _TestWorkerHarness(tmp_path)
    try:
        f1 = harness.wdir / "f1.txt"
        f2 = harness.wdir / "f2.txt"
        f1.write_text("one", encoding="utf-8")
        f2.write_text("two", encoding="utf-8")

        r = httpx.post(
            f"{harness.base_url}/fs/download_range",
            json={"remote_paths": [str(f1), str(f2)], "offset": 0, "length": 65536},
            headers=_auth_headers(harness.token),
        )
        assert r.status_code == 200
        assert r.headers["X-Mode"] == "tar"
        did = r.headers["X-Download-Id"]
        assert len(did) >= 8
        assert hashlib.sha256(r.content).hexdigest() == r.headers["X-Chunk-Sha256"]

        # Verify tar contents
        tar_p = tmp_path / "multi.tar.gz"
        tar_p.write_bytes(r.content)
        out = tmp_path / "multi_out"
        unpack_tar_gz_file(tar_p, out)
        assert (out / "f1.txt").read_text(encoding="utf-8") == "one"
        assert (out / "f2.txt").read_text(encoding="utf-8") == "two"

        # Stale prepared download cleanup (> 30 min) removes disk tar.gz
        removed = harness.state.downloads.cleanup_stale(
            now_mono=time.monotonic() + 3600,
            now_wall=time.time() + 3600,
        )
        assert removed >= 1
        assert not list((harness.rdir / "downloads").glob("*.tar.gz"))
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# 2. In-Memory Secrets Vault + Automatic Redaction Tests
# ---------------------------------------------------------------------------


def test_secrets_vault_http_lifecycle_ram_only_and_validation(
    tmp_path: Path, sample_settings: Settings
) -> None:
    harness = _TestWorkerHarness(tmp_path)
    try:
        client = harness.make_client(sample_settings)
        assert client.secrets_list() == {"ok": True, "keys": [], "count": 0}

        set_res = client.secrets_set(
            {
                "WANDB_API_KEY": "wandb_top_secret_987654",
                "HF_TOKEN": "hf_super_secret_token_123",
            }
        )
        assert set_res["ok"] is True
        assert set_res["keys"] == ["HF_TOKEN", "WANDB_API_KEY"]
        assert set_res["total_count"] == 2

        # GET /secrets/list returns sorted key names ONLY, never values
        list_res = client.secrets_list()
        assert list_res == {"ok": True, "keys": ["HF_TOKEN", "WANDB_API_KEY"], "count": 2}
        assert "hf_super_secret_token_123" not in json.dumps(list_res)
        assert "wandb_top_secret_987654" not in json.dumps(list_res)

        # /status and /monitor NEVER expose secret keys or values
        status_json = json.dumps(client.status())
        monitor_json = json.dumps(client.monitor())
        for leaked in ("hf_super_secret_token_123", "wandb_top_secret_987654"):
            assert leaked not in status_json
            assert leaked not in monitor_json

        # RAM-only: zero files under TMP_DIR or WORKING_DIR contain secret values
        for root_dir in (harness.rdir, harness.wdir):
            for fp in root_dir.rglob("*"):
                if fp.is_file():
                    raw = fp.read_bytes()
                    assert b"hf_super_secret_token_123" not in raw
                    assert b"wandb_top_secret_987654" not in raw

        # Reject invalid env names (400) and protected system vars (403)
        for bad_name in ("123INVALID", "BAD-NAME", "SPACE NAME", ""):
            with pytest.raises(RuntimeError, match="HTTP 400"):
                client.secrets_set({bad_name: "secret_value_123"}) if bad_name else client._request(
                    "POST", "/secrets/set", json_body={"secrets": {"": "secret_value_123"}}
                )

        for protected in (
            "PATH",
            "path",
            "LD_PRELOAD",
            "LD_LIBRARY_PATH",
            "LD_AUDIT",
            "PYTHONPATH",
            "PYTHONSTARTUP",
            "PYTHONBREAKPOINT",
            "HOME",
            "BASH_ENV",
            "BASH_FUNC_evil",
            "IFS",
            "KAGGLE_KEY",
            "KAGGLE_API_TOKEN",
            "TS_AUTHKEY",
            "WORKER_TOKEN",
        ):
            with pytest.raises(RuntimeError, match="HTTP 403"):
                client.secrets_set({protected: "evil_override_123"})

        # Reject NUL bytes in secret value (400) AND ensure value never leaks in raised error
        with pytest.raises(RuntimeError) as exc_info:
            client.secrets_set({"GOOD_KEY": "my_secret_nul\x00value"})
        assert "my_secret_nul" not in str(exc_info.value)

        # Selective clear and full clear
        clr1 = client.secrets_clear(["HF_TOKEN"])
        assert clr1 == {"ok": True, "cleared": ["HF_TOKEN"], "remaining": 1}
        assert client.secrets_list()["keys"] == ["WANDB_API_KEY"]

        clr_all = client.secrets_clear()
        assert clr_all == {"ok": True, "cleared": ["WANDB_API_KEY"], "remaining": 0}
        assert client.secrets_list()["keys"] == []
    finally:
        harness.close()


def test_secrets_vault_redaction_longest_first_env_logs_events_and_pty_quoting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _TestWorkerHarness(tmp_path)
    try:
        vault = harness.state.vault
        vault.set_many(
            {
                "SHORT_TOK": "abc12",  # len=5 (<6): should NOT be over-redacted
                "BASE_SECRET": "supersecret",
                "EXTENDED_SECRET": "supersecret_extended_token_99",
            }
        )

        # Longest-first prevents partial substring leak ("***REDACTED***_extended_token_99")
        sample = "tok1=supersecret_extended_token_99 tok2=supersecret short=abc12"
        redacted = vault.redact(sample)
        assert redacted == "tok1=***REDACTED*** tok2=***REDACTED*** short=abc12"
        assert "extended_token" not in redacted
        assert "supersecret" not in redacted
        assert "supersecret" not in repr(vault)

        # _scrubbed_child_env injects vault entries while still stripping Kaggle/TS secrets
        monkeypatch.setenv("KAGGLE_API_TOKEN", "KGAT_should_be_stripped")
        monkeypatch.setenv("TS_AUTHKEY", "tskey_should_be_stripped")
        child_env = harness.ns["_scrubbed_child_env"]()
        assert child_env["BASE_SECRET"] == "supersecret"
        assert child_env["EXTENDED_SECRET"] == "supersecret_extended_token_99"
        assert "KAGGLE_API_TOKEN" not in child_env
        assert "TS_AUTHKEY" not in child_env

        # EventBus redacts summary & detail BEFORE 1500-char slicing (no boundary leak!)
        boundary_detail = ("X" * 1495) + "supersecret_extended_token_99" + ("Y" * 50)
        ev = harness.state.events.push(
            "mcp",
            "term_exec",
            summary="run with supersecret_extended_token_99",
            detail=boundary_detail,
        )
        assert "supersecret" not in ev["summary"]
        assert "supersecret" not in ev["detail"]
        assert "extended_token" not in ev["detail"]
        assert "***REDACTED***" in ev["summary"]

        # JobManager.read_logs redacts BEFORE grep (no grep oracle!) and redacts command
        jm = harness.state.job_mgr
        log_file = harness.log_dir / "job_secret_1.log"
        log_file.write_text(
            "boot ok\n"
            "leaked=supersecret_extended_token_99\n"
            + ("A" * 1000)
            + "\n"
            + "line2=supersecret\n",
            encoding="utf-8",
        )
        jm._jobs["job_secret_1"] = {
            "job_id": "job_secret_1",
            "name": "train",
            "command": "python train.py --key supersecret_extended_token_99",
            "cwd": str(harness.wdir),
            "gpu_ids": "",
            "pid": 99999,
            "status": "completed",
            "exit_code": 0,
            "started_at": time.time() - 5,
            "ended_at": time.time(),
            "log_path": str(log_file),
        }
        jm._persist_index()
        idx_raw = (harness.log_dir / "jobs_index.json").read_text(encoding="utf-8")
        assert "supersecret" not in idx_raw
        assert "***REDACTED***" in idx_raw

        listed = jm.list_jobs()
        assert "supersecret" not in listed[0]["command"]

        # Grep for the raw secret MUST return 0 lines (redacted before grep!)
        grep_oracle = jm.read_logs("job_secret_1", tail_lines=50, grep="supersecret")
        assert grep_oracle["logs"] == ""
        assert grep_oracle["returned_lines"] == 0

        full_logs = jm.read_logs("job_secret_1", tail_lines=50)
        assert "supersecret" not in full_logs["logs"]
        assert "extended_token" not in full_logs["logs"]
        assert "***REDACTED***" in full_logs["logs"]

        # JobManager.read_logs_chunk aligns to newline before redacting so secrets aren't split
        ch1 = jm.read_logs_chunk("job_secret_1", offset=0, max_bytes=1024)
        ch2 = jm.read_logs_chunk("job_secret_1", offset=ch1["next_offset"], max_bytes=1024)
        combined = ch1["chunk"] + ch2["chunk"]
        assert "supersecret" not in combined
        assert "extended_token" not in combined
        assert "***REDACTED***" in combined

        # PtySession._bash_dollar_quote and live_snapshot redaction (loaded via AST without POSIX pty)
        pty_ns = load_worker_symbols(
            "clean_tqdm",
            "PtySession",
            extra_globals={"WORKING_DIR": harness.wdir, "STATE": harness.state},
        )
        quoted = pty_ns["PtySession"]._bash_dollar_quote("a'b\\c\nd$(rm -rf /)`id`")
        assert "\n" not in quoted
        assert quoted.startswith("$'") and quoted.endswith("'")
        assert r"\'" in quoted and r"\\" in quoted and r"\n" in quoted

        fake_pty = pty_ns["PtySession"].__new__(pty_ns["PtySession"])
        fake_pty.name = "default"
        fake_pty._live_lock = threading.Lock()
        fake_pty._live_running = True
        fake_pty._live_cmd = "curl -H 'Auth: supersecret_extended_token_99' https://example.com"
        fake_pty._live_started = time.monotonic()
        fake_pty._live_sentinel = ""
        fake_pty._live_buf = bytearray(b"output token=supersecret_extended_token_99 done\n")
        snap = fake_pty.live_snapshot()
        assert snap is not None
        assert "supersecret" not in snap["command"]
        assert "supersecret" not in snap["output"]
        assert "***REDACTED***" in snap["output"]

        # WorkerHandler error responses redact any vault secret that appears in exception text
        r_err = httpx.post(
            f"{harness.base_url}/fs/download_range",
            json={"remote_path": str(harness.wdir / "missing_supersecret_extended_token_99.bin")},
            headers=_auth_headers(harness.token),
        )
        assert r_err.status_code == 404
        assert "supersecret" not in r_err.text
        assert "***REDACTED***" in r_err.text
    finally:
        harness.close()


def test_client_secrets_and_proxy_url_error_scrubbing(
    sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy_url = "https://kkb-production.jupyter-proxy.kaggle.net/k/987654321/TOP_SECRET_PROXY_TOK/proxy/8765"
    assert (
        _redact_proxy_url(f"{proxy_url}/status?token=QUERY_SECRET_123")
        == "https://kkb-production.jupyter-proxy.kaggle.net/k/987654321/***/proxy/8765/status?token=***"
    )
    # Non-numeric / alphanumeric UUID proxy kernel IDs must also be redacted
    alnum_proxy = "https://kkb-production.jupyter-proxy.kaggle.net/k/nb-uuid-9a7f/ALNUM_SECRET_TOK/proxy/8765/status"
    assert (
        _redact_proxy_url(alnum_proxy)
        == "https://kkb-production.jupyter-proxy.kaggle.net/k/nb-uuid-9a7f/***/proxy/8765/status"
    )

    sess = ActiveSession(
        session_id="s_att",
        worker_token="tok",
        kernel_ref="attached",
        tunnel_url=proxy_url,
        slot="1",
    )
    sess.attached = True  # type: ignore[attr-defined]
    client = WorkerClient(sample_settings, slot="1", session_override=sess)

    # _refresh_endpoint MUST immediately return None without hitting Kaggle API
    api_called = {"flag": False}
    monkeypatch.setattr(
        "kaggle_mcp.client.get_kaggle_api",
        lambda _s: api_called.__setitem__("flag", True),
    )
    assert client._refresh_endpoint(sess) is None
    assert api_called["flag"] is False

    # ConnectError on attached proxy URL MUST NOT leak proxy token in message or __cause__
    def _boom_connect(*_a: Any, **_kw: Any) -> Any:
        raise httpx.ConnectError(f"Failed connecting to {proxy_url}/status")

    monkeypatch.setattr(httpx.Client, "request", _boom_connect)
    with pytest.raises(RuntimeError) as conn_exc:
        client.status()
    assert "TOP_SECRET_PROXY_TOK" not in str(conn_exc.value)
    assert "/k/987654321/***/proxy/8765" in str(conn_exc.value)
    assert conn_exc.value.__cause__ is None

    # secrets_set error scrubbing MUST strip secret values AND chain from None
    monkeypatch.setattr(
        client,
        "_request",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            RuntimeError("Proxy echoed HF_SECRET_VALUE_99999 and " + proxy_url)
        ),
    )
    with pytest.raises(RuntimeError) as sec_exc:
        client.secrets_set({"HF_TOKEN": "HF_SECRET_VALUE_99999"})
    assert "HF_SECRET_VALUE_99999" not in str(sec_exc.value)
    assert "TOP_SECRET_PROXY_TOK" not in str(sec_exc.value)
    assert "***REDACTED***" in str(sec_exc.value)
    assert sec_exc.value.__cause__ is None


# ---------------------------------------------------------------------------
# 3. ATTACHED Mode Compatibility Tests
# ---------------------------------------------------------------------------


def test_attached_mode_disables_gzip_skips_tunnels_and_compiles_without_kaggle_creds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Template compiles & defaults cleanly when attached=True and Kaggle creds omitted
    src = WORKER_TEMPLATE_PATH.read_text(encoding="utf-8")
    cfg = {
        "session_id": "attached_sess_1",
        "worker_token": "tok_attached_1",
        "attached": True,
    }
    b64 = base64.b64encode(json.dumps(cfg).encode("utf-8")).decode("ascii")
    rendered = src.replace("__BOOTSTRAP_CONFIG_B64__", b64)
    compile(rendered, str(WORKER_TEMPLATE_PATH), "exec")
    assert "MAX_LIFETIME_SEC >= 10**8" in src

    # 2. ATTACHED=True disables gzip in _send_json even for >2KB JSON with Accept-Encoding: gzip
    h_att = _TestWorkerHarness(tmp_path / "att", attached=True)
    h_std = _TestWorkerHarness(tmp_path / "std", attached=False)
    try:
        for idx in range(25):
            (h_att.wdir / f"file_{idx:02d}_padding_for_gzip_threshold.txt").write_text("x", encoding="utf-8")
            (h_std.wdir / f"file_{idx:02d}_padding_for_gzip_threshold.txt").write_text("x", encoding="utf-8")

        r_att = httpx.post(
            f"{h_att.base_url}/fs/list",
            json={"path": str(h_att.wdir)},
            headers=_auth_headers(h_att.token, **{"Accept-Encoding": "gzip"}),
        )
        assert r_att.status_code == 200
        assert "content-encoding" not in {k.lower() for k in r_att.headers}
        assert len(r_att.json()["entries"]) >= 25

        r_std = httpx.post(
            f"{h_std.base_url}/fs/list",
            json={"path": str(h_std.wdir)},
            headers=_auth_headers(h_std.token, **{"Accept-Encoding": "gzip"}),
        )
        assert r_std.status_code == 200
        assert r_std.headers.get("content-encoding", "").lower() == "gzip"
        assert len(r_std.json()["entries"]) >= 25

        assert httpx.get(
            f"{h_att.base_url}/status",
            headers=_auth_headers(h_att.token),
        ).json()["attached"] is True
    finally:
        h_att.close()
        h_std.close()

    # 3. ATTACHED=True makes cloudflared/tailscale/sdk-upgrade/publish_state strict no-ops
    called = {"subproc": 0, "url": 0}
    fake_sub = SimpleNamespace(
        run=lambda *a, **k: called.__setitem__("subproc", called["subproc"] + 1),
        Popen=lambda *a, **k: called.__setitem__("subproc", called["subproc"] + 1),
    )
    fake_url = SimpleNamespace(
        request=SimpleNamespace(
            urlretrieve=lambda *a, **k: called.__setitem__("url", called["url"] + 1)
        )
    )
    att_ns = load_worker_symbols(
        "ensure_kaggle_sdk_for_publish",
        "publish_state",
        "start_tailscale_if_configured",
        "cloudflared_supervisor",
        extra_globals={
            "ATTACHED": True,
            "STATE": SimpleNamespace(kaggle_sdk_ready=False, tunnel_url="", ts_url=""),
            "KAGGLE_SECRET": "KGAT_test",
            "STATE_DATASET_REF": "alice/state",
            "TS_AUTHKEY": "tskey-abc",
            "TMP_DIR": tmp_path,
            "SHUTDOWN_EVENT": threading.Event(),
            "subprocess": fake_sub,
            "urllib": fake_url,
        },
    )
    att_ns["ensure_kaggle_sdk_for_publish"]()
    att_ns["publish_state"]("running")
    att_ns["start_tailscale_if_configured"]()
    att_ns["cloudflared_supervisor"]()
    assert called == {"subproc": 0, "url": 0}


def test_sync_streaming_pack_to_file_and_unpack_file_limits(tmp_path: Path) -> None:
    proj = tmp_path / "stream_proj"
    proj.mkdir()
    (proj / "a.txt").write_text("hello stream\n", encoding="utf-8")
    (proj / ".env").write_text("SECRET=skip\n", encoding="utf-8")

    tar_out = tmp_path / "out.tar.gz"
    sz = pack_tar_gz_to_file(proj, tar_out, compresslevel=1)
    assert sz > 0 and tar_out.is_file()

    dest = tmp_path / "extracted_stream"
    names = unpack_tar_gz_file(tar_out, dest)
    assert (dest / "stream_proj" / "a.txt").read_text(encoding="utf-8") == "hello stream\n"
    assert not (dest / "stream_proj" / ".env").exists()
    assert "stream_proj/a.txt" in names

    # Enforce max_bytes cap on unpack_tar_gz_file
    with pytest.raises(ValueError, match="maximum safe extraction limit"):
        unpack_tar_gz_file(tar_out, tmp_path / "capped", max_bytes=4)


def test_chunked_push_blocks_secret_file_pull_size_change_and_fifo_skip(
    tmp_path: Path, sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _TestWorkerHarness(tmp_path)
    try:
        client = harness.make_client(sample_settings)

        # 1. Oversized .env file MUST still be rejected by fs_push (never bypasses is_secret_file)
        big_env = tmp_path / ".env"
        big_env.write_text("SECRET=" + ("X" * 5000) + "\n", encoding="utf-8")
        with pytest.raises(PermissionError, match="Refused to pack credential file"):
            client.fs_push(str(big_env), str(harness.wdir), chunk_size=1024)

        # 2. Remote file changing size mid-download aborts cleanly & removes .part
        f_mut = harness.wdir / "mutating.bin"
        f_mut.write_bytes(b"A" * 4096)
        orig_req = client._request
        calls = {"n": 0}

        def _mutating_req(method: str, path: str, **kwargs: Any) -> httpx.Response:
            calls["n"] += 1
            if path == "/fs/download_range" and calls["n"] == 2:
                f_mut.write_bytes(b"A" * 6000)
            return orig_req(method, path, **kwargs)

        monkeypatch.setattr(client, "_request", _mutating_req)
        mut_dest = tmp_path / "mut_out"
        with pytest.raises(RuntimeError, match="size changed mid-download"):
            client.fs_pull(str(f_mut), str(mut_dest), chunk_size=2048)
        assert not list(mut_dest.glob("*.part"))
        assert not (mut_dest / "mutating.bin").exists()

        # 3. Directory tar archive preparation skips FIFOs/non-regular entries cleanly (no hang)
        fifo_dir = harness.wdir / "fifo_dir"
        fifo_dir.mkdir()
        regular = fifo_dir / "keep.txt"
        fake_fifo = fifo_dir / "pipe_fifo"
        regular.write_text("regular-ok", encoding="utf-8")
        fake_fifo.write_text("pretend-fifo", encoding="utf-8")

        real_lstat = os.lstat

        def _lstat_with_fifo(p: Any, *args: Any, **kwargs: Any) -> Any:
            st = real_lstat(p, *args, **kwargs)
            if Path(p) == fake_fifo:
                return SimpleNamespace(st_mode=stat.S_IFIFO | 0o600, st_size=0)
            return st

        monkeypatch.setattr(os, "lstat", _lstat_with_fifo)
        data, hdrs = harness.state.downloads.read_range(remote_path=str(fifo_dir), offset=0, length=65536)
        assert hdrs["X-Mode"] == "tar"
        tar_path = tmp_path / "fifo_check.tar.gz"
        tar_path.write_bytes(data)
        out_fifo = tmp_path / "fifo_out"
        extracted = unpack_tar_gz_file(tar_path, out_fifo)
        assert (out_fifo / "fifo_dir" / "keep.txt").read_text(encoding="utf-8") == "regular-ok"
        assert not (out_fifo / "fifo_dir" / "pipe_fifo").exists()
        assert all("pipe_fifo" not in name for name in extracted)
    finally:
        harness.close()


def test_pty_vault_sync_chunked_lines_max_canon_short_write_and_marker_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns = load_worker_symbols(
        "clean_tqdm",
        "SecretsVault",
        "PtySession",
        extra_globals={
            "WORKING_DIR": tmp_path,
            "uuid": uuid,
            "select": SimpleNamespace(select=lambda r, w, x, t=0: (r, w, [])),
        },
    )
    PtySession = ns["PtySession"]
    vault = ns["SecretsVault"]()

    # 1. >4 KB secret with quotes, backslashes, newlines, tabs, control bytes, and Vietnamese UTF-8
    big_val = ("token'with\\slash\nline\t日本語_tiếng_Việt_\x07_" * 250)  # > 10 KB UTF-8
    assert len(big_val.encode("utf-8")) > 10000
    vault.set_many({"BIG_SECRET": big_val, "EMPTY_SECRET": ""})

    lines = PtySession._build_vault_sync_lines(
        removed_keys=["OLD_KEY"],
        secrets_snap=vault.snapshot(),
        max_line_bytes=2048,
    )
    assert "set +o history" in lines[0] and "unset HISTFILE" in lines[0]
    assert "unset OLD_KEY" in lines
    assert "export EMPTY_SECRET=''" in lines
    for ln in lines:
        assert "\n" not in ln
        assert len(ln.encode("utf-8")) <= 2048

    big_lines = [ln for ln in lines if ln.startswith(("export BIG_SECRET=$'", "BIG_SECRET+=$'"))]
    assert len(big_lines) >= 6
    assert big_lines[0].startswith("export BIG_SECRET=$'")
    assert all(ln.startswith("BIG_SECRET+=$'") for ln in big_lines[1:])

    # Verify ANSI-C unescaping of concatenated chunks reconstructs exact original >10 KB value
    def _unescape_dollar_ansi(lit: str) -> str:
        assert lit.startswith("$'") and lit.endswith("'")
        inner = lit[2:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            if inner[i] == "\\":
                nxt = inner[i + 1]
                if nxt == "n":
                    out.append("\n")
                    i += 2
                elif nxt == "r":
                    out.append("\r")
                    i += 2
                elif nxt == "t":
                    out.append("\t")
                    i += 2
                elif nxt in {"\\", "'"}:
                    out.append(nxt)
                    i += 2
                elif nxt == "x":
                    out.append(chr(int(inner[i + 2 : i + 4], 16)))
                    i += 4
                else:
                    raise AssertionError(f"Unexpected escape \\{nxt}")
            else:
                out.append(inner[i])
                i += 1
        return "".join(out)

    reconstructed = "".join(_unescape_dollar_ansi(ln.split("=", 1)[1]) for ln in big_lines)
    assert reconstructed == big_val

    # 2. _write_all handles BlockingIOError + 7-byte short writes without losing bytes
    written_buf = bytearray()
    write_calls = {"n": 0}

    def _short_write(_fd: int, chunk: memoryview | bytes) -> int:
        write_calls["n"] += 1
        if write_calls["n"] % 3 == 0:
            raise BlockingIOError("EAGAIN")
        piece = bytes(chunk)[:7]
        written_buf.extend(piece)
        return len(piece)

    fake_pty = PtySession.__new__(PtySession)
    fake_pty.master_fd = 99
    fake_pty.proc = SimpleNamespace(poll=lambda: None)
    fake_pty._vault_version = 0
    fake_pty._vault_keys = {"OLD_KEY"}
    ns["select"] = SimpleNamespace(select=lambda r, w, x, t=0: ([], w, []))
    monkeypatch.setattr(os, "write", _short_write)
    assert fake_pty._write_all(b"0123456789abcdefghijklmnopqrstuvwxyz", timeout_sec=2.0) is True
    assert bytes(written_buf) == b"0123456789abcdefghijklmnopqrstuvwxyz"

    # 3. _sync_vault_env MUST NOT advance _vault_version when marker is missing (EOF/timeout)
    sent_lines: list[bytes] = []
    monkeypatch.setattr(os, "write", lambda _fd, b: (sent_lines.append(bytes(b)), len(b))[1])
    monkeypatch.setattr(os, "read", lambda _fd, _n: b"")  # EOF before marker
    ns["select"] = SimpleNamespace(select=lambda r, w, x, t=0: (r, w, []))
    fake_pty._sync_vault_env(vault)
    assert fake_pty._vault_version == 0
    assert fake_pty._vault_keys == {"OLD_KEY"}

    # 4. _sync_vault_env advances _vault_version and _vault_keys once marker IS observed
    fixed_uid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    ns["uuid"] = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=fixed_uid))
    read_queue = [f"\n__MCP_ENV_{fixed_uid}__\n".encode(), b""]
    monkeypatch.setattr(os, "read", lambda _fd, _n: read_queue.pop(0) if read_queue else b"")
    fake_pty._sync_vault_env(vault)
    assert fake_pty._vault_version == vault.version_and_snapshot()[0]
    assert fake_pty._vault_keys == {"BIG_SECRET", "EMPTY_SECRET"}


