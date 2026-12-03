"""Attach kgsh to an already-running Kaggle Interactive Notebook via Jupyter Proxy."""

from __future__ import annotations

import base64
import contextlib
import datetime
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import struct
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpcore
import httpx

from .activity import record_local_activity
from .config import (
    ActiveSession,
    load_active_session,
    normalize_slot,
    save_active_session,
)

ATTACH_WORKER_PORT = 8765
_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_HANDSHAKE_BYTES = 65536
_MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024

_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_NUMERIC_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")
_BLOCKED_HOST_EXACT = {
    "localhost",
    "localhost.localdomain",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
}
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".arpa",
    ".localdomain",
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_KAGGLE_PROXY_TOKEN_RE = re.compile(r"(/k/[^/\s?#]+/)([^/\s?#]+)")
_QUERY_SECRET_RE = re.compile(r"([?&](?:token|access_token|auth|key)=)([^&\s#]+)", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(r"(Authorization\s*:\s*(?:Bearer|token)\s+)(\S+)", re.IGNORECASE)
_JUPYTER_UI_SUFFIX_RE = re.compile(
    r"/(?:lab|tree|notebooks|edit|terminals|api|consoles)(?:/.*)?$",
    re.IGNORECASE,
)
_WORKER_PROXY_SUFFIX_RE = re.compile(r"/proxy/\d+(?:/.*)?$", re.IGNORECASE)
_SHARED_SSL_CTX = ssl.create_default_context()


@dataclass(frozen=True)
class ParsedAttachTarget:
    """Normalized, SSRF-validated Jupyter Proxy target."""

    host: str
    port: int
    base_path: str
    base_url: str
    worker_url: str
    query_token: str = ""
    secrets_to_redact: tuple[str, ...] = ()
    resolved_ip: str = ""
    resolved_family: int = socket.AF_INET


def redact_proxy_url(text: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    """Scrub Kaggle Jupyter proxy path tokens, query tokens, and auth headers from text."""
    out = str(text or "")
    if not out:
        return out
    out = _KAGGLE_PROXY_TOKEN_RE.sub(r"\1***", out)
    out = _QUERY_SECRET_RE.sub(r"\1***", out)
    out = _AUTH_HEADER_RE.sub(r"\1***", out)
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    return out


def _assert_public_ip(ip_str: str) -> None:
    """Reject loopback, private, link-local, CGNAT, multicast, reserved, unspecified, or IPv6-transition non-public IPs."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError as exc:
        raise ValueError("Attach URL resolved to an invalid IP address.") from exc

    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            _assert_public_ip(str(ip.ipv4_mapped))
            return
        if ip.sixtofour is not None:
            _assert_public_ip(str(ip.sixtofour))
        if ip.teredo is not None:
            teredo_server, teredo_client = ip.teredo
            _assert_public_ip(str(teredo_server))
            _assert_public_ip(str(teredo_client))
        if ip in _NAT64_LOCAL_NET:
            raise ValueError("Attach URL resolved to a non-public local NAT64 IPv6 address.")
        if ip in _NAT64_WELL_KNOWN_NET:
            embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            _assert_public_ip(str(embedded_v4))

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        raise ValueError("Attach URL resolved to a loopback, private, or non-public IP address.")

    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        raise ValueError("Attach URL resolved to a non-public CGNAT IP address.")


def _resolve_and_verify_host(host: str, port: int = 443) -> tuple[int, str]:
    """Resolve DNS for `host` and verify EVERY returned A/AAAA address is strictly public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve attach hostname '{host}': {exc}") from exc

    if not infos:
        raise ValueError(f"Could not resolve attach hostname '{host}'.")

    first_family: int | None = None
    first_ip: str = ""
    for family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_str = str(sockaddr[0])
        _assert_public_ip(ip_str)
        if first_family is None:
            first_family = family
            first_ip = ip_str

    assert first_family is not None
    return first_family, first_ip


def _validate_path_no_traversal(raw_path: str) -> None:
    """Reject path traversal (`..`, `.`), encoded slashes, backslashes, and control bytes."""
    low_raw = raw_path.lower()
    if "%2f" in low_raw or "%5c" in low_raw or "%00" in low_raw or "\\" in raw_path:
        raise ValueError("Attach URL path contains forbidden characters or encoded separators.")

    # Iteratively unquote up to 3 rounds to catch double-encoded traversal like %252e%252e
    candidate = raw_path
    for _ in range(3):
        if "\\" in candidate or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
            raise ValueError("Attach URL path contains control characters or backslashes.")
        for seg in candidate.split("/"):
            if seg in {".", ".."}:
                raise ValueError("Attach URL path must not contain traversal segments ('.' or '..').")
        unquoted = urllib.parse.unquote(candidate)
        if unquoted == candidate:
            break
        candidate = unquoted


def _normalize_jupyter_base_path(raw_path: str) -> str:
    """Normalize Jupyter UI/proxy suffixes while preserving Kaggle `/k/<id>/<token>/proxy`."""
    path = (raw_path or "").rstrip("/")
    if not path:
        return ""
    path = _WORKER_PROXY_SUFFIX_RE.sub("", path).rstrip("/")
    path = _JUPYTER_UI_SUFFIX_RE.sub("", path).rstrip("/")
    return path


def validate_attach_url(link: str, *, resolve_dns: bool = True) -> ParsedAttachTarget:
    """Strictly validate and normalize a Kaggle Jupyter Proxy HTTPS URL against SSRF."""
    raw = str(link or "").strip()
    if not raw:
        raise ValueError("Attach URL must not be empty.")

    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        raise ValueError("Attach URL must not contain whitespace or control characters.")

    if "\\" in raw:
        raise ValueError("Attach URL must not contain backslashes.")

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "https":
        raise ValueError("Attach URL must use the https:// scheme.")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Attach URL must not contain userinfo credentials.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Attach URL contains an invalid port.") from exc

    if port is not None and port != 443:
        raise ValueError("Attach URL must use standard HTTPS port 443.")

    raw_host = (parsed.hostname or "").strip().lower()
    host = raw_host.rstrip(".")
    if not host or len(host) > 253:
        raise ValueError("Attach URL must contain a valid hostname.")

    # Reject raw IP literals (IPv4/IPv6)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("Attach URL must use a public DNS hostname, not an IP literal.")

    # Reject numeric/octal/hex IPv4 obfuscations (e.g. 2130706433, 0x7f000001, 0177.0.0.1)
    labels = host.split(".")
    if all(_NUMERIC_LABEL_RE.match(lbl) for lbl in labels):
        raise ValueError("Attach URL must use a public DNS hostname, not a numeric IP encoding.")

    if host in _BLOCKED_HOST_EXACT or any(host.endswith(suf) for suf in _BLOCKED_HOST_SUFFIXES):
        raise ValueError("Attach URL hostname points to a forbidden local or metadata domain.")

    if not _HOSTNAME_RE.match(host):
        raise ValueError("Attach URL contains an invalid hostname.")

    _validate_path_no_traversal(parsed.path)
    base_path = _normalize_jupyter_base_path(parsed.path)

    query_token = ""
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        if k.lower() == "token" and v:
            query_token = v
            break

    secrets_list: list[str] = []
    if query_token:
        secrets_list.append(query_token)
    m_ktok = _KAGGLE_PROXY_TOKEN_RE.search(base_path)
    if m_ktok and m_ktok.group(2):
        secrets_list.append(m_ktok.group(2))

    resolved_family = socket.AF_INET
    resolved_ip = ""
    if resolve_dns:
        resolved_family, resolved_ip = _resolve_and_verify_host(host, 443)

    base_url = f"https://{host}{base_path}"
    worker_url = f"{base_url}/proxy/{ATTACH_WORKER_PORT}"
    return ParsedAttachTarget(
        host=host,
        port=443,
        base_path=base_path,
        base_url=base_url,
        worker_url=worker_url,
        query_token=query_token,
        secrets_to_redact=tuple(secrets_list),
        resolved_ip=resolved_ip,
        resolved_family=resolved_family,
    )


def _mask_payload(payload: bytes, mask_key: bytes) -> bytes:
    """XOR-mask or unmask RFC 6455 WebSocket payload bytes."""
    return bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))


def _encode_client_frame(opcode: int, payload: bytes) -> bytes:
    """Build a single FIN masked RFC 6455 client frame."""
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask_key = os.urandom(4)
    header.extend(mask_key)
    return bytes(header) + _mask_payload(payload, mask_key)


class _SimpleTlsWebSocket:
    """Minimal RFC 6455 TLS WebSocket client using stdlib sockets with direct IP pinning."""

    def __init__(self, sock: socket.socket, *, initial_buf: bytes = b"") -> None:
        self._sock = sock
        self._buf = bytearray(initial_buf)
        self._closed = False

    @classmethod
    def connect(
        cls,
        *,
        host: str,
        port: int,
        request_target: str,
        connect_ip: str = "",
        connect_family: int = socket.AF_UNSPEC,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> _SimpleTlsWebSocket:
        target_addr = connect_ip or host
        raw_sock: socket.socket | None = None
        tls_sock: socket.socket | None = None
        try:
            if connect_ip and connect_family in {socket.AF_INET, socket.AF_INET6}:
                raw_sock = socket.socket(connect_family, socket.SOCK_STREAM)
                raw_sock.settimeout(timeout)
                raw_sock.connect((connect_ip, port))
            else:
                raw_sock = socket.create_connection((target_addr, port), timeout=timeout)

            ctx = ssl_context or _SHARED_SSL_CTX
            tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            tls_sock.settimeout(timeout)

            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + _WS_MAGIC_GUID).encode("ascii")).digest()
            ).decode("ascii")

            host_hdr = host if port == 443 else f"{host}:{port}"
            req_headers = {
                "Host": host_hdr,
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Key": ws_key,
                "Sec-WebSocket-Version": "13",
                "Origin": f"https://{host_hdr}",
                "User-Agent": "kaggle-shell-mcp/1.1",
            }
            if headers:
                for k, v in headers.items():
                    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in f"{k}{v}"):
                        raise ValueError("Invalid control character in WebSocket header.")
                    req_headers[k] = v

            lines = [f"GET {request_target} HTTP/1.1"]
            for k, v in req_headers.items():
                lines.append(f"{k}: {v}")
            handshake_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
            tls_sock.sendall(handshake_bytes)

            resp_buf = bytearray()
            while b"\r\n\r\n" not in resp_buf:
                chunk = tls_sock.recv(4096)
                if not chunk:
                    raise RuntimeError("WebSocket server closed connection during handshake.")
                resp_buf.extend(chunk)
                if len(resp_buf) > _MAX_WS_HANDSHAKE_BYTES:
                    raise RuntimeError("WebSocket handshake response headers too large.")

            sep_idx = resp_buf.index(b"\r\n\r\n")
            header_bytes = bytes(resp_buf[:sep_idx])
            leftover = bytes(resp_buf[sep_idx + 4 :])

            header_lines = header_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
            status_line = header_lines[0] if header_lines else ""
            parts = status_line.split(" ", 2)
            if len(parts) < 2 or parts[1] != "101":
                raise RuntimeError(f"WebSocket handshake failed: {status_line[:120]}")

            resp_hdrs: dict[str, str] = {}
            for line in header_lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    resp_hdrs[k.strip().lower()] = v.strip()

            if resp_hdrs.get("upgrade", "").lower() != "websocket":
                raise RuntimeError("WebSocket handshake missing Upgrade: websocket header.")
            if "upgrade" not in resp_hdrs.get("connection", "").lower():
                raise RuntimeError("WebSocket handshake missing Connection: Upgrade header.")
            actual_accept = resp_hdrs.get("sec-websocket-accept", "")
            if not hmac.compare_digest(actual_accept, expected_accept):
                raise RuntimeError("WebSocket handshake failed Sec-WebSocket-Accept verification.")

            return cls(tls_sock, initial_buf=leftover)
        except Exception:
            for s in (tls_sock, raw_sock):
                if s is not None:
                    with contextlib.suppress(OSError):
                        s.close()
            raise

    def _read_exact(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Timed out reading from Jupyter WebSocket channel.")
            self._sock.settimeout(min(5.0, max(0.05, rem)))
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("Jupyter WebSocket closed unexpectedly.")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_text(self, text: str) -> None:
        if self._closed:
            raise RuntimeError("WebSocket is already closed.")
        frame = _encode_client_frame(0x1, text.encode("utf-8"))
        self._sock.sendall(frame)

    def _send_control(self, opcode: int, payload: bytes = b"") -> None:
        with contextlib.suppress(OSError):
            self._sock.sendall(_encode_client_frame(opcode, payload[:125]))

    def recv_text(self, timeout: float = 30.0) -> str | None:
        deadline = time.monotonic() + max(0.1, float(timeout))
        frag_opcode: int | None = None
        fragments: list[bytes] = []
        assembled_len = 0

        while True:
            b0, b1 = self._read_exact(2, deadline)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F

            if length == 126:
                (length,) = struct.unpack("!H", self._read_exact(2, deadline))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._read_exact(8, deadline))

            if length > _MAX_WS_MESSAGE_BYTES:
                raise RuntimeError("WebSocket frame exceeds maximum allowed size.")

            mask_key = self._read_exact(4, deadline) if masked else b""
            payload = self._read_exact(length, deadline) if length else b""
            if masked:
                payload = _mask_payload(payload, mask_key)

            # Control frames may appear between fragmented data frames (RFC 6455 §5.5)
            if opcode == 0x9:  # PING
                self._send_control(0xA, payload)
                continue
            if opcode == 0xA:  # PONG
                continue
            if opcode == 0x8:  # CLOSE
                if not self._closed:
                    self._send_control(0x8, payload[:2])
                    self._closed = True
                return None

            if opcode in {0x1, 0x2}:
                frag_opcode = opcode
                fragments = [payload]
                assembled_len = len(payload)
            elif opcode == 0x0:
                if frag_opcode is None:
                    raise RuntimeError("Received unexpected WebSocket continuation frame.")
                assembled_len += len(payload)
                if assembled_len > _MAX_WS_MESSAGE_BYTES:
                    raise RuntimeError("Assembled WebSocket message exceeds maximum allowed size.")
                fragments.append(payload)
            else:
                continue

            if fin:
                op = frag_opcode
                data = b"".join(fragments)
                frag_opcode = None
                fragments = []
                assembled_len = 0
                if op == 0x1:
                    return data.decode("utf-8", errors="replace")
                # Ignore binary frames on Jupyter shell/iopub channel and keep waiting

    def close(self) -> None:
        if not self._closed:
            self._send_control(0x8)
            self._closed = True
        with contextlib.suppress(OSError):
            self._sock.close()

    def __enter__(self) -> _SimpleTlsWebSocket:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _render_attached_worker_code(
    *,
    session_id: str,
    slot: str,
    worker_token: str,
) -> str:
    """Render `worker_template.py` configured for `attached=True` Jupyter proxy mode."""
    template_path = Path(__file__).resolve().parent / "remote" / "worker_template.py"
    template_code = template_path.read_text(encoding="utf-8")

    worker_cfg = {
        "session_id": session_id,
        "slot": slot,
        "worker_token": worker_token,
        "kaggle_username": "",
        "kaggle_secret": "",
        "state_dataset_ref": "",
        "ts_authkey": "",
        "ts_hostname": "",
        "idle_timeout_sec": 0,
        "max_lifetime_sec": 10**9,
        "drain_at_sec": 10**9,
        "rpc_port": ATTACH_WORKER_PORT,
        "attached": True,
    }
    b64_cfg = base64.b64encode(json.dumps(worker_cfg).encode("utf-8")).decode("ascii")
    return template_code.replace("__BOOTSTRAP_CONFIG_B64__", b64_cfg)


def _build_kernel_launcher_snippet(rendered_worker_code: str) -> str:
    """Return compact Python code executed in a temporary Jupyter kernel to spawn the daemon."""
    gz_b64 = base64.b64encode(gzip.compress(rendered_worker_code.encode("utf-8"), compresslevel=6)).decode(
        "ascii"
    )
    return (
        "import base64, gzip, json, os, pathlib, secrets, signal, subprocess, sys, time\n"
        "rt = pathlib.Path('/tmp/kaggle_mcp_runtime')\n"
        "rt.mkdir(parents=True, exist_ok=True)\n"
        "try:\n"
        "    os.chmod(rt, 0o700)\n"
        "except OSError:\n"
        "    pass\n"
        "pid_file = rt / 'attached_worker.pid'\n"
        "script_path = rt / 'bootstrap_attached_worker.py'\n"
        "if pid_file.is_file():\n"
        "    try:\n"
        "        old_pid = int(pid_file.read_text(encoding='utf-8').strip())\n"
        "        cmdline = pathlib.Path(f'/proc/{old_pid}/cmdline').read_bytes().decode('utf-8', 'ignore')\n"
        "        if 'bootstrap_attached_worker.py' in cmdline:\n"
        "            os.kill(old_pid, signal.SIGTERM)\n"
        "            for _ in range(20):\n"
        "                time.sleep(0.1)\n"
        "                if not pathlib.Path(f'/proc/{old_pid}').exists():\n"
        "                    break\n"
        "            else:\n"
        "                os.kill(old_pid, signal.SIGKILL)\n"
        "    except Exception:\n"
        "        pass\n"
        f"code = gzip.decompress(base64.b64decode({gz_b64!r}))\n"
        "tmp_script = rt / f'.bootstrap_attached_{os.getpid()}_{secrets.token_hex(6)}.tmp'\n"
        "fd = os.open(str(tmp_script), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n"
        "with os.fdopen(fd, 'wb') as wf:\n"
        "    wf.write(code)\n"
        "os.replace(tmp_script, script_path)\n"
        "log_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)\n"
        "log_fd = os.open(str(rt / 'attached_worker.log'), log_flags, 0o600)\n"
        "log_fh = os.fdopen(log_fd, 'wb')\n"
        "proc = subprocess.Popen(\n"
        "    [sys.executable, str(script_path)],\n"
        "    stdin=subprocess.DEVNULL,\n"
        "    stdout=log_fh,\n"
        "    stderr=subprocess.STDOUT,\n"
        "    start_new_session=True,\n"
        "    close_fds=True,\n"
        ")\n"
        "log_fh.close()\n"
        "pid_file.write_text(str(proc.pid), encoding='utf-8')\n"
        "print(json.dumps({'ok': True, 'pid': proc.pid}))\n"
    )


def _execute_in_temp_kernel(
    *,
    target: ParsedAttachTarget,
    code: str,
    http_client: httpx.Client,
    timeout_sec: float = 30.0,
) -> None:
    """Create a temporary Jupyter kernel, execute `code` over WS channels, and delete the kernel."""
    req_headers: dict[str, str] = {}
    if target.query_token:
        req_headers["Authorization"] = f"token {target.query_token}"

    kernels_url = f"{target.base_url}/api/kernels"
    resp = http_client.post(
        kernels_url,
        json={"name": "python3"},
        headers=req_headers,
        timeout=20.0,
    )

    # Transparently handle Jupyter servers that enforce XSRF cookie verification
    if resp.status_code == 403 and "xsrf" in resp.text.lower():
        http_client.get(kernels_url, headers=req_headers, timeout=15.0)
        xsrf = http_client.cookies.get("_xsrf")
        if xsrf:
            req_headers["X-XSRFToken"] = xsrf
            resp = http_client.post(
                kernels_url,
                json={"name": "python3"},
                headers=req_headers,
                timeout=20.0,
            )

    if resp.status_code not in {200, 201}:
        raise RuntimeError(
            f"Jupyter kernel creation failed (HTTP {resp.status_code}) on {target.host}."
        )

    kernel_data = resp.json()
    kernel_id = str(kernel_data.get("id") or "").strip()
    if not kernel_id or not re.match(r"^[A-Za-z0-9._-]+$", kernel_id):
        raise RuntimeError("Jupyter server returned an invalid temporary kernel ID.")

    try:
        ws_path = f"{target.base_path}/api/kernels/{kernel_id}/channels"
        if target.query_token:
            ws_path = f"{ws_path}?token={urllib.parse.quote(target.query_token, safe='')}"

        ws_headers: dict[str, str] = {}
        if target.query_token:
            ws_headers["Authorization"] = f"token {target.query_token}"
        cookie_pairs = [f"{k}={v}" for k, v in http_client.cookies.items()]
        if cookie_pairs:
            ws_headers["Cookie"] = "; ".join(cookie_pairs)

        msg_id = uuid.uuid4().hex
        ws_session = uuid.uuid4().hex
        exec_msg = {
            "header": {
                "msg_id": msg_id,
                "session": ws_session,
                "username": "kgsh",
                "date": datetime.datetime.now(datetime.UTC).isoformat(),
                "msg_type": "execute_request",
                "version": "5.3",
            },
            "parent_header": {},
            "metadata": {},
            "content": {
                "code": code,
                "silent": True,
                "store_history": False,
                "user_expressions": {},
                "allow_stdin": False,
                "stop_on_error": True,
            },
            "channel": "shell",
        }

        with _SimpleTlsWebSocket.connect(
            host=target.host,
            port=target.port,
            request_target=ws_path,
            connect_ip=target.resolved_ip,
            connect_family=target.resolved_family,
            headers=ws_headers,
            timeout=timeout_sec,
        ) as ws:
            ws.send_text(json.dumps(exec_msg))
            deadline = time.monotonic() + max(5.0, float(timeout_sec))
            while time.monotonic() < deadline:
                rem = deadline - time.monotonic()
                raw_msg = ws.recv_text(timeout=rem)
                if raw_msg is None:
                    raise RuntimeError("Jupyter WebSocket closed before execute_reply arrived.")
                try:
                    msg = json.loads(raw_msg)
                except json.JSONDecodeError:
                    continue
                parent_id = (msg.get("parent_header") or {}).get("msg_id")
                if parent_id != msg_id:
                    continue
                msg_type = msg.get("msg_type") or (msg.get("header") or {}).get("msg_type")
                if msg_type == "execute_reply":
                    content = msg.get("content") or {}
                    if content.get("status") == "error":
                        ename = str(content.get("ename") or "ExecutionError")
                        evalue = redact_proxy_url(
                            str(content.get("evalue") or ""),
                            extra_secrets=target.secrets_to_redact,
                        )
                        raise RuntimeError(f"Jupyter bootstrap execution failed ({ename}): {evalue}")
                    return
            raise TimeoutError(f"Timed out waiting for Jupyter execute_reply after {timeout_sec:.0f}s.")
    finally:
        with contextlib.suppress(Exception):
            http_client.delete(
                f"{target.base_url}/api/kernels/{kernel_id}",
                headers=req_headers,
                timeout=10.0,
            )


def _probe_attached_ping(
    http_client: httpx.Client,
    worker_url: str,
    expected_session_id: str,
) -> dict[str, Any] | None:
    """Ping `{base}/proxy/8765/ping` with redirects disabled."""
    try:
        resp = http_client.get(f"{worker_url.rstrip('/')}/ping", timeout=6.0)
        if resp.status_code == 200:
            data = resp.json()
            if not expected_session_id or data.get("session_id") == expected_session_id:
                return data
    except Exception:
        return None
    return None


def _detect_attached_accelerator(
    http_client: httpx.Client,
    worker_url: str,
    worker_token: str,
) -> tuple[str, list[dict[str, Any]]]:
    """Best-effort fetch of GPU/TPU label from the attached worker's `/status` endpoint."""
    try:
        resp = http_client.get(
            f"{worker_url.rstrip('/')}/status",
            headers={"Authorization": f"Bearer {worker_token}"},
            timeout=8.0,
        )
        if resp.status_code == 200:
            st = resp.json()
            gpus = list(st.get("gpus") or [])
            if gpus:
                name = str(gpus[0].get("name") or "GPU").strip()
                label = f"{name} x{len(gpus)}" if len(gpus) > 1 else name
                return label, gpus
            tpu = st.get("tpu")
            if isinstance(tpu, dict) and tpu.get("type"):
                return str(tpu["type"]), []
            return "CPU (Attached)", []
    except Exception:
        pass
    return "Attached", []


class _PinnedPublicBackend(httpcore.SyncBackend):
    """Pin httpx TCP connections to SSRF-verified public IPs (eliminates DNS rebinding)."""

    def __init__(self, pinned_host: str, pinned_ip: str) -> None:
        super().__init__()
        self._pinned_host = pinned_host.lower()
        self._pinned_ip = pinned_ip

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        norm = (host or "").strip().lower().rstrip(".")
        if self._pinned_ip and norm == self._pinned_host:
            connect_host = self._pinned_ip
        else:
            _, connect_host = _resolve_and_verify_host(norm, port)
        return super().connect_tcp(
            connect_host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


def _create_http_client(target: ParsedAttachTarget) -> httpx.Client:
    """Create an httpx.Client with redirects disabled and DNS-rebinding-safe IP pinning."""
    transport = httpx.HTTPTransport(verify=_SHARED_SSL_CTX)
    backend = _PinnedPublicBackend(target.host, target.resolved_ip)
    if hasattr(transport, "_pool"):
        transport._pool = httpcore.ConnectionPool(
            ssl_context=_SHARED_SSL_CTX,
            network_backend=backend,
        )
    return httpx.Client(
        transport=transport,
        follow_redirects=False,
        timeout=httpx.Timeout(connect=8.0, read=25.0, write=20.0, pool=8.0),
    )


def attach_session(
    link: str,
    slot: str = "1",
    force: bool = False,
    *,
    wait_ready_sec: float = 25.0,
    caller: str = "cli",
) -> dict[str, Any]:
    """Attach `slot` to an already-running Kaggle Interactive Notebook via its Jupyter Proxy URL."""
    s = normalize_slot(slot)
    target = validate_attach_url(link, resolve_dns=True)
    redacted_endpoint = redact_proxy_url(
        target.worker_url,
        extra_secrets=target.secrets_to_redact,
    )

    try:
        with _create_http_client(target) as http_client:
            existing = load_active_session(s)
            if existing is not None and not force:
                if existing.attached and existing.base_url == target.worker_url:
                    ping = _probe_attached_ping(http_client, existing.base_url, existing.session_id)
                    if ping is not None:
                        return {
                            "slot": s,
                            "attached": True,
                            "reused_existing": True,
                            "session_id": existing.session_id,
                            "host": target.host,
                            "endpoint": redacted_endpoint,
                            "accelerator": existing.accelerator,
                            "uptime_sec": ping.get("uptime_sec"),
                        }
                else:
                    existing_alive = existing.mode == "batch" or existing.status == "provisioning"
                    if not existing_alive and existing.base_url:
                        if existing.attached:
                            existing_alive = (
                                _probe_attached_ping(http_client, existing.base_url, existing.session_id)
                                is not None
                            )
                        else:
                            # Use standard launcher probe for non-attached managed workers (incl. Tailscale CGNAT)
                            from .launcher import probe_worker_ping

                            existing_alive = (
                                probe_worker_ping(existing.base_url, existing.session_id) is not None
                            )
                    if existing_alive:
                        raise RuntimeError(
                            f"Slot '{s}' already has an active session ({existing.kernel_ref or existing.session_id}). "
                            f"Pass force=True / --force to replace it, or use another slot (e.g. slot='2')."
                        )

            session_id = secrets.token_hex(12)
            worker_token = secrets.token_hex(32)
            rendered_worker = _render_attached_worker_code(
                session_id=session_id,
                slot=s,
                worker_token=worker_token,
            )
            launcher_snippet = _build_kernel_launcher_snippet(rendered_worker)

            record_local_activity(
                s,
                caller,
                "attach_start",
                f"Attaching slot '{s}' to interactive notebook on {target.host}",
            )

            _execute_in_temp_kernel(
                target=target,
                code=launcher_snippet,
                http_client=http_client,
                timeout_sec=30.0,
            )

            deadline = time.monotonic() + max(5.0, float(wait_ready_sec))
            ping: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                ping = _probe_attached_ping(http_client, target.worker_url, session_id)
                if ping is not None:
                    break
                time.sleep(0.75)

            if ping is None:
                raise RuntimeError(
                    f"Attached worker did not respond on {redacted_endpoint}/ping within {wait_ready_sec:.0f}s. "
                    "Verify the Kaggle Interactive Notebook is running and jupyter-server-proxy is enabled."
                )

            acc_label, gpus = _detect_attached_accelerator(
                http_client,
                target.worker_url,
                worker_token,
            )

            active = ActiveSession(
                session_id=session_id,
                worker_token=worker_token,
                kernel_ref=f"attached://{target.host}",
                state_dataset_ref="",
                tunnel_url=target.worker_url,
                ts_url="",
                created_at=time.time(),
                idle_timeout_min=0,
                slot=s,
                mode="live",
                accelerator=acc_label,
                version_number=None,
                competition="",
                enable_internet=True,
                status="ready",
                attached=True,
            )
            save_active_session(active, slot=s)
            record_local_activity(
                s,
                caller,
                "attach_ready",
                f"Slot '{s}' ATTACHED ({acc_label}) on {target.host}",
                detail=redacted_endpoint,
            )
            return {
                "slot": s,
                "attached": True,
                "reused_existing": False,
                "session_id": session_id,
                "host": target.host,
                "endpoint": redacted_endpoint,
                "accelerator": acc_label,
                "gpus": gpus,
                "uptime_sec": ping.get("uptime_sec"),
            }
    except Exception as exc:
        safe_msg = redact_proxy_url(str(exc), extra_secrets=target.secrets_to_redact)
        record_local_activity(
            s,
            caller,
            "attach_error",
            f"Attach failed for slot '{s}' on {target.host}",
            detail=safe_msg,
        )
        if isinstance(exc, ValueError):
            raise ValueError(safe_msg) from None
        raise RuntimeError(safe_msg) from None
