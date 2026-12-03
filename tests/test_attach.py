"""Tests for kgsh attach SSRF validation, RFC 6455 WebSocket client, attach lifecycle, and launcher guards."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import re
import socket
import struct
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from kaggle_mcp import attach, launcher, server
from kaggle_mcp.activity import read_local_activities
from kaggle_mcp.client import WorkerClient
from kaggle_mcp.config import (
    ActiveSession,
    Settings,
    load_active_session,
    save_active_session,
)

SAMPLE_SECRET_TOK = "supersecretproxytok987654"
SAMPLE_KAGGLE_URL = f"https://kkb-production.jupyter-proxy.kaggle.net/k/12345678/{SAMPLE_SECRET_TOK}/proxy"


def _fake_public_dns(_host: str, _port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("34.117.59.81", 443))]


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://kkb-production.jupyter-proxy.kaggle.net/k/1/tok/proxy",
        "file:///etc/passwd",
        "ftp://kkb-production.jupyter-proxy.kaggle.net/proxy",
        "ws://kkb-production.jupyter-proxy.kaggle.net/proxy",
        "https://127.0.0.1/proxy",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/proxy",
        "https://172.16.0.5/proxy",
        "https://192.168.1.10/proxy",
        "https://0.0.0.0/proxy",
        "https://[::1]/proxy",
        "https://[::ffff:127.0.0.1]/proxy",
        "https://[fe80::1]/proxy",
        "https://2130706433/proxy",
        "https://0x7f000001/proxy",
        "https://0177.0.0.1/proxy",
        "https://localhost/proxy",
        "https://sub.localhost/proxy",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://printer.local/proxy",
        "https://service.internal/proxy",
        f"https://user:passsecret@kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}/proxy",
        f"https://evil.com@kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}/proxy",
        f"https://kkb-production.jupyter-proxy.kaggle.net:8443/k/1/{SAMPLE_SECRET_TOK}/proxy",
        f"https://kkb-production.jupyter-proxy.kaggle.net:22/k/1/{SAMPLE_SECRET_TOK}/proxy",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}\r\nX-Inject: 1",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}\x00/proxy",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK} /proxy",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}/../../etc/passwd",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}/%2e%2e/admin",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}/%252e%252e/admin",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}/..%2fadmin",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}\\..\\admin",
        f"https://kkb-production.jupyter-proxy.kaggle.net/k/1/{SAMPLE_SECRET_TOK}/%00/proxy",
    ],
)
def test_validate_attach_url_blocks_ssrf_traversal_and_never_leaks_secrets(bad_url: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        attach.validate_attach_url(bad_url, resolve_dns=False)
    msg = str(exc_info.value)
    assert SAMPLE_SECRET_TOK not in msg
    assert "passsecret" not in msg


@pytest.mark.parametrize(
    "resolved_ips",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["10.0.0.42"],
        ["172.16.1.1"],
        ["192.168.0.1"],
        ["100.64.10.1"],
        ["::1"],
        ["::ffff:127.0.0.1"],
        ["::ffff:169.254.169.254"],
        ["fc00::1"],
        ["fe80::1"],
        ["2002:7f00:1::"],          # 6to4 -> 127.0.0.1
        ["2002:a9fe:a9fe::"],       # 6to4 -> 169.254.169.254
        ["2002:0a00:0001::"],       # 6to4 -> 10.0.0.1
        ["64:ff9b::127.0.0.1"],     # NAT64 -> 127.0.0.1
        ["64:ff9b::169.254.169.254"],  # NAT64 -> 169.254.169.254
        ["64:ff9b::10.0.0.1"],      # NAT64 -> 10.0.0.1
        ["64:ff9b:1::1"],           # RFC 8215 local-use NAT64
        ["2001:0000:7f00:0001:0000:0000:f7f7:f7f7"],  # Teredo server=127.0.0.1
        ["2001:0000:0808:0808:0000:0000:80ff:fffe"],  # Teredo client=127.0.0.1 (obfuscated)
        ["34.117.59.81", "10.0.0.1"],  # mixed public + private must still reject!
    ],
)
def test_validate_attach_url_rejects_dns_resolving_to_non_public_ips(
    resolved_ips: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_dns(_host: str, _port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
        out = []
        for ip in resolved_ips:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            out.append((fam, socket.SOCK_STREAM, 6, "", (ip, 443)))
        return out

    monkeypatch.setattr(attach.socket, "getaddrinfo", _fake_dns)
    with pytest.raises(ValueError, match="non-public|private|loopback|CGNAT"):
        attach.validate_attach_url(SAMPLE_KAGGLE_URL, resolve_dns=True)


def test_validate_attach_url_normalizes_jupyter_suffixes_fragments_and_query_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(attach.socket, "getaddrinfo", _fake_public_dns)

    t1 = attach.validate_attach_url(f"{SAMPLE_KAGGLE_URL}/lab/tree/work.ipynb?token=qtok999#section")
    assert t1.host == "kkb-production.jupyter-proxy.kaggle.net"
    assert t1.base_url == SAMPLE_KAGGLE_URL
    assert t1.worker_url == f"{SAMPLE_KAGGLE_URL}/proxy/8765"
    assert t1.query_token == "qtok999"
    assert SAMPLE_SECRET_TOK in t1.secrets_to_redact
    assert "qtok999" in t1.secrets_to_redact
    assert t1.resolved_ip == "34.117.59.81"
    assert "?" not in t1.worker_url and "#" not in t1.worker_url

    t2 = attach.validate_attach_url(f"{SAMPLE_KAGGLE_URL}/proxy/8765/ping#top")
    assert t2.base_url == SAMPLE_KAGGLE_URL
    assert t2.worker_url == f"{SAMPLE_KAGGLE_URL}/proxy/8765"

    t3 = attach.validate_attach_url(f"{SAMPLE_KAGGLE_URL}/tree/")
    assert t3.base_url == SAMPLE_KAGGLE_URL


def test_redact_proxy_url_scrubs_path_query_and_auth_tokens() -> None:
    raw = (
        f"ConnectError for {SAMPLE_KAGGLE_URL}/api/kernels?token=mytok123 "
        "Authorization: Bearer bearer_secret_xyz"
    )
    redacted = attach.redact_proxy_url(raw, extra_secrets=("extra_tok_abc",))
    assert SAMPLE_SECRET_TOK not in redacted
    assert "mytok123" not in redacted
    assert "bearer_secret_xyz" not in redacted
    assert "/k/12345678/***/proxy" in redacted
    assert "token=***" in redacted


def _server_ws_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        hdr = bytes([b0, n])
    elif n < 65536:
        hdr = bytes([b0, 126]) + struct.pack("!H", n)
    else:
        hdr = bytes([b0, 127]) + struct.pack("!Q", n)
    return hdr + payload


def _read_exact_sock(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("closed")
        buf.extend(chunk)
    return bytes(buf)


def _read_masked_client_frame(sock: socket.socket) -> tuple[int, bytes]:
    b0, b1 = _read_exact_sock(sock, 2)
    opcode = b0 & 0x0F
    assert (b1 & 0x80) != 0, "Client frames MUST be masked per RFC 6455"
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _read_exact_sock(sock, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _read_exact_sock(sock, 8))
    mask = _read_exact_sock(sock, 4)
    payload = _read_exact_sock(sock, length)
    return opcode, bytes(b ^ mask[i & 3] for i, b in enumerate(payload))


def test_simple_ws_framing_handshake_fragmentation_and_ping_pong() -> None:
    """Exercise the real RFC 6455 wire state machine over an actual loopback TCP socket pair."""
    srv_sock, cli_sock = socket.socketpair()
    received_on_server: list[tuple[int, bytes]] = []
    server_errors: list[Exception] = []

    def _server_thread() -> None:
        try:
            # 1. Read client's big masked text frame (>126 bytes to test 16-bit extended length)
            op1, msg1 = _read_masked_client_frame(srv_sock)
            received_on_server.append((op1, msg1))

            # 2. Send fragmented TEXT frame with an interleaved PING control frame in the middle!
            part1 = b'{"header":{"msg_type":"execute_reply"},'
            part2 = b'"content":{"status":"ok"}}'
            srv_sock.sendall(
                _server_ws_frame(0x1, part1, fin=False)
                + _server_ws_frame(0x9, b"hb1", fin=True)
                + _server_ws_frame(0x0, part2, fin=True)
            )

            # 3. Expect masked PONG echoing "hb1"
            op_pong, pong_payload = _read_masked_client_frame(srv_sock)
            received_on_server.append((op_pong, pong_payload))

            # 4. Send CLOSE frame
            srv_sock.sendall(_server_ws_frame(0x8, struct.pack("!H", 1000), fin=True))
            # Drain client CLOSE ack
            _read_masked_client_frame(srv_sock)
        except Exception as exc:
            server_errors.append(exc)
        finally:
            srv_sock.close()

    t = threading.Thread(target=_server_thread, daemon=True)
    t.start()
    try:
        # Also verify initial_buf (coalesced frame after HTTP 101) is read before socket bytes!
        coalesced = _server_ws_frame(0x1, b"coalesced-hello", fin=True)
        ws = attach._SimpleTlsWebSocket(cli_sock, initial_buf=coalesced)
        assert ws.recv_text(timeout=5.0) == "coalesced-hello"

        big_text = "x" * 300
        ws.send_text(big_text)
        reassembled = ws.recv_text(timeout=5.0)
        assert reassembled is not None
        assert json.loads(reassembled)["content"]["status"] == "ok"
        assert ws.recv_text(timeout=5.0) is None
        ws.close()
    finally:
        t.join(timeout=5.0)

    assert not server_errors
    assert received_on_server[0] == (0x1, ("x" * 300).encode("utf-8"))
    assert received_on_server[1] == (0xA, b"hb1")


def test_simple_ws_handshake_validates_accept_header_and_coalesced_frames() -> None:
    """Verify _SimpleTlsWebSocket.connect over real TCP checks HTTP 101, Sec-WebSocket-Accept, and coalesced data."""

    class _PassThroughSSL:
        def wrap_socket(self, sock: socket.socket, server_hostname: str = "") -> socket.socket:
            assert server_hostname == "kkb-production.jupyter-proxy.kaggle.net"
            return sock

    def _run_case(*, bad_accept: bool, coalesced_payload: bytes = b"") -> str | None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        err_box: list[Exception] = []

        def _server() -> None:
            conn: socket.socket | None = None
            try:
                conn, _ = listener.accept()
                conn.settimeout(5.0)
                buf = bytearray()
                while b"\r\n\r\n" not in buf:
                    buf.extend(conn.recv(4096))
                req = buf.decode("iso-8859-1")
                assert "Origin: https://kkb-production.jupyter-proxy.kaggle.net" in req
                m = re.search(r"Sec-WebSocket-Key:\s*(\S+)", req, re.IGNORECASE)
                assert m is not None
                key = m.group(1)
                accept = (
                    "WRONG_ACCEPT_KEY"
                    if bad_accept
                    else base64.b64encode(
                        hashlib.sha1((key + attach._WS_MAGIC_GUID).encode("ascii")).digest()
                    ).decode("ascii")
                )
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("iso-8859-1") + coalesced_payload
                conn.sendall(resp)
            except Exception as exc:
                err_box.append(exc)
            finally:
                if conn is not None:
                    conn.close()
                listener.close()

        t = threading.Thread(target=_server, daemon=True)
        t.start()
        try:
            with attach._SimpleTlsWebSocket.connect(
                host="kkb-production.jupyter-proxy.kaggle.net",
                port=port,
                request_target="/k/1/t/proxy/api/kernels/kid/channels",
                connect_ip="127.0.0.1",
                connect_family=socket.AF_INET,
                ssl_context=_PassThroughSSL(),  # type: ignore[arg-type]
                timeout=5.0,
            ) as ws:
                return ws.recv_text(timeout=5.0)
        finally:
            t.join(timeout=5.0)
            assert not err_box

    with pytest.raises(RuntimeError, match="Sec-WebSocket-Accept"):
        _run_case(bad_accept=True)

    got = _run_case(bad_accept=False, coalesced_payload=_server_ws_frame(0x1, b'{"ok":true}', fin=True))
    assert got == '{"ok":true}'


def test_pinned_public_backend_blocks_dns_rebinding_and_private_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected: list[tuple[str, int]] = []
    backend = attach._PinnedPublicBackend("kkb-production.jupyter-proxy.kaggle.net", "34.117.59.81")

    monkeypatch.setattr(
        attach.httpcore.SyncBackend,
        "connect_tcp",
        lambda self, host, port, **_kw: connected.append((host, port)) or "stream",
    )
    # Even if DNS is poisoned to 127.0.0.1 later, pinned host connects directly to verified 34.117.59.81!
    monkeypatch.setattr(
        attach.socket,
        "getaddrinfo",
        lambda _h, _p, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    assert backend.connect_tcp("kkb-production.jupyter-proxy.kaggle.net", 443) == "stream"
    assert connected == [("34.117.59.81", 443)]

    # Any unpinned host resolving to 127.0.0.1 is rejected immediately!
    with pytest.raises(ValueError, match="loopback|private|non-public"):
        backend.connect_tcp("other.evil.example", 443)


def test_attach_session_e2e_lifecycle_xsrf_temp_kernel_cleanup_and_redaction(
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(attach.socket, "getaddrinfo", _fake_public_dns)
    monkeypatch.setattr(attach.time, "sleep", lambda _s: None)

    http_calls: list[tuple[str, str, dict[str, str]]] = []
    ws_sent_messages: list[dict[str, Any]] = []
    booted_session_id = [""]
    booted_token = [""]
    xsrf_challenged = [False]

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        http_calls.append((request.method, path, dict(request.headers)))

        # Simulate XSRF challenge on first POST /api/kernels
        if request.method == "POST" and path.endswith("/api/kernels"):
            if not xsrf_challenged[0]:
                xsrf_challenged[0] = True
                return httpx.Response(403, text="_xsrf argument missing from POST")
            assert request.headers.get("x-xsrftoken") == "xsrf_cookie_val"
            return httpx.Response(201, json={"id": "temp-kernel-42", "name": "python3"})

        if request.method == "GET" and path.endswith("/api/kernels"):
            return httpx.Response(
                200,
                json=[],
                headers={"Set-Cookie": "_xsrf=xsrf_cookie_val; Path=/"},
            )

        if request.method == "DELETE" and path.endswith("/api/kernels/temp-kernel-42"):
            return httpx.Response(204)

        if request.method == "GET" and path.endswith("/proxy/8765/ping"):
            return httpx.Response(
                200,
                json={"ok": True, "session_id": booted_session_id[0], "uptime_sec": 1.4},
            )

        if request.method == "GET" and path.endswith("/proxy/8765/status"):
            assert request.headers.get("authorization") == f"Bearer {booted_token[0]}"
            return httpx.Response(
                200,
                json={"gpus": [{"name": "Tesla T4"}, {"name": "Tesla T4"}]},
            )

        return httpx.Response(404, text="not found")

    def _fake_http_client(_target: attach.ParsedAttachTarget) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(_mock_handler), follow_redirects=False)

    class _FakeWS:
        def __init__(self, headers: dict[str, str]) -> None:
            assert "_xsrf=xsrf_cookie_val" in headers.get("Cookie", "")
            self._replies: list[str] = []

        def send_text(self, text: str) -> None:
            msg = json.loads(text)
            ws_sent_messages.append(msg)
            code = msg["content"]["code"]
            # Extract compressed worker code and verify it compiles with attached=True!
            m = re.search(r"base64\.b64decode\('([^']+)'\)", code)
            assert m is not None
            worker_src = gzip.decompress(base64.b64decode(m.group(1))).decode("utf-8")
            compile(worker_src, "bootstrap_attached_worker.py", "exec")
            cm = re.search(r'BOOTSTRAP_CONFIG_B64 = "([^"]+)"', worker_src)
            assert cm is not None
            cfg = json.loads(base64.b64decode(cm.group(1)).decode("utf-8"))
            assert cfg["attached"] is True
            assert cfg["rpc_port"] == 8765
            assert cfg["max_lifetime_sec"] >= 10**8
            booted_session_id[0] = cfg["session_id"]
            booted_token[0] = cfg["worker_token"]

            self._replies.append(
                json.dumps(
                    {
                        "header": {"msg_type": "execute_reply"},
                        "parent_header": {"msg_id": msg["header"]["msg_id"]},
                        "msg_type": "execute_reply",
                        "content": {"status": "ok"},
                    }
                )
            )

        def recv_text(self, timeout: float = 30.0) -> str | None:
            return self._replies.pop(0) if self._replies else None

        def close(self) -> None:
            pass

        def __enter__(self) -> _FakeWS:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

    monkeypatch.setattr(attach, "_create_http_client", _fake_http_client)
    monkeypatch.setattr(
        attach._SimpleTlsWebSocket,
        "connect",
        classmethod(lambda cls, **kw: _FakeWS(kw.get("headers") or {})),
    )

    res = attach.attach_session(f"{SAMPLE_KAGGLE_URL}/lab#cell1", slot="1")
    assert res["attached"] is True
    assert res["reused_existing"] is False
    assert res["accelerator"] == "Tesla T4 x2"
    assert SAMPLE_SECRET_TOK not in json.dumps(res)
    assert "/k/12345678/***/proxy/proxy/8765" in res["endpoint"]

    # Temporary kernel MUST have been deleted cleanly
    assert any(m == "DELETE" and p.endswith("/api/kernels/temp-kernel-42") for m, p, _ in http_calls)

    # Saved session stores real tunnel_url (in 0600 sessions.json) with attached=True
    saved = load_active_session("1")
    assert saved is not None
    assert saved.attached is True
    assert saved.tunnel_url == f"{SAMPLE_KAGGLE_URL}/proxy/8765"
    assert saved.session_id == booted_session_id[0]

    # Activity log MUST NEVER contain the raw proxy token
    events = read_local_activities(slot="1")
    assert events
    assert SAMPLE_SECRET_TOK not in json.dumps(events)

    # Second call with force=False on same link reuses existing alive session without spawning another kernel
    prev_ws_count = len(ws_sent_messages)
    res_reuse = attach.attach_session(SAMPLE_KAGGLE_URL, slot="1", force=False)
    assert res_reuse["reused_existing"] is True
    assert len(ws_sent_messages) == prev_ws_count

    # Calling with a DIFFERENT link on occupied slot without force=True refuses cleanly
    other_url = "https://kkb-production.jupyter-proxy.kaggle.net/k/99999/othersecret999/proxy"
    with pytest.raises(RuntimeError, match="already has an active session"):
        attach.attach_session(other_url, slot="1", force=False)


def test_attach_session_does_not_clobber_live_tailscale_worker_when_force_false(
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live Tailscale worker (100.64.x.x CGNAT) must NOT be clobbered when attach_session(force=False)."""
    ts_sess = ActiveSession(
        session_id="ts_live_1",
        worker_token="ts_tok_1",
        kernel_ref="alice/kaggle-mcp-worker",
        ts_url="https://kaggle-mcp-worker.tail12345.ts.net",
        slot="1",
        mode="live",
        accelerator="NvidiaTeslaT4",
        status="ready",
        attached=False,
    )
    save_active_session(ts_sess, slot="1")

    def _dns(host: str, _port: int, **_kw: Any) -> list[tuple[Any, ...]]:
        if host.endswith(".ts.net"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.5", 443))]
        return _fake_public_dns(host, _port)

    monkeypatch.setattr(attach.socket, "getaddrinfo", _dns)
    monkeypatch.setattr(
        launcher,
        "probe_worker_ping",
        lambda url, sid: {"ok": True, "session_id": sid}
        if url == ts_sess.ts_url and sid == "ts_live_1"
        else None,
    )

    with pytest.raises(RuntimeError, match="already has an active session"):
        attach.attach_session(SAMPLE_KAGGLE_URL, slot="1", force=False)

    kept = load_active_session("1")
    assert kept is not None
    assert kept.session_id == "ts_live_1"
    assert kept.attached is False


def test_attach_session_deletes_temp_kernel_on_ws_error_and_redacts_error(
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(attach.socket, "getaddrinfo", _fake_public_dns)
    deleted_kernels: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/api/kernels"):
            return httpx.Response(201, json={"id": "err-kernel-9"})
        if request.method == "DELETE" and request.url.path.endswith("/api/kernels/err-kernel-9"):
            deleted_kernels.append("err-kernel-9")
            return httpx.Response(204)
        return httpx.Response(404)

    monkeypatch.setattr(
        attach,
        "_create_http_client",
        lambda _t: httpx.Client(transport=httpx.MockTransport(_mock_handler), follow_redirects=False),
    )

    class _ErrWS:
        def send_text(self, text: str) -> None:
            self._msg_id = json.loads(text)["header"]["msg_id"]

        def recv_text(self, timeout: float = 30.0) -> str:
            return json.dumps(
                {
                    "msg_type": "execute_reply",
                    "parent_header": {"msg_id": self._msg_id},
                    "content": {
                        "status": "error",
                        "ename": "OSError",
                        "evalue": f"failed at {SAMPLE_KAGGLE_URL}?token=leaked99",
                    },
                }
            )

        def __enter__(self) -> _ErrWS:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

    monkeypatch.setattr(
        attach._SimpleTlsWebSocket,
        "connect",
        classmethod(lambda cls, **_kw: _ErrWS()),
    )

    with pytest.raises(RuntimeError) as exc_info:
        attach.attach_session(SAMPLE_KAGGLE_URL, slot="1")

    assert deleted_kernels == ["err-kernel-9"]
    assert SAMPLE_SECRET_TOK not in str(exc_info.value)
    assert "leaked99" not in str(exc_info.value)
    assert SAMPLE_SECRET_TOK not in json.dumps(read_local_activities(slot="1"))


def test_attached_guards_in_launcher_and_server_status(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sess = ActiveSession(
        session_id="att_sess_1",
        worker_token="tok_att_1",
        kernel_ref="attached://kkb-production.jupyter-proxy.kaggle.net",
        tunnel_url=f"{SAMPLE_KAGGLE_URL}/proxy/8765",
        slot="1",
        mode="live",
        accelerator="Tesla T4 x2",
        status="ready",
        attached=True,
    )
    save_active_session(sess, slot="1")

    # ActiveSession legacy default & round-trip
    assert ActiveSession.from_dict({"session_id": "legacy"}).attached is False
    loaded = load_active_session("1")
    assert loaded is not None and loaded.attached is True

    # Ensure Kaggle API is NEVER touched for attached sessions!
    def _forbidden_kaggle_api(_s: Settings) -> Any:
        raise AssertionError("Kaggle API must NEVER be called for attached sessions")

    monkeypatch.setattr(launcher, "get_kaggle_api", _forbidden_kaggle_api)
    monkeypatch.setattr(server, "get_kaggle_api", _forbidden_kaggle_api)

    # 1. launch_worker reuses alive attached session with redacted endpoint
    monkeypatch.setattr(
        launcher,
        "probe_worker_ping",
        lambda _u, sid: {"ok": True, "uptime_sec": 12.0} if sid == "att_sess_1" else None,
    )
    reused = launcher.launch_worker(sample_settings, slot="1")
    assert reused["attached"] is True
    assert reused["reused_existing"] is True
    assert SAMPLE_SECRET_TOK not in reused["endpoint"]

    # 2. launch_worker refuses to push over attached slot even with force_new=True
    with pytest.raises(RuntimeError, match="Refusing to push"):
        launcher.launch_worker(sample_settings, slot="1", force_new=True)

    # 3. kaggle_status short-circuits BEFORE Kaggle API (even without local Kaggle creds!)
    monkeypatch.setattr(
        server,
        "load_settings",
        lambda: (_ for _ in ()).throw(RuntimeError("Missing Kaggle credentials")),
    )
    monkeypatch.setattr(
        WorkerClient,
        "status",
        lambda self: (_ for _ in ()).throw(RuntimeError(f"Error connecting to {SAMPLE_KAGGLE_URL}/proxy/8765")),
    )
    st_out = json.loads(server.kaggle_status(slot="1"))
    assert st_out["attached"] is True
    assert st_out["kaggle_api_status"] == "ATTACHED"
    assert SAMPLE_SECRET_TOK not in json.dumps(st_out)
    assert load_active_session("1") is not None  # status MUST NOT wipe attached session

    # 4. pull_kernel_outputs refuses attached slot
    with pytest.raises(RuntimeError, match="attached"):
        launcher.pull_kernel_outputs(sample_settings, isolated_state_dir / "out", slot="1")

    # 5. shutdown_slot detaches cleanly, redacts errors, clears session, NEVER calls kernels_delete
    monkeypatch.setattr(
        WorkerClient,
        "shutdown",
        lambda self: (_ for _ in ()).throw(RuntimeError(f"Timeout on {SAMPLE_KAGGLE_URL}/proxy/8765/shutdown")),
    )
    down_res = launcher.shutdown_slot(sample_settings, slot="1", pull_outputs=True, force=True)
    assert down_res["attached"] is True
    assert down_res["detached"] is True
    assert down_res["stopped"] is True
    assert "pull_outputs_note" in down_res
    assert SAMPLE_SECRET_TOK not in json.dumps(down_res)
    assert load_active_session("1") is None


@pytest.mark.parametrize(
    ("exc_payload", "expected_status"),
    [
        (
            '{"error": {"code": 403, "message": "Permission \'kernels.get\' was denied", "status": "PERMISSION_DENIED"}}',
            "NOT_CREATED_YET",
        ),
        (
            'ApiException: 403 Forbidden - {"code": 7, "message": "Permission \'kernels.get\' was denied"}',
            "NOT_CREATED_YET",
        ),
        (
            json.dumps(
                {
                    "error": {
                        "code": 403,
                        "message": json.dumps({"code": 7, "message": "Permission 'kernels.get' was denied"}),
                    }
                }
            ),
            "NOT_CREATED_YET",
        ),
        (
            '{"error": {"code": 5, "status": "NOT_FOUND", "message": "Kernel does not exist"}}',
            "NOT_CREATED_YET",
        ),
        (
            '{"error": {"code": 500, "status": "INTERNAL", "message": "Backend unavailable"}}',
            "UNKNOWN",
        ),
    ],
)
def test_get_kernel_status_parses_nested_google_rpc_errors(
    exc_payload: str,
    expected_status: str,
) -> None:
    class _FakeErrApi:
        def kernels_status(self, _ref: str) -> Any:
            err = RuntimeError("HTTP error")
            err.response = SimpleNamespace(text=exc_payload)  # type: ignore[attr-defined]
            raise err

    res = launcher.get_kernel_status(_FakeErrApi(), "alice/kaggle-mcp-worker")
    assert res["status"] == expected_status
    if expected_status == "UNKNOWN":
        assert "Backend unavailable" in res["failure_message"]
