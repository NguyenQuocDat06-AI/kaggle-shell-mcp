"""Offline unit tests for `project.py` (`kgsh.toml`), `runner.py` (`kgsh run`/`watch`/`.ipynb`), and `forward.py`."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from kaggle_mcp import forward, launcher, project, runner
from kaggle_mcp.config import ActiveSession, Settings, save_active_session

# ---------------------------------------------------------------------------
# 1. project.py — kgsh.toml discovery, schema validation, security, spec_hash
# ---------------------------------------------------------------------------


def test_load_project_config_walks_up_and_stops_at_git_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Outer kgsh.toml ABOVE git root must NOT be discovered when stopping at .git
    (tmp_path / "kgsh.toml").write_text('[worker]\naccelerator = "NvidiaH100"\n', encoding="utf-8")

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "src" / "models"
    nested.mkdir(parents=True)

    # No kgsh.toml inside repo -> stops at .git and returns None
    assert project.load_project_config(nested) is None

    # Place kgsh.toml at git root -> discovered from nested subdir
    (repo / "kgsh.toml").write_text(
        """
[worker]
slot = "2"
accelerator = "t4"
transport = "direct"
idle_timeout_min = 30
datasets = ["owner/ds-b", "owner/ds-a"]
models = ["google/gemma/pyTorch/2b"]
competition = "titanic"
setup = ["pip install -q timm"]
queue_timeout_sec = 90
queue_retries = 2
remote_dir = "/kaggle/working/myproj"

[secrets]
from_env = ["HF_TOKEN", "WANDB_API_KEY", "HF_TOKEN"]
""",
        encoding="utf-8",
    )

    cfg = project.load_project_config(nested)
    assert cfg is not None
    # JSON-serializable for kgsh://project MCP resource
    json.dumps(cfg)
    assert isinstance(cfg["path"], str)
    assert isinstance(cfg["root"], str)
    assert Path(cfg["root"]) == repo.resolve()
    assert cfg["worker"]["slot"] == "2"
    assert cfg["worker"]["transport"] == "direct"
    assert cfg["worker"]["queue_retries"] == 2
    assert cfg["worker"]["remote_dir"] == "/kaggle/working/myproj"
    assert cfg["secrets"]["from_env"] == ["HF_TOKEN", "WANDB_API_KEY"]
    assert len(cfg["spec_hash"]) == 12


def test_load_project_config_stops_at_home_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Put kgsh.toml ABOVE fake_home; walking from fake_home/work must stop at fake_home
    (tmp_path / "kgsh.toml").write_text('[worker]\naccelerator = "l4"\n', encoding="utf-8")
    fake_home = tmp_path / "home"
    work = fake_home / "work" / "sub"
    work.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert project.load_project_config(work) is None


@pytest.mark.parametrize(
    ("toml_text", "secret_must_not_leak"),
    [
        ('[secrets]\nHF_TOKEN = "hf_super_secret_token_987654"\n', "hf_super_secret_token_987654"),
        ('[secrets]\nvalues = { WANDB = "wandb_v1_secret_xyz" }\n', "wandb_v1_secret_xyz"),
        ('[secrets]\nfrom_env = ["HF_TOKEN=hf_inline_leak_444"]\n', "hf_inline_leak_444"),
        ('[secrets]\nfrom_env = ["sk-proj-literal-openai-secret-999"]\n', "literal-openai-secret-999"),
        ('[secrets]\nfrom_env = ["KGAT_literal_kaggle_token_888"]\n', "literal_kaggle_token_888"),
        ('[secrets]\nfrom_env = ["9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d"]\n', "5e4f3a2b1c0d9e8f7a6b5c4d"),
        ('[secrets]\nfrom_env = { HF_TOKEN = "hf_dict_leak_777" }\n', "hf_dict_leak_777"),
        ('[worker]\nkaggle_key = "super_secret_kaggle_key"\n', "super_secret_kaggle_key"),
        ('api_token = "top_level_secret_12345"\n', "top_level_secret_12345"),
    ],
)
def test_load_project_config_rejects_literal_secrets_without_echoing_values(
    tmp_path: Path,
    toml_text: str,
    secret_must_not_leak: str,
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "kgsh.toml").write_text(toml_text, encoding="utf-8")
    with pytest.raises(ValueError, match="SECURITY ERROR") as exc_info:
        project.load_project_config(tmp_path)
    assert secret_must_not_leak not in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_env_name",
    ["KAGGLE_KEY", "KAGGLE_API_TOKEN", "TS_AUTHKEY", "WORKER_TOKEN", "PATH", "LD_PRELOAD", "BASH_FUNC_x"],
)
def test_load_project_config_rejects_protected_env_vars(tmp_path: Path, bad_env_name: str) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "kgsh.toml").write_text(f'[secrets]\nfrom_env = ["{bad_env_name}"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="SECURITY ERROR"):
        project.load_project_config(tmp_path)


@pytest.mark.parametrize(
    "bad_worker_toml",
    [
        "[worker]\nqueue_retries = 4\n",
        "[worker]\nqueue_retries = true\n",
        '[worker]\ntransport = "ssh"\n',
        '[worker]\nremote_dir = "/etc/passwd"\n',
        '[worker]\nremote_dir = "/kaggle/working/../../etc"\n',
        '[worker]\nremote_dir = "/tmp/kaggle_mcp_runtime/x"\n',
        '[worker]\nremote_dir = "relative/path"\n',
        "[worker]\nidle_timeout_min = -5\n",
    ],
)
def test_load_project_config_validates_worker_schema(tmp_path: Path, bad_worker_toml: str) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "kgsh.toml").write_text(bad_worker_toml, encoding="utf-8")
    with pytest.raises(ValueError):
        project.load_project_config(tmp_path)


def test_compute_spec_hash_canonical_and_deterministic() -> None:
    h1 = project.compute_spec_hash(
        {
            "worker": {
                "accelerator": "t4",
                "datasets": ["User/DS-B", "user/ds-a"],
                "models": ["google/gemma/pyTorch/2b"],
                "competition": "Titanic",
            }
        }
    )
    h2 = project.compute_spec_hash(
        {
            "accelerator": "NvidiaTeslaT4",
            "datasets": ["user/ds-a", "user/ds-b"],
            "models": ["GOOGLE/GEMMA/PYTORCH/2B"],
            "competition": ["titanic"],
        }
    )
    h3 = project.compute_spec_hash(
        {
            "accelerator": "NvidiaL4",
            "datasets": ["user/ds-a", "user/ds-b"],
            "models": ["google/gemma/pyTorch/2b"],
            "competition": "titanic",
        }
    )
    assert len(h1) == 12
    assert all(c in "0123456789abcdef" for c in h1)
    assert h1 == h2
    assert h1 != h3


def test_kgshignore_never_unmasks_secret_files(tmp_path: Path) -> None:
    (tmp_path / ".kgshignore").write_text(
        "*.log\n*.pt\n!best.pt\n!*.env\n!.env\n!.env.local\n!kaggle.json\n!*.pem\n",
        encoding="utf-8",
    )
    patterns = project.load_kgshignore_patterns(tmp_path)

    for name in (".env", ".env.local", "kaggle.json", "priv.pem", "run.log", "epoch1.pt"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    (tmp_path / "best.pt").write_text("ok", encoding="utf-8")
    (tmp_path / "train.py").write_text("print(1)", encoding="utf-8")

    # Non-secret negation works
    assert project.is_path_ignored(tmp_path, tmp_path / "epoch1.pt", patterns) is True
    assert project.is_path_ignored(tmp_path, tmp_path / "best.pt", patterns) is False
    assert project.is_path_ignored(tmp_path, tmp_path / "run.log", patterns) is True
    assert project.is_path_ignored(tmp_path, tmp_path / "train.py", patterns) is False

    # Hardcoded secrets ALWAYS stay ignored despite `!` negation in .kgshignore
    assert project.is_path_ignored(tmp_path, tmp_path / ".env", patterns) is True
    assert project.is_path_ignored(tmp_path, tmp_path / ".env.local", patterns) is True
    assert project.is_path_ignored(tmp_path, tmp_path / "kaggle.json", patterns) is True
    assert project.is_path_ignored(tmp_path, tmp_path / "priv.pem", patterns) is True


# ---------------------------------------------------------------------------
# 2. forward.py — dual-loopback security & real localhost HTTP roundtrip
# ---------------------------------------------------------------------------


def test_parse_forward_spec_and_security_guards() -> None:
    assert forward.parse_forward_spec("6006") == ("127.0.0.1", 6006, 6006)
    assert forward.parse_forward_spec("8080:6006") == ("127.0.0.1", 8080, 6006)
    assert forward.parse_forward_spec("127.0.0.1:8080:6006") == ("127.0.0.1", 8080, 6006)
    assert forward.parse_forward_spec("localhost:7860:7860") == ("localhost", 7860, 7860)
    assert forward.parse_forward_spec("[::1]:8080:6006") == ("::1", 8080, 6006)

    for bad_spec in (
        "0.0.0.0:8080:6006",
        "[::]:8080:6006",
        "192.168.1.5:8080:6006",
        "8080:8765",  # worker internal RPC port
        "8080:80",    # privileged remote port
        "0:6006",     # local_port=0 disallowed in CLI spec
        "8080:70000",
        "",
    ):
        with pytest.raises(ValueError):
            forward.parse_forward_spec(bad_spec)


def test_create_forward_server_refuses_non_loopback_and_rpc_port() -> None:
    class _DummyClient:
        def forward_request(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"status": 200, "headers": {}, "body": b"ok"}

    for bad_host in ("0.0.0.0", "::", "10.0.0.1", "example.com", ""):
        with pytest.raises(ValueError, match="SECURITY ERROR"):
            forward.create_forward_server(
                _DummyClient(), local_port=0, remote_port=6006, bind_host=bad_host
            )

    for bad_remote in (8765, 80, 1023, 65536, True):
        with pytest.raises(ValueError):
            forward.create_forward_server(
                _DummyClient(), local_port=0, remote_port=bad_remote, bind_host="127.0.0.1"
            )


def test_create_forward_server_real_localhost_http_roundtrip() -> None:
    recorded: list[dict[str, Any]] = []

    class _MockForwardClient:
        def forward_request(
            self,
            remote_port: int,
            method: str,
            path: str,
            headers: dict[str, str],
            body: bytes,
        ) -> dict[str, Any]:
            recorded.append(
                {
                    "remote_port": remote_port,
                    "method": method,
                    "path": path,
                    "headers": dict(headers),
                    "body": body,
                }
            )
            if path == "/no-content":
                return {"status": 204, "headers": {"X-Empty": "yes"}, "body": b""}
            if path == "/fail":
                raise RuntimeError(
                    "upstream failed at https://proxy.kaggle.net/k/99999/secret_jupyter_tok_xyz/proxy/8765"
                )
            if path == "/b64":
                return {
                    "status": 201,
                    "headers_list": [
                        ("Content-Type", "application/json"),
                        ("Set-Cookie", "a=1"),
                        ("Set-Cookie", "b=2"),
                        ("Connection", "X-Drop-Me"),
                        ("X-Drop-Me", "secret-hop"),
                        ("X-Bad-CRLF", "ok\r\nX-Injected: evil"),
                        ("Keep-Alive", "timeout=5"),
                    ],
                    "body_b64": base64.b64encode(b'{"created":true}').decode("ascii"),
                }
            echo = json.dumps(
                {
                    "method": method,
                    "path": path,
                    "body": body.decode("utf-8", errors="replace"),
                }
            ).encode("utf-8")
            return {
                "status": 200,
                "headers": {
                    "Content-Type": "application/json",
                    "Transfer-Encoding": "chunked",  # hop-by-hop must be stripped
                },
                "body": echo,
            }

    srv = forward.create_forward_server(
        _MockForwardClient(),
        local_port=0,
        remote_port=6006,
        bind_host="127.0.0.1",
    )
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(timeout=5.0) as http:
            # 1. GET with hop-by-hop headers -> stripped before client.forward_request
            r_get = http.get(
                f"{base}/tensorboard?tag=loss",
                headers={
                    "X-Client-Header": "hello",
                    "Connection": "X-Custom-Hop",
                    "X-Custom-Hop": "must-strip",
                    "Proxy-Authorization": "Basic secret",
                },
            )
            assert r_get.status_code == 200
            assert "access-control-allow-origin" not in r_get.headers
            assert "transfer-encoding" not in r_get.headers
            assert r_get.json() == {"method": "GET", "path": "/tensorboard?tag=loss", "body": ""}

            req_hdrs_lower = {k.lower(): v for k, v in recorded[-1]["headers"].items()}
            assert recorded[-1]["remote_port"] == 6006
            assert req_hdrs_lower.get("x-client-header") == "hello"
            assert "connection" not in req_hdrs_lower
            assert "x-custom-hop" not in req_hdrs_lower
            assert "proxy-authorization" not in req_hdrs_lower
            assert "host" not in req_hdrs_lower

            # 2. POST / PUT / PATCH / DELETE / OPTIONS / HEAD
            for meth in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
                resp = http.request(meth, f"{base}/api/{meth.lower()}", content=f"payload-{meth}".encode())
                assert resp.status_code == 200
                assert resp.json()["method"] == meth
                assert resp.json()["body"] == f"payload-{meth}"

            r_head = http.head(f"{base}/api/head")
            assert r_head.status_code == 200
            assert r_head.content == b""
            assert int(r_head.headers["content-length"]) > 0

            # 3. body_b64 + multi-value headers_list + response hop-by-hop/CRLF stripping
            r_b64 = http.get(f"{base}/b64")
            assert r_b64.status_code == 201
            assert r_b64.json() == {"created": True}
            assert r_b64.headers.get_list("set-cookie") == ["a=1", "b=2"]
            assert "x-drop-me" not in r_b64.headers
            assert "x-bad-crlf" not in r_b64.headers
            assert "x-injected" not in r_b64.headers
            assert "keep-alive" not in r_b64.headers

            # 4. Upstream error -> 502 with proxy token redacted
            r_err = http.get(f"{base}/fail")
            assert r_err.status_code == 502
            assert "secret_jupyter_tok_xyz" not in r_err.text
            assert "/k/99999/***" in r_err.text

            # 4b. 204 No Content must omit Content-Length (RFC 7230 §3.3.2)
            r_204 = http.get(f"{base}/no-content")
            assert r_204.status_code == 204
            assert "content-length" not in r_204.headers
            assert r_204.headers.get("x-empty") == "yes"

        # 5. Raw socket tests: oversized CL -> 413, negative CL -> 400, CL+TE -> 400, TE -> 501, dup CL -> 400
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(
                f"POST /huge HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {forward.MAX_FORWARD_BODY_BYTES + 1}\r\n\r\n".encode()
            )
            raw_413 = sock.recv(4096).decode("utf-8", errors="replace")
            assert raw_413.startswith("HTTP/1.1 413")

        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(b"POST /neg HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -5\r\n\r\n")
            raw_400 = sock.recv(4096).decode("utf-8", errors="replace")
            assert raw_400.startswith("HTTP/1.1 400")

        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(
                b"POST /clte HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\nContent-Length: 4\r\n\r\n0\r\n\r\n"
            )
            raw_clte = sock.recv(4096).decode("utf-8", errors="replace")
            assert raw_clte.startswith("HTTP/1.1 400")

        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(
                b"POST /te HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
            )
            raw_te = sock.recv(4096).decode("utf-8", errors="replace")
            assert raw_te.startswith("HTTP/1.1 501")

        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(
                b"POST /dupcl HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\nContent-Length: 4\r\n\r\nabcd"
            )
            raw_dup = sock.recv(4096).decode("utf-8", errors="replace")
            assert raw_dup.startswith("HTTP/1.1 400")

        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(b"GET //evil.example/path HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            raw_smug = sock.recv(4096).decode("utf-8", errors="replace")
            assert raw_smug.startswith("HTTP/1.1 400")

        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(b"GET http://evil.example/path HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            raw_abs = sock.recv(4096).decode("utf-8", errors="replace")
            assert raw_abs.startswith("HTTP/1.1 400")
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3.0)


def test_create_forward_server_ipv6_address_family() -> None:
    assert forward._LoopbackForwardServerIPv6.address_family == socket.AF_INET6
    assert forward._LoopbackForwardServer.address_family == socket.AF_INET


def test_run_port_forward_handles_keyboard_interrupt(
    sample_settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    closed = {"done": False}

    class _FakeServer:
        server_address = ("127.0.0.1", 16006)

        def serve_forever(self) -> None:
            raise KeyboardInterrupt()

        def server_close(self) -> None:
            closed["done"] = True

    monkeypatch.setattr(forward, "create_forward_server", lambda *a, **kw: _FakeServer())
    forward.run_port_forward(sample_settings, local_port=16006, remote_port=6006, slot="1")
    assert closed["done"] is True
    out = capsys.readouterr().out
    assert "http://127.0.0.1:16006" in out
    assert "127.0.0.1:6006" in out


# ---------------------------------------------------------------------------
# 3. runner.py — kgsh run (delta sync, secrets, spec_hash, .ipynb, auto_down)
# ---------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_run_project_command_full_lifecycle_delta_secrets_pull_down_notify(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = tmp_path / "myproj"
    (proj / ".git").mkdir(parents=True)
    (proj / "kgsh.toml").write_text(
        """
[worker]
slot = "2"
accelerator = "NvidiaL4"
datasets = ["owner/my-ds"]
setup = ["pip install -q einops"]
remote_dir = "/kaggle/working"

[secrets]
from_env = ["HF_TOKEN", "MISSING_VAR"]
""",
        encoding="utf-8",
    )
    (proj / "train.py").write_text("print('training ok')\n", encoding="utf-8")
    (proj / "unchanged.py").write_text("X = 1\n", encoding="utf-8")
    (proj / ".env").write_text("HF_TOKEN=never_upload_this\n", encoding="utf-8")

    monkeypatch.setenv("HF_TOKEN", "hf_super_secret_runtime_value_12345")
    monkeypatch.delenv("MISSING_VAR", raising=False)

    events: dict[str, Any] = {
        "launched": None,
        "secrets_set": None,
        "tar_members": [],
        "setup_cmds": [],
        "spawn": None,
        "pulled": None,
        "shutdown": None,
    }

    def _fake_launch(settings: Settings, **kwargs: Any) -> dict[str, Any]:
        events["launched"] = kwargs
        return {"slot": kwargs.get("slot", "1"), "reused_existing": False, "session_id": "s1"}

    def _fake_shutdown(settings: Settings, slot: str = "1", **kwargs: Any) -> dict[str, Any]:
        events["shutdown"] = {"slot": slot, **kwargs}
        return {"slot": slot, "stopped": True}

    monkeypatch.setattr(launcher, "launch_worker", _fake_launch)
    monkeypatch.setattr(launcher, "shutdown_slot", _fake_shutdown)

    unchanged_bytes = (proj / "unchanged.py").read_bytes()
    unchanged_sha = _sha256_bytes(unchanged_bytes)
    unchanged_size = len(unchanged_bytes)

    class _FakeClient:
        def __init__(self, settings: Settings, slot: str = "1", caller: str = "cli") -> None:
            self.slot = slot

        def secrets_set(self, smap: dict[str, str]) -> dict[str, Any]:
            events["secrets_set"] = dict(smap)
            return {"ok": True, "keys": sorted(smap.keys())}

        def fs_manifest(self, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {
                "root": remote_path,
                "files": {
                    "unchanged.py": {"size": unchanged_size, "mtime": 1.0, "sha256": unchanged_sha},
                },
                "truncated": False,
            }

        def fs_push_tar_bytes(self, tar_bytes: bytes, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                events["tar_members"] = sorted(m.name for m in tf.getmembers())
            return {"ok": True, "remote_path": remote_path, "uploaded_kb": 0.5}

        def term_exec(self, command: str, session: str = "default", timeout_sec: float = 60.0) -> dict[str, Any]:
            events["setup_cmds"].append(command)
            return {"exit_code": 0, "output": "ok"}

        def job_spawn(self, command: str, cwd: str = "", name: str = "", gpu_ids: str = "") -> dict[str, Any]:
            events["spawn"] = {"command": command, "cwd": cwd, "name": name, "gpu_ids": gpu_ids}
            return {"job_id": "job_42", "status": "running"}

        def job_logs_chunk(self, job_id: str, offset: int = 0, max_bytes: int = 65536) -> dict[str, Any]:
            if offset == 0:
                return {
                    "chunk": "epoch 1 loss=0.42\n",
                    "next_offset": 18,
                    "job": {"job_id": job_id, "status": "running"},
                }
            return {
                "chunk": "done!\n",
                "next_offset": 24,
                "job": {"job_id": job_id, "status": "completed", "exit_code": 0},
            }

        def fs_pull(self, remote_path: str, local_path: str) -> dict[str, Any]:
            events["pulled"] = {"remote_path": remote_path, "local_path": local_path}
            return {"ok": True}

    monkeypatch.setattr(runner, "WorkerClient", _FakeClient)
    # Prevent actual OS desktop notification during test while verifying bell
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)

    pull_dest = tmp_path / "artifacts"
    res = runner.run_project_command(
        sample_settings,
        "train.py",
        extra_args=["--", "--epochs", "3"],
        gpu_ids="0",
        pull_dir=str(pull_dest),
        auto_down=True,
        notify=True,
        cwd=proj,
        poll_sec=0.01,
    )

    assert res["ok"] is True
    assert res["slot"] == "2"
    assert res["booted"] is True
    assert res["exit_code"] == 0
    assert "epoch 1 loss=0.42" in res["output"]
    assert res["injected_secrets"] == ["HF_TOKEN"]
    assert res["missing_secrets"] == ["MISSING_VAR"]
    # Secret value must never leak into result or stdout/stderr
    captured = capsys.readouterr()
    assert "hf_super_secret_runtime_value_12345" not in json.dumps(res)
    assert "hf_super_secret_runtime_value_12345" not in captured.out
    assert "hf_super_secret_runtime_value_12345" not in captured.err
    assert "\a" in captured.out

    # Delta sync pushed ONLY train.py & kgsh.toml (NOT unchanged.py, NEVER .env!)
    assert "train.py" in events["tar_members"]
    assert "unchanged.py" not in events["tar_members"]
    assert ".env" not in events["tar_members"]

    assert events["secrets_set"] == {"HF_TOKEN": "hf_super_secret_runtime_value_12345"}
    assert events["setup_cmds"] == ["cd /kaggle/working/myproj && pip install -q einops"]
    assert events["spawn"]["cwd"] == "/kaggle/working/myproj"
    assert events["spawn"]["gpu_ids"] == "0"
    assert events["spawn"]["command"] == "python3 train.py --epochs 3"
    assert events["pulled"] == {"remote_path": "/kaggle/working/myproj", "local_path": str(pull_dest)}
    assert events["shutdown"]["slot"] == "2"


def test_run_project_command_spec_hash_mismatch_and_fallback_fs_push_and_detach_guard(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = tmp_path / "exp1"
    (proj / ".git").mkdir(parents=True)
    (proj / "kgsh.toml").write_text('[worker]\naccelerator = "NvidiaL4"\n', encoding="utf-8")
    (proj / "run.py").write_text("print('hi')\n", encoding="utf-8")

    # Active live session with a DIFFERENT spec_hash attribute
    sess = ActiveSession(
        session_id="live_s1",
        worker_token="tok",
        tunnel_url="https://example.trycloudflare.com",
        slot="1",
        mode="live",
        accelerator="NvidiaTeslaT4",
        status="ready",
    )
    sess.spec_hash = "000000000000"  # type: ignore[attr-defined]
    save_active_session(sess, slot="1")
    # Return session object with spec_hash preserved even before config.py adds the field
    monkeypatch.setattr(runner, "load_active_session", lambda _slot: sess)
    monkeypatch.setattr(launcher, "probe_worker_ping", lambda _u, _sid: {"session_id": "live_s1"})

    shutdown_called = {"called": False}
    monkeypatch.setattr(
        launcher,
        "shutdown_slot",
        lambda *a, **kw: shutdown_called.update(called=True) or {"stopped": True},
    )

    fs_push_calls: list[tuple[str, str]] = []

    class _LegacyClient:
        def __init__(self, settings: Settings, slot: str = "1", caller: str = "cli") -> None:
            self.slot = slot

        # No fs_manifest -> must gracefully fall back to client.fs_push into aligned parent dir!
        def fs_push(self, local_path: str, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            fs_push_calls.append((local_path, remote_path))
            return {"ok": True, "uploaded_kb": 1.2}

        def job_spawn(self, command: str, cwd: str = "", name: str = "", gpu_ids: str = "") -> dict[str, Any]:
            return {"job_id": "job_bg", "cwd": cwd, "status": "running"}

    monkeypatch.setattr(runner, "WorkerClient", _LegacyClient)

    res = runner.run_project_command(
        sample_settings,
        "run.py",
        detach=True,
        auto_down=True,
        cwd=proj,
    )

    assert res["ok"] is True
    assert res["detached"] is True
    assert res["job_id"] == "job_bg"
    assert res["remote_cwd"] == "/kaggle/working/exp1"
    assert res["sync"]["mode"] == "full_push"
    assert fs_push_calls == [(str(proj.resolve()), "/kaggle/working")]
    assert shutdown_called["called"] is False
    assert res["auto_down"] == {"skipped": True, "reason": "detach=True"}
    assert any("Spec mismatch" in w for w in res["warnings"])
    assert any("Ignoring --down" in w for w in res["warnings"])
    assert "Spec mismatch" in capsys.readouterr().err


def test_run_project_command_ipynb_real_execution_and_error_roundtrip(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "nbproj"
    (proj / ".git").mkdir(parents=True)

    # Filename with spaces & shell metacharacters to verify zero shell/code injection
    nb_name = "exp (1) ; echo PWNED.ipynb"
    nb_path = proj / nb_name
    nb_doc = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}},
        "cells": [
            {
                "cell_type": "markdown",
                "metadata": {"keep_me": True},
                "source": ["# Title Cell\n"],
            },
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {"tags": ["init"]},
                "outputs": [],
                "source": ["import sys\n", "val = 21\n", "print('hello cell 1')\n"],
            },
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": ["print('warn msg', file=sys.stderr)\n", "val * 2\n"],
            },
        ],
    }
    nb_path.write_text(json.dumps(nb_doc), encoding="utf-8")

    # Sandbox simulating /kaggle/working and /tmp on the remote worker
    remote_root = tmp_path / "fake_remote"
    remote_root.mkdir()

    def _map_remote(posix_p: str) -> Path:
        return remote_root / posix_p.lstrip("/")

    sess = ActiveSession(
        session_id="nb_s1",
        worker_token="tok",
        tunnel_url="https://example.trycloudflare.com",
        slot="1",
        mode="live",
        status="ready",
    )
    save_active_session(sess, slot="1")
    monkeypatch.setattr(launcher, "probe_worker_ping", lambda _u, _sid: {"session_id": "nb_s1"})

    written_scripts: dict[str, str] = {}
    spawned_cmds: list[str] = []

    class _RemoteSandboxClient:
        def __init__(self, settings: Settings, slot: str = "1", caller: str = "cli") -> None:
            self.slot = slot
            self._last_rc = 0
            self._last_out = ""

        def fs_manifest(self, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {"root": remote_path, "files": {}, "truncated": False}

        def fs_push_tar_bytes(self, tar_bytes: bytes, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            dest = _map_remote(remote_path)
            dest.mkdir(parents=True, exist_ok=True)
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if member.isfile():
                        out_f = dest / member.name
                        out_f.parent.mkdir(parents=True, exist_ok=True)
                        src = tf.extractfile(member)
                        assert src is not None
                        out_f.write_bytes(src.read())
            return {"ok": True}

        def fs_write_text(self, remote_path: str, content: str) -> dict[str, Any]:
            written_scripts[remote_path] = content
            local_f = _map_remote(remote_path)
            local_f.parent.mkdir(parents=True, exist_ok=True)
            local_f.write_text(content, encoding="utf-8")
            return {"ok": True}

        def fs_delete(self, remote_path: str) -> dict[str, Any]:
            _map_remote(remote_path).unlink(missing_ok=True)
            return {"ok": True}

        def job_spawn(self, command: str, cwd: str = "", name: str = "", gpu_ids: str = "") -> dict[str, Any]:
            spawned_cmds.append(command)
            tokens = shlex.split(command)
            assert tokens[0] == "python3"
            # Execute the real uploaded stdlib notebook runner locally inside the sandbox!
            real_argv = [
                sys.executable,
                str(_map_remote(tokens[1])),
                str(_map_remote(tokens[2])),
                str(_map_remote(tokens[3])),
                *tokens[4:],
            ]
            proc = subprocess.run(real_argv, capture_output=True, text=True, check=False)
            self._last_rc = proc.returncode
            self._last_out = proc.stdout + proc.stderr
            return {"job_id": "job_nb", "status": "running"}

        def job_logs_chunk(self, job_id: str, offset: int = 0, max_bytes: int = 65536) -> dict[str, Any]:
            return {
                "chunk": self._last_out if offset == 0 else "",
                "next_offset": len(self._last_out),
                "job": {
                    "job_id": job_id,
                    "status": "completed" if self._last_rc == 0 else "failed",
                    "exit_code": self._last_rc,
                },
            }

        def fs_pull(self, remote_path: str, local_path: str) -> dict[str, Any]:
            # Enforces real WorkerClient.fs_pull semantics: local_path MUST be a directory!
            dest_dir = Path(local_path)
            assert dest_dir.is_dir(), "fs_pull expects a directory path, not a file path"
            src = _map_remote(remote_path)
            assert src.is_file(), f"remote file missing: {src}"
            shutil.copy2(src, dest_dir / src.name)
            return {"ok": True}

    monkeypatch.setattr(runner, "WorkerClient", _RemoteSandboxClient)

    custom_out = tmp_path / "results" / "my_executed.ipynb"
    res = runner.run_project_command(
        sample_settings,
        nb_name,
        nb_out=str(custom_out),
        cwd=proj,
        poll_sec=0.01,
        stream_output=False,
    )

    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert Path(res["notebook_output"]) == custom_out.resolve()
    assert custom_out.is_file()

    # Runner script must NOT interpolate the untrusted filename into Python source
    assert len(written_scripts) == 1
    script_src = next(iter(written_scripts.values()))
    assert "PWNED" not in script_src
    assert nb_name not in script_src

    executed_nb = json.loads(custom_out.read_text(encoding="utf-8"))
    assert executed_nb["metadata"]["kernelspec"]["name"] == "python3"
    assert executed_nb["cells"][0]["cell_type"] == "markdown"
    assert executed_nb["cells"][0]["metadata"] == {"keep_me": True}
    assert executed_nb["cells"][1]["execution_count"] == 1
    assert executed_nb["cells"][1]["outputs"] == [
        {"output_type": "stream", "name": "stdout", "text": ["hello cell 1\n"]}
    ]
    assert executed_nb["cells"][2]["execution_count"] == 2
    assert executed_nb["cells"][2]["outputs"] == [
        {"output_type": "stream", "name": "stderr", "text": ["warn msg\n"]},
        {
            "output_type": "execute_result",
            "execution_count": 2,
            "data": {"text/plain": ["42"]},
            "metadata": {},
        },
    ]

    # Now test a failing cell: error output recorded, cell 2 skipped, executed .ipynb still pulled!
    err_nb = proj / "boom.ipynb"
    err_nb.write_text(
        json.dumps(
            {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {},
                "cells": [
                    {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": ["1 / 0\n"]},
                    {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": ["print('never')\n"]},
                ],
            }
        ),
        encoding="utf-8",
    )
    res_err = runner.run_project_command(
        sample_settings,
        "boom.ipynb",
        cwd=proj,
        poll_sec=0.01,
        stream_output=False,
    )
    assert res_err["ok"] is False
    assert res_err["exit_code"] == 1
    default_out = proj / "boom_executed.ipynb"
    assert Path(res_err["notebook_output"]) == default_out.resolve()
    err_data = json.loads(default_out.read_text(encoding="utf-8"))
    assert err_data["cells"][0]["outputs"][0]["output_type"] == "error"
    assert err_data["cells"][0]["outputs"][0]["ename"] == "ZeroDivisionError"
    assert err_data["cells"][1]["execution_count"] is None


# ---------------------------------------------------------------------------
# 4. runner.py — watch_and_sync(once=True) delta push + secret/symlink guards
# ---------------------------------------------------------------------------


def test_watch_and_sync_once_delta_push_enforces_ignore_and_secrets(
    tmp_path: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "watch_proj"
    proj.mkdir()
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

    # Malicious .kgshignore trying to unmask secret files with `!`
    (proj / ".kgshignore").write_text(
        "*.log\ncache/\n!*.env\n!.env\n!kaggle.json\n!*.pem\n",
        encoding="utf-8",
    )
    (proj / "changed.py").write_text("print('v2')\n", encoding="utf-8")
    (proj / "same.py").write_text("print('same')\n", encoding="utf-8")
    (proj / "train.log").write_text("noisy log\n", encoding="utf-8")
    (proj / "cache").mkdir()
    (proj / "cache" / "blob.bin").write_bytes(b"1234")
    (proj / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (proj / "kaggle.json").write_text('{"key":"secret"}', encoding="utf-8")
    (proj / "server.pem").write_text("-----BEGIN PRIVATE KEY-----", encoding="utf-8")

    # Attempt symlink escape if OS allows symlinks (skip gracefully if Windows lacks privilege)
    symlink_created = False
    try:
        os.symlink(outside, proj / "escape_link.txt")
        symlink_created = True
    except OSError:
        pass

    same_bytes = (proj / "same.py").read_bytes()
    ignore_bytes = (proj / ".kgshignore").read_bytes()
    same_sha = _sha256_bytes(same_bytes)
    ignore_sha = _sha256_bytes(ignore_bytes)
    pushed_archives: list[list[str]] = []

    class _WatchClient:
        def __init__(self, settings: Settings, slot: str = "1", caller: str = "cli") -> None:
            self.slot = slot

        def fs_manifest(self, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {
                "root": remote_path,
                "files": {
                    "same.py": {"size": len(same_bytes), "mtime": 1.0, "sha256": same_sha},
                    ".kgshignore": {"size": len(ignore_bytes), "mtime": 1.0, "sha256": ignore_sha},
                },
                "truncated": False,
            }

        def fs_push_tar_bytes(self, tar_bytes: bytes, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                pushed_archives.append(sorted(m.name for m in tf.getmembers()))
            return {"ok": True}

    monkeypatch.setattr(runner, "WorkerClient", _WatchClient)

    res = runner.watch_and_sync(
        sample_settings,
        proj,
        remote_path="/kaggle/working",
        slot="1",
        interval_sec=0.1,
        once=True,
    )

    assert res["ok"] is True
    assert res["scans"] == 1
    assert res["pushes"] == 1
    assert res["stopped_reason"] == "once"
    assert res["files_pushed"] == ["changed.py"]
    assert pushed_archives == [["changed.py"]]

    if symlink_created:
        assert "escape_link.txt" not in pushed_archives[0]


def test_watch_and_sync_handles_keyboard_interrupt_cleanly(
    tmp_path: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "watch_int"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")

    class _WatchClient:
        def __init__(self, settings: Settings, slot: str = "1", caller: str = "cli") -> None:
            self.slot = slot

        def fs_manifest(self, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {"root": remote_path, "files": {}, "truncated": False}

        def fs_push_tar_bytes(self, tar_bytes: bytes, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {"ok": True}

    monkeypatch.setattr(runner, "WorkerClient", _WatchClient)

    sleep_calls = {"n": 0}

    def _fake_sleep(_sec: float) -> None:
        sleep_calls["n"] += 1
        # 1st sleep is debounce window; 2nd sleep is main loop interval -> simulate Ctrl+C
        if sleep_calls["n"] >= 2:
            raise KeyboardInterrupt()

    monkeypatch.setattr(runner.time, "sleep", _fake_sleep)

    res = runner.watch_and_sync(sample_settings, proj, interval_sec=0.2, once=False)
    assert res["ok"] is True
    assert res["stopped_reason"] == "interrupted"
    assert res["pushes"] == 1
    assert res["files_pushed"] == ["app.py"]


def test_run_project_command_auto_down_runs_on_failure_and_notify_uses_shell_false(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "fail_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / "fail.py").write_text("import sys; sys.exit(2)\n", encoding="utf-8")

    sess = ActiveSession(
        session_id="s_fail",
        worker_token="tok",
        tunnel_url="https://example.trycloudflare.com",
        slot="1",
        mode="live",
        status="ready",
    )
    save_active_session(sess, slot="1")
    monkeypatch.setattr(launcher, "probe_worker_ping", lambda _u, _sid: {"session_id": "s_fail"})

    shutdown_slots: list[str] = []
    monkeypatch.setattr(
        launcher,
        "shutdown_slot",
        lambda _s, slot="1", **kw: shutdown_slots.append(slot) or {"slot": slot, "stopped": True},
    )

    class _FailClient:
        def __init__(self, settings: Settings, slot: str = "1", caller: str = "cli") -> None:
            self.slot = slot

        def fs_manifest(self, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {"root": remote_path, "files": {}, "truncated": False}

        def fs_push_tar_bytes(self, tar_bytes: bytes, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {"ok": True}

        def job_spawn(self, command: str, cwd: str = "", name: str = "", gpu_ids: str = "") -> dict[str, Any]:
            return {"job_id": "job_fail", "status": "running"}

        def job_logs_chunk(self, job_id: str, offset: int = 0, max_bytes: int = 65536) -> dict[str, Any]:
            return {
                "chunk": "boom\n",
                "next_offset": 5,
                "job": {"job_id": job_id, "status": "failed", "exit_code": 2},
            }

    monkeypatch.setattr(runner, "WorkerClient", _FailClient)

    subproc_calls: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/notify-send" if cmd == "notify-send" else None)
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda argv, **kw: subproc_calls.append((argv, kw)),
    )

    res = runner.run_project_command(
        sample_settings,
        "fail.py",
        auto_down=True,
        notify=True,
        cwd=proj,
        poll_sec=0.01,
        stream_output=False,
    )
    assert res["ok"] is False
    assert res["exit_code"] == 2
    assert shutdown_slots == ["1"]
    assert res["notified"] is True
    assert len(subproc_calls) == 1
    argv, kw = subproc_calls[0]
    assert argv[:2] == ["notify-send", "--"]
    assert kw.get("shell") is False


def test_run_project_command_auto_down_runs_when_setup_fails(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "setup_fail_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / "kgsh.toml").write_text('[worker]\nsetup = ["pip install nonexistent-pkg"]\n', encoding="utf-8")
    (proj / "train.py").write_text("print(1)\n", encoding="utf-8")

    monkeypatch.setattr(
        launcher,
        "launch_worker",
        lambda _s, **kw: {"slot": kw.get("slot", "1"), "reused_existing": False, "session_id": "s_new"},
    )
    shutdown_slots: list[str] = []
    monkeypatch.setattr(
        launcher,
        "shutdown_slot",
        lambda _s, slot="1", **kw: shutdown_slots.append(slot) or {"slot": slot, "stopped": True},
    )

    class _SetupFailClient:
        def __init__(self, settings: Settings, slot: str = "1", caller: str = "cli") -> None:
            self.slot = slot

        def fs_manifest(self, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {"root": remote_path, "files": {}, "truncated": False}

        def fs_push_tar_bytes(self, tar_bytes: bytes, remote_path: str = "/kaggle/working") -> dict[str, Any]:
            return {"ok": True}

        def term_exec(self, command: str, session: str = "default", timeout_sec: float = 60.0) -> dict[str, Any]:
            return {"exit_code": 1, "output": "ERROR: No matching distribution"}

    monkeypatch.setattr(runner, "WorkerClient", _SetupFailClient)

    with pytest.raises(RuntimeError, match="Setup command failed"):
        runner.run_project_command(
            sample_settings,
            "train.py",
            auto_down=True,
            cwd=proj,
            stream_output=False,
        )
    # GPU slot MUST still be shut down so freshly booted VM does not leak quota
    assert shutdown_slots == ["1"]


def test_stream_job_killed_with_none_exit_code_and_notebook_dotfile_and_traversal(
    tmp_path: Path,
) -> None:
    class _KilledClient:
        def job_logs_chunk(self, job_id: str, offset: int = 0, max_bytes: int = 65536) -> dict[str, Any]:
            return {
                "chunk": "Killed\n",
                "next_offset": 7,
                "job": {"job_id": job_id, "status": "killed", "exit_code": None},
            }

    ec, out, _ = runner._stream_job_until_exit(_KilledClient(), "job_oom", poll_sec=0.01, stream_output=False)
    assert ec == 1
    assert "Killed" in out

    written: list[str] = []

    class _DummyNbClient:
        def fs_write_text(self, remote_path: str, content: str) -> dict[str, Any]:
            written.append(remote_path)
            return {"ok": True}

    # Path traversal in remote notebook target must be rejected before uploading runner script
    with pytest.raises(ValueError, match="traversal"):
        runner._prepare_command_and_notebook(
            _DummyNbClient(),
            "../../etc/evil.ipynb",
            extra_args=[],
            work_dir=tmp_path,
            sync_root=tmp_path,
            remote_project_dir="/kaggle/working/proj",
            nb_out="",
        )
    assert written == []

    # Dotfile notebook preserves its leading dot (lstrip("./") must NOT strip ".")
    cmd, _name, remote_out, _local_out, _runner_script = runner._prepare_command_and_notebook(
        _DummyNbClient(),
        "./.hidden.ipynb",
        extra_args=[],
        work_dir=tmp_path,
        sync_root=tmp_path,
        remote_project_dir="/kaggle/working/proj",
        nb_out="",
    )
    assert "/kaggle/working/proj/.hidden.ipynb" in cmd
    assert "/kaggle/working/proj/.hidden_executed_" in remote_out
