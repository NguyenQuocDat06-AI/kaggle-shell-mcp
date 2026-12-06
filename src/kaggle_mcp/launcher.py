"""Kaggle API orchestration: multi-slot kernel bootstrap, accelerator & model mounts, output pull."""

from __future__ import annotations

import base64
import contextlib
import json
import random
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .accelerators import resolve_accelerator
from .activity import record_local_activity
from .attach import redact_proxy_url
from .config import (
    STATE_DIR,
    ActiveSession,
    Settings,
    clear_active_session,
    configure_kaggle_env,
    ensure_secure_state_dir,
    load_active_session,
    normalize_slot,
    save_active_session,
)

TERMINAL_KERNEL_STATUSES = {
    "COMPLETE",
    "ERROR",
    "CANCELLED",
    "CANCEL_ACKNOWLEDGED",
    "CANCEL_REQUESTED",
}
VALID_TRANSPORTS = frozenset({"auto", "direct", "cloudflare", "tailscale", "iroh"})
MAX_QUEUE_RETRIES = 3
_EMPTY_NOTEBOOK_JSON = json.dumps(
    {"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5},
    separators=(",", ":"),
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_KGAT_RE = re.compile(r"KGAT_[A-Za-z0-9_\-]+")


def resolve_transport(transport: str | None, settings: Settings) -> str:
    """Resolve `transport` (`auto|direct|cloudflare|tailscale|iroh`) using `KGSH_TRANSPORT` fallback."""
    raw = (transport or "auto").strip().lower()
    if raw in {"", "auto"}:
        cfg_default = (getattr(settings, "default_transport", "") or "").strip().lower()
        if cfg_default and cfg_default != "auto":
            if cfg_default not in VALID_TRANSPORTS:
                raise ValueError(
                    f"Unsupported KGSH_TRANSPORT={cfg_default!r}. "
                    "Choose from: auto, direct, cloudflare, tailscale, iroh."
                )
            return cfg_default
        return "cloudflare"
    if raw not in VALID_TRANSPORTS:
        raise ValueError(
            f"Unsupported transport {transport!r}. "
            "Choose from: auto, direct, cloudflare, tailscale, iroh."
        )
    return raw


def _clamp_queue_retries(queue_retries: int) -> int:
    """Hard-cap queue auto-retries to [0, MAX_QUEUE_RETRIES] to prevent Kaggle API spam."""
    try:
        val = int(queue_retries or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(MAX_QUEUE_RETRIES, val))


def _extract_op_field(obj: Any, *names: str) -> Any:
    """Read a field from a dict or protobuf/KaggleObject response regardless of camelCase/snake_case."""
    if obj is None:
        return None
    for name in names:
        if isinstance(obj, dict):
            val = obj.get(name)
        else:
            val = getattr(obj, name, None)
        if val not in (None, ""):
            return val
    return None


def _cancel_kernel_session_api(api: Any, kernel_session_id: int) -> None:
    """Cancel an interactive Kaggle Kernel Session via kagglesdk without deleting the kernel."""
    from kagglesdk.kernels.types.kernels_api_service import ApiCancelKernelSessionRequest

    req = ApiCancelKernelSessionRequest()
    req.kernel_session_id = int(kernel_session_id)
    with protect_stdout(), api.build_kaggle_client() as kaggle:
        kaggle.kernels.kernels_api_client.cancel_kernel_session(req)


def _fetch_sealed_handshake_from_sse(
    api: Any,
    kernel_ref: str,
    version_number: int | None,
    worker_token: str,
    session_id: str,
    *,
    wait_sec: float = 4.0,
) -> dict[str, Any] | None:
    """Read Host SSE logs (`kernels_logs_stream`) and open the newest sealed `[kgsh-hs1]` frame."""
    from .batch import collect_stream_window
    from .p2p import open_handshake_payload

    base_ref = strip_kernel_version(kernel_ref)
    ver_ref = f"{base_ref}/{version_number}" if version_number else base_ref
    try:
        with protect_stdout():
            gen = api.kernels_logs_stream(ver_ref)
            raw_log, _eof = collect_stream_window(gen, wait_sec=wait_sec)
        if not raw_log:
            return None
        return open_handshake_payload(
            worker_token,
            raw_log,
            expected_session_id=session_id,
        )
    except Exception:
        return None


def strip_kernel_version(kernel_ref: str) -> str:
    """Convert `owner/slug/12` -> `owner/slug` for APIs like `kernels_delete` & `kernels_output`."""
    parts = [p for p in str(kernel_ref or "").strip().split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return str(kernel_ref or "").strip()


@contextlib.contextmanager
def protect_stdout():
    """Redirect stdout to stderr during Kaggle SDK calls so MCP stdio stays clean."""
    with contextlib.redirect_stdout(sys.stderr):
        yield


def get_kaggle_api(settings: Settings):
    configure_kaggle_env(settings.kaggle_username, settings.kaggle_secret)
    with protect_stdout():
        from kaggle.api.kaggle_api_extended import KaggleApi

        api = KaggleApi()
        api.authenticate()
        return api


def normalize_str_list(val: str | list[str] | None) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        return [s.strip() for s in val.split(",") if s.strip()]
    return [str(s).strip() for s in val if str(s).strip()]


def validate_push_response(push_resp: Any) -> int | None:
    """Validate ApiSaveKernelResponse for errors or invalid dataset/competition/model sources."""
    push_err = getattr(push_resp, "error", None)
    if push_err:
        raise RuntimeError(f"Kaggle kernels_push failed: {push_err}")

    bad_comp = getattr(push_resp, "invalid_competition_sources", None) or []
    bad_ds = getattr(push_resp, "invalid_dataset_sources", None) or []
    bad_mdl = getattr(push_resp, "invalid_model_sources", None) or []
    bad_krn = getattr(push_resp, "invalid_kernel_sources", None) or []

    problems: list[str] = []
    if bad_comp:
        problems.append(
            f"invalid_competition_sources={bad_comp} (check slug & accept competition rules on kaggle.com)"
        )
    if bad_ds:
        problems.append(f"invalid_dataset_sources={bad_ds}")
    if bad_mdl:
        problems.append(f"invalid_model_sources={bad_mdl}")
    if bad_krn:
        problems.append(f"invalid_kernel_sources={bad_krn}")

    if problems:
        raise RuntimeError("Kaggle rejected attached sources: " + "; ".join(problems))

    ver = getattr(push_resp, "version_number", None)
    return int(ver) if ver is not None else None


def _parse_nested_rpc_error(exc: Exception) -> tuple[list[int], list[str], list[str], str]:
    """Extract nested Google RPC JSON codes, statuses, and messages from Kaggle SDK exceptions."""
    raw_parts: list[str] = []
    for candidate in (
        str(exc),
        getattr(exc, "body", None),
        getattr(getattr(exc, "response", None), "text", None),
    ):
        if isinstance(candidate, bytes):
            text = candidate.decode("utf-8", errors="replace").strip()
        elif isinstance(candidate, str):
            text = candidate.strip()
        else:
            text = ""
        if text and text not in raw_parts:
            raw_parts.append(text)

    codes: list[int] = []
    statuses: list[str] = []
    messages: list[str] = []

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            code_val = obj.get("code")
            if isinstance(code_val, int):
                codes.append(code_val)
            elif isinstance(code_val, str) and code_val.isdigit():
                codes.append(int(code_val))
            status_val = obj.get("status")
            if isinstance(status_val, str) and status_val.strip():
                statuses.append(status_val.strip().upper())
            msg_val = obj.get("message")
            if isinstance(msg_val, str) and msg_val.strip():
                messages.append(msg_val.strip())
                # Some Google RPC payloads embed a JSON string inside `message`
                if "{" in msg_val and "}" in msg_val:
                    _try_parse_json(msg_val)
            for key in ("error", "errors", "details"):
                if key in obj:
                    _walk(obj[key])
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    def _try_parse_json(blob: str) -> None:
        s = blob.strip()
        parsed_any = False
        if s.startswith(("{", "[")):
            try:
                _walk(json.loads(s))
                parsed_any = True
            except Exception:
                pass
        if not parsed_any:
            start = s.find("{")
            end = s.rfind("}")
            if start != -1 and end > start:
                try:
                    _walk(json.loads(s[start : end + 1]))
                except Exception:
                    pass

    for part in raw_parts:
        _try_parse_json(part)

    combined = " | ".join(raw_parts + statuses + messages)
    return codes, statuses, messages, combined


def get_kernel_status(api: Any, kernel_ref: str) -> dict[str, str]:
    """Return normalized {'status': ..., 'failure_message': ...} for a Kaggle kernel."""
    try:
        with protect_stdout():
            resp = api.kernels_status(strip_kernel_version(kernel_ref))
        raw_status = getattr(resp, "status", resp)
        name = getattr(raw_status, "name", str(raw_status)).split(".")[-1].upper()
        failure = getattr(resp, "failure_message", "") or ""
        return {"status": name, "failure_message": str(failure)}
    except Exception as exc:
        msg = str(exc)
        codes, statuses, messages, combined = _parse_nested_rpc_error(exc)
        low = combined.lower()
        if (
            "404" in combined
            or 404 in codes
            or 5 in codes
            or "NOT_FOUND" in statuses
            or "notfound" in low
            or "not found" in low
            or "cannot access kernel" in low
            or ("kernels.get" in low and "denied" in low)
        ):
            return {"status": "NOT_CREATED_YET", "failure_message": ""}
        best_msg = messages[-1] if messages else msg
        return {"status": "UNKNOWN", "failure_message": best_msg}


def wait_for_kernel_terminal(api: Any, kernel_ref: str, timeout_sec: float = 60.0) -> str:
    """Poll Kaggle API until kernel reaches a terminal state (e.g. COMPLETE after /shutdown)."""
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    last_status = "UNKNOWN"
    base_ref = strip_kernel_version(kernel_ref)
    while time.monotonic() < deadline:
        info = get_kernel_status(api, base_ref)
        last_status = info["status"]
        if last_status in TERMINAL_KERNEL_STATUSES or last_status == "NOT_CREATED_YET":
            return last_status
        time.sleep(3.0)
    return last_status


def ensure_state_dataset(api: Any, settings: Settings, slot: str = "1") -> str:
    """Ensure private handshake dataset <user>/kaggle-mcp-state[-<slot>] exists."""
    ds_ref = settings.state_dataset_ref_for_slot(slot)
    ds_slug = settings.state_dataset_slug_for_slot(slot)
    try:
        with protect_stdout():
            api.dataset_list_files(ds_ref)
        return ds_ref
    except Exception:
        pass

    with tempfile.TemporaryDirectory(prefix=f"kaggle_mcp_init_ds_{normalize_slot(slot)}_") as tmp:
        tmp_p = Path(tmp)
        meta = {
            "title": ds_slug,
            "id": ds_ref,
            "licenses": [{"name": "CC0-1.0"}],
        }
        (tmp_p / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        init_state = {"session_id": "init", "slot": normalize_slot(slot), "status": "initialized", "updated_at": time.time()}
        (tmp_p / "state.json").write_text(json.dumps(init_state, indent=2), encoding="utf-8")

        with protect_stdout():
            api.dataset_create_new(
                folder=str(tmp_p),
                public=False,
                quiet=True,
                convert_to_csv=False,
                dir_mode="skip",
            )
    time.sleep(4.0)
    return ds_ref


def fetch_remote_state(api: Any, settings: Settings, slot: str = "1") -> dict[str, Any] | None:
    """Download and parse state.json from the slot's private handshake dataset."""
    ds_ref = settings.state_dataset_ref_for_slot(slot)
    try:
        with tempfile.TemporaryDirectory(prefix=f"kaggle_mcp_state_{normalize_slot(slot)}_") as tmp:
            with protect_stdout():
                api.dataset_download_files(
                    ds_ref,
                    path=tmp,
                    force=True,
                    quiet=True,
                    unzip=True,
                )
            state_file = Path(tmp) / "state.json"
            if state_file.is_file():
                return json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


def probe_worker_ping(base_url: str, expected_session_id: str = "") -> dict[str, Any] | None:
    if not base_url:
        return None
    try:
        from .client import _get_pooled_client

        clean_base = base_url.rstrip("/")
        client = _get_pooled_client(clean_base)
        r = client.get(f"{clean_base}/ping", timeout=6.0)
        if r.status_code == 200:
            data = r.json()
            if not expected_session_id or data.get("session_id") == expected_session_id:
                return data
    except Exception:
        return None
    return None


def build_bootstrap_bundle(
    settings: Settings,
    session_id: str,
    worker_token: str,
    gpu: bool = True,
    idle_timeout_min: int = 0,
    mount_datasets: list[str] | None = None,
    chain_previous_output: bool = False,
    *,
    slot: str = "1",
    accelerator: str | None = None,
    competition: str | list[str] | None = None,
    mount_models: list[str] | None = None,
    transport: str = "cloudflare",
    zero_secret: bool = False,
) -> Path:
    s = normalize_slot(slot)
    acc_spec = resolve_accelerator(accelerator, gpu=gpu)
    kernel_ref = settings.kernel_ref_for_slot(s, mode="live")
    kernel_slug = settings.kernel_slug_for_slot(s, mode="live")
    state_ds_ref = settings.state_dataset_ref_for_slot(s)

    norm_transport = (transport or "cloudflare").strip().lower()
    if norm_transport == "auto":
        norm_transport = "cloudflare"
    if norm_transport not in {"cloudflare", "tailscale", "iroh"}:
        raise ValueError(
            f"Unsupported bootstrap bundle transport {transport!r} (expected cloudflare, tailscale, or iroh)."
        )
    if norm_transport == "tailscale" and not settings.ts_authkey:
        raise ValueError(
            "Transport 'tailscale' requires TS_AUTHKEY to be configured in settings/environment."
        )

    ensure_secure_state_dir(STATE_DIR)
    bundle_dir = STATE_DIR / f"build_bundle_{s}_{session_id[:6]}"
    bundle_dir.mkdir(parents=True, exist_ok=True)

    template_path = Path(__file__).resolve().parent / "remote" / "worker_template.py"
    template_code = template_path.read_text(encoding="utf-8")

    worker_cfg: dict[str, Any] = {
        "session_id": session_id,
        "slot": s,
        "worker_token": worker_token,
        "kaggle_username": settings.kaggle_username,
        "transport": norm_transport,
        "zero_secret": bool(zero_secret),
        "ts_hostname": settings.ts_hostname_for_slot(s),
        "idle_timeout_sec": max(0, int(idle_timeout_min) * 60),
        "max_lifetime_sec": acc_spec.max_lifetime_sec,
        "drain_at_sec": acc_spec.drain_at_sec,
        "rpc_port": 8765,
    }
    if not zero_secret:
        worker_cfg["kaggle_secret"] = settings.kaggle_secret
        worker_cfg["state_dataset_ref"] = state_ds_ref
        worker_cfg["ts_authkey"] = settings.ts_authkey
    elif norm_transport == "tailscale":
        worker_cfg["ts_authkey"] = settings.ts_authkey

    b64_cfg = base64.b64encode(json.dumps(worker_cfg).encode("utf-8")).decode("ascii")
    rendered_worker = template_code.replace("__BOOTSTRAP_CONFIG_B64__", b64_cfg)
    (bundle_dir / "bootstrap_worker.py").write_text(rendered_worker, encoding="utf-8")

    comp_list = normalize_str_list(competition)
    ds_list = normalize_str_list(mount_datasets)
    mdl_list = normalize_str_list(mount_models)

    kernel_meta: dict[str, Any] = {
        "id": kernel_ref,
        "title": kernel_slug,
        "code_file": "bootstrap_worker.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": acc_spec.enable_gpu,
        "enable_tpu": acc_spec.enable_tpu,
        "enable_internet": True,
        "dataset_sources": ds_list,
        "competition_sources": comp_list,
        "kernel_sources": [kernel_ref] if chain_previous_output else [],
        "model_sources": mdl_list,
    }
    if acc_spec.machine_shape:
        kernel_meta["machine_shape"] = acc_spec.machine_shape

    (bundle_dir / "kernel-metadata.json").write_text(
        json.dumps(kernel_meta, indent=2),
        encoding="utf-8",
    )
    return bundle_dir


def _emit_progress(
    progress_cb: Callable[[float, float | None, str], None] | None,
    progress: float,
    total: float | None,
    message: str,
) -> None:
    if progress_cb is None:
        return
    with contextlib.suppress(Exception):
        progress_cb(progress, total, message)


def _sanitize_api_error_text(text: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    """Redact proxy URLs, raw HTTP URLs, and KGAT tokens from an API error fragment."""
    cleaned = redact_proxy_url(str(text or ""), extra_secrets=extra_secrets)
    cleaned = _KGAT_RE.sub("***REDACTED***", cleaned)
    cleaned = _URL_RE.sub("[redacted-url]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > 300:
        cleaned = cleaned[:297] + "..."
    return cleaned


def _format_direct_api_error(
    exc: Exception,
    *,
    action: str = "create_kernel_session",
    extra_secrets: tuple[str, ...] = (),
) -> str:
    """Build a concise, redacted error summary from a Kaggle SDK / HTTP exception."""
    codes, statuses, messages, _combined = _parse_nested_rpc_error(exc)
    resp = getattr(exc, "response", None)
    http_status = getattr(resp, "status_code", None)
    reason = str(getattr(resp, "reason", "") or "").strip()

    tags: list[str] = []
    if http_status is not None:
        tags.append(f"HTTP {http_status}")
    elif codes:
        tags.append(f"code {codes[0]}")
    if statuses:
        tags.append(statuses[0])

    # Prefer the innermost human-readable RPC message (skipping raw JSON wrappers)
    detail = ""
    for msg in reversed(messages):
        if not msg.startswith(("{", "[")):
            detail = msg
            break
    if not detail and messages:
        detail = messages[-1]
    if not detail:
        detail = reason or str(exc)

    safe_detail = _sanitize_api_error_text(detail, extra_secrets=extra_secrets)
    prefix = f"Kaggle {action} failed"
    if tags:
        prefix += f" ({' '.join(tags)})"
    if safe_detail:
        return f"{prefix}: {safe_detail}"
    return prefix


def _is_create_session_seedable_error(exc: Exception) -> bool:
    """Return True if a CreateKernelSession error indicates a missing/unseeded kernel slug (403/404)."""
    codes, statuses, _messages, combined = _parse_nested_rpc_error(exc)
    resp = getattr(exc, "response", None)
    http_status = getattr(resp, "status_code", None)
    low = combined.lower()
    if http_status in (403, 404) or 403 in codes or 404 in codes or 7 in codes or 5 in codes:
        return True
    if "PERMISSION_DENIED" in statuses or "NOT_FOUND" in statuses:
        return True
    if "403" in combined or "404" in combined:
        return True
    if "kernelsessions.create" in low and "denied" in low:
        return True
    return "permission_denied" in low or "not_found" in low or "not found" in low


def _ensure_direct_kernel_placeholder(
    api: Any,
    settings: Settings,
    *,
    slug: str,
    title: str,
    kernel_ref: str,
    force_seed: bool = False,
    kaggle_client: Any = None,
) -> bool:
    """Ensure a private zero-GPU placeholder notebook exists for `kernel_ref` via QUICK_SAVE.

    Returns True if a placeholder was newly seeded via `save_kernel(QUICK_SAVE)`, or False if
    the kernel already existed (or status could not be proven missing when `force_seed=False`).
    """
    base_ref = strip_kernel_version(kernel_ref or slug)
    if not force_seed:
        kinfo = get_kernel_status(api, base_ref)
        if kinfo.get("status") != "NOT_CREATED_YET":
            return False

    # Safety guard: only auto-seed managed worker kernels owned by this user
    if not settings.is_ephemeral_managed_kernel(base_ref):
        return False

    from kagglesdk.kernels.types.kernels_api_service import ApiSaveKernelRequest
    from kagglesdk.kernels.types.kernels_enums import KernelExecutionType

    clean_title = (title or slug or "").strip()
    if "/" in clean_title:
        clean_title = clean_title.split("/", 1)[1]
    if len(clean_title) < 5:
        clean_title = base_ref.split("/", 1)[1] if "/" in base_ref else "kaggle-mcp-worker"

    save_req = ApiSaveKernelRequest()
    save_req.slug = base_ref
    save_req.new_title = clean_title
    save_req.text = _EMPTY_NOTEBOOK_JSON
    save_req.language = "python"
    save_req.kernel_type = "notebook"
    save_req.is_private = True
    save_req.enable_gpu = False
    save_req.enable_tpu = False
    save_req.enable_internet = True
    save_req.kernel_execution_type = KernelExecutionType.QUICK_SAVE

    try:
        if kaggle_client is not None:
            with protect_stdout():
                save_resp = kaggle_client.kernels.kernels_api_client.save_kernel(save_req)
        else:
            with protect_stdout(), api.build_kaggle_client() as kaggle:
                save_resp = kaggle.kernels.kernels_api_client.save_kernel(save_req)
    except Exception as exc:
        raise RuntimeError(_format_direct_api_error(exc, action="save_kernel")) from None

    save_err = getattr(save_resp, "error", None)
    if save_err:
        raise RuntimeError(
            f"Kaggle save_kernel failed for {base_ref}: {_sanitize_api_error_text(str(save_err))}"
        )
    return True


def _launch_direct_worker(
    settings: Settings,
    *,
    s: str,
    acc_spec: Any,
    wait_ready_sec: int,
    force_new: bool,
    existing: ActiveSession | None,
    mount_datasets: list[str] | None,
    competition: str | list[str] | None,
    mount_models: list[str] | None,
    spec_hash: str,
    progress_cb: Callable[[float, float | None, str], None] | None,
) -> dict[str, Any]:
    """Boot a fast (~12s) interactive Kaggle Kernel Session via kagglesdk and attach to its Jupyter Proxy."""
    kernel_slug = settings.kernel_slug_for_slot(s, mode="live")
    kernel_ref = settings.kernel_ref_for_slot(s, mode="live")
    ds_list = normalize_str_list(mount_datasets)
    comp_list = normalize_str_list(competition)
    mdl_list = normalize_str_list(mount_models)

    if existing and existing.attached and existing.transport != "direct" and existing.kernel_session_id is None:
        if not force_new and existing.base_url:
            ping = probe_worker_ping(existing.base_url, existing.session_id)
            if ping:
                _emit_progress(
                    progress_cb,
                    100.0,
                    100.0,
                    f"[slot={s}] Reused attached notebook worker ({existing.accelerator})",
                )
                return {
                    "slot": s,
                    "attached": True,
                    "transport": existing.transport or "attached",
                    "reused_existing": True,
                    "session_id": existing.session_id,
                    "kernel_ref": existing.kernel_ref,
                    "accelerator": existing.accelerator,
                    "endpoint": redact_proxy_url(existing.base_url),
                    "uptime_sec": ping.get("uptime_sec"),
                }
        raise RuntimeError(
            f"Slot '{s}' is attached to an interactive Kaggle Notebook ({existing.kernel_ref}). "
            f"Refusing to push a managed worker over an attached slot; call `kaggle_down(slot='{s}')` "
            "to detach first or choose another slot (e.g. slot='2')."
        )

    if existing and existing.transport == "direct" and not force_new and existing.base_url:
        ping = probe_worker_ping(existing.base_url, existing.session_id)
        if ping:
            _emit_progress(
                progress_cb,
                100.0,
                100.0,
                f"[slot={s}] Reused direct interactive worker ({existing.accelerator})",
            )
            return {
                "slot": s,
                "transport": "direct",
                "attached": True,
                "reused_existing": True,
                "session_id": existing.session_id,
                "kernel_ref": existing.kernel_ref,
                "kernel_session_id": existing.kernel_session_id,
                "accelerator": existing.accelerator,
                "spec_hash": existing.spec_hash,
                "endpoint": redact_proxy_url(existing.base_url),
                "uptime_sec": ping.get("uptime_sec"),
            }

    api = get_kaggle_api(settings)

    if existing and existing.kernel_session_id is not None:
        with contextlib.suppress(Exception):
            _cancel_kernel_session_api(api, existing.kernel_session_id)

    warnings: list[str] = []
    if ds_list or comp_list or mdl_list:
        warn_msg = (
            "Kaggle's interactive create_kernel_session API (--transport direct) cannot attach new "
            "datasets/competitions/models dynamically without a pre-saved kernel. "
            "Use `--transport cloudflare` for declarative source mounts, or download data inside the session."
        )
        warnings.append(warn_msg)
        _emit_progress(progress_cb, 5.0, 100.0, f"[slot={s}] Warning: {warn_msg}")

    from kagglesdk.kernels.types.kernels_api_service import ApiCreateKernelSessionRequest

    req = ApiCreateKernelSessionRequest()
    req.slug = kernel_ref
    req.language = "python"
    req.kernel_type = "notebook"
    req.enable_internet = True
    if acc_spec.machine_shape:
        req.machine_shape = acc_spec.machine_shape

    kernel_session_id: int | None = None
    jupyter_url = ""
    total_wait = max(15, int(wait_ready_sec))
    wait_start = time.monotonic()
    deadline = wait_start + total_wait

    try:
        seeded_placeholder = False
        if _ensure_direct_kernel_placeholder(
            api,
            settings,
            slug=kernel_slug,
            title=kernel_slug,
            kernel_ref=kernel_ref,
            force_seed=False,
        ):
            seeded_placeholder = True
            _emit_progress(
                progress_cb,
                8.0,
                100.0,
                f"[slot={s}] Seeded private placeholder notebook {kernel_ref} via QUICK_SAVE (0 GPU)",
            )

        _emit_progress(
            progress_cb,
            10.0,
            100.0,
            f"[slot={s}] Requesting direct interactive session {kernel_ref} ({acc_spec.label})",
        )
        record_local_activity(
            s,
            "mcp",
            "boot_start",
            f"Provisioning direct session slot '{s}' ({acc_spec.label}) -> {kernel_ref}",
        )

        with protect_stdout(), api.build_kaggle_client() as kaggle:
            try:
                op = kaggle.kernels.kernels_api_client.create_kernel_session(req)
            except Exception as create_exc:
                if not seeded_placeholder and _is_create_session_seedable_error(create_exc):
                    _emit_progress(
                        progress_cb,
                        12.0,
                        100.0,
                        f"[slot={s}] Direct session returned 403/404; seeding placeholder {kernel_ref} via QUICK_SAVE and retrying once",
                    )
                    seeded_placeholder = _ensure_direct_kernel_placeholder(
                        api,
                        settings,
                        slug=kernel_slug,
                        title=kernel_slug,
                        kernel_ref=kernel_ref,
                        force_seed=True,
                        kaggle_client=kaggle,
                    )
                    if not seeded_placeholder:
                        raise RuntimeError(
                            _format_direct_api_error(create_exc, action="create_kernel_session")
                        ) from None
                    try:
                        op = kaggle.kernels.kernels_api_client.create_kernel_session(req)
                    except Exception as retry_exc:
                        raise RuntimeError(
                            _format_direct_api_error(retry_exc, action="create_kernel_session")
                        ) from None
                else:
                    raise RuntimeError(
                        _format_direct_api_error(create_exc, action="create_kernel_session")
                    ) from None
            raw_ksid = _extract_op_field(getattr(op, "metadata", None), "kernelSessionId", "kernel_session_id")
            if raw_ksid is not None:
                kernel_session_id = int(raw_ksid)

            op_name = str(getattr(op, "name", "") or "").strip()
            while not bool(getattr(op, "done", False)):
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for direct Kaggle kernel session ({kernel_ref}) after {total_wait}s."
                    )
                if not op_name:
                    raise RuntimeError("Kaggle create_kernel_session returned an incomplete operation without a name.")
                elapsed = max(0.0, time.monotonic() - wait_start)
                pct = min(75.0, round(15.0 + 60.0 * (elapsed / total_wait), 1))
                _emit_progress(
                    progress_cb,
                    pct,
                    100.0,
                    f"[slot={s}] Provisioning direct interactive VM ({int(elapsed)}s/{total_wait}s)",
                )
                time.sleep(1.5)
                op = kaggle.common.operations_client.get_operation(name=op_name)
                raw_ksid = _extract_op_field(
                    getattr(op, "metadata", None), "kernelSessionId", "kernel_session_id"
                )
                if raw_ksid is not None:
                    kernel_session_id = int(raw_ksid)

        op_err = getattr(op, "error", None)
        if op_err:
            err_msg = _extract_op_field(op_err, "message") or str(op_err)
            raise RuntimeError(f"Direct Kaggle session creation failed: {err_msg}")

        resp_obj = getattr(op, "response", None)
        if kernel_session_id is None:
            raw_ksid = _extract_op_field(resp_obj, "kernelSessionId", "kernel_session_id")
            if raw_ksid is not None:
                kernel_session_id = int(raw_ksid)

        jupyter_url = str(_extract_op_field(resp_obj, "jupyterUrl", "jupyter_url") or "").strip()
        if not jupyter_url:
            raise RuntimeError(
                f"Kaggle create_kernel_session completed for {kernel_ref} without returning a jupyterUrl."
            )

        _emit_progress(
            progress_cb,
            80.0,
            100.0,
            f"[slot={s}] Direct interactive VM ready (session_id={kernel_session_id}); attaching daemon",
        )

        # Lazy import to avoid circular dependencies with attach.py
        from . import attach

        attach_res = attach.attach_session(jupyter_url, slot=s, force=True, caller="mcp")

        saved = load_active_session(s)
        if saved is None:
            raise RuntimeError(f"Direct attach did not persist ActiveSession for slot '{s}'.")

        detected_acc = str(saved.accelerator or "").strip()
        final_acc = (
            acc_spec.label
            if detected_acc in {"", "Attached", "CPU (Attached)"} and acc_spec.machine_shape
            else (detected_acc or acc_spec.label)
        )
        saved.kernel_session_id = kernel_session_id
        saved.transport = "direct"
        saved.spec_hash = spec_hash
        saved.kernel_ref = kernel_ref
        saved.accelerator = final_acc
        saved.competition = ",".join(comp_list)
        saved.attached = True
        save_active_session(saved, slot=s)

        redacted_ep = redact_proxy_url(saved.base_url, extra_secrets=(jupyter_url,))
        record_local_activity(
            s,
            "mcp",
            "boot_ready",
            f"Slot '{s}' LIVE via direct ({final_acc})",
            detail=redacted_ep,
        )
        _emit_progress(
            progress_cb,
            100.0,
            100.0,
            f"[slot={s}] Direct worker LIVE ({final_acc})",
        )
        out: dict[str, Any] = {
            "slot": s,
            "transport": "direct",
            "attached": True,
            "reused_existing": False,
            "session_id": saved.session_id,
            "kernel_ref": kernel_ref,
            "kernel_session_id": kernel_session_id,
            "accelerator": final_acc,
            "spec_hash": spec_hash,
            "endpoint": redacted_ep,
            "gpus": attach_res.get("gpus", []),
            "uptime_sec": attach_res.get("uptime_sec"),
        }
        if warnings:
            out["warnings"] = warnings
        return out
    except Exception as exc:
        if kernel_session_id is not None:
            with contextlib.suppress(Exception):
                _cancel_kernel_session_api(api, kernel_session_id)
        extra_sec = (jupyter_url,) if jupyter_url else ()
        if getattr(exc, "response", None) is not None:
            safe_msg = _format_direct_api_error(exc, action="direct_session", extra_secrets=extra_sec)
        else:
            safe_msg = _KGAT_RE.sub("***REDACTED***", redact_proxy_url(str(exc), extra_secrets=extra_sec))
        record_local_activity(
            s,
            "mcp",
            "boot_error",
            f"Direct session failed for slot '{s}' ({kernel_ref})",
            detail=safe_msg,
        )
        if isinstance(exc, TimeoutError):
            raise TimeoutError(safe_msg) from None
        if isinstance(exc, ValueError):
            raise ValueError(safe_msg) from None
        raise RuntimeError(safe_msg) from None


def launch_worker(
    settings: Settings,
    gpu: bool = True,
    idle_timeout_min: int = 0,
    mount_datasets: list[str] | None = None,
    chain_previous_output: bool = False,
    wait_ready_sec: int = 240,
    force_new: bool = False,
    *,
    slot: str = "1",
    accelerator: str | None = None,
    competition: str | list[str] | None = None,
    mount_models: list[str] | None = None,
    progress_cb: Callable[[float, float | None, str], None] | None = None,
    transport: str = "auto",
    queue_timeout_sec: int = 0,
    queue_retries: int = 0,
    spec_hash: str = "",
    zero_secret: bool = False,
) -> dict[str, Any]:
    """Start or reuse a Kaggle worker in `slot` (supports direct, cloudflare, tailscale, and iroh transports)."""
    s = normalize_slot(slot)
    acc_spec = resolve_accelerator(accelerator, gpu=gpu)
    norm_transport = resolve_transport(transport, settings)
    existing = load_active_session(s)

    if norm_transport == "direct":
        return _launch_direct_worker(
            settings,
            s=s,
            acc_spec=acc_spec,
            wait_ready_sec=wait_ready_sec,
            force_new=force_new,
            existing=existing,
            mount_datasets=mount_datasets,
            competition=competition,
            mount_models=mount_models,
            spec_hash=spec_hash,
            progress_cb=progress_cb,
        )

    kernel_ref = settings.kernel_ref_for_slot(s, mode="live")
    base_kref = strip_kernel_version(kernel_ref)
    state_ds_ref = settings.state_dataset_ref_for_slot(s)
    comp_list = normalize_str_list(competition)

    if existing and existing.attached and existing.transport != "direct" and existing.kernel_session_id is None:
        if not force_new and existing.base_url:
            ping = probe_worker_ping(existing.base_url, existing.session_id)
            if ping:
                _emit_progress(
                    progress_cb,
                    100.0,
                    100.0,
                    f"[slot={s}] Reused attached notebook worker ({existing.accelerator})",
                )
                return {
                    "slot": s,
                    "attached": True,
                    "transport": existing.transport or "attached",
                    "reused_existing": True,
                    "session_id": existing.session_id,
                    "kernel_ref": existing.kernel_ref,
                    "accelerator": existing.accelerator,
                    "endpoint": redact_proxy_url(existing.base_url),
                    "uptime_sec": ping.get("uptime_sec"),
                }
        raise RuntimeError(
            f"Slot '{s}' is attached to an interactive Kaggle Notebook ({existing.kernel_ref}). "
            f"Refusing to push a managed worker over an attached slot; call `kaggle_down(slot='{s}')` "
            "to detach first or choose another slot (e.g. slot='2')."
        )

    if norm_transport == "tailscale" and not settings.ts_authkey:
        raise ValueError(
            "Transport 'tailscale' requires TS_AUTHKEY to be configured in settings/environment."
        )

    api = get_kaggle_api(settings)

    session_id = ""
    worker_token = ""
    version_number: int | None = None
    created_at = time.time()
    resumed_provisioning = False
    effective_zero_secret = bool(zero_secret)

    if existing and existing.mode == "live" and not force_new:
        if existing.base_url:
            ping = probe_worker_ping(existing.base_url, existing.session_id)
            if ping:
                _emit_progress(
                    progress_cb,
                    100.0,
                    100.0,
                    f"[slot={s}] Reused live worker ({existing.accelerator})",
                )
                return {
                    "slot": s,
                    "reused_existing": True,
                    "transport": existing.transport or norm_transport,
                    "session_id": existing.session_id,
                    "kernel_ref": existing.kernel_ref,
                    "accelerator": existing.accelerator,
                    "spec_hash": existing.spec_hash,
                    "endpoint": redact_proxy_url(existing.base_url),
                    "uptime_sec": ping.get("uptime_sec"),
                }
        elif existing.worker_token and (time.time() - existing.created_at) < 900:
            # Resume waiting for an already-pushed provisioning kernel instead of pushing a duplicate version
            kinfo = get_kernel_status(api, existing.kernel_ref or kernel_ref)
            if kinfo["status"] in {"QUEUED", "RUNNING"}:
                session_id = existing.session_id
                worker_token = existing.worker_token
                version_number = existing.version_number
                created_at = existing.created_at
                resumed_provisioning = True
                if existing.transport in {"cloudflare", "tailscale", "iroh"}:
                    norm_transport = existing.transport
                if not existing.state_dataset_ref:
                    effective_zero_secret = True
                _emit_progress(
                    progress_cb,
                    20.0,
                    100.0,
                    f"[slot={s}] Resuming wait for provisioning kernel {kernel_ref} ({kinfo['status']})",
                )

    if not resumed_provisioning and existing and existing.kernel_session_id is not None:
        with contextlib.suppress(Exception):
            _cancel_kernel_session_api(api, existing.kernel_session_id)

    def _push_bootstrap_once(cur_session_id: str, cur_worker_token: str, cur_created_at: float) -> int | None:
        if not effective_zero_secret:
            ensure_state_dataset(api, settings, slot=s)

        bundle_dir = build_bootstrap_bundle(
            settings=settings,
            session_id=cur_session_id,
            worker_token=cur_worker_token,
            gpu=gpu,
            idle_timeout_min=idle_timeout_min,
            mount_datasets=mount_datasets,
            chain_previous_output=chain_previous_output,
            slot=s,
            accelerator=accelerator,
            competition=comp_list,
            mount_models=mount_models,
            transport=norm_transport,
            zero_secret=effective_zero_secret,
        )
        try:
            record_local_activity(
                s,
                "mcp",
                "boot_start",
                f"Provisioning slot '{s}' ({acc_spec.label}, transport={norm_transport}) -> {kernel_ref}",
            )
            with protect_stdout():
                push_resp = api.kernels_push(
                    str(bundle_dir),
                    acc=acc_spec.machine_shape,
                )
            ver = validate_push_response(push_resp)
        finally:
            # Never leave rendered bootstrap_worker.py containing credentials on local disk
            shutil.rmtree(bundle_dir, ignore_errors=True)

        # Persist worker_token immediately after push so SSH drops or 60s MCP timeouts never orphan the VM
        provisioning_sess = ActiveSession(
            session_id=cur_session_id,
            worker_token=cur_worker_token,
            kernel_ref=kernel_ref,
            state_dataset_ref="" if effective_zero_secret else state_ds_ref,
            created_at=cur_created_at,
            idle_timeout_min=idle_timeout_min,
            slot=s,
            mode="live",
            accelerator=acc_spec.label,
            version_number=ver,
            competition=",".join(comp_list),
            enable_internet=True,
            status="provisioning",
            transport=norm_transport,
            spec_hash=spec_hash,
        )
        save_active_session(provisioning_sess, slot=s)
        return ver

    if not resumed_provisioning:
        _emit_progress(
            progress_cb,
            5.0,
            100.0,
            (
                f"[slot={s}] Pushing {kernel_ref} ({acc_spec.label}, transport={norm_transport}, zero-secret)"
                if effective_zero_secret
                else f"[slot={s}] Ensuring handshake dataset & pushing {kernel_ref} ({acc_spec.label})"
            ),
        )
        session_id = secrets.token_hex(12)
        worker_token = secrets.token_hex(32)
        created_at = time.time()
        version_number = _push_bootstrap_once(session_id, worker_token, created_at)
        _emit_progress(
            progress_cb,
            15.0,
            100.0,
            f"[slot={s}] Pushed {kernel_ref} v{version_number}; waiting for Kaggle VM ({norm_transport})",
        )

    total_wait = max(30, int(wait_ready_sec))
    wait_start = time.monotonic()
    deadline = wait_start + total_wait
    last_kstatus = "PUSHED"

    max_queue_retries = _clamp_queue_retries(queue_retries)
    queue_timeout = max(0, int(queue_timeout_sec or 0))
    queued_since: float | None = None
    queue_retries_used = 0

    while time.monotonic() < deadline:
        time.sleep(6.0)
        kinfo = get_kernel_status(api, kernel_ref)
        last_kstatus = kinfo["status"]
        now_mono = time.monotonic()
        elapsed = max(0.0, now_mono - wait_start)
        pct = min(95.0, round(20.0 + 75.0 * (elapsed / total_wait), 1))
        _emit_progress(
            progress_cb,
            pct,
            100.0,
            f"[slot={s}] Kernel status={last_kstatus} ({int(elapsed)}s/{total_wait}s)",
        )

        if last_kstatus in {"ERROR", "CANCELLED", "CANCEL_ACKNOWLEDGED"}:
            clear_active_session(s)
            record_local_activity(
                s,
                "mcp",
                "boot_error",
                f"Kernel {kernel_ref} entered {last_kstatus}",
                detail=kinfo.get("failure_message", ""),
            )
            raise RuntimeError(
                f"Kaggle kernel ({kernel_ref}) entered {last_kstatus}: "
                f"{kinfo.get('failure_message') or 'check Kaggle logs (note: some competition GPUs force enable_internet=false; use kaggle_batch_run for offline GPUs)'}"
            )

        # Smart Queue Watchdog (Issue #1): auto-cancel & re-push strictly QUEUED ephemeral kernels
        if last_kstatus == "QUEUED":
            if queued_since is None:
                queued_since = now_mono
            queued_elapsed = now_mono - queued_since
            if (
                queue_timeout > 0
                and max_queue_retries > 0
                and queue_retries_used < max_queue_retries
                and queued_elapsed >= queue_timeout
                and settings.is_ephemeral_managed_kernel(base_kref)
            ):
                # Re-confirm kernel is STILL strictly QUEUED right before deleting to prevent racing RUNNING
                recheck = get_kernel_status(api, kernel_ref)
                if recheck["status"] == "QUEUED":
                    queue_retries_used += 1
                    _emit_progress(
                        progress_cb,
                        min(90.0, pct),
                        100.0,
                        (
                            f"[slot={s}] Kernel stuck QUEUED for {int(queued_elapsed)}s; "
                            f"cancelling & re-pushing (retry {queue_retries_used}/{max_queue_retries})"
                        ),
                    )
                    record_local_activity(
                        s,
                        "mcp",
                        "queue_retry",
                        f"Cancelled stuck QUEUED {base_kref} after {int(queued_elapsed)}s (retry {queue_retries_used}/{max_queue_retries})",
                    )
                    with protect_stdout():
                        api.kernels_delete(base_kref, no_confirm=True)
                    backoff = min(15.0, 2.0 * (2 ** (queue_retries_used - 1))) + random.uniform(0.25, 1.25)
                    time.sleep(backoff)
                    session_id = secrets.token_hex(12)
                    worker_token = secrets.token_hex(32)
                    created_at = time.time()
                    resumed_provisioning = False
                    version_number = _push_bootstrap_once(session_id, worker_token, created_at)
                    queued_since = None
                    wait_start = time.monotonic()
                    deadline = wait_start + total_wait
                    continue
                last_kstatus = recheck["status"]
                queued_since = None
        else:
            queued_since = None

        rstate: dict[str, Any] | None = None
        if effective_zero_secret:
            rstate = _fetch_sealed_handshake_from_sse(
                api,
                kernel_ref,
                version_number,
                worker_token,
                session_id,
            )
        else:
            rstate = fetch_remote_state(api, settings, slot=s)
            if (not rstate or rstate.get("session_id") != session_id) and norm_transport == "iroh":
                rstate = _fetch_sealed_handshake_from_sse(
                    api,
                    kernel_ref,
                    version_number,
                    worker_token,
                    session_id,
                )

        if not rstate or rstate.get("session_id") != session_id:
            continue

        if norm_transport == "iroh":
            iroh_ticket = str(rstate.get("iroh_ticket") or "").strip()
            if not iroh_ticket:
                continue
            from . import p2p

            handle = p2p.start_local_iroh_forward(iroh_ticket, local_port=0)
            ping = probe_worker_ping(handle.base_url, session_id)
            if not ping:
                handle.stop()
                continue
            p2p.register_iroh_forward(s, handle)
            active = ActiveSession(
                session_id=session_id,
                worker_token=worker_token,
                kernel_ref=kernel_ref,
                state_dataset_ref="" if effective_zero_secret else state_ds_ref,
                tunnel_url=handle.base_url,
                ts_url="",
                created_at=created_at,
                idle_timeout_min=idle_timeout_min,
                slot=s,
                mode="live",
                accelerator=acc_spec.label,
                version_number=version_number,
                competition=",".join(comp_list),
                enable_internet=True,
                status="ready",
                transport="iroh",
                spec_hash=spec_hash,
            )
            save_active_session(active, slot=s)
            record_local_activity(
                s,
                "mcp",
                "boot_ready",
                f"Slot '{s}' LIVE via iroh ({acc_spec.label})",
                detail=active.base_url,
            )
            _emit_progress(
                progress_cb,
                100.0,
                100.0,
                f"[slot={s}] Worker LIVE via iroh ({acc_spec.label})",
            )
            return {
                "slot": s,
                "transport": "iroh",
                "zero_secret": effective_zero_secret,
                "reused_existing": resumed_provisioning,
                "session_id": session_id,
                "kernel_ref": kernel_ref,
                "version_number": version_number,
                "accelerator": acc_spec.label,
                "spec_hash": spec_hash,
                "kernel_status": last_kstatus,
                "endpoint": active.base_url,
                "gpus": rstate.get("gpus", []),
                "max_session_hours": round(acc_spec.max_lifetime_sec / 3600, 2),
                "idle_timeout_min": idle_timeout_min,
                "queue_retries_used": queue_retries_used,
            }

        ts_url = (rstate.get("ts_url") or "").strip()
        tunnel_url = (rstate.get("tunnel_url") or "").strip()
        if norm_transport == "tailscale":
            candidate_urls = [u for u in (ts_url,) if u]
        else:
            candidate_urls = [u for u in (ts_url, tunnel_url) if u]

        for url in candidate_urls:
            ping = probe_worker_ping(url, session_id)
            if ping:
                active = ActiveSession(
                    session_id=session_id,
                    worker_token=worker_token,
                    kernel_ref=kernel_ref,
                    state_dataset_ref="" if effective_zero_secret else state_ds_ref,
                    tunnel_url=tunnel_url,
                    ts_url=ts_url if url == ts_url else "",
                    created_at=created_at,
                    idle_timeout_min=idle_timeout_min,
                    slot=s,
                    mode="live",
                    accelerator=acc_spec.label,
                    version_number=version_number,
                    competition=",".join(comp_list),
                    enable_internet=True,
                    status="ready",
                    transport=norm_transport,
                    spec_hash=spec_hash,
                )
                save_active_session(active, slot=s)
                record_local_activity(
                    s,
                    "mcp",
                    "boot_ready",
                    f"Slot '{s}' LIVE ({acc_spec.label})",
                    detail=active.base_url,
                )
                _emit_progress(
                    progress_cb,
                    100.0,
                    100.0,
                    f"[slot={s}] Worker LIVE ({acc_spec.label})",
                )
                return {
                    "slot": s,
                    "transport": norm_transport,
                    "zero_secret": effective_zero_secret,
                    "reused_existing": resumed_provisioning,
                    "session_id": session_id,
                    "kernel_ref": kernel_ref,
                    "version_number": version_number,
                    "accelerator": acc_spec.label,
                    "spec_hash": spec_hash,
                    "kernel_status": last_kstatus,
                    "endpoint": active.base_url,
                    "gpus": rstate.get("gpus", []),
                    "max_session_hours": round(acc_spec.max_lifetime_sec / 3600, 2),
                    "idle_timeout_min": idle_timeout_min,
                    "queue_retries_used": queue_retries_used,
                }

    return {
        "slot": s,
        "transport": norm_transport,
        "zero_secret": effective_zero_secret,
        "reused_existing": resumed_provisioning,
        "ready": False,
        "session_id": session_id,
        "kernel_ref": kernel_ref,
        "version_number": version_number,
        "accelerator": acc_spec.label,
        "spec_hash": spec_hash,
        "kernel_status": last_kstatus,
        "queue_retries_used": queue_retries_used,
        "message": (
            f"Kernel ({kernel_ref}) đã push (status={last_kstatus}) nhưng chưa nhận được tunnel sau {wait_ready_sec}s "
            "(đang xếp hàng cấp phát phần cứng). Gọi kaggle_status hoặc kaggle_up lại sau ít giây để tự kết nối tiếp."
        ),
    }


def launch_workers_multi(
    settings: Settings,
    slots: list[str],
    *,
    progress_cb: Callable[[float, float | None, str], None] | None = None,
    transport: str = "auto",
    queue_timeout_sec: int = 0,
    queue_retries: int = 0,
    spec_hash: str = "",
    zero_secret: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """Launch multiple Kaggle worker slots concurrently (e.g. slots=['1', '2'] for 2 parallel GPU VMs)."""
    norm_slots = [normalize_slot(s) for s in slots]
    call_kwargs = dict(kwargs)
    if transport != "auto":
        call_kwargs["transport"] = transport
    if queue_timeout_sec:
        call_kwargs["queue_timeout_sec"] = queue_timeout_sec
    if queue_retries:
        call_kwargs["queue_retries"] = queue_retries
    if spec_hash:
        call_kwargs["spec_hash"] = spec_hash
    if zero_secret:
        call_kwargs["zero_secret"] = zero_secret

    if len(norm_slots) == 1:
        if progress_cb is not None:
            return launch_worker(settings, slot=norm_slots[0], progress_cb=progress_cb, **call_kwargs)
        return launch_worker(settings, slot=norm_slots[0], **call_kwargs)

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    cb_lock = threading.Lock()
    slot_progress = {s: 0.0 for s in norm_slots}

    def _slot_progress_cb(target_slot: str) -> Callable[[float, float | None, str], None] | None:
        if progress_cb is None:
            return None

        def _wrapped(progress: float, total: float | None, message: str) -> None:
            with cb_lock:
                slot_progress[target_slot] = float(progress)
                avg = round(sum(slot_progress.values()) / max(1, len(norm_slots)), 1)
                _emit_progress(progress_cb, avg, total if total is not None else 100.0, message)

        return _wrapped

    def _run_one(target_slot: str) -> tuple[str, dict[str, Any]]:
        slot_cb = _slot_progress_cb(target_slot)
        if slot_cb is not None:
            return target_slot, launch_worker(settings, slot=target_slot, progress_cb=slot_cb, **call_kwargs)
        return target_slot, launch_worker(settings, slot=target_slot, **call_kwargs)

    with ThreadPoolExecutor(max_workers=min(4, len(norm_slots))) as pool:
        futures = {pool.submit(_run_one, s): s for s in norm_slots}
        for fut, s in futures.items():
            try:
                _, res = fut.result()
                results[s] = res
            except Exception as exc:
                errors[s] = f"{type(exc).__name__}: {redact_proxy_url(str(exc))}"

    return {
        "multi_slot": True,
        "requested_slots": norm_slots,
        "workers": results,
        "errors": errors,
        "note": (
            "Đang chạy song song nhiều phiên GPU: mỗi phiên trừ giờ độc lập vào quỹ 30h GPU/tuần."
            if len(results) > 1
            else ""
        ),
    }


def pull_kernel_outputs(
    settings: Settings,
    local_dest: Path,
    slot: str = "1",
    kernel_ref: str = "",
    wait_complete_sec: float = 0.0,
) -> list[str]:
    s = normalize_slot(slot)
    sess = load_active_session(s)
    if not kernel_ref and sess and (sess.attached or sess.transport == "direct"):
        raise RuntimeError(
            f"Slot '{s}' is attached to an interactive Kaggle Notebook; "
            "use fs_sync(direction='pull') instead of Kaggle kernel output pull."
        )
    api = get_kaggle_api(settings)
    raw_ref = kernel_ref or (sess.kernel_ref if sess and sess.kernel_ref else settings.kernel_ref_for_slot(s))
    target_ref = strip_kernel_version(raw_ref)

    if wait_complete_sec > 0:
        wait_for_kernel_terminal(api, target_ref, timeout_sec=wait_complete_sec)

    local_dest = local_dest.expanduser().resolve()
    local_dest.mkdir(parents=True, exist_ok=True)
    with protect_stdout():
        files, _ = api.kernels_output(
            target_ref,
            path=str(local_dest),
            force=True,
            quiet=True,
        )
    return list(files or [])


def shutdown_slot(
    settings: Settings,
    slot: str = "1",
    *,
    pull_outputs: bool = False,
    local_output_dir: str = "",
    single_slot_dest: bool = False,
    force: bool = False,
    caller: str = "mcp",
) -> dict[str, Any]:
    """Verified 3-tier shutdown preventing silent GPU quota leaks when tunnel is down or mode=='batch'."""
    from .client import WorkerClient
    from .p2p import stop_iroh_forward

    s = normalize_slot(slot)
    sess = load_active_session(s)
    raw_kref = sess.kernel_ref if (sess and sess.kernel_ref) else settings.kernel_ref_for_slot(s, mode="live")
    base_kref = strip_kernel_version(raw_kref)
    out: dict[str, Any] = {
        "slot": s,
        "kernel_ref": base_kref,
        "stopped": False,
        "shutdown_sent": False,
    }

    # Direct interactive kernel sessions: cancel via kagglesdk cancel_kernel_session (NEVER delete kernel!)
    if sess is not None and sess.kernel_session_id is not None:
        ksid = int(sess.kernel_session_id)
        out["transport"] = sess.transport or "direct"
        out["kernel_session_id"] = ksid
        try:
            client = WorkerClient(settings, slot=s, caller=caller)
            out["worker_response"] = client.shutdown()
            out["shutdown_sent"] = True
        except Exception as exc:
            out["shutdown_note"] = redact_proxy_url(str(exc))

        if pull_outputs:
            out["pull_outputs_note"] = (
                "Skipped Kaggle kernel output pull for direct interactive session; "
                "use fs_sync(direction='pull') before shutting down."
            )

        cancelled = False
        cancel_err_msg = ""
        try:
            api = get_kaggle_api(settings)
            _cancel_kernel_session_api(api, ksid)
            cancelled = True
            out["session_cancelled"] = True
        except Exception as exc:
            cancel_err_msg = redact_proxy_url(str(exc))
            out["cancel_error"] = cancel_err_msg
            low = cancel_err_msg.lower()
            if "404" in low or "not found" in low or "already" in low:
                cancelled = True

        if cancelled or force:
            clear_active_session(s)
            out["stopped"] = True
            if not cancelled:
                out["forced_clear"] = True
                action_msg = (
                    f"Force-cleared direct kernel session {ksid} for slot '{s}' ({base_kref}) "
                    "after Kaggle API cancel failure"
                )
            else:
                action_msg = f"Cancelled direct kernel session {ksid} for slot '{s}' ({base_kref})"
            record_local_activity(s, caller, "shutdown", action_msg)
            return out

        sess.status = "unreachable"
        save_active_session(sess, slot=s)
        out["session_kept"] = True
        out["warning"] = (
            f"Direct kernel session {ksid} could not be cancelled via Kaggle API ({cancel_err_msg}). "
            "Session kept in sessions.json to prevent hidden GPU quota drain "
            "(retry `kaggle_down` or pass force=True)."
        )
        return out

    # Attached interactive Kaggle notebooks: detach only (NEVER delete user's Kaggle kernel!)
    if sess is not None and sess.attached:
        out["attached"] = True
        try:
            client = WorkerClient(settings, slot=s, caller=caller)
            out["worker_response"] = client.shutdown()
            out["shutdown_sent"] = True
        except Exception as exc:
            out["shutdown_note"] = redact_proxy_url(str(exc))
        if pull_outputs:
            out["pull_outputs_note"] = (
                "Skipped Kaggle kernel output pull for attached notebook; "
                "use fs_sync(direction='pull') before detaching."
            )
        clear_active_session(s)
        out["stopped"] = True
        out["detached"] = True
        record_local_activity(
            s,
            caller,
            "detach",
            f"Detached slot '{s}' from interactive notebook ({sess.kernel_ref})",
        )
        return out

    dest = (
        Path(local_output_dir or "./kaggle_outputs")
        if single_slot_dest
        else (Path(local_output_dir) / f"slot_{s}" if local_output_dir else Path(f"./kaggle_outputs/slot_{s}"))
    )

    # Tier 1: Graceful in-band RPC `/shutdown` for live workers
    if not sess or sess.mode == "live":
        try:
            client = WorkerClient(settings, slot=s, caller=caller)
            out["worker_response"] = client.shutdown()
            out["shutdown_sent"] = True
            out["stopped"] = True
        except Exception as exc:
            out["shutdown_note"] = redact_proxy_url(str(exc))

    if out["shutdown_sent"]:
        stop_iroh_forward(s)
        if pull_outputs:
            out["pulled_files"] = pull_kernel_outputs(
                settings,
                dest,
                slot=s,
                kernel_ref=base_kref,
                wait_complete_sec=60.0,
            )
        clear_active_session(s)
        record_local_activity(s, caller, "shutdown", f"Gracefully shut down slot '{s}'")
        return out

    # Tier 2: Check actual Kaggle Kernel status out-of-band
    api = get_kaggle_api(settings)
    kinfo = get_kernel_status(api, base_kref)
    kstatus = kinfo["status"]
    out["kaggle_api_status"] = kstatus

    if kstatus in TERMINAL_KERNEL_STATUSES or kstatus == "NOT_CREATED_YET":
        stop_iroh_forward(s)
        out["stopped"] = True
        if pull_outputs and kstatus == "COMPLETE":
            out["pulled_files"] = pull_kernel_outputs(settings, dest, slot=s, kernel_ref=base_kref)
        clear_active_session(s)
        record_local_activity(s, caller, "shutdown", f"Cleaned ended slot '{s}' ({kstatus})")
        return out

    # Tier 3: Kernel is still QUEUED / RUNNING (or batch run) -> out-of-band cancel via ephemeral kernel delete
    can_hard_delete = settings.is_ephemeral_managed_kernel(base_kref) and (
        force or not pull_outputs or kstatus == "QUEUED"
    )
    if can_hard_delete:
        try:
            with protect_stdout():
                api.kernels_delete(base_kref, no_confirm=True)
            stop_iroh_forward(s)
            out["stopped"] = True
            out["hard_cancelled"] = True
            clear_active_session(s)
            record_local_activity(
                s,
                caller,
                "shutdown",
                f"Hard-cancelled active kernel {base_kref} ({kstatus}) via Kaggle API",
            )
            return out
        except Exception as exc:
            out["cancel_error"] = str(exc)

    # Refuse to wipe sessions.json while the remote VM is still burning GPU quota!
    if sess is not None:
        sess.status = "unreachable"
        save_active_session(sess, slot=s)
    out["session_kept"] = sess is not None
    out["warning"] = (
        f"Kernel {base_kref} is still {kstatus} on Kaggle and could not be stopped cleanly. "
        "Session kept in sessions.json to prevent hidden GPU quota drain "
        "(pass force=True / --force to delete the ephemeral runner, or stop it on kaggle.com)."
    )
    return out
