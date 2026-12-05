"""Strict dual-loopback HTTP port-forwarding proxy (`kgsh forward 127.0.0.1:<local>:<remote>`)."""

from __future__ import annotations

import base64
import socket
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .attach import redact_proxy_url
from .client import WorkerClient
from .config import Settings

ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MIN_REMOTE_PORT = 1024
MAX_PORT = 65535
WORKER_RPC_PORT = 8765
MAX_FORWARD_BODY_BYTES = 32 * 1024 * 1024  # 32 MiB request body cap

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def validate_bind_host(bind_host: str) -> str:
    """Strictly enforce local loopback binding only (refuses 0.0.0.0, ::, LAN IPs)."""
    if not isinstance(bind_host, str):
        raise ValueError("bind_host must be a loopback address string ('127.0.0.1', 'localhost', or '::1').")
    host = bind_host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if host not in ALLOWED_BIND_HOSTS:
        raise ValueError(
            f"SECURITY ERROR: Refused non-loopback bind_host={bind_host!r}. "
            f"Port forwarding is strictly restricted to loopback hosts: {sorted(ALLOWED_BIND_HOSTS)}."
        )
    return host


def validate_remote_port(remote_port: int) -> int:
    """Validate remote worker port is an unprivileged port and not the internal RPC port (8765)."""
    if not _is_strict_int(remote_port):
        raise ValueError("remote_port must be an integer.")
    if remote_port < MIN_REMOTE_PORT or remote_port > MAX_PORT:
        raise ValueError(
            f"Invalid remote_port={remote_port}: must be between {MIN_REMOTE_PORT} and {MAX_PORT}."
        )
    if remote_port == WORKER_RPC_PORT:
        raise ValueError(
            f"SECURITY ERROR: Refused forwarding to worker internal RPC port {WORKER_RPC_PORT}."
        )
    return int(remote_port)


def validate_local_port(local_port: int, *, allow_ephemeral: bool = False) -> int:
    """Validate local listening port (1..65535, or 0 when `allow_ephemeral=True`)."""
    if not _is_strict_int(local_port):
        raise ValueError("local_port must be an integer.")
    min_port = 0 if allow_ephemeral else 1
    if local_port < min_port or local_port > MAX_PORT:
        raise ValueError(
            f"Invalid local_port={local_port}: must be between {min_port} and {MAX_PORT}."
        )
    return int(local_port)


def _parse_port_token(token: str, label: str) -> int:
    cleaned = token.strip()
    if not cleaned or not cleaned.isdigit():
        raise ValueError(f"Invalid {label} port {token!r}: expected an integer port number.")
    return int(cleaned)


def parse_forward_spec(spec: str, default_bind: str = "127.0.0.1") -> tuple[str, int, int]:
    """Parse `6006`, `8080:6006`, `127.0.0.1:8080:6006`, or `[::1]:8080:6006` into `(bind_host, local_port, remote_port)`."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("Forward spec must be a non-empty string (e.g. '6006', '8080:6006', or '127.0.0.1:8080:6006').")
    raw = spec.strip()
    host = default_bind

    if raw.startswith("["):
        end_bracket = raw.find("]")
        if end_bracket == -1 or end_bracket + 1 >= len(raw) or raw[end_bracket + 1] != ":":
            raise ValueError(f"Invalid bracketed IPv6 forward spec: {spec!r}")
        host = raw[1:end_bracket]
        rest = raw[end_bracket + 2 :]
        port_parts = rest.split(":")
        if len(port_parts) != 2:
            raise ValueError(f"Invalid IPv6 forward spec {spec!r}: expected '[::1]:<local>:<remote>'.")
        local_port = _parse_port_token(port_parts[0], "local")
        remote_port = _parse_port_token(port_parts[1], "remote")
    else:
        parts = raw.split(":")
        if len(parts) == 1:
            port = _parse_port_token(parts[0], "port")
            local_port = port
            remote_port = port
        elif len(parts) == 2:
            local_port = _parse_port_token(parts[0], "local")
            remote_port = _parse_port_token(parts[1], "remote")
        elif len(parts) == 3:
            host = parts[0]
            local_port = _parse_port_token(parts[1], "local")
            remote_port = _parse_port_token(parts[2], "remote")
        else:
            raise ValueError(
                f"Invalid forward spec {spec!r}: expected '<port>', '<local>:<remote>', "
                "'127.0.0.1:<local>:<remote>', or '[::1]:<local>:<remote>'."
            )

    clean_host = validate_bind_host(host)
    clean_local = validate_local_port(local_port, allow_ephemeral=False)
    clean_remote = validate_remote_port(remote_port)
    return clean_host, clean_local, clean_remote


def _has_header_control_chars(text: str) -> bool:
    return any(ch in text for ch in ("\r", "\n", "\x00"))


def _strip_hop_by_hop_headers(
    raw_headers: Iterable[tuple[str, str]],
    *,
    extra_drop: frozenset[str] = frozenset(),
) -> list[tuple[str, str]]:
    """Strip RFC 7230 hop-by-hop headers, Connection-listed headers, and CRLF-injected headers."""
    items = [(str(k), str(v)) for k, v in raw_headers]
    dynamic_drop: set[str] = set(HOP_BY_HOP_HEADERS) | set(extra_drop)
    for k, v in items:
        if k.lower() == "connection":
            for token in v.split(","):
                tok = token.strip().lower()
                if tok:
                    dynamic_drop.add(tok)

    cleaned: list[tuple[str, str]] = []
    for k, v in items:
        k_clean = k.strip()
        if not k_clean or _has_header_control_chars(k_clean) or _has_header_control_chars(v):
            continue
        if k_clean.lower() in dynamic_drop:
            continue
        cleaned.append((k_clean, v))
    return cleaned


def _validate_request_path(path: str, method: str = "GET") -> str:
    if not isinstance(path, str) or not path:
        raise ValueError("Empty request path.")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in path):
        raise ValueError("Request path contains forbidden control or whitespace characters.")
    if path == "*" and method == "OPTIONS":
        return path
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError(
            "Invalid request path: expected origin-form path starting with single '/'."
        )
    return path


def _normalize_response_headers(res: dict[str, Any]) -> list[tuple[str, str]]:
    hdr_list = res.get("headers_list")
    if isinstance(hdr_list, list) and hdr_list:
        pairs: list[tuple[str, str]] = []
        for entry in hdr_list:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                pairs.append((str(entry[0]), str(entry[1])))
        if pairs:
            return pairs

    hdrs = res.get("headers")
    if isinstance(hdrs, dict):
        return [(str(k), str(v)) for k, v in hdrs.items()]
    if isinstance(hdrs, list):
        pairs = []
        for entry in hdrs:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                pairs.append((str(entry[0]), str(entry[1])))
        return pairs
    return []


def _extract_response_body(res: dict[str, Any]) -> bytes:
    body = res.get("body")
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    body_b64 = res.get("body_b64")
    if isinstance(body_b64, str):
        return base64.b64decode(body_b64.encode("ascii"))
    if isinstance(body, str):
        return body.encode("utf-8")
    return b""


class _LoopbackForwardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32


class _LoopbackForwardServerIPv6(_LoopbackForwardServer):
    address_family = socket.AF_INET6


def create_forward_server(
    client: Any,
    *,
    local_port: int,
    remote_port: int,
    bind_host: str = "127.0.0.1",
) -> ThreadingHTTPServer:
    """Create a strict loopback-only HTTP forwarding server tunneling to `127.0.0.1:<remote_port>` on the worker."""
    clean_host = validate_bind_host(bind_host)
    clean_local = validate_local_port(local_port, allow_ephemeral=True)
    clean_remote = validate_remote_port(remote_port)

    class _ForwardProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_plain_error(self, code: int, message: str) -> None:
            safe = redact_proxy_url(message).replace("\r", " ").replace("\n", " ").strip()
            payload = (safe + "\n").encode("utf-8", errors="replace")
            self.close_connection = True
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
            self.wfile.flush()

        def _read_body(self) -> tuple[bytes | None, int | None, str]:
            te_values = [v.strip() for v in (self.headers.get_all("Transfer-Encoding") or []) if v.strip()]
            cl_values = self.headers.get_all("Content-Length") or []

            if te_values and cl_values:
                return (
                    None,
                    400,
                    "Refused ambiguous request containing both Transfer-Encoding and Content-Length.",
                )
            if te_values:
                return None, 501, "Transfer-Encoding is not supported by loopback port forwarder."
            if len(cl_values) > 1:
                return None, 400, "Duplicate Content-Length headers are not permitted."
            if not cl_values:
                return b"", None, ""

            raw_cl = cl_values[0].strip()
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                return None, 400, "Invalid Content-Length header."
            content_len = int(raw_cl)
            if content_len > MAX_FORWARD_BODY_BYTES:
                return (
                    None,
                    413,
                    f"Request body exceeds maximum forward limit ({MAX_FORWARD_BODY_BYTES} bytes).",
                )
            if content_len == 0:
                return b"", None, ""

            chunks: list[bytes] = []
            remaining = content_len
            while remaining > 0:
                part = self.rfile.read(remaining)
                if not part:
                    return None, 400, "Unexpected EOF while reading request body."
                chunks.append(part)
                remaining -= len(part)
            return b"".join(chunks), None, ""

        def _proxy(self, method: str) -> None:
            raw_parts = (getattr(self, "requestline", "") or "").split()
            raw_target = raw_parts[1] if len(raw_parts) >= 2 else self.path
            try:
                _validate_request_path(raw_target, method=method)
                req_path = _validate_request_path(self.path, method=method)
            except ValueError as exc:
                self._send_plain_error(400, str(exc))
                return

            body, err_code, err_msg = self._read_body()
            if err_code is not None or body is None:
                self._send_plain_error(err_code or 400, err_msg or "Invalid request body.")
                return

            req_hdr_pairs = _strip_hop_by_hop_headers(
                self.headers.items(),
                extra_drop=frozenset({"host", "content-length"}),
            )
            req_headers: dict[str, str] = {}
            seen_lower: dict[str, str] = {}
            for k, v in req_hdr_pairs:
                lk = k.lower()
                if lk in seen_lower:
                    orig_k = seen_lower[lk]
                    req_headers[orig_k] = f"{req_headers[orig_k]}, {v}"
                else:
                    seen_lower[lk] = k
                    req_headers[k] = v

            try:
                res = client.forward_request(
                    clean_remote,
                    method,
                    req_path,
                    req_headers,
                    body,
                )
            except Exception as exc:
                self._send_plain_error(502, f"Port forward upstream error: {exc}")
                return

            if not isinstance(res, dict):
                self._send_plain_error(502, "Invalid upstream response payload from worker.")
                return

            try:
                status = int(res.get("status", res.get("status_code", 200)))
            except (TypeError, ValueError):
                status = 502
            if status < 100 or status > 599:
                status = 502

            try:
                resp_body = _extract_response_body(res)
            except Exception as exc:
                self._send_plain_error(502, f"Invalid upstream response body encoding: {exc}")
                return

            resp_hdrs = _strip_hop_by_hop_headers(
                _normalize_response_headers(res),
                extra_drop=frozenset({"content-length"}),
            )

            self.close_connection = True
            self.send_response(status)
            for hk, hv in resp_hdrs:
                self.send_header(hk, hv)
            # RFC 7230 §3.3.2: MUST NOT send Content-Length on 1xx or 204 responses
            if not (status == 204 or 100 <= status < 200):
                self.send_header("Content-Length", str(len(resp_body)))
            self.send_header("Connection", "close")
            self.end_headers()

            no_body = method == "HEAD" or status in {204, 304} or (100 <= status < 200)
            if not no_body and resp_body:
                self.wfile.write(resp_body)
            self.wfile.flush()

        def do_GET(self) -> None:
            self._proxy("GET")

        def do_POST(self) -> None:
            self._proxy("POST")

        def do_PUT(self) -> None:
            self._proxy("PUT")

        def do_DELETE(self) -> None:
            self._proxy("DELETE")

        def do_PATCH(self) -> None:
            self._proxy("PATCH")

        def do_HEAD(self) -> None:
            self._proxy("HEAD")

        def do_OPTIONS(self) -> None:
            self._proxy("OPTIONS")

    server_cls = _LoopbackForwardServerIPv6 if clean_host == "::1" else _LoopbackForwardServer
    return server_cls((clean_host, clean_local), _ForwardProxyHandler)


def run_port_forward(
    settings: Settings,
    *,
    local_port: int,
    remote_port: int,
    slot: str = "1",
    bind_host: str = "127.0.0.1",
) -> None:
    """Start loopback HTTP port forwarding to a remote Kaggle worker service until Ctrl+C."""
    clean_host = validate_bind_host(bind_host)
    client = WorkerClient(settings, slot=slot, caller="cli")
    server = create_forward_server(
        client,
        local_port=local_port,
        remote_port=remote_port,
        bind_host=clean_host,
    )
    actual_port = int(server.server_address[1])
    display_host = f"[{clean_host}]" if ":" in clean_host else clean_host
    print(
        f"Forwarding http://{display_host}:{actual_port} -> Kaggle slot '{client.slot}' "
        f"127.0.0.1:{remote_port} (Ctrl+C to stop)",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped port forwarding.", flush=True)
    finally:
        server.server_close()
