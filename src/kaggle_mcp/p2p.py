"""Zero-secret sealed handshakes ([kgsh-hs1]), brokered presigned GCS upload, and iroh/dumbpipe P2P."""

from __future__ import annotations

import atexit
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import math
import os
import posixpath
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import STATE_DIR, Settings, normalize_slot

HANDSHAKE_PREFIX = "[kgsh-hs1]"
HANDSHAKE_VERSION = 1
HANDSHAKE_NONCE_BYTES = 16
HANDSHAKE_TAG_BYTES = 32
HANDSHAKE_MAX_PLAINTEXT_BYTES = 16 * 1024

_HANDSHAKE_LINE_RE = re.compile(r"\[kgsh-hs1\]\s+([A-Za-z0-9_-]{40,32768}={0,2})")
_IROH_TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{15,4096}$")
_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_GCS_QUERY_SECRET_RE = re.compile(
    r"([?&](?:X-Goog-Signature|X-Goog-Credential|GoogleAccessId|Signature|upload_id|token|key)=)([^&\s#]+)",
    re.IGNORECASE,
)

_HANDLE_LOCK = threading.Lock()
_SLOT_IROH_HANDLES: dict[str, IrohForwardHandle] = {}
_ALL_IROH_HANDLES: list[IrohForwardHandle] = []


# ---------------------------------------------------------------------------
# 1. Sealed [kgsh-hs1] Handshake (stdlib-only SHAKE256-CTR + HMAC-SHA256 EtM)
# ---------------------------------------------------------------------------


def _derive_handshake_keys(worker_token: str, nonce: bytes) -> tuple[bytes, bytes]:
    """Derive per-message domain-separated encryption and MAC keys from `worker_token` + `nonce`."""
    if not isinstance(worker_token, str) or not worker_token.strip():
        raise ValueError("worker_token must be a non-empty string.")
    token_bytes = worker_token.encode("utf-8")
    enc_key = hmac.new(token_bytes, b"kgsh-hs1:enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(token_bytes, b"kgsh-hs1:mac:" + nonce, hashlib.sha256).digest()
    return enc_key, mac_key


def _shake256_ctr_keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    """Generate `length` bytes of keystream using 64-byte SHAKE256-CTR blocks."""
    out = bytearray()
    ctr = 0
    while len(out) < length:
        block = hashlib.shake_256(
            b"kgsh-hs1:ctr:" + enc_key + nonce + struct.pack(">I", ctr)
        ).digest(64)
        out.extend(block)
        ctr += 1
    return bytes(out[:length])


def seal_handshake_payload(worker_token: str, payload: dict[str, Any]) -> str:
    """Seal a JSON handshake dict into a `[kgsh-hs1] <urlsafe_b64>` authenticated envelope.

    Wire layout before urlsafe-base64 encoding:
        version (1B = 0x01) || nonce (16B random) || ciphertext (N B) || hmac_sha256_tag (32B)
    """
    if not isinstance(payload, dict):
        raise ValueError("Handshake payload must be a dict.")
    plaintext = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(plaintext) > HANDSHAKE_MAX_PLAINTEXT_BYTES:
        raise ValueError(
            f"Handshake payload exceeds maximum size ({HANDSHAKE_MAX_PLAINTEXT_BYTES} bytes)."
        )

    nonce = os.urandom(HANDSHAKE_NONCE_BYTES)
    enc_key, mac_key = _derive_handshake_keys(worker_token, nonce)
    ks = _shake256_ctr_keystream(enc_key, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, ks, strict=True))
    ver = bytes([HANDSHAKE_VERSION])
    tag = hmac.new(mac_key, b"kgsh-hs1:tag:" + ver + nonce + ciphertext, hashlib.sha256).digest()
    b64 = base64.urlsafe_b64encode(ver + nonce + ciphertext + tag).decode("ascii")
    return f"{HANDSHAKE_PREFIX} {b64}"


def _open_single_token(
    worker_token: str,
    token_b64: str,
    *,
    expected_session_id: str = "",
    seen_nonces: set[bytes] | None = None,
    max_age_sec: float | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Verify-then-decrypt a single `[kgsh-hs1]` urlsafe-base64 token."""
    padded = token_b64 + "=" * (-len(token_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception:
        return None

    min_len = 1 + HANDSHAKE_NONCE_BYTES + 2 + HANDSHAKE_TAG_BYTES
    max_len = 1 + HANDSHAKE_NONCE_BYTES + HANDSHAKE_MAX_PLAINTEXT_BYTES + HANDSHAKE_TAG_BYTES
    if len(raw) < min_len or len(raw) > max_len:
        return None

    ver = raw[:1]
    if ver != bytes([HANDSHAKE_VERSION]):
        return None

    nonce = raw[1 : 1 + HANDSHAKE_NONCE_BYTES]
    ciphertext = raw[1 + HANDSHAKE_NONCE_BYTES : -HANDSHAKE_TAG_BYTES]
    got_tag = raw[-HANDSHAKE_TAG_BYTES:]

    enc_key, mac_key = _derive_handshake_keys(worker_token, nonce)
    expected_tag = hmac.new(
        mac_key,
        b"kgsh-hs1:tag:" + ver + nonce + ciphertext,
        hashlib.sha256,
    ).digest()

    # Constant-time Encrypt-then-MAC verification BEFORE any decryption
    if not hmac.compare_digest(expected_tag, got_tag):
        return None

    if seen_nonces is not None and nonce in seen_nonces:
        return None

    ks = _shake256_ctr_keystream(enc_key, nonce, len(ciphertext))
    plaintext = bytes(a ^ b for a, b in zip(ciphertext, ks, strict=True))
    try:
        parsed = json.loads(plaintext.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None

    if expected_session_id and str(parsed.get("session_id") or "") != expected_session_id:
        return None

    if max_age_sec is not None:
        raw_ts = parsed.get("ts")
        if not isinstance(raw_ts, (int, float)) or isinstance(raw_ts, bool) or not math.isfinite(float(raw_ts)):
            return None
        ref_now = time.time() if now is None else float(now)
        if abs(ref_now - float(raw_ts)) > float(max_age_sec):
            return None

    if seen_nonces is not None:
        seen_nonces.add(nonce)
    return parsed


def open_handshake_payload(
    worker_token: str,
    text: str,
    *,
    expected_session_id: str = "",
    seen_nonces: set[bytes] | None = None,
    max_age_sec: float | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Scan `text` (single line or multi-line SSE logs) for the newest valid `[kgsh-hs1]` payload.

    Returns the authenticated JSON dict, or `None` if no authentic, fresh, non-replayed frame is found.
    """
    if not isinstance(worker_token, str) or not worker_token.strip():
        raise ValueError("worker_token must be a non-empty string.")
    if not text:
        return None

    matches = _HANDSHAKE_LINE_RE.findall(str(text))
    for token_b64 in reversed(matches):
        opened = _open_single_token(
            worker_token,
            token_b64,
            expected_session_id=expected_session_id,
            seen_nonces=seen_nonces,
            max_age_sec=max_age_sec,
            now=now,
        )
        if opened is not None:
            return opened
    return None


# ---------------------------------------------------------------------------
# 2. Brokered Presigned GCS Split-Protocol (zero Kaggle credentials on worker)
# ---------------------------------------------------------------------------


def _validate_gcs_upload_url(url: str) -> str:
    """Strictly verify Kaggle's presigned GCS upload URL before forwarding to the worker."""
    raw = str(url or "").strip()
    if not raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        raise ValueError("Presigned GCS upload URL is empty or contains invalid characters.")
    if "\\" in raw:
        raise ValueError("Presigned GCS upload URL must not contain backslashes.")

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "https":
        raise ValueError("Presigned GCS upload URL must use https://.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Presigned GCS upload URL must not contain userinfo.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Presigned GCS upload URL contains an invalid port.") from exc
    if port is not None and port != 443:
        raise ValueError("Presigned GCS upload URL must use standard HTTPS port 443.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or not _HOSTNAME_RE.match(host):
        raise ValueError("Presigned GCS upload URL contains an invalid hostname.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("Presigned GCS upload URL must not be an IP literal.")

    if host != "storage.googleapis.com" and not host.endswith(".googleapis.com"):
        raise ValueError(
            f"Refused non-Google upload host {host!r}; only storage.googleapis.com / *.googleapis.com allowed."
        )
    return raw


def _redact_gcs_secrets(text: str, *, create_url: str = "", blob_token: str = "") -> str:
    out = str(text or "")
    if create_url:
        out = out.replace(create_url, "<redacted-gcs-url>")
    if blob_token and len(blob_token) >= 4:
        out = out.replace(blob_token, "***")
    return _GCS_QUERY_SECRET_RE.sub(r"\1***", out)


def _normalize_dataset_target(settings: Settings, dataset_slug: str) -> tuple[str, str]:
    """Validate and normalize `dataset_slug` (accepting `slug` or `<owner>/slug`)."""
    raw = str(dataset_slug or "").strip()
    if not raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        raise ValueError("dataset_slug must be a non-empty slug without whitespace or control chars.")
    if "\\" in raw or ".." in raw or raw.startswith("/") or raw.endswith("/"):
        raise ValueError(f"Invalid dataset_slug {dataset_slug!r}: contains forbidden path characters.")

    owner = settings.kaggle_username
    slug_part = raw
    if "/" in raw:
        parts = raw.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ValueError(f"Invalid dataset_slug {dataset_slug!r}: expected 'slug' or 'owner/slug'.")
        req_owner, slug_part = parts
        if req_owner.lower() != owner.lower():
            raise ValueError(
                f"Cannot publish dataset under owner {req_owner!r}; authenticated user is {owner!r}."
            )

    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]*$", slug_part):
        raise ValueError(
            f"Invalid dataset slug {slug_part!r}: use only ASCII letters, digits, hyphens, or underscores."
        )
    norm_slug = re.sub(r"[^a-z0-9-]+", "-", slug_part.lower()).strip("-")
    if len(norm_slug) < 6 or len(norm_slug) > 50:
        raise ValueError(
            f"Normalized dataset slug {norm_slug!r} must be 6-50 lowercase alphanumeric/hyphen characters."
        )
    return owner, norm_slug


def _resolve_remote_file_info(client: Any, remote_path: str) -> tuple[str, int]:
    """Resolve safe basename and byte length of `remote_path` on the remote worker."""
    rp = str(remote_path or "").strip()
    if not rp or "\x00" in rp or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in rp):
        raise ValueError("remote_path must be a valid non-empty path without control characters.")

    file_name = posixpath.basename(rp.rstrip("/"))
    if not file_name or file_name in {".", ".."} or "/" in file_name or "\\" in file_name:
        raise ValueError(f"remote_path {remote_path!r} must point to a concrete file.")

    size_bytes: int | None = None
    if hasattr(client, "fs_inspect"):
        info = client.fs_inspect(rp)
        if isinstance(info, dict):
            if info.get("is_dir") or info.get("kind") == "dir":
                raise ValueError(f"remote_path {remote_path!r} is a directory; pass a single file path.")
            raw_sz = info.get("size_bytes")
            if isinstance(raw_sz, int) and not isinstance(raw_sz, bool) and raw_sz >= 0:
                size_bytes = raw_sz

    if size_bytes is None and hasattr(client, "fs_list"):
        parent = posixpath.dirname(rp.rstrip("/")) or "/"
        entries = client.fs_list(parent) or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("name") == file_name or entry.get("path") == rp:
                if entry.get("is_dir"):
                    raise ValueError(f"remote_path {remote_path!r} is a directory; pass a single file path.")
                raw_sz = entry.get("size_bytes")
                if isinstance(raw_sz, int) and not isinstance(raw_sz, bool) and raw_sz >= 0:
                    size_bytes = raw_sz
                    break

    if size_bytes is None:
        raise RuntimeError(f"Could not determine size of remote file {remote_path!r}.")
    return file_name, size_bytes


def publish_remote_file_via_gcs(
    settings: Settings,
    client: Any,
    remote_path: str,
    dataset_slug: str,
    title: str = "",
    public: bool = False,
    *,
    version_notes: str = "Published via kgsh brokered GCS upload",
) -> dict[str, Any]:
    """Publish a file directly from Kaggle VM to a Kaggle Dataset without sending Kaggle secrets to the VM.

    Split-protocol flow:
    1. Local host inspects remote file size and calls Kaggle `BlobApiClient.start_blob_upload`.
    2. Local host validates the presigned Google Cloud Storage `create_url` and sends ONLY
       `(remote_path, create_url)` to the worker via `client.fs_gcs_put(...)`.
    3. Local host finalizes the Kaggle Dataset (`create_dataset` or `create_dataset_version`)
       using the opaque blob `token` held strictly on the local host.
    """
    from .launcher import get_kaggle_api, protect_stdout

    owner, slug = _normalize_dataset_target(settings, dataset_slug)
    ds_ref = f"{owner}/{slug}"
    ds_title = (title or slug).strip()
    file_name, content_length = _resolve_remote_file_info(client, remote_path)

    from kagglesdk.blobs.types.blob_api_service import (
        ApiBlobType,
        ApiStartBlobUploadRequest,
    )
    from kagglesdk.datasets.types.dataset_api_service import (
        ApiCreateDatasetRequest,
        ApiCreateDatasetVersionRequest,
        ApiCreateDatasetVersionRequestBody,
        ApiDatasetNewFile,
    )

    api = get_kaggle_api(settings)
    create_url = ""
    blob_token = ""

    try:
        with protect_stdout(), api.build_kaggle_client() as kaggle:
            blob_req = ApiStartBlobUploadRequest()
            blob_req.type = ApiBlobType.DATASET
            blob_req.name = file_name
            blob_req.content_length = int(content_length)
            blob_req.last_modified_epoch_seconds = int(time.time())
            blob_resp = kaggle.blobs.blob_api_client.start_blob_upload(blob_req)

            blob_token = str(getattr(blob_resp, "token", "") or "").strip()
            create_url = _validate_gcs_upload_url(str(getattr(blob_resp, "create_url", "") or ""))
            if not blob_token:
                raise RuntimeError("Kaggle start_blob_upload returned an empty blob token.")

        upload_res = client.fs_gcs_put(remote_path, create_url)
        if not isinstance(upload_res, dict) or not upload_res.get("ok"):
            detail = _redact_gcs_secrets(
                str(upload_res),
                create_url=create_url,
                blob_token=blob_token,
            )
            raise RuntimeError(f"Worker GCS upload failed for {remote_path!r}: {detail}")

        exists = False
        try:
            with protect_stdout():
                api.dataset_list_files(ds_ref)
            exists = True
        except Exception:
            exists = False

        with protect_stdout(), api.build_kaggle_client() as kaggle:
            new_file = ApiDatasetNewFile()
            new_file.token = blob_token

            if exists:
                body = ApiCreateDatasetVersionRequestBody()
                body.version_notes = version_notes or f"Uploaded {file_name}"
                body.delete_old_versions = False
                body.files = [new_file]

                ver_req = ApiCreateDatasetVersionRequest()
                ver_req.owner_slug = owner
                ver_req.dataset_slug = slug
                ver_req.body = body
                ds_resp = kaggle.datasets.dataset_api_client.create_dataset_version(ver_req)
                created_new = False
            else:
                create_req = ApiCreateDatasetRequest()
                create_req.owner_slug = owner
                create_req.slug = slug
                create_req.title = ds_title
                create_req.license_name = "CC0-1.0"
                create_req.is_private = not bool(public)
                create_req.files = [new_file]
                ds_resp = kaggle.datasets.dataset_api_client.create_dataset(create_req)
                created_new = True

        resp_err = getattr(ds_resp, "error", None)
        if resp_err:
            raise RuntimeError(f"Kaggle dataset finalization failed for {ds_ref}: {resp_err}")

        url = str(getattr(ds_resp, "url", "") or f"https://www.kaggle.com/datasets/{ds_ref}")
        return {
            "ok": True,
            "dataset_ref": ds_ref,
            "url": url,
            "created_new": created_new,
            "file_name": file_name,
            "bytes_uploaded": int(upload_res.get("bytes_uploaded", content_length)),
            "sha256": str(upload_res.get("sha256") or ""),
            "public": bool(public),
            "brokered_gcs": True,
        }
    except Exception as exc:
        safe_msg = _redact_gcs_secrets(
            str(exc),
            create_url=create_url,
            blob_token=blob_token,
        )
        if isinstance(exc, ValueError):
            raise ValueError(safe_msg) from None
        raise RuntimeError(safe_msg) from None


# ---------------------------------------------------------------------------
# 3. iroh / dumbpipe Loopback P2P Connector Helper
# ---------------------------------------------------------------------------


def validate_iroh_ticket(ticket: str) -> str:
    """Strictly validate an iroh/dumbpipe ticket to block CLI option and shell injection."""
    if not isinstance(ticket, str):
        raise ValueError("Iroh ticket must be a string.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ticket):
        raise ValueError("Iroh ticket contains forbidden control characters.")
    cleaned = ticket.strip()
    if not cleaned or not _IROH_TICKET_RE.match(cleaned):
        raise ValueError(
            "Invalid iroh ticket format (expected 16-4096 ASCII alphanumeric/'-'/'_' chars, not starting with '-')."
        )
    return cleaned


def locate_dumbpipe_binary() -> str | None:
    """Locate a local `dumbpipe` executable via KGSH_DUMBPIPE_BIN, PATH, cargo, or STATE_DIR."""
    exe_name = "dumbpipe.exe" if os.name == "nt" else "dumbpipe"

    override = (os.environ.get("KGSH_DUMBPIPE_BIN") or "").strip()
    if override:
        p = Path(override).expanduser()
        if p.is_file():
            return str(p.resolve())

    on_path = shutil.which("dumbpipe")
    if on_path:
        return on_path

    candidates = [
        Path.home() / ".cargo" / "bin" / exe_name,
        STATE_DIR / "bin" / exe_name,
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand.resolve())
    return None


def _pick_loopback_port(local_port: int = 0) -> int:
    if isinstance(local_port, bool) or not isinstance(local_port, int):
        raise ValueError("local_port must be an integer.")
    if local_port != 0:
        if not (1024 <= local_port <= 65535):
            raise ValueError("local_port must be 0 (auto) or in range 1024..65535.")
        return local_port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _can_connect_loopback(port: int, timeout: float = 0.1) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass
class IrohForwardHandle:
    """Managed loopback `127.0.0.1` TCP forwarder backed by `dumbpipe connect-tcp`."""

    local_host: str
    local_port: int
    process: subprocess.Popen[bytes]
    ticket_prefix: str = ""
    _stopped: bool = False

    @property
    def base_url(self) -> str:
        return f"http://{self.local_host}:{self.local_port}"

    def is_running(self) -> bool:
        return not self._stopped and self.process.poll() is None

    def stop(self, timeout: float = 3.0) -> None:
        if self._stopped:
            return
        self._stopped = True
        proc = self.process
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=max(0.2, float(timeout)))
                except subprocess.TimeoutExpired:
                    proc.kill()
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=1.0)
        finally:
            for stream in (proc.stdout, proc.stderr, proc.stdin):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            with _HANDLE_LOCK:
                with contextlib.suppress(ValueError):
                    _ALL_IROH_HANDLES.remove(self)

    def __enter__(self) -> IrohForwardHandle:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def _cleanup_all_iroh_handles() -> None:
    with _HANDLE_LOCK:
        handles = list(_ALL_IROH_HANDLES)
        _ALL_IROH_HANDLES.clear()
        _SLOT_IROH_HANDLES.clear()
    for handle in handles:
        with contextlib.suppress(Exception):
            handle.stop(timeout=1.0)


atexit.register(_cleanup_all_iroh_handles)


def register_iroh_forward(slot: str, handle: IrohForwardHandle) -> None:
    """Associate a live `IrohForwardHandle` with `slot`, stopping any prior handle for that slot."""
    s = normalize_slot(slot)
    old: IrohForwardHandle | None = None
    with _HANDLE_LOCK:
        old = _SLOT_IROH_HANDLES.get(s)
        _SLOT_IROH_HANDLES[s] = handle
    if old is not None and old is not handle:
        with contextlib.suppress(Exception):
            old.stop()


def stop_iroh_forward(slot: str) -> bool:
    """Stop and unregister the local iroh forwarder associated with `slot`, if any."""
    s = normalize_slot(slot)
    with _HANDLE_LOCK:
        handle = _SLOT_IROH_HANDLES.pop(s, None)
    if handle is None:
        return False
    handle.stop()
    return True


def start_local_iroh_forward(
    ticket: str,
    local_port: int = 0,
    *,
    binary: str | None = None,
    startup_timeout_sec: float = 1.5,
) -> IrohForwardHandle:
    """Spawn a strict loopback `127.0.0.1` `dumbpipe connect-tcp` forwarder for `ticket`."""
    validated_ticket = validate_iroh_ticket(ticket)
    bin_path = binary or locate_dumbpipe_binary()
    if not bin_path:
        raise FileNotFoundError(
            "Could not locate `dumbpipe` binary for iroh P2P transport. "
            "Install via `cargo install dumbpipe` or set KGSH_DUMBPIPE_BIN."
        )

    port = _pick_loopback_port(local_port)
    argv = [
        str(bin_path),
        "connect-tcp",
        "--addr",
        f"127.0.0.1:{port}",
        validated_ticket,
    ]
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )

    deadline = time.monotonic() + max(0.05, float(startup_timeout_sec))
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            err_raw = b""
            if proc.stderr is not None:
                with contextlib.suppress(OSError):
                    err_raw = proc.stderr.read() or b""
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            err_txt = err_raw.decode("utf-8", errors="replace").replace(validated_ticket, "***")
            raise RuntimeError(
                f"dumbpipe exited immediately (code={rc}) while binding 127.0.0.1:{port}: {err_txt.strip()[:240]}"
            )
        if _can_connect_loopback(port, timeout=0.05):
            break
        time.sleep(0.05)

    handle = IrohForwardHandle(
        local_host="127.0.0.1",
        local_port=port,
        process=proc,
        ticket_prefix=f"{validated_ticket[:8]}...",
    )
    with _HANDLE_LOCK:
        _ALL_IROH_HANDLES.append(handle)
    return handle
