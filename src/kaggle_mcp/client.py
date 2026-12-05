"""Authenticated HTTP client to a slotted remote Kaggle worker with shared SSL & keep-alive pooling."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import shlex
import ssl
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

from .config import (
    ActiveSession,
    Settings,
    clear_active_session,
    load_active_session,
    normalize_slot,
    save_active_session,
)
from .launcher import (
    TERMINAL_KERNEL_STATUSES,
    fetch_remote_state,
    get_kaggle_api,
    get_kernel_status,
    probe_worker_ping,
)
from .sync import (
    _ensure_no_symlink_escape,
    estimate_local_sync_bytes,
    is_secret_file,
    pack_tar_gz,
    pack_tar_gz_to_file,
    unpack_tar_gz,
    unpack_tar_gz_file,
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_PROXY_PATH_TOKEN_RE = re.compile(r"(/k/[^/?#\s\"']+/)([^/?#\s\"']+)")
_PROXY_QUERY_TOKEN_RE = re.compile(r"([?&]token=)([^&\s\"']+)", re.IGNORECASE)

CHUNK_TRANSFER_BYTES = 16 * 1024 * 1024  # 16 MiB chunks (breaks Cloudflare 100MB/100s limits)
CHUNK_MAX_RETRIES = 3


class WorkerSessionStoppedError(RuntimeError):
    """Raised when the remote Kaggle worker has cleanly stopped or terminated."""


class _LegacyTransferFallback(Exception):
    """Internal signal to fall back to legacy /fs/upload or /fs/download on HTTP 404."""


def _redact_proxy_url(text: str) -> str:
    """Scrub Kaggle Jupyter proxy auth tokens from URLs and exception messages."""
    if not text:
        return text
    cleaned = _PROXY_PATH_TOKEN_RE.sub(r"\1***", text)
    return _PROXY_QUERY_TOKEN_RE.sub(r"\1***", cleaned)


def _scrub_secret_values(text: str, values: Iterable[str]) -> str:
    """Remove any secret values (longest-first) and proxy URL tokens from error text."""
    out = _redact_proxy_url(text)
    candidates = sorted({v for v in values if isinstance(v, str) and len(v) >= 4}, key=len, reverse=True)
    for val in candidates:
        if val in out:
            out = out.replace(val, "***REDACTED***")
        stripped = val.strip()
        if len(stripped) >= 4 and stripped in out:
            out = out.replace(stripped, "***REDACTED***")
    return out


def _validate_downloaded_filename(raw_header_name: str, remote_path: str) -> str:
    """Strictly validate a server-supplied download filename as a single safe basename."""
    decoded = urllib.parse.unquote(raw_header_name).strip() if raw_header_name else ""
    name = decoded or Path(remote_path).name
    if (
        not name
        or len(name) > 255
        or name in {".", ".."}
        or any(ch in name for ch in ("/", "\\", ":", "\x00"))
        or any(ord(c) < 32 for c in name)
        or Path(name).name != name
    ):
        raise ValueError(f"Refused unsafe downloaded filename from worker: {name!r}")
    return name


def _is_retryable_chunk_error(exc: Exception) -> bool:
    if isinstance(exc, WorkerSessionStoppedError):
        return False
    msg = str(exc)
    if any(code in msg for code in ("HTTP 401", "HTTP 403", "HTTP 404", "HTTP 409", "HTTP 413", "HTTP 507")):
        return False
    return any(
        tok in msg
        for tok in (
            "HTTP 429",
            "HTTP 500",
            "HTTP 502",
            "HTTP 503",
            "HTTP 504",
            "HTTP 524",
            "HTTP 530",
            "SHA-256 mismatch",
            "Lỗi kết nối",
            "timed out",
            "tunnel",
        )
    )


def summarize_http_error(slot: str, status_code: int, raw_body: str) -> str:
    """Turn noisy Cloudflare HTML error pages (530/502/504) into a concise single-line message."""
    body = _redact_proxy_url((raw_body or "").strip())
    low = body.lower()
    is_html = "<!doctype html" in low or "<html" in low

    if status_code == 530 or "cloudflare tunnel error" in low:
        return f"Worker [slot={slot}] tunnel closed (HTTP {status_code} — VM stopped or tunnel offline)."
    if status_code == 524:
        return f"Worker [slot={slot}] HTTP 524: Cloudflare 100s origin timeout exceeded."
    if status_code in {502, 504} and is_html:
        return f"Worker [slot={slot}] tunnel unreachable (HTTP {status_code})."
    if is_html:
        plain = " ".join(_HTML_TAG_RE.sub(" ", body).split())[:120]
        return f"Worker [slot={slot}] HTTP {status_code}: {plain or 'HTML error response'}"
    one_line = " ".join(body.splitlines()).strip()[:200]
    return f"Worker [slot={slot}] HTTP {status_code}: {one_line}"

_POOL_LOCK = threading.Lock()
_CLIENT_POOL: dict[str, httpx.Client] = {}
# Pre-load CA certs once per process instead of re-reading certifi PEMs on every client (~250ms saved)
_SHARED_SSL_CTX = ssl.create_default_context()


def _get_pooled_client(base_url: str) -> httpx.Client:
    """Return a persistent HTTP/1.1 keep-alive client sharing one pre-loaded SSLContext."""
    with _POOL_LOCK:
        client = _CLIENT_POOL.get(base_url)
        if client is None or client.is_closed:
            client = httpx.Client(
                verify=_SHARED_SSL_CTX,
                follow_redirects=True,
                limits=httpx.Limits(
                    max_keepalive_connections=16,
                    max_connections=32,
                    keepalive_expiry=120.0,
                ),
                headers={"Accept-Encoding": "gzip, deflate"},
            )
            _CLIENT_POOL[base_url] = client
        return client


def _evict_pooled_client(base_url: str) -> None:
    with _POOL_LOCK:
        client = _CLIENT_POOL.pop(base_url, None)
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


class WorkerClient:
    def __init__(
        self,
        settings: Settings,
        slot: str = "1",
        caller: str = "mcp",
        session_override: ActiveSession | None = None,
    ) -> None:
        self.settings = settings
        self.slot = normalize_slot(slot)
        self.caller = caller
        self._session_override = session_override

    def _get_ready_session(self, allow_refresh: bool = True) -> ActiveSession:
        sess = self._session_override or load_active_session(self.slot)
        if not sess:
            raise RuntimeError(
                f"Chưa có phiên Kaggle nào ở slot '{self.slot}'. Hãy gọi `kaggle_up(slot='{self.slot}')` trước."
            )
        if sess.mode == "batch":
            raise RuntimeError(
                f"Slot '{self.slot}' ({sess.kernel_ref}) là phiên chạy batch offline (không có live tunnel). "
                "Hãy dùng `kaggle_batch_logs` hoặc `kaggle_status` để theo dõi."
            )

        if sess.base_url:
            return sess

        if allow_refresh:
            refreshed = self._refresh_endpoint(sess)
            if refreshed and refreshed.base_url:
                return refreshed

        raise RuntimeError(
            f"Không kết nối được tới worker ở slot '{self.slot}' (session={sess.session_id}). "
            f"Kiểm tra bằng `kaggle_status(slot='{self.slot}')` hoặc gọi `kaggle_up(slot='{self.slot}')`."
        )

    def _refresh_endpoint(self, sess: ActiveSession) -> ActiveSession | None:
        if getattr(sess, "attached", False):
            return None

        api = get_kaggle_api(self.settings)
        rstate = fetch_remote_state(api, self.settings, slot=self.slot)
        if rstate and rstate.get("session_id") == sess.session_id and rstate.get("status") == "stopped":
            _evict_pooled_client(sess.base_url)
            clear_active_session(self.slot)
            self._session_override = None
            raise WorkerSessionStoppedError(
                f"Slot '{self.slot}' worker stopped (idle timeout or shutdown). Press F5 / call kaggle_up to boot."
            )

        kref = sess.kernel_ref or self.settings.kernel_ref_for_slot(self.slot, mode="live")
        ver_ref = f"{kref}/{sess.version_number}" if sess.version_number else kref
        kinfo = get_kernel_status(api, ver_ref)
        kstatus = kinfo.get("status", "")
        if kstatus in TERMINAL_KERNEL_STATUSES:
            _evict_pooled_client(sess.base_url)
            clear_active_session(self.slot)
            self._session_override = None
            raise WorkerSessionStoppedError(
                f"Slot '{self.slot}' Kaggle kernel ended ({kstatus}). Press F5 / call kaggle_up to boot."
            )

        if not rstate or rstate.get("session_id") != sess.session_id:
            return None

        ts_url = (rstate.get("ts_url") or "").strip()
        tunnel_url = (rstate.get("tunnel_url") or "").strip()
        for url in [u for u in (ts_url, tunnel_url) if u]:
            if probe_worker_ping(url, sess.session_id):
                sess.tunnel_url = tunnel_url
                sess.ts_url = ts_url if url == ts_url else ""
                save_active_session(sess, slot=self.slot)
                self._session_override = sess
                return sess
        return None

    _SAFE_READONLY_POSTS = {
        "/monitor",
        "/fs/list",
        "/fs/read_text",
        "/fs/read_lines",
        "/fs/manifest",
        "/fs/du",
        "/fs/inspect",
        "/fs/find",
        "/fs/download_range",
        "/jobs/logs",
        "/jobs/logs_chunk",
    }

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 90.0,
    ) -> httpx.Response:
        sess = self._get_ready_session(allow_refresh=True)
        headers = {
            "Authorization": f"Bearer {sess.worker_token}",
            "X-Kgsh-Caller": self.caller,
        }
        if method.upper() == "POST" and path not in self._SAFE_READONLY_POSTS:
            headers["X-Idempotency-Key"] = uuid.uuid4().hex
        if extra_headers:
            headers.update(extra_headers)

        req_timeout = httpx.Timeout(
            connect=5.0,
            read=float(timeout),
            write=min(90.0, float(timeout)),
            pool=5.0,
        )
        can_retry_after_send = method.upper() == "GET" or path in self._SAFE_READONLY_POSTS

        for attempt in range(2):
            base = sess.base_url
            url = f"{base}{path}"
            try:
                client = _get_pooled_client(base)
                resp = client.request(
                    method,
                    url,
                    json=json_body,
                    content=content,
                    headers=headers,
                    timeout=req_timeout,
                )
                if resp.status_code in {502, 530} and attempt == 0:
                    _evict_pooled_client(base)
                    refreshed = self._refresh_endpoint(sess)
                    if refreshed:
                        sess = refreshed
                        continue
                if resp.status_code == 504 and attempt == 0 and can_retry_after_send:
                    _evict_pooled_client(base)
                    refreshed = self._refresh_endpoint(sess)
                    if refreshed:
                        sess = refreshed
                        continue
                if resp.status_code >= 400:
                    raise RuntimeError(summarize_http_error(self.slot, resp.status_code, resp.text))
                return resp
            except (httpx.ConnectError, httpx.PoolTimeout) as exc:
                _evict_pooled_client(base)
                if attempt == 0:
                    refreshed = self._refresh_endpoint(sess)
                    if refreshed:
                        sess = refreshed
                        continue
                safe_url = _redact_proxy_url(url)
                raw_exc = str(exc)
                safe_exc = _redact_proxy_url(raw_exc)
                err_msg = f"Lỗi kết nối tới Kaggle worker [slot={self.slot}] ({safe_url}): {safe_exc}"
                if safe_url != url or safe_exc != raw_exc:
                    raise RuntimeError(err_msg) from None
                raise RuntimeError(err_msg) from exc
            except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
                _evict_pooled_client(base)
                if attempt == 0 and can_retry_after_send:
                    refreshed = self._refresh_endpoint(sess)
                    if refreshed:
                        sess = refreshed
                        continue
                safe_url = _redact_proxy_url(url)
                raw_exc = str(exc)
                safe_exc = _redact_proxy_url(raw_exc)
                err_msg = f"Lỗi kết nối tới Kaggle worker [slot={self.slot}] ({safe_url}): {safe_exc}"
                if safe_url != url or safe_exc != raw_exc:
                    raise RuntimeError(err_msg) from None
                raise RuntimeError(err_msg) from exc

        raise RuntimeError("Request failed after endpoint refresh.")

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/status", timeout=20.0).json()

    def monitor(self, since_seq: int = 0, log_job_id: str = "", log_offset: int = 0) -> dict[str, Any]:
        """Single-roundtrip combined poll for TUI over persistent keep-alive TLS."""
        try:
            return self._request(
                "POST",
                "/monitor",
                json_body={
                    "since_seq": int(since_seq),
                    "log_job_id": log_job_id,
                    "log_offset": int(log_offset),
                },
                timeout=12.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            st = self.status()
            jobs = self.job_list().get("jobs", [])
            log_chunk = None
            if log_job_id:
                try:
                    lg = self.job_logs(log_job_id, tail_lines=80)
                    log_chunk = {"chunk": lg.get("logs", ""), "next_offset": 0, "replace": True, "job": lg.get("job")}
                except Exception:
                    log_chunk = None
            return {
                "status": st,
                "jobs": jobs,
                "latest_seq": since_seq,
                "events": [],
                "log_chunk": log_chunk,
            }

    def shutdown(self) -> dict[str, Any]:
        return self._request("POST", "/shutdown", json_body={"graceful": True}, timeout=20.0).json()

    def term_exec(self, command: str, session: str = "default", timeout_sec: float = 60.0) -> dict[str, Any]:
        http_timeout = max(30.0, float(timeout_sec) + 15.0)
        return self._request(
            "POST",
            "/term/exec",
            json_body={"command": command, "session": session, "timeout_sec": timeout_sec},
            timeout=http_timeout,
        ).json()

    def job_spawn(
        self,
        command: str,
        cwd: str = "/kaggle/working",
        name: str = "",
        gpu_ids: str = "",
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/jobs/spawn",
            json_body={"command": command, "cwd": cwd, "name": name, "gpu_ids": gpu_ids},
            timeout=30.0,
        ).json()

    def job_list(self) -> dict[str, Any]:
        return self._request("GET", "/jobs/list", timeout=20.0).json()

    def job_logs(self, job_id: str, tail_lines: int = 100, grep: str = "") -> dict[str, Any]:
        return self._request(
            "POST",
            "/jobs/logs",
            json_body={"job_id": job_id, "tail_lines": tail_lines, "grep": grep},
            timeout=30.0,
        ).json()

    def job_logs_chunk(self, job_id: str, offset: int = 0, max_bytes: int = 65536) -> dict[str, Any]:
        """Incremental byte-offset log reader for `kgsh logs -f`."""
        try:
            return self._request(
                "POST",
                "/jobs/logs_chunk",
                json_body={"job_id": job_id, "offset": int(offset), "max_bytes": int(max_bytes)},
                timeout=20.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            lg = self.job_logs(job_id, tail_lines=120)
            txt = lg.get("logs", "")
            return {"job": lg.get("job", {}), "chunk": txt, "next_offset": len(txt), "fallback": True}

    def job_kill(self, job_id: str, sig: str = "SIGTERM") -> dict[str, Any]:
        return self._request(
            "POST",
            "/jobs/kill",
            json_body={"job_id": job_id, "signal": sig},
            timeout=20.0,
        ).json()

    def _legacy_fs_push_bytes(
        self,
        tar_bytes: bytes,
        remote_path: str,
        *,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        resp = self._request(
            "POST",
            "/fs/upload",
            content=tar_bytes,
            extra_headers={
                "Content-Type": "application/gzip",
                "X-Remote-Path": remote_path,
            },
            timeout=300.0,
        )
        if progress_cb is not None:
            progress_cb(len(tar_bytes), len(tar_bytes))
        res = resp.json()
        res["slot"] = self.slot
        res["uploaded_kb"] = round(len(tar_bytes) / 1024, 1)
        res.setdefault("chunked", False)
        return res

    def _upload_file_chunked(
        self,
        file_path: Path,
        *,
        mode: str,
        filename: str,
        remote_path: str,
        chunk_sz: int,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        total_bytes = file_path.stat().st_size
        total_chunks = max(1, (total_bytes + chunk_sz - 1) // chunk_sz)
        upload_id = uuid.uuid4().hex
        base_headers: dict[str, str] = {
            "Content-Type": "application/octet-stream",
            "X-Upload-Id": upload_id,
            "X-Total-Chunks": str(total_chunks),
            "X-Remote-Path": remote_path,
            "X-Upload-Mode": mode,
            "X-Total-Size": str(total_bytes),
        }
        if mode == "file":
            if filename.isascii():
                base_headers["X-Upload-Filename"] = filename
            else:
                base_headers["X-Upload-Filename-B64"] = base64.b64encode(
                    filename.encode("utf-8")
                ).decode("ascii")

        bytes_sent = 0
        last_res: dict[str, Any] = {}
        with open(file_path, "rb") as rf:
            for chunk_idx in range(total_chunks):
                chunk_data = rf.read(chunk_sz) if total_bytes > 0 else b""
                chunk_sha = hashlib.sha256(chunk_data).hexdigest()
                hdrs = {
                    **base_headers,
                    "X-Chunk-Index": str(chunk_idx),
                    "X-Chunk-Sha256": chunk_sha,
                }
                for attempt in range(CHUNK_MAX_RETRIES):
                    try:
                        resp = self._request(
                            "POST",
                            "/fs/upload_chunk",
                            content=chunk_data,
                            extra_headers=hdrs,
                            timeout=90.0,
                        )
                        last_res = resp.json()
                        break
                    except RuntimeError as exc:
                        if chunk_idx == 0 and "HTTP 404" in str(exc):
                            raise _LegacyTransferFallback() from None
                        if attempt + 1 < CHUNK_MAX_RETRIES and _is_retryable_chunk_error(exc):
                            time.sleep(min(2.0, 0.35 * (attempt + 1)))
                            continue
                        raise
                bytes_sent += len(chunk_data)
                if progress_cb is not None:
                    progress_cb(bytes_sent, total_bytes)

        last_res["slot"] = self.slot
        last_res["uploaded_kb"] = round(total_bytes / 1024, 1)
        last_res["chunked"] = True
        return last_res

    def fs_push_tar_bytes(
        self,
        tar_bytes: bytes,
        remote_path: str = "/kaggle/working",
        *,
        progress_cb: Callable[[int, int], None] | None = None,
        chunk_size: int = CHUNK_TRANSFER_BYTES,
    ) -> dict[str, Any]:
        """Upload a pre-packed .tar.gz buffer (e.g. delta sync) using chunked transfer when large."""
        chunk_sz = max(1024, int(chunk_size))
        if len(tar_bytes) > chunk_sz:
            fd, tmp_name = tempfile.mkstemp(prefix="kgsh_delta_", suffix=".tar.gz")
            os.close(fd)
            tmp_tar = Path(tmp_name)
            try:
                tmp_tar.write_bytes(tar_bytes)
                try:
                    return self._upload_file_chunked(
                        tmp_tar,
                        mode="tar",
                        filename="",
                        remote_path=remote_path,
                        chunk_sz=chunk_sz,
                        progress_cb=progress_cb,
                    )
                except _LegacyTransferFallback:
                    return self._legacy_fs_push_bytes(
                        tar_bytes,
                        remote_path,
                        progress_cb=progress_cb,
                    )
            finally:
                tmp_tar.unlink(missing_ok=True)
        return self._legacy_fs_push_bytes(tar_bytes, remote_path, progress_cb=progress_cb)

    def fs_push(
        self,
        local_path: str,
        remote_path: str = "/kaggle/working",
        *,
        progress_cb: Callable[[int, int], None] | None = None,
        chunk_size: int = CHUNK_TRANSFER_BYTES,
    ) -> dict[str, Any]:
        chunk_sz = max(1024, int(chunk_size))
        src = Path(local_path).expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"Local path does not exist: {src}")
        if src.is_file() and is_secret_file(src):
            raise PermissionError(
                f"Refused to pack credential file '{src.name}' by default to prevent secret leakage."
            )

        if src.is_file() and src.stat().st_size > chunk_sz:
            try:
                return self._upload_file_chunked(
                    src,
                    mode="file",
                    filename=src.name,
                    remote_path=remote_path,
                    chunk_sz=chunk_sz,
                    progress_cb=progress_cb,
                )
            except _LegacyTransferFallback:
                return self._legacy_fs_push_bytes(
                    pack_tar_gz(src),
                    remote_path,
                    progress_cb=progress_cb,
                )

        if src.is_dir() and estimate_local_sync_bytes(src, stop_above=chunk_sz) > chunk_sz:
            fd, tmp_name = tempfile.mkstemp(prefix="kgsh_push_", suffix=".tar.gz")
            os.close(fd)
            tmp_tar = Path(tmp_name)
            try:
                tar_size = pack_tar_gz_to_file(src, tmp_tar, compresslevel=1)
                if tar_size > chunk_sz:
                    try:
                        return self._upload_file_chunked(
                            tmp_tar,
                            mode="tar",
                            filename="",
                            remote_path=remote_path,
                            chunk_sz=chunk_sz,
                            progress_cb=progress_cb,
                        )
                    except _LegacyTransferFallback:
                        return self._legacy_fs_push_bytes(
                            tmp_tar.read_bytes(),
                            remote_path,
                            progress_cb=progress_cb,
                        )
                return self._legacy_fs_push_bytes(
                    tmp_tar.read_bytes(),
                    remote_path,
                    progress_cb=progress_cb,
                )
            finally:
                tmp_tar.unlink(missing_ok=True)

        tar_bytes = pack_tar_gz(src)
        if len(tar_bytes) > chunk_sz:
            fd, tmp_name = tempfile.mkstemp(prefix="kgsh_push_", suffix=".tar.gz")
            os.close(fd)
            tmp_tar = Path(tmp_name)
            try:
                tmp_tar.write_bytes(tar_bytes)
                try:
                    return self._upload_file_chunked(
                        tmp_tar,
                        mode="tar",
                        filename="",
                        remote_path=remote_path,
                        chunk_sz=chunk_sz,
                        progress_cb=progress_cb,
                    )
                except _LegacyTransferFallback:
                    return self._legacy_fs_push_bytes(
                        tar_bytes,
                        remote_path,
                        progress_cb=progress_cb,
                    )
            finally:
                tmp_tar.unlink(missing_ok=True)

        return self._legacy_fs_push_bytes(
            tar_bytes,
            remote_path,
            progress_cb=progress_cb,
        )

    def _legacy_fs_pull(
        self,
        remote_path: str,
        dest: Path,
        *,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        resp = self._request(
            "POST",
            "/fs/download",
            json_body={"remote_path": remote_path},
            timeout=300.0,
        )
        if progress_cb is not None:
            progress_cb(len(resp.content), len(resp.content))
        extracted = unpack_tar_gz(resp.content, dest)
        return {
            "ok": True,
            "slot": self.slot,
            "remote_path": remote_path,
            "local_dest": str(dest),
            "downloaded_kb": round(len(resp.content) / 1024, 1),
            "extracted_count": len(extracted),
            "sample_files": extracted[:20],
            "chunked": False,
        }

    def fs_pull(
        self,
        remote_path: str,
        local_path: str,
        *,
        progress_cb: Callable[[int, int], None] | None = None,
        chunk_size: int = CHUNK_TRANSFER_BYTES,
    ) -> dict[str, Any]:
        chunk_sz = max(1024, min(24 * 1024 * 1024, int(chunk_size)))
        dest = Path(local_path).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)

        offset = 0
        download_id = ""
        expected_total: int | None = None
        mode = ""
        filename = ""
        part_path: Path | None = None
        wf = None

        try:
            while True:
                chunk_bytes: bytes | None = None
                resp_headers: httpx.Headers | None = None
                for attempt in range(CHUNK_MAX_RETRIES):
                    try:
                        resp = self._request(
                            "POST",
                            "/fs/download_range",
                            json_body={
                                "remote_path": remote_path,
                                "offset": offset,
                                "length": chunk_sz,
                                "download_id": download_id,
                            },
                            extra_headers={"Accept-Encoding": "identity"},
                            timeout=90.0,
                        )
                        raw_data = resp.content
                        expected_sha = (resp.headers.get("X-Chunk-Sha256") or "").strip().lower()
                        actual_sha = hashlib.sha256(raw_data).hexdigest()
                        if not expected_sha or not hmac.compare_digest(actual_sha, expected_sha):
                            raise RuntimeError(
                                f"Download chunk SHA-256 mismatch at offset {offset}."
                            )
                        chunk_bytes = raw_data
                        resp_headers = resp.headers
                        break
                    except RuntimeError as exc:
                        msg_low = str(exc).lower()
                        if (
                            offset == 0
                            and "http 404" in msg_low
                            and "remote path not found" not in msg_low
                            and "unknown or expired download_id" not in msg_low
                        ):
                            raise _LegacyTransferFallback() from None
                        if attempt + 1 < CHUNK_MAX_RETRIES and _is_retryable_chunk_error(exc):
                            time.sleep(min(2.0, 0.35 * (attempt + 1)))
                            continue
                        raise

                assert chunk_bytes is not None and resp_headers is not None
                chunk_total = int(resp_headers.get("X-Total-Size", str(len(chunk_bytes))))
                if chunk_total < 0:
                    raise RuntimeError(f"Invalid negative X-Total-Size from worker: {chunk_total}")
                if expected_total is None:
                    expected_total = chunk_total
                    mode = (resp_headers.get("X-Mode") or "file").strip().lower()
                    download_id = (resp_headers.get("X-Download-Id") or "").strip()
                    if mode == "file":
                        filename = _validate_downloaded_filename(
                            resp_headers.get("X-Filename") or "",
                            remote_path,
                        )
                        _ensure_no_symlink_escape(dest, filename)
                    part_path = dest / f".kgsh_dl_{uuid.uuid4().hex[:12]}.part"
                    wf = open(part_path, "wb")
                elif chunk_total != expected_total:
                    raise RuntimeError(
                        f"Remote file size changed mid-download ({expected_total} -> {chunk_total})."
                    )

                assert wf is not None
                if chunk_bytes:
                    wf.write(chunk_bytes)
                offset += len(chunk_bytes)
                if progress_cb is not None:
                    progress_cb(offset, expected_total)

                eof = (resp_headers.get("X-EOF") or "").strip().lower() == "true"
                if eof:
                    break
                if not chunk_bytes:
                    if offset >= expected_total:
                        break
                    raise RuntimeError("Worker returned empty non-EOF download range.")

            assert wf is not None and part_path is not None and expected_total is not None
            wf.flush()
            wf.close()
            wf = None

            if mode == "file":
                actual_size = part_path.stat().st_size
                if actual_size != expected_total:
                    raise RuntimeError(
                        f"Downloaded file size mismatch: expected {expected_total}, got {actual_size}."
                    )
                target = _ensure_no_symlink_escape(dest, filename)
                os.replace(part_path, target)
                part_path = None
                return {
                    "ok": True,
                    "slot": self.slot,
                    "remote_path": remote_path,
                    "local_dest": str(dest),
                    "downloaded_kb": round(expected_total / 1024, 1),
                    "extracted_count": 1,
                    "sample_files": [filename],
                    "chunked": True,
                }

            extracted = unpack_tar_gz_file(part_path, dest)
            if download_id:
                try:
                    self._request(
                        "POST",
                        "/fs/download_range",
                        json_body={"download_id": download_id, "release": True},
                        timeout=10.0,
                    )
                except Exception:
                    pass
            return {
                "ok": True,
                "slot": self.slot,
                "remote_path": remote_path,
                "local_dest": str(dest),
                "downloaded_kb": round(expected_total / 1024, 1),
                "extracted_count": len(extracted),
                "sample_files": extracted[:20],
                "chunked": True,
            }
        except _LegacyTransferFallback:
            return self._legacy_fs_pull(remote_path, dest, progress_cb=progress_cb)
        finally:
            if wf is not None:
                try:
                    wf.close()
                except Exception:
                    pass
            if part_path is not None:
                part_path.unlink(missing_ok=True)

    def secrets_set(self, secrets_map: dict[str, str]) -> dict[str, Any]:
        """Inject one or more secrets into the remote worker RAM-only vault (never logs values)."""
        if not isinstance(secrets_map, dict) or not secrets_map:
            raise ValueError("secrets_map must be a non-empty dict of {name: value}.")
        payload_secrets: dict[str, str] = {}
        for k, v in secrets_map.items():
            if not isinstance(k, str) or not k:
                raise ValueError("Secret key must be a non-empty string.")
            if not isinstance(v, str):
                raise ValueError(f"Secret value for '{k}' must be a string.")
            payload_secrets[k] = v

        secret_vals = list(payload_secrets.values())
        try:
            return self._request(
                "POST",
                "/secrets/set",
                json_body={"secrets": payload_secrets},
                timeout=20.0,
            ).json()
        except Exception as exc:
            raw_msg = str(exc)
            if "HTTP 404" in raw_msg:
                raise RuntimeError(
                    "Worker does not support Secrets Vault (/secrets/set HTTP 404). "
                    "Restart worker with kgsh v1.1.0+."
                ) from None
            safe_msg = _scrub_secret_values(raw_msg, secret_vals)
            raise RuntimeError(safe_msg) from None

    def secrets_list(self) -> dict[str, Any]:
        """List sorted secret key names stored in the remote worker RAM vault (never values)."""
        try:
            return self._request("GET", "/secrets/list", timeout=15.0).json()
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                raise RuntimeError(
                    "Worker does not support Secrets Vault (/secrets/list HTTP 404). "
                    "Restart worker with kgsh v1.1.0+."
                ) from None
            raise

    def secrets_clear(self, names: list[str] | None = None) -> dict[str, Any]:
        """Clear selected secret keys (or all secrets if names is None) from the remote worker RAM vault."""
        body: dict[str, Any] = {} if names is None else {"names": list(names)}
        try:
            return self._request(
                "POST",
                "/secrets/clear",
                json_body=body,
                timeout=15.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                raise RuntimeError(
                    "Worker does not support Secrets Vault (/secrets/clear HTTP 404). "
                    "Restart worker with kgsh v1.1.0+."
                ) from None
            raise

    def fs_list(self, remote_path: str = "/kaggle/working") -> list[dict[str, Any]]:
        """List directory entries on the remote worker for the TUI File Explorer."""
        try:
            resp = self._request("POST", "/fs/list", json_body={"path": remote_path}, timeout=15.0)
            return list(resp.json().get("entries", []))
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import json as _json

            py = (
                "python3 -c \"import json,pathlib; p=pathlib.Path("
                + repr(remote_path)
                + "); print(json.dumps([{'name':c.name,'path':str(c),'is_dir':c.is_dir(),"
                "'size_bytes':0 if c.is_dir() else c.stat().st_size,"
                "'mtime':round(c.stat().st_mtime,2)} "
                "for c in sorted(p.iterdir(), key=lambda x:(not x.is_dir(), x.name.lower()))[:150]] if p.is_dir() else []))\""
            )
            out = self.term_exec(py, timeout_sec=15.0).get("output", "[]")
            try:
                return list(_json.loads(out.splitlines()[-1]))
            except Exception:
                return []

    def fs_read_text(self, remote_path: str, max_bytes: int = 32768) -> dict[str, Any]:
        """Read a UTF-8 preview of a remote file for the TUI File Preview Modal."""
        try:
            return self._request(
                "POST",
                "/fs/read_text",
                json_body={"path": remote_path, "max_bytes": max_bytes},
                timeout=15.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            res = self.term_exec(f"head -c {int(max_bytes)} {remote_path!r}", timeout_sec=15.0)
            txt = res.get("output", "")
            return {"path": remote_path, "size_bytes": len(txt), "truncated": False, "content": txt}

    def fs_write_text(
        self,
        remote_path: str,
        content: str,
        *,
        allow_overwrite_large: bool = False,
    ) -> dict[str, Any]:
        """Create or overwrite a UTF-8 file on the remote worker (with 404 PTY fallback)."""
        try:
            return self._request(
                "POST",
                "/fs/write_text",
                json_body={
                    "path": remote_path,
                    "content": content,
                    "allow_overwrite_large": allow_overwrite_large,
                },
                timeout=30.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import base64 as _b64

            b64 = _b64.b64encode(content.encode("utf-8")).decode("ascii")
            py = (
                "python3 -c \"import base64,pathlib; p=pathlib.Path("
                + repr(remote_path)
                + ").resolve(); "
                + f"assert {self._is_writable_sandbox_expr('p')}, 'Refused unsafe path'; "
                + "p.parent.mkdir(parents=True, exist_ok=True); "
                + f"data=base64.b64decode({b64!r}); p.write_bytes(data); "
                + "print(len(data))\""
            )
            res = self.term_exec(py, timeout_sec=30.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote write failed: {res.get('output', '')}") from None
            return {"ok": True, "path": remote_path, "size_bytes": len(content.encode("utf-8"))}

    def fs_mkdir(self, remote_path: str) -> dict[str, Any]:
        """Create a directory on the remote worker (with 404 PTY fallback)."""
        try:
            return self._request(
                "POST",
                "/fs/mkdir",
                json_body={"path": remote_path},
                timeout=15.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            py = (
                "python3 -c \"import pathlib; p=pathlib.Path("
                + repr(remote_path)
                + ").resolve(); "
                + f"assert {self._is_writable_sandbox_expr('p')}, 'Refused unsafe path'; "
                + "p.mkdir(parents=True, exist_ok=True)\""
            )
            res = self.term_exec(py, timeout_sec=15.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote mkdir failed: {res.get('output', '')}") from None
            return {"ok": True, "path": remote_path}

    def fs_delete(self, remote_path: str) -> dict[str, Any]:
        """Delete a file or directory under /kaggle/working or /tmp (with 404 PTY fallback)."""
        try:
            return self._request(
                "POST",
                "/fs/delete",
                json_body={"path": remote_path},
                timeout=20.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            py = (
                "python3 -c \"import pathlib,shutil; p=pathlib.Path("
                + repr(remote_path)
                + ").resolve(); "
                + "assert str(p).startswith('/kaggle/working/') or str(p).startswith('/tmp/'), 'Refused unsafe path'; "
                + "shutil.rmtree(p) if p.is_dir() else p.unlink()\""
            )
            res = self.term_exec(py, timeout_sec=20.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote delete failed: {res.get('output', '')}") from None
            return {"ok": True, "path": remote_path}

    @staticmethod
    def _is_writable_sandbox_expr(var_name: str) -> str:
        return (
            f"((str({var_name}).startswith('/kaggle/working/') or str({var_name}).startswith('/tmp/')) "
            f"and not str({var_name}).startswith('/tmp/kaggle_mcp_runtime'))"
        )

    def fs_rename(self, src_path: str, dst_path: str) -> dict[str, Any]:
        """Rename or move a file/directory within /kaggle/working or /tmp (with 404 PTY fallback)."""
        try:
            return self._request(
                "POST",
                "/fs/rename",
                json_body={"src": src_path, "dst": dst_path},
                timeout=30.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            py = (
                "python3 -c \"import pathlib,shutil; "
                f"s=pathlib.Path({src_path!r}).resolve(); d=pathlib.Path({dst_path!r}).resolve(); "
                f"assert {self._is_writable_sandbox_expr('s')} and {self._is_writable_sandbox_expr('d')}, 'Refused unsafe path'; "
                "d.parent.mkdir(parents=True, exist_ok=True); shutil.move(str(s), str(d))\""
            )
            res = self.term_exec(py, timeout_sec=30.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote rename failed: {res.get('output', '')}") from None
            return {"ok": True, "src": src_path, "dst": dst_path}

    def fs_copy(self, src_path: str, dst_path: str) -> dict[str, Any]:
        """Duplicate a file/directory into /kaggle/working or /tmp (with 404 PTY fallback)."""
        try:
            return self._request(
                "POST",
                "/fs/copy",
                json_body={"src": src_path, "dst": dst_path},
                timeout=60.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            py = (
                "python3 -c \"import pathlib,shutil; "
                f"s=pathlib.Path({src_path!r}).resolve(); d=pathlib.Path({dst_path!r}).resolve(); "
                f"assert {self._is_writable_sandbox_expr('d')}, 'Refused unsafe path'; "
                "shutil.copytree(s, d, dirs_exist_ok=True) if s.is_dir() else (d.parent.mkdir(parents=True, exist_ok=True), shutil.copy2(s, d))\""
            )
            res = self.term_exec(py, timeout_sec=60.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote copy failed: {res.get('output', '')}") from None
            return {"ok": True, "src": src_path, "dst": dst_path}

    def fs_du(self, remote_path: str = "/kaggle/working", max_sec: float = 3.0) -> dict[str, Any]:
        """Compute per-entry disk usage under remote_path (with 404 PTY fallback)."""
        try:
            return self._request(
                "POST",
                "/fs/du",
                json_body={"path": remote_path, "max_sec": max_sec},
                timeout=20.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import json as _json
            import shlex as _shlex

            out = self.term_exec(
                f"du -sb --max-depth=1 {_shlex.quote(remote_path)} 2>/dev/null | sort -nr",
                timeout_sec=20.0,
            ).get("output", "")
            children = []
            for line in out.splitlines():
                parts = line.split(None, 1)
                if len(parts) != 2 or not parts[0].isdigit():
                    continue
                sz = int(parts[0])
                p = parts[1].strip()
                if p.rstrip("/") == remote_path.rstrip("/"):
                    continue
                name = p.rsplit("/", 1)[-1]
                children.append(
                    {"name": name, "path": p, "is_dir": True, "size_bytes": sz, "pct": 0.0}
                )
            total = sum(c["size_bytes"] for c in children)
            denom = max(1, total)
            for c in children:
                c["pct"] = round((c["size_bytes"] / denom) * 100.0, 1)
            _ = _json
            return {
                "path": remote_path,
                "total_bytes": total,
                "partial": False,
                "children": children[:100],
            }

    def fs_inspect(self, remote_path: str) -> dict[str, Any]:
        """Inspect structured remote files (.csv/.parquet/.zip/.tar.gz/.safetensors/.pt) without full read."""
        try:
            return self._request(
                "POST",
                "/fs/inspect",
                json_body={"path": remote_path},
                timeout=25.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import json as _json

            py = (
                "python3 -c \"import csv,json,pathlib,struct,zipfile; "
                f"fp=pathlib.Path({remote_path!r}); sz=fp.stat().st_size; ext=fp.suffix.lower(); "
                "res={'path':str(fp),'kind':'binary_info','format':ext.lstrip('.'),'size_bytes':sz,'note':'Legacy worker inspect'}; "
                "\nif ext in ('.csv','.tsv'):\n"
                " r=csv.reader(open(fp,encoding='utf-8',errors='replace'),delimiter='\\t' if ext=='.tsv' else ','); "
                " cols=next(r,[]); rows=[row[:40] for _,row in zip(range(25),r)]; "
                " res={'path':str(fp),'kind':'table','format':ext.lstrip('.'),'size_bytes':sz,'columns':cols[:40],'rows':rows,'row_count':len(rows),'estimated':True}\n"
                "elif ext=='.zip':\n"
                " z=zipfile.ZipFile(fp); infos=z.infolist(); "
                " res={'path':str(fp),'kind':'archive','format':'zip','size_bytes':sz,'total_entries':len(infos),'entries':[{'name':i.filename,'size_bytes':i.file_size,'is_dir':i.is_dir()} for i in infos[:200]]}\n"
                "elif ext=='.safetensors':\n"
                " f=open(fp,'rb'); hl=struct.unpack('<Q',f.read(8))[0]; hdr=json.loads(f.read(min(hl,4194304))); "
                " keys=[k for k in hdr if k!='__metadata__']; "
                " res={'path':str(fp),'kind':'tensors','format':'safetensors','size_bytes':sz,'total_tensors':len(keys),'metadata':hdr.get('__metadata__',{}),'tensors':[{'name':k,'dtype':hdr[k].get('dtype','?'),'shape':hdr[k].get('shape',[])} for k in keys[:200]]}\n"
                "print(json.dumps(res))\""
            )
            out = self.term_exec(py, timeout_sec=25.0).get("output", "")
            for line in reversed(out.splitlines()):
                try:
                    return dict(_json.loads(line))
                except Exception:
                    continue
            raise RuntimeError(f"Failed to inspect remote file: {remote_path}") from None

    def fs_extract(self, src_path: str, dest_dir: str = "") -> dict[str, Any]:
        """Extract a .zip / .tar.gz / .tgz / .tar archive inside /kaggle/working or /tmp."""
        try:
            return self._request(
                "POST",
                "/fs/extract",
                json_body={"src": src_path, "dest_dir": dest_dir},
                timeout=120.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            target_dir = dest_dir.strip()
            if not target_dir:
                stem = src_path.rsplit(".", 1)[0]
                if stem.endswith(".tar"):
                    stem = stem[:-4]
                target_dir = stem
            py = (
                "python3 -c \"import pathlib,tarfile,zipfile; "
                f"s=pathlib.Path({src_path!r}).resolve(); d=pathlib.Path({target_dir!r}).resolve(); "
                f"assert {self._is_writable_sandbox_expr('d')}, 'Refused unsafe dest'; "
                "d.mkdir(parents=True, exist_ok=True); "
                "c=0\nif str(s).lower().endswith('.zip'):\n"
                " with zipfile.ZipFile(s) as z:\n"
                "  for i in z.infolist():\n"
                "   assert (d/i.filename).resolve().is_relative_to(d); z.extract(i,d); c+=1\n"
                "else:\n"
                " with tarfile.open(s,'r:*') as t:\n"
                "  for m in t:\n"
                "   assert (d/m.name).resolve().is_relative_to(d)\n"
                "   if not (m.issym() or m.islnk()): t.extract(m,d); c+=1\n"
                "print(c)\""
            )
            res = self.term_exec(py, timeout_sec=120.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote extract failed: {res.get('output', '')}") from None
            try:
                cnt = int(res.get("output", "0").strip().splitlines()[-1])
            except Exception:
                cnt = 0
            return {"ok": True, "src": src_path, "dest_dir": target_dir, "count": cnt}

    def fs_archive(self, paths: list[str], dest_path: str = "") -> dict[str, Any]:
        """Bundle multiple remote files/folders into a .tar.gz archive (with 404 PTY fallback)."""
        try:
            return self._request(
                "POST",
                "/fs/archive",
                json_body={"paths": list(paths), "dest_path": dest_path},
                timeout=120.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import json as _json

            out_target = dest_path.strip() or "/kaggle/working/bundle_archive.tar.gz"
            py = (
                "python3 -c \"import json,pathlib,tarfile; "
                f"srcs={list(paths)!r}; dst=pathlib.Path({out_target!r}).resolve(); "
                f"assert {self._is_writable_sandbox_expr('dst')}, 'Refused unsafe archive dest'; "
                "dst.parent.mkdir(parents=True, exist_ok=True); "
                "tf=tarfile.open(dst,'w:gz')\n"
                "for idx,rp in enumerate(srcs):\n"
                " sp=pathlib.Path(rp).resolve(); tf.add(str(sp), arcname=f'{idx}_{sp.name}' if len(srcs)>1 else sp.name)\n"
                "tf.close(); print(json.dumps({'ok':True,'path':str(dst),'size_bytes':dst.stat().st_size,'count':len(srcs)}))\""
            )
            res = self.term_exec(py, timeout_sec=120.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote archive failed: {res.get('output', '')}") from None
            return dict(_json.loads(res.get("output", "{}").splitlines()[-1]))

    def fs_find(
        self,
        root: str = "/kaggle/working",
        name_glob: str = "",
        content_regex: str = "",
        max_results: int = 150,
    ) -> dict[str, Any]:
        """Find files by glob or grep text content on the worker (with 404 PTY fallback)."""
        try:
            return self._request(
                "POST",
                "/fs/find",
                json_body={
                    "root": root,
                    "name_glob": name_glob,
                    "content_regex": content_regex,
                    "max_results": max_results,
                },
                timeout=25.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import json as _json

            py = (
                "python3 -c \"import fnmatch,json,os,pathlib,re; "
                f"root={root!r}; ng={name_glob!r}; cr={content_regex!r}; mx={int(max_results)}; "
                "rx=re.compile(cr,re.I) if cr else None; skip={'.git','__pycache__','node_modules','.venv'}; "
                "m=[]\nfor dp,dns,fns in os.walk(root):\n"
                " dns[:]=[d for d in dns if d not in skip]\n"
                " for fn in fns:\n"
                "  if ng and not fnmatch.fnmatch(fn.lower(),ng.lower()): continue\n"
                "  fp=pathlib.Path(dp)/fn\n"
                "  try: sz=fp.stat().st_size\n"
                "  except OSError: continue\n"
                "  if rx is None: m.append({'path':str(fp),'name':fn,'is_dir':False,'size_bytes':sz,'line':0,'snippet':''})\n"
                "  elif sz<=2097152:\n"
                "   try:\n"
                "    raw=fp.read_bytes()\n"
                "    if b'\\x00' in raw[:4096]: continue\n"
                "    for lno,ln in enumerate(raw.decode('utf-8','replace').splitlines(),1):\n"
                "     if rx.search(ln): m.append({'path':str(fp),'name':fn,'is_dir':False,'size_bytes':sz,'line':lno,'snippet':ln.strip()[:160]}); break\n"
                "   except OSError: continue\n"
                "  if len(m)>=mx: break\n"
                " if len(m)>=mx: break\n"
                "print(json.dumps({'root':root,'matches':m,'truncated':len(m)>=mx}))\""
            )
            out = self.term_exec(py, timeout_sec=25.0).get("output", "")
            for line in reversed(out.splitlines()):
                try:
                    return dict(_json.loads(line))
                except Exception:
                    continue
            return {"root": root, "matches": [], "truncated": False}

    def fs_publish_dataset(
        self,
        source_dir: str,
        slug: str,
        title: str = "",
        version_notes: str = "Published via kgsh",
        public: bool = False,
    ) -> dict[str, Any]:
        """Publish a remote directory directly from Kaggle VM as a Kaggle Dataset."""
        try:
            return self._request(
                "POST",
                "/fs/publish_dataset",
                json_body={
                    "source_dir": source_dir,
                    "slug": slug,
                    "title": title or slug,
                    "version_notes": version_notes,
                    "public": public,
                },
                timeout=180.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import json as _json

            py = (
                "python3 -c \"import json,os,pathlib,re,shutil,uuid; "
                "from kaggle.api.kaggle_api_extended import KaggleApi; "
                f"src=pathlib.Path({source_dir!r}).resolve(); "
                f"slug=re.sub(r'[^a-z0-9-]+','-',{slug!r}.lower()).strip('-') or 'kaggle-dataset'; "
                "user=os.environ.get('KAGGLE_USERNAME',''); ref=f'{user}/{slug}'; "
                "st=pathlib.Path('/tmp')/f'pub_{uuid.uuid4().hex[:8]}'; st.mkdir(parents=True,exist_ok=True); "
                "[shutil.copytree(x,st/x.name,dirs_exist_ok=True) if x.is_dir() else shutil.copy2(x,st/x.name) for x in src.iterdir() if x.name!='dataset-metadata.json']; "
                f"(st/'dataset-metadata.json').write_text(json.dumps({{'title':{title or slug!r},'id':ref,'licenses':[{{'name':'CC0-1.0'}}]}})); "
                "api=KaggleApi(); api.authenticate()\n"
                "try: api.dataset_create_version(folder=str(st),version_notes="
                + repr(version_notes)
                + ",quiet=True,convert_to_csv=False,dir_mode='zip')\n"
                f"except Exception: api.dataset_create_new(folder=str(st),public={bool(public)!r},quiet=True,convert_to_csv=False,dir_mode='zip')\n"
                "shutil.rmtree(st,ignore_errors=True); "
                "print(json.dumps({'ok':True,'dataset_ref':ref,'url':f'https://www.kaggle.com/datasets/{ref}'}))\""
            )
            res = self.term_exec(py, timeout_sec=180.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Dataset publish failed: {res.get('output', '')}") from None
            return dict(_json.loads(res.get("output", "{}").splitlines()[-1]))

    def proc_kill(self, pid: int, sig: str = "SIGTERM") -> dict[str, Any]:
        """Send SIGTERM or SIGKILL to a remote GPU/compute PID (with 404 PTY fallback)."""
        pid_i = int(pid)
        if pid_i <= 1:
            raise PermissionError(f"Refused to signal protected PID {pid_i}")
        sig_clean = "SIGKILL" if str(sig).strip().upper() == "SIGKILL" else "SIGTERM"
        try:
            return self._request(
                "POST",
                "/proc/kill",
                json_body={"pid": pid_i, "sig": sig_clean},
                timeout=15.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            flag = "-KILL" if sig_clean == "SIGKILL" else "-TERM"
            res = self.term_exec(f"kill {flag} {pid_i}", timeout_sec=15.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote kill failed: {res.get('output', '')}") from None
            return {"ok": True, "pid": pid_i, "sig": sig_clean}

    def fs_patch_text(
        self,
        remote_path: str,
        old_text: str,
        new_text: str,
        *,
        expected_sha256: str = "",
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """Atomically patch text in a remote file with mandatory SHA-256 optimistic locking."""
        if not isinstance(old_text, str) or old_text == "":
            raise ValueError("old_text must be a non-empty string.")
        if not isinstance(new_text, str):
            raise ValueError("new_text must be a string.")
        exp_sha = str(expected_sha256 or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", exp_sha):
            raise ValueError(
                "expected_sha256 is required and must be a 64-character hex SHA-256 digest "
                "(read the file via fs_read_lines first)."
            )
        try:
            return self._request(
                "POST",
                "/fs/patch_text",
                json_body={
                    "path": remote_path,
                    "old_text": old_text,
                    "new_text": new_text,
                    "expected_sha256": exp_sha,
                    "replace_all": bool(replace_all),
                },
                timeout=30.0,
            ).json()
        except RuntimeError as exc:
            if (
                "HTTP 404" not in str(exc)
                or "File not found:" in str(exc)
                or "Remote path not found:" in str(exc)
            ):
                raise
            import json as _json

            old_b64 = base64.b64encode(old_text.encode("utf-8")).decode("ascii")
            new_b64 = base64.b64encode(new_text.encode("utf-8")).decode("ascii")
            py_code = (
                "import base64,difflib,hashlib,hmac,json,os,pathlib,sys,uuid\n"
                f"raw_p=pathlib.Path({remote_path!r})\n"
                "assert not raw_p.is_symlink(), 'Refused symlink target'\n"
                "p=raw_p.resolve()\n"
                f"assert {self._is_writable_sandbox_expr('p')}, 'Refused unsafe path'\n"
                "raw=p.read_bytes()\n"
                "assert len(raw)<=10485760, 'File exceeds 10 MiB patch limit'\n"
                "old_sha=hashlib.sha256(raw).hexdigest()\n"
                f"exp={exp_sha!r}\n"
                "if not hmac.compare_digest(old_sha, exp):\n"
                " print(json.dumps({'conflict':True,'current_sha256':old_sha})); sys.exit(9)\n"
                "txt=raw.decode('utf-8')\n"
                f"old_s=base64.b64decode({old_b64!r}).decode('utf-8')\n"
                f"new_s=base64.b64decode({new_b64!r}).decode('utf-8')\n"
                f"rall={bool(replace_all)!r}\n"
                "cnt=txt.count(old_s)\n"
                "if cnt==0: sys.stderr.write('old_text not found'); sys.exit(2)\n"
                "if cnt>1 and not rall: sys.stderr.write(f'old_text matched {cnt} times'); sys.exit(3)\n"
                "upd=txt.replace(old_s,new_s) if rall else txt.replace(old_s,new_s,1)\n"
                "upd_b=upd.encode('utf-8'); new_sha=hashlib.sha256(upd_b).hexdigest()\n"
                "tmp=p.parent/f'.{p.name}.{uuid.uuid4().hex[:8]}.tmp'\n"
                "tmp.write_bytes(upd_b); os.replace(tmp,p)\n"
                "diff=''.join(difflib.unified_diff(txt.splitlines(True),upd.splitlines(True),fromfile=f'a/{p.name}',tofile=f'b/{p.name}',n=2))[:4000]\n"
                "print(json.dumps({'ok':True,'path':str(p),'old_sha256':old_sha,'new_sha256':new_sha,'replacements':cnt if rall else 1,'diff_preview':diff}))\n"
            )
            res = self.term_exec(f"python3 -c {shlex.quote(py_code)}", timeout_sec=30.0)
            ec = int(res.get("exit_code", 1))
            out = res.get("output", "")
            if ec == 9:
                raise RuntimeError(
                    f"Worker [slot={self.slot}] HTTP 409: SHA-256 mismatch on {remote_path} ({out.strip()})"
                ) from None
            if ec != 0:
                raise RuntimeError(f"Remote patch_text failed: {out}") from None
            for line in reversed(out.splitlines()):
                try:
                    return dict(_json.loads(line))
                except Exception:
                    continue
            raise RuntimeError(f"Failed to parse remote patch_text response for {remote_path}") from None

    def fs_manifest(
        self,
        remote_path: str = "/kaggle/working",
        *,
        max_entries: int = 5000,
        max_sec: float = 5.0,
    ) -> dict[str, Any]:
        """Return delta-sync file manifest `{root, files: {rel: {size, mtime, sha256}}, truncated}`."""
        try:
            return self._request(
                "POST",
                "/fs/manifest",
                json_body={
                    "path": remote_path,
                    "max_entries": int(max_entries),
                    "max_sec": float(max_sec),
                },
                timeout=max(20.0, float(max_sec) + 15.0),
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import json as _json

            py_code = (
                "import hashlib,json,os,pathlib,stat,time\n"
                f"root=pathlib.Path({remote_path!r}).resolve()\n"
                f"mx={int(max_entries)}\n"
                f"dl=time.monotonic()+{float(max_sec)!r}\n"
                "skip={'.git','__pycache__','.venv','venv','node_modules','.mypy_cache','.pytest_cache','.ruff_cache'}\n"
                "files={}; trunc=False; hashed=0\n"
                "if root.is_dir():\n"
                " for dp,dns,fns in os.walk(root,followlinks=False):\n"
                "  dns[:]=[d for d in sorted(dns) if d not in skip and not (pathlib.Path(dp)/d).is_symlink()]\n"
                "  for fn in sorted(fns):\n"
                "   if len(files)>=mx or time.monotonic()>=dl: trunc=True; break\n"
                "   fp=pathlib.Path(dp)/fn\n"
                "   if fp.is_symlink(): continue\n"
                "   try:\n"
                "    st=os.lstat(fp)\n"
                "    if not stat.S_ISREG(st.st_mode): continue\n"
                "    sha=''\n"
                "    if st.st_size<=16777216 and hashed+st.st_size<=134217728:\n"
                "     h=hashlib.sha256()\n"
                "     with open(fp,'rb') as rf:\n"
                "      for ch in iter(lambda:rf.read(65536),b''): h.update(ch)\n"
                "     sha=h.hexdigest(); hashed+=st.st_size\n"
                "    files[fp.relative_to(root).as_posix()]={'size':st.st_size,'mtime':round(st.st_mtime,3),'sha256':sha}\n"
                "   except OSError: continue\n"
                "  if trunc: break\n"
                "print(json.dumps({'root':str(root),'files':files,'truncated':trunc}))\n"
            )
            out = self.term_exec(
                f"python3 -c {shlex.quote(py_code)}",
                timeout_sec=max(20.0, float(max_sec) + 15.0),
            ).get("output", "")
            for line in reversed(out.splitlines()):
                try:
                    return dict(_json.loads(line))
                except Exception:
                    continue
            return {"root": remote_path, "files": {}, "truncated": False}

    def fs_read_lines(
        self,
        remote_path: str,
        start_line: int = 1,
        end_line: int = 200,
    ) -> dict[str, Any]:
        """Read 1-indexed inclusive line slice with full-file SHA-256 (ready for `fs_patch_text`)."""
        s_line = max(1, int(start_line))
        e_line = max(s_line, int(end_line))
        try:
            return self._request(
                "POST",
                "/fs/read_lines",
                json_body={
                    "path": remote_path,
                    "start_line": s_line,
                    "end_line": e_line,
                },
                timeout=20.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc) or "Remote path not found" in str(exc) or "File not found" in str(exc):
                raise
            import json as _json

            py_code = (
                "import hashlib,json,pathlib\n"
                f"fp=pathlib.Path({remote_path!r}).resolve()\n"
                "assert not str(fp).startswith('/tmp/kaggle_mcp_runtime'), 'Protected path'\n"
                "raw=fp.read_bytes(); sha=hashlib.sha256(raw).hexdigest()\n"
                "lines=raw.decode('utf-8','replace').splitlines(); total=len(lines)\n"
                f"s={s_line}; e=min({e_line}, total) if total else 0\n"
                "sel=lines[s-1:e] if total and s<=total else []\n"
                "content='\\n'.join(sel); trunc=len(content)>262144 or (e<total and total>0)\n"
                "content=content[:262144]\n"
                "print(json.dumps({'path':str(fp),'content':content,'sha256':sha,'total_lines':total,"
                "'start_line':s,'end_line':e if sel else 0,'truncated':trunc}))\n"
            )
            res = self.term_exec(f"python3 -c {shlex.quote(py_code)}", timeout_sec=20.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote read_lines failed: {res.get('output', '')}") from None
            for line in reversed(res.get("output", "").splitlines()):
                try:
                    return dict(_json.loads(line))
                except Exception:
                    continue
            raise RuntimeError(f"Failed to read lines from {remote_path}") from None

    def fs_gcs_put(
        self,
        remote_path: str,
        create_url: str,
        *,
        content_type: str = "application/octet-stream",
        timeout: float = 300.0,
    ) -> dict[str, Any]:
        """Stream a remote file directly from worker disk to a presigned GCS upload URL."""
        if not isinstance(remote_path, str) or not remote_path.strip():
            raise ValueError("remote_path must be a non-empty string.")
        if not isinstance(create_url, str) or not create_url.strip():
            raise ValueError("create_url must be a non-empty HTTPS URL.")
        clean_url = create_url.strip()
        if any(ch in clean_url for ch in ("\r", "\n", "\x00", " ", "\t", "\\")) or any(
            ord(c) < 0x20 or ord(c) == 0x7F for c in clean_url
        ):
            raise ValueError("Refused presigned URL containing backslash, control characters, or whitespace.")
        try:
            parsed = urllib.parse.urlsplit(clean_url)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Refused malformed presigned URL.") from exc
        host = (parsed.hostname or "").lower().rstrip(".")
        valid_dns = bool(
            re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+",
                host,
            )
        )
        if (
            parsed.scheme.lower() != "https"
            or "@" in parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 443)
            or not valid_dns
            or not (host == "storage.googleapis.com" or host.endswith(".googleapis.com"))
        ):
            raise ValueError(
                "Refused unsafe presigned URL: only https://storage.googleapis.com or https://*.googleapis.com (port 443) is allowed."
            )
        try:
            return self._request(
                "POST",
                "/fs/gcs_put",
                json_body={
                    "remote_path": remote_path,
                    "create_url": create_url.strip(),
                    "content_type": content_type,
                },
                timeout=float(timeout),
            ).json()
        except Exception as exc:
            raw_msg = str(exc)
            if "HTTP 404" in raw_msg and "Remote path not found" not in raw_msg and "File not found" not in raw_msg:
                raise RuntimeError(
                    "Worker does not support brokered GCS upload (/fs/gcs_put HTTP 404). "
                    "Restart worker with kgsh v1.2.0+."
                ) from None
            safe_msg = _scrub_secret_values(raw_msg, [create_url.strip(), parsed.query])
            raise RuntimeError(safe_msg) from None

    def forward_request(
        self,
        remote_port: int,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        *,
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        """Proxy a single loopback HTTP request to `127.0.0.1:<remote_port>` on the remote worker."""
        if isinstance(remote_port, bool) or not isinstance(remote_port, int):
            raise ValueError(f"Invalid remote_port: {remote_port!r}")
        if not (1024 <= remote_port <= 65535) or remote_port == 8765:
            raise ValueError(
                f"Invalid remote_port {remote_port}: must be in 1024..65535 and != 8765."
            )
        method_clean = str(method or "GET").strip().upper()
        if method_clean not in {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}:
            raise ValueError(f"Unsupported HTTP method for forward_request: {method!r}")
        req_path = str(path or "/")
        if not req_path.startswith("/") or req_path.startswith("//"):
            raise ValueError(f"Invalid forward path: {path!r}")
        raw_body = bytes(body) if body else b""
        body_b64 = base64.b64encode(raw_body).decode("ascii") if raw_body else ""
        try:
            data = self._request(
                "POST",
                "/forward/proxy",
                json_body={
                    "port": remote_port,
                    "method": method_clean,
                    "path": req_path,
                    "headers": dict(headers or {}),
                    "body_b64": body_b64,
                },
                timeout=float(timeout),
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                raise RuntimeError(
                    "Worker does not support /forward/proxy (HTTP 404). Restart worker with kgsh v1.2.0+."
                ) from None
            raise
        resp_b64 = str(data.get("body_b64") or "")
        resp_body = base64.b64decode(resp_b64.encode("ascii")) if resp_b64 else b""
        hdrs_dict = dict(data.get("headers") or {})
        raw_hdr_list = data.get("headers_list")
        if isinstance(raw_hdr_list, list):
            hdrs_list = [(str(k), str(v)) for k, v in raw_hdr_list if isinstance(k, str)]
        else:
            hdrs_list = [(str(k), str(v)) for k, v in hdrs_dict.items()]
        return {
            "status": int(data.get("status", 502)),
            "headers": hdrs_dict,
            "headers_list": hdrs_list,
            "body": resp_body,
        }

    def clean_cache(
        self,
        *,
        max_log_age_sec: float = 3600.0,
        clear_old_logs: bool = True,
    ) -> dict[str, Any]:
        """Clear `/tmp/kgsh_cache` (pip/hf/torch) and old finished logs on the remote worker."""
        try:
            return self._request(
                "POST",
                "/fs/clean_cache",
                json_body={
                    "max_log_age_sec": float(max_log_age_sec),
                    "clear_old_logs": bool(clear_old_logs),
                },
                timeout=30.0,
            ).json()
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            import json as _json

            py_code = (
                "import json,os,pathlib,shutil\n"
                "c=pathlib.Path('/tmp/kgsh_cache'); freed=0; cnt=0\n"
                "if c.is_dir() and not c.is_symlink():\n"
                " for p in list(c.iterdir()):\n"
                "  if p.is_symlink(): p.unlink(missing_ok=True); cnt+=1; continue\n"
                "  if p.is_dir():\n"
                "   for dp,_,fns in os.walk(p):\n"
                "    for fn in fns:\n"
                "     try: freed+=(pathlib.Path(dp)/fn).lstat().st_size\n"
                "     except OSError: pass\n"
                "   shutil.rmtree(p,ignore_errors=True); cnt+=1\n"
                "  else:\n"
                "   try: freed+=p.lstat().st_size; p.unlink(missing_ok=True); cnt+=1\n"
                "   except OSError: pass\n"
                "for sub in ('pip','hf','torch'): (c/sub).mkdir(parents=True,exist_ok=True)\n"
                "print(json.dumps({'ok':True,'freed_bytes':freed,'freed_mb':round(freed/1048576,2),'removed_entries':cnt,'cleaned_logs':0,'cache_dir':str(c)}))\n"
            )
            res = self.term_exec(f"python3 -c {shlex.quote(py_code)}", timeout_sec=30.0)
            if int(res.get("exit_code", 1)) != 0:
                raise RuntimeError(f"Remote clean_cache failed: {res.get('output', '')}") from None
            for line in reversed(res.get("output", "").splitlines()):
                try:
                    return dict(_json.loads(line))
                except Exception:
                    continue
            return {
                "ok": True,
                "freed_bytes": 0,
                "freed_mb": 0.0,
                "removed_entries": 0,
                "cleaned_logs": 0,
                "cache_dir": "/tmp/kgsh_cache",
            }
