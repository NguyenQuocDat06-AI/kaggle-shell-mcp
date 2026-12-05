"""Offline unit & security tests for config v1.2 fields, p2p ([kgsh-hs1], GCS split, iroh), and gc."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kaggle_mcp import gc, launcher, p2p
from kaggle_mcp.config import (
    ActiveSession,
    Settings,
    load_active_session,
    load_settings,
    save_active_session,
)

# ---------------------------------------------------------------------------
# 1. config.py v1.2 backward compatibility & KGSH_TRANSPORT
# ---------------------------------------------------------------------------


def test_active_session_backward_compat_and_new_v12_fields(isolated_state_dir: Path) -> None:
    # Legacy sessions.json without kernel_session_id / transport / spec_hash
    legacy_payload = {
        "slots": {
            "1": {
                "session_id": "legacy123",
                "worker_token": "tok_legacy",
                "kernel_ref": "alice/kaggle-mcp-worker",
                "tunnel_url": "https://legacy.trycloudflare.com",
                "slot": "1",
                "mode": "live",
                "status": "ready",
            }
        }
    }
    (isolated_state_dir / "sessions.json").write_text(json.dumps(legacy_payload), encoding="utf-8")

    loaded = load_active_session("1")
    assert loaded is not None
    assert loaded.session_id == "legacy123"
    assert loaded.kernel_session_id is None
    assert loaded.transport == ""
    assert loaded.spec_hash == ""

    # Roundtrip with v1.2 fields
    v12 = ActiveSession(
        session_id="direct123",
        worker_token="tok_direct",
        kernel_ref="alice/kaggle-mcp-worker-2",
        tunnel_url="https://kkb.jupyter-proxy.kaggle.net/k/1/tok/proxy/8765",
        slot="2",
        attached=True,
        kernel_session_id=987654321,
        transport="direct",
        spec_hash="a1b2c3d4e5f6",
    )
    save_active_session(v12, slot="2")
    loaded2 = load_active_session("2")
    assert loaded2 is not None
    assert loaded2.kernel_session_id == 987654321
    assert loaded2.transport == "direct"
    assert loaded2.spec_hash == "a1b2c3d4e5f6"


def test_load_settings_reads_kgsh_transport_and_resolve_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KAGGLE_USERNAME", "alice")
    monkeypatch.setenv("KAGGLE_API_TOKEN", "KGAT_test_token")
    monkeypatch.setenv("KGSH_TRANSPORT", "Direct ")

    settings = load_settings()
    assert settings.default_transport == "direct"
    assert launcher.resolve_transport("auto", settings) == "direct"
    assert launcher.resolve_transport("cloudflare", settings) == "cloudflare"

    # Unset KGSH_TRANSPORT falls back to backward-compatible cloudflare
    default_s = Settings(kaggle_username="alice", kaggle_secret="KGAT_x")
    assert launcher.resolve_transport("auto", default_s) == "cloudflare"

    with pytest.raises(ValueError, match="Unsupported transport"):
        launcher.resolve_transport("invalid-proto", default_s)

    bad_default = Settings(kaggle_username="alice", kaggle_secret="KGAT_x", default_transport="bogus")
    with pytest.raises(ValueError, match="Unsupported KGSH_TRANSPORT"):
        launcher.resolve_transport("auto", bad_default)


# ---------------------------------------------------------------------------
# 2. p2p.py Sealed [kgsh-hs1] Handshake Crypto & Replay Hardening
# ---------------------------------------------------------------------------


def test_handshake_roundtrip_multi_block_and_exact_wire_format() -> None:
    token = "a" * 64
    payload = {
        "session_id": "sess_abc123",
        "transport": "iroh",
        "tunnel_url": "",
        "ts_url": "",
        "iroh_ticket": "node" + "x" * 180,  # Forces multi-block SHAKE256-CTR (ctr=0,1,2,3)
        "ts": 1700000000.5,
    }

    sealed1 = p2p.seal_handshake_payload(token, payload)
    sealed2 = p2p.seal_handshake_payload(token, payload)
    assert sealed1.startswith("[kgsh-hs1] ")
    assert sealed1 != sealed2  # Fresh random 16B nonce per seal

    # Verify exact wire layout shared with worker_template.py
    b64_part = sealed1.split(" ", 1)[1]
    raw = base64.urlsafe_b64decode(b64_part + "=" * (-len(b64_part) % 4))
    assert raw[0] == 1
    nonce = raw[1:17]
    ct = raw[17:-32]
    tag = raw[-32:]
    enc_key = hmac.new(token.encode("utf-8"), b"kgsh-hs1:enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(token.encode("utf-8"), b"kgsh-hs1:mac:" + nonce, hashlib.sha256).digest()
    expected_tag = hmac.new(mac_key, b"kgsh-hs1:tag:" + b"\x01" + nonce + ct, hashlib.sha256).digest()
    assert hmac.compare_digest(tag, expected_tag)

    # Verify CTR keystream formula independently
    pt_expected = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ks = bytearray()
    ctr = 0
    while len(ks) < len(pt_expected):
        ks.extend(hashlib.shake_256(b"kgsh-hs1:ctr:" + enc_key + nonce + struct.pack(">I", ctr)).digest(64))
        ctr += 1
    assert bytes(a ^ b for a, b in zip(pt_expected, ks[: len(pt_expected)], strict=True)) == ct

    # Open both padded and unpadded variants
    assert p2p.open_handshake_payload(token, sealed1, expected_session_id="sess_abc123") == payload
    unpadded = f"[kgsh-hs1] {b64_part.rstrip('=')}"
    assert p2p.open_handshake_payload(token, unpadded, expected_session_id="sess_abc123") == payload


def test_handshake_rejects_tamper_wrong_key_replay_and_clock_skew() -> None:
    token = "secret_worker_token_0123456789abcdef"
    now = 1700000100.0
    payload = {"session_id": "s1", "tunnel_url": "https://ok.trycloudflare.com", "ts": now}
    sealed = p2p.seal_handshake_payload(token, payload)
    b64_part = sealed.split(" ", 1)[1]
    raw = bytearray(base64.urlsafe_b64decode(b64_part + "=" * (-len(b64_part) % 4)))

    # Flip 1 bit in version, nonce, ciphertext, and tag -> EVERY tamper must return None
    for idx in (0, 5, 20, len(raw) - 1):
        tampered = bytearray(raw)
        tampered[idx] ^= 0x01
        tline = f"[kgsh-hs1] {base64.urlsafe_b64encode(bytes(tampered)).decode('ascii')}"
        seen_check: set[bytes] = set()
        assert p2p.open_handshake_payload(token, tline, seen_nonces=seen_check) is None
        # Tampered frame MUST NOT poison seen_nonces cache!
        assert len(seen_check) == 0

    # Wrong token fails verification
    assert p2p.open_handshake_payload("wrong_token_" + "0" * 24, sealed) is None

    # Empty token raises ValueError
    with pytest.raises(ValueError, match="worker_token"):
        p2p.seal_handshake_payload("", payload)
    with pytest.raises(ValueError, match="worker_token"):
        p2p.open_handshake_payload("   ", sealed)

    # Replay rejection with seen_nonces
    seen: set[bytes] = set()
    assert p2p.open_handshake_payload(token, sealed, expected_session_id="s1", seen_nonces=seen) == payload
    assert len(seen) == 1
    assert p2p.open_handshake_payload(token, sealed, expected_session_id="s1", seen_nonces=seen) is None

    # Session ID mismatch
    assert p2p.open_handshake_payload(token, sealed, expected_session_id="other_sid") is None

    # Clock skew rejection in BOTH directions (past & future)
    assert p2p.open_handshake_payload(token, sealed, max_age_sec=60.0, now=now + 30.0) == payload
    assert p2p.open_handshake_payload(token, sealed, max_age_sec=60.0, now=now + 120.0) is None
    assert p2p.open_handshake_payload(token, sealed, max_age_sec=60.0, now=now - 120.0) is None

    # Oversized payload rejected on seal
    with pytest.raises(ValueError, match="maximum size"):
        p2p.seal_handshake_payload(token, {"blob": "x" * (p2p.HANDSHAKE_MAX_PLAINTEXT_BYTES + 100)})


def test_handshake_scans_noisy_sse_logs_newest_first() -> None:
    token = "worker_tok_9876543210abcdef"
    old_line = p2p.seal_handshake_payload(token, {"session_id": "s1", "tunnel_url": "https://old.trycloudflare.com"})
    other_tok_line = p2p.seal_handshake_payload("other_session_tok_1234", {"session_id": "s0", "tunnel_url": "https://x"})
    new_line = p2p.seal_handshake_payload(token, {"session_id": "s1", "tunnel_url": "https://new.trycloudflare.com"})

    sse_log = "\n".join(
        [
            "[worker] booting session=s1",
            other_tok_line,
            old_line,
            "[kgsh-hs1] NOT_VALID_BASE64_OR_TAMPERED_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            new_line,
            "[worker] ready",
        ]
    )
    opened = p2p.open_handshake_payload(token, sse_log, expected_session_id="s1")
    assert opened is not None
    assert opened["tunnel_url"] == "https://new.trycloudflare.com"


# ---------------------------------------------------------------------------
# 3. p2p.py Brokered Presigned GCS Split-Protocol
# ---------------------------------------------------------------------------


def _build_fake_gcs_kaggle_api(
    *,
    create_url: str,
    blob_token: str = "opaque_blob_tok_secret",
    dataset_exists: bool = False,
) -> tuple[Any, dict[str, Any]]:
    recorded: dict[str, Any] = {
        "start_blob_req": None,
        "create_dataset_req": None,
        "create_version_req": None,
    }

    class FakeBlobClient:
        def start_blob_upload(self, req: Any) -> Any:
            recorded["start_blob_req"] = req
            return SimpleNamespace(token=blob_token, create_url=create_url)

    class FakeDatasetClient:
        def create_dataset(self, req: Any) -> Any:
            recorded["create_dataset_req"] = req
            return SimpleNamespace(error=None, url=f"https://www.kaggle.com/datasets/{req.owner_slug}/{req.slug}")

        def create_dataset_version(self, req: Any) -> Any:
            recorded["create_version_req"] = req
            return SimpleNamespace(
                error=None,
                url=f"https://www.kaggle.com/datasets/{req.owner_slug}/{req.dataset_slug}",
            )

    class FakeKaggleClient:
        def __init__(self) -> None:
            self.blobs = SimpleNamespace(blob_api_client=FakeBlobClient())
            self.datasets = SimpleNamespace(dataset_api_client=FakeDatasetClient())

        def __enter__(self) -> FakeKaggleClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class FakeApi:
        def build_kaggle_client(self) -> FakeKaggleClient:
            return FakeKaggleClient()

        def dataset_list_files(self, ds_ref: str) -> Any:
            if dataset_exists:
                return SimpleNamespace(files=[])
            raise RuntimeError(f"404 dataset {ds_ref} not found")

    return FakeApi(), recorded


def test_publish_remote_file_via_gcs_new_and_existing_dataset(
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    presigned = "https://storage.googleapis.com/kaggle-data/upload?X-Goog-Signature=SECRET_SIG_123"
    fake_api, rec = _build_fake_gcs_kaggle_api(create_url=presigned, dataset_exists=False)
    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: fake_api)

    gcs_calls: list[tuple[str, str]] = []

    class FakeWorkerClient:
        def fs_inspect(self, rp: str) -> dict[str, Any]:
            return {"path": rp, "kind": "binary_info", "size_bytes": 4096}

        def fs_gcs_put(self, rp: str, url: str) -> dict[str, Any]:
            gcs_calls.append((rp, url))
            return {"ok": True, "bytes_uploaded": 4096, "sha256": "deadbeef" * 8}

    res = p2p.publish_remote_file_via_gcs(
        sample_settings,
        FakeWorkerClient(),
        "/kaggle/working/model.safetensors",
        "my-trained-weights",
        title="My Trained Weights",
        public=False,
    )
    assert res["ok"] is True
    assert res["created_new"] is True
    assert res["dataset_ref"] == "alice/my-trained-weights"
    assert res["brokered_gcs"] is True
    assert gcs_calls == [("/kaggle/working/model.safetensors", presigned)]
    assert rec["start_blob_req"].name == "model.safetensors"
    assert rec["start_blob_req"].content_length == 4096
    assert rec["create_dataset_req"].slug == "my-trained-weights"
    assert rec["create_dataset_req"].is_private is True
    assert rec["create_dataset_req"].files[0].token == "opaque_blob_tok_secret"
    # Ensure secrets NEVER leak into returned dict
    res_json = json.dumps(res)
    assert "SECRET_SIG_123" not in res_json
    assert "opaque_blob_tok_secret" not in res_json

    # Existing dataset -> create_dataset_version
    fake_api2, rec2 = _build_fake_gcs_kaggle_api(create_url=presigned, dataset_exists=True)
    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: fake_api2)
    res2 = p2p.publish_remote_file_via_gcs(
        sample_settings,
        FakeWorkerClient(),
        "/kaggle/working/model.safetensors",
        "alice/my-trained-weights",
    )
    assert res2["created_new"] is False
    assert rec2["create_version_req"].owner_slug == "alice"
    assert rec2["create_version_req"].dataset_slug == "my-trained-weights"
    assert rec2["create_version_req"].body.files[0].token == "opaque_blob_tok_secret"


def test_publish_remote_file_via_gcs_blocks_ssrf_bad_slug_and_redacts_errors(
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeWorkerClient:
        def __init__(self, fail_put: bool = False) -> None:
            self.fail_put = fail_put
            self.put_called = False

        def fs_inspect(self, rp: str) -> dict[str, Any]:
            return {"path": rp, "size_bytes": 128}

        def fs_gcs_put(self, rp: str, url: str) -> dict[str, Any]:
            self.put_called = True
            if self.fail_put:
                raise RuntimeError(f"PUT failed to {url} with token opaque_blob_tok_secret")
            return {"ok": True, "bytes_uploaded": 128, "sha256": "0" * 64}

    # Block non-Google / HTTP / metadata / userinfo / backslash parser-differential presigned URLs BEFORE calling worker
    for bad_url in (
        "http://storage.googleapis.com/bucket/obj",
        "https://evil.example.com/upload",
        "https://169.254.169.254/latest/meta-data",
        "https://attacker@storage.googleapis.com/bucket/obj",
        "https://storage.googleapis.com:8443/bucket/obj",
        "https://evil.com\\@storage.googleapis.com/bucket/obj",
        "https://storage.googleapis.com\\evil/bucket/obj",
    ):
        fake_api, _ = _build_fake_gcs_kaggle_api(create_url=bad_url)
        monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s, a=fake_api: a)
        wc = FakeWorkerClient()
        with pytest.raises(ValueError):
            p2p.publish_remote_file_via_gcs(sample_settings, wc, "/kaggle/working/a.bin", "valid-dataset-slug")
        assert wc.put_called is False

    # Block cross-owner / traversal / too-short dataset slugs
    wc_slug = FakeWorkerClient()
    for bad_slug in ("bob/my-dataset-1", "../escape-slug", "short"):
        with pytest.raises(ValueError):
            p2p.publish_remote_file_via_gcs(sample_settings, wc_slug, "/kaggle/working/a.bin", bad_slug)

    # Redact presigned create_url & blob_token if worker raises an error
    secret_url = "https://storage.googleapis.com/kaggle-data/up?X-Goog-Signature=TOP_SECRET_SIG"
    fake_api_err, _ = _build_fake_gcs_kaggle_api(create_url=secret_url)
    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: fake_api_err)
    with pytest.raises(RuntimeError) as exc_info:
        p2p.publish_remote_file_via_gcs(
            sample_settings,
            FakeWorkerClient(fail_put=True),
            "/kaggle/working/a.bin",
            "valid-dataset-slug",
        )
    assert "TOP_SECRET_SIG" not in str(exc_info.value)
    assert "opaque_blob_tok_secret" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# 4. p2p.py iroh / dumbpipe Connector Helper
# ---------------------------------------------------------------------------


def test_validate_iroh_ticket_blocks_cli_and_shell_injection() -> None:
    good = "nodea1b2c3d4e5f6g7h8i9j0_ABC-123"
    assert p2p.validate_iroh_ticket(good) == good

    for bad in (
        "",
        "short",
        "--help",
        "-oProxyCommand=calc",
        "node1234567890abcdef; rm -rf /",
        "node1234567890abcdef && whoami",
        "node1234567890abcdef\n--evil",
        "node1234567890abcdef\x00tail",
        "node 1234567890abcdef",
        "$(id)1234567890abcdef",
    ):
        with pytest.raises(ValueError):
            p2p.validate_iroh_ticket(bad)


def test_start_local_iroh_forward_loopback_lifecycle_and_error_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket = "node1234567890abcdefXYZ987654"
    # Spawn a real Python subprocess simulating dumbpipe listening on 127.0.0.1:<port>
    stub = tmp_path / "fake_dumbpipe.py"
    stub.write_text(
        "import socket, sys, time\n"
        "assert sys.argv[1] == 'connect-tcp'\n"
        "assert sys.argv[2] == '--addr'\n"
        "host, port_s = sys.argv[3].split(':')\n"
        "assert host == '127.0.0.1'\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "s.bind((host, int(port_s)))\n"
        "s.listen(1)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    captured_argv: list[list[str]] = []
    real_popen = subprocess.Popen

    def _wrapped_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        assert kwargs.get("shell") is False
        captured_argv.append(list(argv))
        # Replace fake bin path with `[sys.executable, str(stub)]`
        return real_popen([sys.executable, str(stub), *argv[1:]], **kwargs)

    monkeypatch.setattr(p2p.subprocess, "Popen", _wrapped_popen)

    handle = p2p.start_local_iroh_forward(ticket, local_port=0, binary="/fake/dumbpipe", startup_timeout_sec=3.0)
    try:
        assert handle.local_host == "127.0.0.1"
        assert 1024 <= handle.local_port <= 65535
        assert handle.base_url == f"http://127.0.0.1:{handle.local_port}"
        assert handle.is_running() is True
        assert captured_argv[0] == [
            "/fake/dumbpipe",
            "connect-tcp",
            "--addr",
            f"127.0.0.1:{handle.local_port}",
            ticket,
        ]
    finally:
        handle.stop()

    assert handle.is_running() is False
    assert handle not in p2p._ALL_IROH_HANDLES

    # Reject privileged/invalid ports
    for bad_port in (80, -1, 70000, True):
        with pytest.raises(ValueError):
            p2p.start_local_iroh_forward(ticket, local_port=bad_port, binary="/fake/dumbpipe")  # type: ignore[arg-type]

    # Immediate subprocess failure redacts ticket from RuntimeError
    fail_stub = tmp_path / "fail_dumbpipe.py"
    fail_stub.write_text(
        "import sys; sys.stderr.write('connect failed for ' + sys.argv[-1]); sys.exit(2)\n",
        encoding="utf-8",
    )

    def _fail_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        return real_popen([sys.executable, str(fail_stub), *argv[1:]], **kwargs)

    monkeypatch.setattr(p2p.subprocess, "Popen", _fail_popen)
    with pytest.raises(RuntimeError) as exc_info:
        p2p.start_local_iroh_forward(ticket, local_port=0, binary="/fake/dumbpipe", startup_timeout_sec=2.0)
    assert ticket not in str(exc_info.value)


def test_locate_dumbpipe_binary_respects_env_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / ("dumbpipe.exe" if os.name == "nt" else "dumbpipe")
    fake_bin.write_bytes(b"bin")
    monkeypatch.setenv("KGSH_DUMBPIPE_BIN", str(fake_bin))
    assert p2p.locate_dumbpipe_binary() == str(fake_bin.resolve())


# ---------------------------------------------------------------------------
# 5. gc.py Safe Garbage Collector
# ---------------------------------------------------------------------------


def test_is_managed_temp_dataset_strict_prefix_and_owner(sample_settings: Settings) -> None:
    assert gc.is_managed_temp_dataset(sample_settings, "alice/kgsh-code-1") is True
    assert gc.is_managed_temp_dataset(sample_settings, "alice/kgsh-wheels") is True
    assert gc.is_managed_temp_dataset(sample_settings, "alice/kgsh-wheels-torch") is True
    assert gc.is_managed_temp_dataset(sample_settings, "alice/kaggle-mcp-state") is True
    assert gc.is_managed_temp_dataset(sample_settings, "alice/kaggle-mcp-state-2") is True

    # Strictly reject user datasets, substring traps, and other owners
    assert gc.is_managed_temp_dataset(sample_settings, "alice/my-competition-data") is False
    assert gc.is_managed_temp_dataset(sample_settings, "alice/kaggle-mcp-stateful") is False
    assert gc.is_managed_temp_dataset(sample_settings, "alice/kgsh-codebook") is False
    assert gc.is_managed_temp_dataset(sample_settings, "alice/kgsh-wheels2") is False
    assert gc.is_managed_temp_dataset(sample_settings, "bob/kgsh-code-1") is False
    assert gc.is_managed_temp_dataset(sample_settings, "invalid-no-slash") is False


def test_gc_dry_run_and_apply_protects_active_and_user_resources(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Active slot 1 session in sessions.json
    save_active_session(
        ActiveSession(
            session_id="active_s1",
            worker_token="tok1",
            kernel_ref="alice/kaggle-mcp-worker",
            state_dataset_ref="alice/kaggle-mcp-state",
            slot="1",
            mode="live",
            status="ready",
        ),
        slot="1",
    )

    deleted_kernels: list[str] = []
    deleted_datasets: list[tuple[str, str]] = []

    fake_kernels = [
        SimpleNamespace(ref="alice/kaggle-mcp-worker", title="worker-1"),          # Protected (active slot 1)
        SimpleNamespace(ref="alice/kaggle-mcp-worker-2", title="worker-2"),        # Protected (remote RUNNING)
        SimpleNamespace(ref="alice/kgsh-batch-1-111111", title="batch-queued"),    # Protected (remote QUEUED)
        SimpleNamespace(ref="alice/kgsh-batch-1-222222", title="batch-unknown"),   # Protected (fail-closed UNKNOWN)
        SimpleNamespace(ref="alice/kgsh-batch-1-333333", title="batch-new"),       # Protected (fail-closed NEW)
        SimpleNamespace(ref="alice/kgsh-batch-1-deadbe", title="batch-complete"),  # Candidate (COMPLETE)
        SimpleNamespace(ref="alice/kaggle-mcp-worker-3", title="worker-error"),    # Candidate (ERROR)
        SimpleNamespace(ref="alice/my-titanic-notebook", title="user-nb"),         # Ignored (user kernel!)
        SimpleNamespace(ref="bob/kaggle-mcp-worker", title="other-owner"),         # Ignored (other owner!)
    ]
    fake_datasets = [
        SimpleNamespace(ref="alice/kaggle-mcp-state", title="state-1", total_bytes=1024),      # Protected (active slot 1)
        SimpleNamespace(ref="alice/kgsh-code-1", title="code-1", total_bytes=2048),            # Protected (active slot 1)
        SimpleNamespace(ref="alice/kaggle-mcp-state-2", title="state-2", total_bytes=1024),    # Candidate
        SimpleNamespace(ref="alice/kgsh-code-batch-2", title="code-b2", total_bytes=4096),     # Candidate
        SimpleNamespace(ref="alice/kgsh-wheels-old", title="wheels-old", total_bytes=8192),    # Candidate
        SimpleNamespace(ref="alice/kaggle-mcp-stateful", title="user-trap", total_bytes=999),  # Ignored (user dataset!)
        SimpleNamespace(ref="alice/prod-training-data", title="prod", total_bytes=99999),      # Ignored (user dataset!)
        SimpleNamespace(ref="bob/kgsh-code-9", title="other-owner-ds", total_bytes=512),       # Ignored (other owner!)
    ]

    status_map = {
        "alice/kaggle-mcp-worker": {"status": "RUNNING", "failure_message": ""},
        "alice/kaggle-mcp-worker-2": {"status": "RUNNING", "failure_message": ""},
        "alice/kgsh-batch-1-111111": {"status": "QUEUED", "failure_message": ""},
        "alice/kgsh-batch-1-222222": {"status": "UNKNOWN", "failure_message": "timeout"},
        "alice/kgsh-batch-1-333333": {"status": "NEW", "failure_message": ""},
        "alice/kgsh-batch-1-deadbe": {"status": "COMPLETE", "failure_message": ""},
        "alice/kaggle-mcp-worker-3": {"status": "ERROR", "failure_message": ""},
    }

    class FakeApi:
        def kernels_list(self, mine: bool = True, page: int = 1, page_size: int = 100) -> list[Any]:
            return fake_kernels if page == 1 else []

        def dataset_list(self, mine: bool = True, page: int = 1) -> list[Any]:
            return fake_datasets if page == 1 else []

        def kernels_delete(self, ref: str, no_confirm: bool = True) -> None:
            deleted_kernels.append(ref)

        def dataset_delete(self, owner: str, slug: str, no_confirm: bool = True) -> bool:
            deleted_datasets.append((owner, slug))
            return True

    monkeypatch.setattr(gc, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(gc, "get_kernel_status", lambda _api, ref: status_map[ref])

    # 1. Default dry_run=True deletes NOTHING
    dry_res = gc.run_gc(sample_settings)
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert deleted_kernels == []
    assert deleted_datasets == []
    assert {k["ref"] for k in dry_res["candidates"]["kernels"]} == {
        "alice/kgsh-batch-1-deadbe",
        "alice/kaggle-mcp-worker-3",
    }
    assert {d["ref"] for d in dry_res["candidates"]["datasets"]} == {
        "alice/kaggle-mcp-state-2",
        "alice/kgsh-code-batch-2",
        "alice/kgsh-wheels-old",
    }
    assert {k["ref"] for k in dry_res["protected"]["kernels"]} == {
        "alice/kaggle-mcp-worker",
        "alice/kaggle-mcp-worker-2",
        "alice/kgsh-batch-1-111111",
        "alice/kgsh-batch-1-222222",
        "alice/kgsh-batch-1-333333",
    }
    assert {d["ref"] for d in dry_res["protected"]["datasets"]} == {
        "alice/kaggle-mcp-state",
        "alice/kgsh-code-1",
    }
    # User kernels/datasets must NEVER appear in candidates OR protected
    all_seen_refs = (
        {k["ref"] for k in dry_res["candidates"]["kernels"]}
        | {k["ref"] for k in dry_res["protected"]["kernels"]}
        | {d["ref"] for d in dry_res["candidates"]["datasets"]}
        | {d["ref"] for d in dry_res["protected"]["datasets"]}
    )
    assert "alice/my-titanic-notebook" not in all_seen_refs
    assert "bob/kaggle-mcp-worker" not in all_seen_refs
    assert "alice/kaggle-mcp-stateful" not in all_seen_refs
    assert "alice/prod-training-data" not in all_seen_refs

    # 2. Apply mode (dry_run=False) deletes ONLY candidates
    apply_res = gc.run_gc(sample_settings, dry_run=False)
    assert apply_res["ok"] is True
    assert apply_res["dry_run"] is False
    assert set(deleted_kernels) == {"alice/kgsh-batch-1-deadbe", "alice/kaggle-mcp-worker-3"}
    assert set(deleted_datasets) == {
        ("alice", "kaggle-mcp-state-2"),
        ("alice", "kgsh-code-batch-2"),
        ("alice", "kgsh-wheels-old"),
    }
    assert apply_res["summary"]["deleted_kernels"] == 2
    assert apply_res["summary"]["deleted_datasets"] == 3

    # 3. include_kernels=False / include_datasets=False flags
    deleted_kernels.clear()
    deleted_datasets.clear()
    ds_only = gc.run_gc(sample_settings, dry_run=False, include_kernels=False, include_datasets=True)
    assert ds_only["deleted"]["kernels"] == []
    assert len(ds_only["deleted"]["datasets"]) == 3
    assert deleted_kernels == []
