"""Tests for the warm NDJSON-RPC sidecar daemon in `kaggle_mcp.bridge --daemon`."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from kaggle_mcp import bridge


def _spawn_daemon(state_dir: Path, extra_env: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["KAGGLE_MCP_HOME"] = str(state_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    return subprocess.Popen(
        [sys.executable, "-m", "kaggle_mcp.bridge", "--daemon"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def _rpc(proc: subprocess.Popen[bytes], req: dict) -> dict:
    assert proc.stdin is not None and proc.stdout is not None
    raw = (json.dumps(req, ensure_ascii=True) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "daemon closed stdout unexpectedly"
    return json.loads(line.decode("ascii"))


def test_daemon_subprocess_ndjson_roundtrip_and_eof_exit(tmp_path: Path) -> None:
    proc = _spawn_daemon(tmp_path)
    try:
        r1 = _rpc(proc, {"id": 1, "action": "__ping__", "payload": {}})
        assert r1["id"] == 1
        assert r1["ok"] is True
        assert r1["data"]["pong"] is True
        pid1 = r1["data"]["pid"]

        # Second call reuses the exact same warm Python process
        r2 = _rpc(proc, {"id": 2, "action": "__ping__", "payload": {}})
        assert r2["id"] == 2
        assert r2["ok"] is True
        assert r2["data"]["pid"] == pid1

        # Application error does not terminate the daemon loop
        r3 = _rpc(proc, {"id": 3, "action": "unknown_xyz", "payload": {}})
        assert r3["id"] == 3
        assert r3["ok"] is False
        assert "Unknown bridge action" in r3["error"] or "Missing Kaggle credentials" in r3["error"]

        # Daemon still alive after error and invalid JSON line
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(b"{not-valid-json\n")
        proc.stdin.flush()
        bad = json.loads(proc.stdout.readline().decode("ascii"))
        assert bad["ok"] is False
        assert bad["id"] is None

        r4 = _rpc(proc, {"id": 4, "action": "__ping__", "payload": {}})
        assert r4["id"] == 4
        assert r4["ok"] is True
        assert r4["data"]["pid"] == pid1

        # Closing stdin causes immediate clean exit (zero orphan process)
        proc.stdin.close()
        rc = proc.wait(timeout=5)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_daemon_subprocess_fd_isolation_blocks_stdout_and_thread_noise(tmp_path: Path) -> None:
    """Verify OS-level fd dup/dup2 keeps print(), os.write(1,...), and thread prints out of NDJSON."""
    script = (
        "import os, sys, threading\n"
        "from kaggle_mcp import bridge\n"
        "orig = bridge.dispatch_bridge_action\n"
        "def noisy_dispatch(action, payload):\n"
        "    if action == 'noisy':\n"
        "        print('THIRD PARTY PRINT NOISE')\n"
        "        os.write(1, b'RAW FD1 NOISE\\n')\n"
        "        t = threading.Thread(target=lambda: print('BG THREAD PRINT NOISE'))\n"
        "        t.start()\n"
        "        t.join()\n"
        "        return {'msg': 'Tiếng Việt 日本語 OK'}\n"
        "    return orig(action, payload)\n"
        "bridge.dispatch_bridge_action = noisy_dispatch\n"
        "raise SystemExit(bridge.main(['--daemon']))\n"
    )
    env = os.environ.copy()
    env["KAGGLE_MCP_HOME"] = str(tmp_path)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        proc.stdin.write(b'{"id": 42, "action": "noisy", "payload": {}}\n')
        proc.stdin.flush()

        raw_out = proc.stdout.readline()
        # Ensure strict ASCII wire encoding (Windows cp1252 safe) with zero stdout noise contamination
        decoded_ascii = raw_out.decode("ascii")
        resp = json.loads(decoded_ascii)
        assert resp == {"id": 42, "ok": True, "data": {"msg": "Tiếng Việt 日本語 OK"}}

        proc.stdin.close()
        rc = proc.wait(timeout=5)
        assert rc == 0

        stderr_txt = proc.stderr.read().decode("utf-8", errors="replace")
        assert "THIRD PARTY PRINT NOISE" in stderr_txt
        assert "RAW FD1 NOISE" in stderr_txt
        assert "BG THREAD PRINT NOISE" in stderr_txt
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_daemon_reloads_sessions_json_fresh_every_call(tmp_path: Path) -> None:
    """Daemon must never cache stale sessions.json in RAM across consecutive requests."""
    env = {
        "KAGGLE_USERNAME": "demo_user",
        "KAGGLE_KEY": "0123456789abcdef0123456789abcdef",
    }
    proc = _spawn_daemon(tmp_path, extra_env=env)
    try:
        # 1. No sessions.json yet -> refresh_endpoint sees stopped=True
        r1 = _rpc(proc, {"id": 10, "action": "refresh_endpoint", "payload": {"slot": "1"}})
        assert r1["id"] == 10
        assert r1["ok"] is True
        assert r1["data"]["stopped"] is True
        assert "No active session" in r1["data"]["message"]

        # 2. Externally write sessions.json while daemon is STILL running
        sessions_path = tmp_path / "sessions.json"
        sessions_path.write_text(
            json.dumps(
                {
                    "slots": {
                        "1": {
                            "session_id": "sess_fresh_1",
                            "worker_token": "tok_abc",
                            "tunnel_url": "https://fresh.trycloudflare.com",
                            "slot": "1",
                            "mode": "live",
                            "accelerator": "NvidiaTeslaT4",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        # 3. Verify via a tiny wrapper that load_active_session sees the updated disk state
        #    (and via live daemon: refresh_endpoint no longer returns "No active session")
        # Wait: calling refresh_endpoint directly would hit Kaggle API; test with mock inside subprocess instead!
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # Now test fresh disk reload inside a single warm daemon with mocked WorkerClient._refresh_endpoint
    script = (
        "from kaggle_mcp import bridge\n"
        "class FakeClient:\n"
        "    def __init__(self, settings, slot='1', caller='tui', session_override=None):\n"
        "        self._s = session_override\n"
        "    def _refresh_endpoint(self, sess):\n"
        "        return sess\n"
        "bridge.WorkerClient = FakeClient\n"
        "raise SystemExit(bridge.main(['--daemon']))\n"
    )
    run_env = os.environ.copy()
    run_env["KAGGLE_MCP_HOME"] = str(tmp_path)
    run_env["KAGGLE_USERNAME"] = "demo_user"
    run_env["KAGGLE_KEY"] = "0123456789abcdef0123456789abcdef"
    proc2 = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=run_env,
    )
    try:
        r_a = _rpc(proc2, {"id": 1, "action": "refresh_endpoint", "payload": {"slot": "1"}})
        assert r_a["ok"] is True
        assert r_a["data"]["tunnel_url"] == "https://fresh.trycloudflare.com"

        # Mutate sessions.json on disk while daemon remains warm
        sessions_path.write_text(
            json.dumps(
                {
                    "slots": {
                        "1": {
                            "session_id": "sess_fresh_2",
                            "worker_token": "tok_xyz",
                            "tunnel_url": "https://rotated-v2.trycloudflare.com",
                            "slot": "1",
                            "mode": "live",
                            "accelerator": "NvidiaL4",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        r_b = _rpc(proc2, {"id": 2, "action": "refresh_endpoint", "payload": {"slot": "1"}})
        assert r_b["ok"] is True
        assert r_b["data"]["tunnel_url"] == "https://rotated-v2.trycloudflare.com"

        # Delete sessions.json -> immediately reflects stopped=True
        sessions_path.unlink()
        r_c = _rpc(proc2, {"id": 3, "action": "refresh_endpoint", "payload": {"slot": "1"}})
        assert r_c["ok"] is True
        assert r_c["data"]["stopped"] is True

        assert proc2.stdin is not None
        proc2.stdin.close()
        assert proc2.wait(timeout=5) == 0
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=5)


def test_run_daemon_in_process_handles_non_serializable_and_partial_writes(monkeypatch) -> None:
    """In-process unit test verifies partial write loop and non-JSON-serializable fallback."""

    class ChunkedWriter:
        def __init__(self) -> None:
            self.buf = bytearray()

        def write(self, data: bytes | memoryview) -> int:
            raw = bytes(data)
            # Deliberately write only 5 bytes at a time to verify _write_all loop
            chunk = raw[:5]
            self.buf.extend(chunk)
            return len(chunk)

        def flush(self) -> None:
            pass

    def fake_dispatch(action: str, payload: dict) -> object:
        if action == "bad_type":
            return {"bad": object()}
        return {"echo": payload}

    monkeypatch.setattr(bridge, "dispatch_bridge_action", fake_dispatch)

    req_lines = (
        b'{"id": 1, "action": "ok", "payload": {"k": "v"}}\n'
        b'\n'
        b'{"id": 2, "action": "bad_type", "payload": {}}\n'
        b'{"id": 3, "action": "", "payload": {}}\n'
    )
    in_buf = io.BytesIO(req_lines)
    out_buf = ChunkedWriter()
    rc = bridge.run_daemon(in_stream=in_buf, out_stream=out_buf, detach_fds=False)
    assert rc == 0

    lines = [json.loads(ln) for ln in out_buf.buf.decode("ascii").splitlines() if ln.strip()]
    assert len(lines) == 3
    assert lines[0] == {"id": 1, "ok": True, "data": {"echo": {"k": "v"}}}
    assert lines[1]["id"] == 2 and lines[1]["ok"] is False and "TypeError" in lines[1]["error"]
    assert lines[2]["id"] == 3 and lines[2]["ok"] is False


def test_daemon_exits_fast_even_with_non_daemon_thread_on_stdin_eof(tmp_path: Path) -> None:
    """Verify __main__ os._exit(0) prevents lingering non-daemon threads from creating orphans."""
    script = (
        "import os, sys, threading, time\n"
        "from kaggle_mcp import bridge\n"
        "orig = bridge.dispatch_bridge_action\n"
        "def spawn_sticky(action, payload):\n"
        "    if action == 'sticky':\n"
        "        threading.Thread(target=lambda: time.sleep(60), daemon=False).start()\n"
        "        return {'spawned': True}\n"
        "    return orig(action, payload)\n"
        "bridge.dispatch_bridge_action = spawn_sticky\n"
        "rc = bridge.main(['--daemon'])\n"
        "os._exit(rc)\n"
    )
    env = os.environ.copy()
    env["KAGGLE_MCP_HOME"] = str(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        r = _rpc(proc, {"id": 9, "action": "sticky", "payload": {}})
        assert r == {"id": 9, "ok": True, "data": {"spawned": True}}
        assert proc.stdin is not None
        t0 = time.monotonic()
        proc.stdin.close()
        rc = proc.wait(timeout=3)
        elapsed = time.monotonic() - t0
        assert rc == 0
        assert elapsed < 2.5
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_bridge_oneshot_mode_preserved(tmp_path: Path) -> None:
    """Verify legacy one-shot `python -m kaggle_mcp.bridge <action>` contract still works."""
    env = os.environ.copy()
    env["KAGGLE_MCP_HOME"] = str(tmp_path)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "kaggle_mcp.bridge", "__ping__"],
        input=b"{}",
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    resp = json.loads(proc.stdout.decode("ascii").strip())
    assert resp["ok"] is True
    assert resp["data"]["pong"] is True


def test_attached_session_down_and_refresh_endpoint_without_kaggle_creds(monkeypatch) -> None:
    """Attached sessions must detach (`down`) and skip `refresh_endpoint` even without Kaggle API creds."""
    from types import SimpleNamespace

    import pytest

    def fail_load_settings():
        raise RuntimeError("Missing Kaggle credentials")

    attached_sess = SimpleNamespace(
        session_id="att_sess_1",
        worker_token="tok_att",
        tunnel_url="https://kkb-production.jupyter-proxy.kaggle.net/k/123/secret/proxy/8765",
        slot="1",
        mode="live",
        attached=True,
    )
    normal_sess = SimpleNamespace(
        session_id="norm_sess_1",
        worker_token="tok_norm",
        tunnel_url="https://demo.trycloudflare.com",
        slot="2",
        mode="live",
        attached=False,
    )

    shutdown_calls: list[tuple[str, str, bool]] = []

    def fake_shutdown_slot(settings, slot, *, force=False, caller="tui"):
        shutdown_calls.append((settings.kaggle_username, slot, force))
        return {"ok": True, "slot": slot, "detached": True}

    monkeypatch.setattr(bridge, "load_settings", fail_load_settings)
    monkeypatch.setattr(
        bridge,
        "load_active_session",
        lambda slot: attached_sess if slot == "1" else normal_sess,
    )
    monkeypatch.setattr(bridge, "shutdown_slot", fake_shutdown_slot)

    # 1. refresh_endpoint on attached slot returns updated=False without touching Kaggle creds
    res_ref = bridge.dispatch_bridge_action("refresh_endpoint", {"slot": "1"})
    assert res_ref == {"stopped": False, "updated": False}

    # 2. down on attached slot falls back to Settings(kaggle_username="attached", kaggle_secret="")
    res_down = bridge.dispatch_bridge_action("down", {"slot": "1", "force": False})
    assert res_down == {"ok": True, "slot": "1", "detached": True}
    assert shutdown_calls == [("attached", "1", False)]

    # 3. Non-attached slot still fails closed when Kaggle credentials are missing
    with pytest.raises(RuntimeError, match="Missing Kaggle credentials"):
        bridge.dispatch_bridge_action("down", {"slot": "2"})
    with pytest.raises(RuntimeError, match="Missing Kaggle credentials"):
        bridge.dispatch_bridge_action("refresh_endpoint", {"slot": "2"})


def test_bridge_attach_action_without_creds_and_redacts_tokens(monkeypatch) -> None:
    """`attach` works without Kaggle API creds and scrubs proxy tokens from output & errors."""
    import pytest

    from kaggle_mcp import attach

    def fail_load_settings():
        raise RuntimeError("Missing Kaggle credentials")

    monkeypatch.setattr(bridge, "load_settings", fail_load_settings)

    secret_path_tok = "SUPER_SECRET_PATH_TOK_9988"
    secret_qs_tok = "SUPER_SECRET_QS_TOK_7766"
    raw_link = (
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/424242/{secret_path_tok}"
        f"/proxy?token={secret_qs_tok}"
    )

    calls: list[dict] = []

    def fake_attach_session(link: str, slot: str = "1", force: bool = False, *, caller: str = "cli"):
        calls.append({"link": link, "slot": slot, "force": force, "caller": caller})
        return {
            "slot": slot,
            "attached": True,
            "session_id": "att_demo",
            "accelerator": "NvidiaL4",
            # Deliberately include unredacted URL & worker_token to confirm bridge scrubs defensively
            "worker_token": "MUST_NEVER_LEAK_WORKER_TOK",
            "endpoint": f"https://kkb-production.jupyter-proxy.kaggle.net/k/424242/{secret_path_tok}/proxy/8765",
            "note": f"Connected with token={secret_qs_tok}",
        }

    monkeypatch.setattr(attach, "attach_session", fake_attach_session)

    # Empty link rejected cleanly
    with pytest.raises(ValueError, match="must not be empty"):
        bridge.dispatch_bridge_action("attach", {"link": "   ", "slot": "1"})

    # Valid attach succeeds without Kaggle creds and redacts all proxy tokens in output
    res = bridge.dispatch_bridge_action("attach", {"link": raw_link, "slot": "  2 ", "force": True})
    assert calls == [{"link": raw_link, "slot": "2", "force": True, "caller": "tui"}]
    assert res["slot"] == "2"
    assert res["attached"] is True
    assert secret_path_tok not in json.dumps(res)
    assert secret_qs_tok not in json.dumps(res)
    assert "MUST_NEVER_LEAK_WORKER_TOK" not in json.dumps(res)
    assert "worker_token" not in res
    assert "/k/424242/***/proxy/8765" in res["endpoint"]

    # Errors containing raw URL/tokens are redacted both in dispatch and in run_daemon wire output
    def failing_attach(link: str, slot: str = "1", force: bool = False, *, caller: str = "cli"):
        raise RuntimeError(f"Failed connecting to {link} (token {secret_path_tok} / {secret_qs_tok})")

    monkeypatch.setattr(attach, "attach_session", failing_attach)
    with pytest.raises(RuntimeError) as exc_info:
        bridge.dispatch_bridge_action("attach", {"link": raw_link, "slot": "1", "force": False})
    err_txt = str(exc_info.value)
    assert secret_path_tok not in err_txt
    assert secret_qs_tok not in err_txt
    assert "***" in err_txt

    # Verify daemon NDJSON error frame also never leaks proxy tokens
    req = json.dumps({"id": 77, "action": "attach", "payload": {"link": raw_link, "slot": "1"}}) + "\n"
    out_buf = io.BytesIO()
    rc = bridge.run_daemon(in_stream=io.BytesIO(req.encode("utf-8")), out_stream=out_buf, detach_fds=False)
    assert rc == 0
    wire = out_buf.getvalue().decode("ascii")
    assert secret_path_tok not in wire
    assert secret_qs_tok not in wire
    parsed = json.loads(wire.strip())
    assert parsed["id"] == 77 and parsed["ok"] is False


def test_bridge_boot_passes_transport_and_queue_retry_with_signature_compat(monkeypatch) -> None:
    """`boot` forwards transport/queue retry when supported, clamps retries<=3, and degrades cleanly on legacy sig."""
    import pytest

    from kaggle_mcp.config import Settings

    fake_settings = Settings(kaggle_username="demo", kaggle_secret="0123456789abcdef")
    monkeypatch.setattr(bridge, "load_settings", lambda: fake_settings)

    # 1. Post-merge signature accepting transport, queue_timeout_sec, queue_retries
    captured_v12: list[dict] = []

    def fake_launch_v12(
        settings,
        slots,
        *,
        gpu=True,
        accelerator=None,
        idle_timeout_min=0,
        mount_datasets=None,
        mount_models=None,
        competition=None,
        chain_previous_output=False,
        wait_ready_sec=240,
        transport="auto",
        queue_timeout_sec=0,
        queue_retries=0,
    ):
        captured_v12.append(
            {
                "slots": slots,
                "accelerator": accelerator,
                "transport": transport,
                "queue_timeout_sec": queue_timeout_sec,
                "queue_retries": queue_retries,
            }
        )
        return {
            "slot": slots[0],
            "transport": transport,
            "endpoint": "https://kkb-production.jupyter-proxy.kaggle.net/k/55/LEAKED_DIRECT_TOK/proxy/8765",
        }

    monkeypatch.setattr(bridge, "launch_workers_multi", fake_launch_v12)

    res = bridge.dispatch_bridge_action(
        "boot",
        {
            "slots": "1",
            "accelerator": "NvidiaTeslaT4",
            "transport": "direct",
            "queue_timeout_sec": 180,
            "queue_retries": 9,  # must be clamped to hard cap <= 3
        },
    )
    assert captured_v12 == [
        {
            "slots": ["1"],
            "accelerator": "NvidiaTeslaT4",
            "transport": "direct",
            "queue_timeout_sec": 180,
            "queue_retries": 3,
        }
    ]
    assert "LEAKED_DIRECT_TOK" not in json.dumps(res)
    assert "/k/55/***/proxy/8765" in res["endpoint"]

    # Invalid transport rejected cleanly
    with pytest.raises(ValueError, match="Unsupported transport"):
        bridge.dispatch_bridge_action("boot", {"slots": "1", "transport": "carrier_pigeon"})

    # 2. Legacy signature without transport/queue_* kwargs (pre-merge safety)
    captured_legacy: list[dict] = []

    def fake_launch_legacy(
        settings,
        slots,
        *,
        gpu=True,
        accelerator=None,
        idle_timeout_min=0,
        mount_datasets=None,
        mount_models=None,
        competition=None,
        chain_previous_output=False,
        wait_ready_sec=240,
    ):
        captured_legacy.append({"slots": slots, "accelerator": accelerator, "gpu": gpu})
        return {"slot": slots[0], "ok": True}

    monkeypatch.setattr(bridge, "launch_workers_multi", fake_launch_legacy)
    res_legacy = bridge.dispatch_bridge_action(
        "boot",
        {
            "slots": "2",
            "accelerator": "cpu",
            "transport": "cloudflare",
            "queue_timeout_sec": 120,
            "queue_retries": 2,
        },
    )
    assert res_legacy == {"slot": "2", "ok": True}
    assert captured_legacy == [{"slots": ["2"], "accelerator": "cpu", "gpu": False}]

    # 3. Real launcher.launch_workers_multi (**kwargs wrapper) forwarding to current launch_worker
    from kaggle_mcp import launcher as real_launcher

    monkeypatch.setattr(bridge, "launch_workers_multi", real_launcher.launch_workers_multi)
    captured_real_worker: list[dict] = []

    def fake_legacy_launch_worker(
        settings,
        *,
        gpu=True,
        idle_timeout_min=0,
        mount_datasets=None,
        chain_previous_output=False,
        wait_ready_sec=240,
        force_new=False,
        slot="1",
        accelerator=None,
        competition=None,
        mount_models=None,
        progress_cb=None,
    ):
        captured_real_worker.append({"slot": slot, "accelerator": accelerator})
        return {"slot": slot, "ok": True}

    monkeypatch.setattr(real_launcher, "launch_worker", fake_legacy_launch_worker)
    res_real_wrap = bridge.dispatch_bridge_action(
        "boot",
        {
            "slots": "1",
            "accelerator": "NvidiaTeslaT4",
            "transport": "direct",
            "queue_timeout_sec": 120,
            "queue_retries": 2,
        },
    )
    assert res_real_wrap == {"slot": "1", "ok": True}
    assert captured_real_worker == [{"slot": "1", "accelerator": "NvidiaTeslaT4"}]



