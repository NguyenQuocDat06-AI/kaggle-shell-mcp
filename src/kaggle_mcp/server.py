"""kaggle-shell-mcp (`kgsh`) Server & CLI entrypoint exposing 17 MCP tools, 3 resources, 3 prompts + TUI & REPL."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import hashlib
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver import MCPServer as _MCPServerClass
except ImportError:
    from mcp.server.fastmcp import Context  # type: ignore[no-redef]
    from mcp.server.fastmcp import FastMCP as _MCPServerClass  # type: ignore[no-redef]
from mcp.types import ToolAnnotations

from . import __version__, config, launcher
from .activity import mcp_call_span
from .attach import attach_session, redact_proxy_url
from .batch import build_wheelhouse, read_batch_logs_windowed, submit_offline_batch
from .client import WorkerClient
from .config import (
    Settings,
    clear_active_session,
    load_active_session,
    load_all_sessions,
    load_settings,
    normalize_slot,
)
from .kaggle_hub import (
    fetch_competition_leaderboard,
    fetch_competition_submissions,
    inspect_kaggle_hub_item,
    search_kaggle_hub,
    submit_competition_file,
)
from .launcher import (
    TERMINAL_KERNEL_STATUSES,
    fetch_remote_state,
    get_kaggle_api,
    get_kernel_status,
    launch_workers_multi,
    shutdown_slot,
)
from .quota import fetch_quota_summary
from .sync import is_secret_file

logging.getLogger("httpx").setLevel(logging.WARNING)

_VALID_TRANSPORTS = frozenset({"auto", "direct", "cloudflare", "tailscale", "iroh"})
_HUB_CATEGORIES = frozenset({"datasets", "my_datasets", "competitions", "models", "my_kernels"})
_LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_KGAT_TOKEN_RE = re.compile(r"KGAT_[A-Za-z0-9_\-]+")
_SECRET_KEY_EXACT = frozenset(
    {
        "KAGGLE_KEY",
        "KAGGLE_API_TOKEN",
        "KAGGLE_SECRET",
        "TS_AUTHKEY",
        "WORKER_TOKEN",
        "API_KEY",
        "AUTH_TOKEN",
        "ACCESS_TOKEN",
        "SECRET",
        "TOKEN",
        "PASSWORD",
    }
)
_SECRET_KEY_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_AUTHKEY")
_LAST_QUOTA_CACHE: dict[str, Any] | None = None

_RO_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
_ADDITIVE_IDEMPOTENT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
_ADDITIVE_NON_IDEMPOTENT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
_DESTRUCTIVE_IDEMPOTENT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=True,
    openWorldHint=True,
)
_DESTRUCTIVE_NON_IDEMPOTENT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)

_mcp_server_kwargs: dict[str, Any] = {
    "instructions": (
        "Control up to 2 concurrent headless Kaggle GPU sessions (`slot='1'`, `slot='2'`), attach to "
        "running Kaggle Interactive Notebooks (`kaggle_attach`), or run offline Competition GPUs "
        "(`NvidiaL4x4`, `NvidiaRtxPro6000`). Check weekly GPU/TPU allowance first via `kaggle_quota` "
        "or local resources `kgsh://sessions`, `kgsh://quota`, and `kgsh://project`. "
        "Use `kaggle_up` / `kaggle_attach` + `term_exec` / `job_spawn` / `fs_inspect` / `fs_sync` "
        "(`push`, `pull`, `patch_text`, `publish_dataset`) for interactive GPU sessions with internet; "
        "use `kaggle_hub` to browse datasets/competitions/leaderboards and `kaggle_submit` (with "
        "built-in Submission Gatekeeper) for safe competition submissions; use `kaggle_wheelhouse` + "
        "`kaggle_batch_run` + `kaggle_batch_logs` when competition hardware forces `enable_internet=False`. "
        "Call `kaggle_down` when finished to preserve weekly GPU quota (or safely detach an attached notebook)."
    ),
}
try:
    _mcp_init_sig = inspect.signature(_MCPServerClass.__init__)
    if "version" in _mcp_init_sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in _mcp_init_sig.parameters.values()
    ):
        _mcp_server_kwargs["version"] = __version__
except (TypeError, ValueError):
    pass

mcp = _MCPServerClass("kaggle-shell-mcp", **_mcp_server_kwargs)


def _fmt(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _is_secret_key_name(name: str) -> bool:
    upper = str(name or "").strip().upper()
    if upper in _SECRET_KEY_EXACT:
        return True
    return any(upper.endswith(suf) for suf in _SECRET_KEY_SUFFIXES)


def _redact_resource_obj(obj: Any) -> Any:
    """Recursively scrub secret strings, KGAT tokens, and Jupyter proxy tokens from resource payloads."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(v, str) and v and _is_secret_key_name(str(k)):
                out[k] = "***REDACTED***"
            else:
                out[k] = _redact_resource_obj(v)
        return out
    if isinstance(obj, list):
        return [_redact_resource_obj(item) for item in obj]
    if isinstance(obj, str):
        return _KGAT_TOKEN_RE.sub("***REDACTED***", redact_proxy_url(obj))
    return obj


def _sanitize_session_for_resource(sess: Any) -> dict[str, Any]:
    """Allowlist-serialize ActiveSession for MCP resources (NEVER exposes worker_token or raw proxy URLs)."""
    attached = bool(getattr(sess, "attached", False))
    transport = str(getattr(sess, "transport", "") or "")
    if not transport:
        if attached:
            transport = "attached"
        elif getattr(sess, "ts_url", ""):
            transport = "tailscale"
        elif getattr(sess, "tunnel_url", ""):
            transport = "cloudflare"
    return {
        "slot": str(getattr(sess, "slot", "")),
        "session_id": str(getattr(sess, "session_id", "")),
        "mode": str(getattr(sess, "mode", "live")),
        "status": redact_proxy_url(str(getattr(sess, "status", ""))),
        "accelerator": str(getattr(sess, "accelerator", "")),
        "kernel_ref": redact_proxy_url(str(getattr(sess, "kernel_ref", ""))),
        "attached": attached,
        "transport": transport,
        "kernel_session_id": getattr(sess, "kernel_session_id", None),
        "spec_hash": str(getattr(sess, "spec_hash", "")),
        "created_at": float(getattr(sess, "created_at", 0.0) or 0.0),
        "idle_timeout_min": int(getattr(sess, "idle_timeout_min", 0) or 0),
        "version_number": getattr(sess, "version_number", None),
        "competition": str(getattr(sess, "competition", "")),
        "enable_internet": bool(getattr(sess, "enable_internet", True)),
        "endpoint": redact_proxy_url(str(getattr(sess, "base_url", ""))),
    }


def _normalize_transport(transport: str) -> str:
    val = str(transport or "auto").strip().lower() or "auto"
    if val not in _VALID_TRANSPORTS:
        allowed = ", ".join(sorted(_VALID_TRANSPORTS))
        raise ValueError(f"Invalid transport {transport!r}. Must be one of: {allowed}.")
    return val


def _validate_queue_options(queue_timeout_sec: int, queue_retries: int) -> tuple[int, int]:
    timeout_i = int(queue_timeout_sec)
    retries_i = int(queue_retries)
    if timeout_i < 0:
        raise ValueError("`queue_timeout_sec` must be >= 0.")
    if retries_i < 0:
        raise ValueError("`queue_retries` must be >= 0.")
    return timeout_i, min(3, retries_i)


def _filter_launch_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Pass v1.2 launch kwargs only when supported by the target callable (pre/post-merge safe)."""
    target = launcher.launch_worker if fn is launcher.launch_workers_multi else fn
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in sig.parameters}


def _parse_forward_spec(spec: str, default_bind: str = "127.0.0.1") -> tuple[str, int, int]:
    """Parse `<port>`, `<local>:<remote>`, or `<bind>:<local>:<remote>` with strict loopback enforcement."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Forward spec cannot be empty (use e.g. '6006' or '8080:6006').")

    bind_host = str(default_bind or "127.0.0.1").strip()
    if raw.startswith("["):
        closing = raw.find("]")
        if closing == -1 or closing + 1 >= len(raw) or raw[closing + 1] != ":":
            raise ValueError(f"Invalid IPv6 forward spec {spec!r}. Use e.g. '[::1]:8080:6006'.")
        bind_host = raw[1:closing].strip()
        rest = raw[closing + 2 :]
        parts = rest.split(":")
        if len(parts) == 1:
            local_s = remote_s = parts[0]
        elif len(parts) == 2:
            local_s, remote_s = parts
        else:
            raise ValueError(f"Invalid forward spec {spec!r}.")
    else:
        parts = raw.split(":")
        if len(parts) == 1:
            local_s = remote_s = parts[0]
        elif len(parts) == 2:
            local_s, remote_s = parts
        elif len(parts) == 3:
            bind_host, local_s, remote_s = parts
        else:
            raise ValueError(f"Invalid forward spec {spec!r}. Use '<port>' or '<local>:<remote>'.")

    bind_clean = bind_host.strip().lower()
    if bind_clean.startswith("[") and bind_clean.endswith("]"):
        bind_clean = bind_clean[1:-1].strip()
    if bind_clean not in _LOOPBACK_BIND_HOSTS:
        raise ValueError(
            f"Refused non-loopback bind host {bind_host!r}. "
            "For security, `kgsh forward` only binds to 127.0.0.1, localhost, or ::1."
        )

    try:
        local_port = int(local_s.strip())
        remote_port = int(remote_s.strip())
    except ValueError as exc:
        raise ValueError(f"Forward spec {spec!r} must contain integer ports.") from exc

    if not (1 <= local_port <= 65535):
        raise ValueError(f"Local port {local_port} out of range (1..65535).")
    if not (1024 <= remote_port <= 65535):
        raise ValueError(f"Remote port {remote_port} out of range (1024..65535).")
    if remote_port == 8765:
        raise ValueError("Refused forwarding internal worker RPC port 8765.")
    return bind_clean, local_port, remote_port


def _split_gc_bucket(bucket: Any) -> tuple[list[Any], list[Any]]:
    """Normalize a gc report bucket whether shaped as {'kernels': [...], 'datasets': [...]} or a list."""
    if isinstance(bucket, dict):
        return list(bucket.get("kernels") or []), list(bucket.get("datasets") or [])
    if isinstance(bucket, list):
        kernels: list[Any] = []
        datasets: list[Any] = []
        for item in bucket:
            kind = str(item.get("kind") or item.get("type") or "").lower() if isinstance(item, dict) else ""
            if "dataset" in kind:
                datasets.append(item)
            else:
                kernels.append(item)
        return kernels, datasets
    return [], []


def _format_gc_report(report: dict[str, Any]) -> str:
    """Format `kgsh gc` output into a clean, Windows-cp1252-safe ASCII summary."""
    dry_run = bool(report.get("dry_run", True))
    mode_tag = "DRY-RUN (no resources deleted)" if dry_run else "APPLIED"
    cand_k, cand_d = _split_gc_bucket(report.get("candidates"))
    del_k, del_d = _split_gc_bucket(report.get("deleted"))
    prot_k, prot_d = _split_gc_bucket(report.get("protected"))
    errors = report.get("errors") or []

    lines: list[str] = [
        f"kgsh gc [{mode_tag}]",
        "=" * 56,
        f"Candidates : {len(cand_k)} kernel(s), {len(cand_d)} dataset(s)",
        f"Protected  : {len(prot_k)} kernel(s), {len(prot_d)} dataset(s)",
    ]
    if not dry_run:
        lines.append(f"Deleted    : {len(del_k)} kernel(s), {len(del_d)} dataset(s)")

    if cand_k:
        lines.append("Candidate kernels:")
        for item in cand_k:
            ref = item.get("ref", str(item)) if isinstance(item, dict) else str(item)
            lines.append(f"  - {ref}")
    if cand_d:
        lines.append("Candidate datasets:")
        for item in cand_d:
            ref = item.get("ref", str(item)) if isinstance(item, dict) else str(item)
            lines.append(f"  - {ref}")
    if errors:
        lines.append(f"Errors ({len(errors)}):")
        for err in errors:
            lines.append(f"  ! {err}")
    if dry_run and (cand_k or cand_d):
        lines.append("-" * 56)
        lines.append("Run `kgsh gc --apply` to delete the candidate managed resources above.")
    return "\n".join(lines)


def _load_settings_for_slot(slot: str) -> Settings:
    """Load Kaggle settings, falling back cleanly for attached slots when no Kaggle API key is configured."""
    try:
        return load_settings()
    except RuntimeError:
        raw = (slot or "1").strip().lower()
        if raw == "all":
            all_sess = load_all_sessions()
            if all_sess and all(s.attached for s in all_sess.values()):
                return Settings(kaggle_username="attached", kaggle_secret="")
        else:
            with contextlib.suppress(ValueError):
                sess = load_active_session(normalize_slot(raw))
                if sess is not None and sess.attached:
                    return Settings(kaggle_username="attached", kaggle_secret="")
        raise


async def _safe_report_progress(
    ctx: Any,
    progress: float,
    total: float | None,
    message: str,
) -> None:
    """Report MCP progress on both mcp v2 and older mcp v1 Context implementations."""
    try:
        await ctx.report_progress(progress, total=total, message=message)
    except TypeError:
        await ctx.report_progress(progress, total=total)


@mcp.tool(annotations=_RO_ANNOTATIONS)
def kaggle_quota() -> str:
    """Check remaining weekly Kaggle GPU & TPU quota hours, usage percentage, and reset timestamp."""
    global _LAST_QUOTA_CACHE
    with mcp_call_span("kaggle_quota", slot="all", summary="weekly GPU/TPU quota"):
        settings = load_settings()
        summary = fetch_quota_summary(settings)
        if isinstance(summary, dict):
            _LAST_QUOTA_CACHE = {
                "username": summary.get("username", ""),
                "gpu": summary.get("gpu"),
                "tpu": summary.get("tpu"),
                "quota_refresh_time": summary.get("quota_refresh_time", ""),
                "fetched_at": round(time.time(), 2),
            }
        return _fmt(summary)


def _kaggle_up_impl(
    *,
    gpu: bool = True,
    accelerator: str = "NvidiaTeslaT4",
    slot: str = "1",
    idle_timeout_min: int = 0,
    competition: str = "",
    mount_datasets: list[str] | None = None,
    mount_models: list[str] | None = None,
    chain_previous_output: bool = False,
    wait_ready_sec: int = 240,
    transport: str = "auto",
    queue_timeout_sec: int = 0,
    queue_retries: int = 0,
    progress_cb: Callable[[float, float | None, str], None] | None = None,
) -> str:
    norm_transport = _normalize_transport(transport)
    q_timeout, q_retries = _validate_queue_options(queue_timeout_sec, queue_retries)
    with mcp_call_span(
        "kaggle_up",
        slot=slot,
        summary=f"acc={accelerator} slot={slot} transport={norm_transport}",
    ):
        settings = load_settings()
        slots = [s.strip() for s in slot.split(",") if s.strip()] or ["1"]
        extra_kwargs = _filter_launch_kwargs(
            launch_workers_multi,
            {
                "transport": norm_transport,
                "queue_timeout_sec": q_timeout,
                "queue_retries": q_retries,
            },
        )
        res = launch_workers_multi(
            settings=settings,
            slots=slots,
            gpu=gpu,
            accelerator=accelerator,
            idle_timeout_min=idle_timeout_min,
            competition=competition or None,
            mount_datasets=mount_datasets,
            mount_models=mount_models,
            chain_previous_output=chain_previous_output,
            wait_ready_sec=wait_ready_sec,
            progress_cb=progress_cb,
            **extra_kwargs,
        )
        return _fmt(res)


@mcp.tool(annotations=_ADDITIVE_IDEMPOTENT_ANNOTATIONS)
async def kaggle_up(
    gpu: bool = True,
    accelerator: str = "NvidiaTeslaT4",
    slot: str = "1",
    idle_timeout_min: int = 0,
    competition: str = "",
    mount_datasets: list[str] | None = None,
    mount_models: list[str] | None = None,
    chain_previous_output: bool = False,
    wait_ready_sec: int = 240,
    transport: str = "auto",
    queue_timeout_sec: int = 0,
    queue_retries: int = 0,
    ctx: Context | None = None,
) -> str:
    """Provision 1 or 2 concurrent headless Kaggle GPU workers (stays alive up to 11h40m; 8h40m on TPU).

    - `slot`: `'1'` (default), `'2'` for a second parallel GPU VM, or `'1,2'` to boot both GPU VMs simultaneously!
    - `accelerator`: `'NvidiaTeslaT4'` (default 2x15GB), `'NvidiaL4'`, `'NvidiaH100'`, `'TpuV5E8'`, or `'cpu'`.
    - `idle_timeout_min`: `0` = disabled by default; set e.g. `30` for optional idle auto-shutdown.
    - `competition`: competition slug to attach (`competition_sources`). Note: if the competition forces internet OFF, use `kaggle_batch_run` instead.
    - `mount_datasets` / `mount_models`: attach Kaggle Datasets or Kaggle Hub Models at `/kaggle/input`.
    - `transport`: `'auto'` (default), `'direct'` (fast interactive pool), `'cloudflare'`, `'tailscale'`, or `'iroh'`.
    - `queue_timeout_sec` / `queue_retries`: optional Smart Queue Auto-Retry (`queue_retries` capped at `<= 3`) when commit kernels stall in `QUEUED`.
    """
    progress_cb: Callable[[float, float | None, str], None] | None = None
    if ctx is not None:
        loop = asyncio.get_running_loop()

        def _report(progress: float, total: float | None, message: str) -> None:
            with contextlib.suppress(Exception):
                fut = asyncio.run_coroutine_threadsafe(
                    _safe_report_progress(ctx, progress, total, message),
                    loop,
                )
                fut.result(timeout=2.0)

        progress_cb = _report

    return await asyncio.to_thread(
        _kaggle_up_impl,
        gpu=gpu,
        accelerator=accelerator,
        slot=slot,
        idle_timeout_min=idle_timeout_min,
        competition=competition,
        mount_datasets=mount_datasets,
        mount_models=mount_models,
        chain_previous_output=chain_previous_output,
        wait_ready_sec=wait_ready_sec,
        transport=transport,
        queue_timeout_sec=queue_timeout_sec,
        queue_retries=queue_retries,
        progress_cb=progress_cb,
    )


@mcp.tool(annotations=_ADDITIVE_IDEMPOTENT_ANNOTATIONS)
def kaggle_attach(
    link: str,
    slot: str = "1",
    force: bool = False,
) -> str:
    """Attach `slot` to an already-running Kaggle Interactive Notebook via its Jupyter Proxy HTTPS URL.

    Starts the lightweight worker daemon on port 8765 inside a temporary Jupyter kernel (which is deleted
    immediately afterward so your interactive notebook state stays untouched). Never deletes or pushes over
    the notebook when `kaggle_down` is called (detaches cleanly instead).
    """
    with mcp_call_span("kaggle_attach", slot=slot, summary=f"attach slot={slot}"):
        res = attach_session(link=link, slot=slot, force=force, caller="mcp")
        return _fmt(res)


def _inspect_one_slot(
    settings: Settings,
    api_getter: Callable[[], Any],
    slot_name: str,
) -> dict[str, Any]:
    s = normalize_slot(slot_name)
    active = load_active_session(s)

    if active is not None and active.attached:
        entry: dict[str, Any] = {
            "slot": s,
            "mode": active.mode,
            "attached": True,
            "transport": active.transport,
            "kernel_session_id": active.kernel_session_id,
            "spec_hash": active.spec_hash,
            "accelerator": active.accelerator,
            "kernel_ref": active.kernel_ref,
            "kaggle_api_status": "ATTACHED",
            "failure_message": "",
            "local_session_id": active.session_id,
            "endpoint": redact_proxy_url(active.base_url),
        }
        try:
            entry["worker_live"] = WorkerClient(settings, slot=s, caller="mcp").status()
        except Exception as exc:
            entry["worker_connect_note"] = redact_proxy_url(str(exc))
        return entry

    api = api_getter()
    kref = active.kernel_ref if (active and active.kernel_ref) else settings.kernel_ref_for_slot(s, mode="live")
    ver_ref = f"{kref}/{active.version_number}" if (active and active.version_number) else kref
    kinfo = get_kernel_status(api, ver_ref)

    entry = {
        "slot": s,
        "mode": active.mode if active else "live",
        "attached": False,
        "transport": active.transport if active else "",
        "kernel_session_id": active.kernel_session_id if active else None,
        "spec_hash": active.spec_hash if active else "",
        "accelerator": active.accelerator if active else None,
        "kernel_ref": ver_ref,
        "kaggle_api_status": kinfo["status"],
        "failure_message": kinfo["failure_message"],
        "local_session_id": active.session_id if active else None,
    }

    if active and active.mode == "live":
        if kinfo["status"] in TERMINAL_KERNEL_STATUSES:
            clear_active_session(s)
            entry["local_session_id"] = None
            entry["cleaned_stale_session"] = True
        elif kinfo["status"] == "RUNNING":
            try:
                entry["worker_live"] = WorkerClient(settings, slot=s, caller="mcp").status()
                return entry
            except Exception as exc:
                entry["worker_connect_note"] = str(exc)

        if kinfo["status"] != "NOT_CREATED_YET":
            rstate = fetch_remote_state(api, settings, slot=s)
            if rstate:
                entry["last_handshake_state"] = rstate

    return entry


@mcp.tool(annotations=_RO_ANNOTATIONS)
def kaggle_status(slot: str = "all") -> str:
    """Inspect Kaggle kernel status, Dual-T4 / multi-slot GPU telemetry, RAM, disk, and batch job states.

    - `slot='all'` (default): inspects all active/registered slots (or slot `'1'` if none registered).
    - `slot='1'` or `slot='2'`: inspects a specific worker slot.
    """
    with mcp_call_span("kaggle_status", slot=slot, summary=f"slot={slot}"):
        settings = _load_settings_for_slot(slot)
        cached_api: list[Any] = []

        def _get_api() -> Any:
            if not cached_api:
                cached_api.append(get_kaggle_api(settings))
            return cached_api[0]

        raw = (slot or "all").strip().lower()

        if raw != "all":
            return _fmt(_inspect_one_slot(settings, _get_api, raw))

        all_sessions = load_all_sessions()
        target_slots = sorted(all_sessions.keys()) if all_sessions else ["1"]
        if len(target_slots) == 1:
            return _fmt(_inspect_one_slot(settings, _get_api, target_slots[0]))

        slots_report = {s: _inspect_one_slot(settings, _get_api, s) for s in target_slots}
        running_gpu_slots = [
            s
            for s, info in slots_report.items()
            if (
                info.get("kaggle_api_status") in {"RUNNING", "QUEUED"}
                or (info.get("attached") and bool(info.get("worker_live")))
            )
            and "CPU" not in str(info.get("accelerator") or "").upper()
        ]
        return _fmt(
            {
                "active_gpu_slots_count": len(running_gpu_slots),
                "active_gpu_slots": running_gpu_slots,
                "slots": slots_report,
            }
        )


@mcp.tool(annotations=_DESTRUCTIVE_IDEMPOTENT_ANNOTATIONS)
def kaggle_down(
    slot: str = "1",
    pull_outputs: bool = False,
    local_output_dir: str = "./kaggle_outputs",
    force: bool = False,
) -> str:
    """Gracefully stop a remote Kaggle worker (`exit 0`) to save GPU quota; pass `slot='all'` to stop all slots."""
    with mcp_call_span("kaggle_down", slot=slot, summary=f"slot={slot} pull={pull_outputs}"):
        settings = _load_settings_for_slot(slot)
        raw = (slot or "1").strip().lower()

        if raw == "all":
            slots = sorted(load_all_sessions().keys()) or ["1"]
            with ThreadPoolExecutor(max_workers=min(4, len(slots))) as pool:
                results = list(
                    pool.map(
                        lambda s: shutdown_slot(
                            settings,
                            s,
                            pull_outputs=pull_outputs,
                            local_output_dir=local_output_dir,
                            single_slot_dest=False,
                            force=force,
                            caller="mcp",
                        ),
                        slots,
                    )
                )
            return _fmt({"stopped_slots": results})

        s = normalize_slot(raw)
        out = shutdown_slot(
            settings,
            s,
            pull_outputs=pull_outputs,
            local_output_dir=local_output_dir,
            single_slot_dest=True,
            force=force,
            caller="mcp",
        )
        return _fmt(out)


@mcp.tool(annotations=_DESTRUCTIVE_NON_IDEMPOTENT_ANNOTATIONS)
def term_exec(
    command: str,
    session: str = "default",
    timeout_sec: int = 60,
    slot: str = "1",
) -> str:
    """Execute a bash command inside a persistent stateful PTY on Kaggle `slot` (preserves `cwd`, env, CUDA, venv)."""
    with mcp_call_span("term_exec", slot=slot, summary=command):
        settings = _load_settings_for_slot(slot)
        res = WorkerClient(settings, slot=slot, caller="mcp").term_exec(
            command=command,
            session=session,
            timeout_sec=float(timeout_sec),
        )
        res["slot"] = normalize_slot(slot)
        return _fmt(res)


@mcp.tool(annotations=_DESTRUCTIVE_NON_IDEMPOTENT_ANNOTATIONS)
def job_spawn(
    command: str,
    cwd: str = "/kaggle/working",
    name: str = "",
    gpu_ids: str = "",
    slot: str = "1",
) -> str:
    """Launch a detached background GPU/CPU job on `slot`.

    - `gpu_ids`: optional `CUDA_VISIBLE_DEVICES` pin (e.g. `'0'` or `'1'`) to run 2 separate GPU jobs per Dual-T4 VM!
    - `slot`: target worker VM (`'1'` or `'2'`). Combine 2 slots x 2 GPUs to run up to 4 parallel single-GPU jobs.
    """
    with mcp_call_span("job_spawn", slot=slot, summary=f"{name or 'job'}: {command}"):
        settings = _load_settings_for_slot(slot)
        res = WorkerClient(settings, slot=slot, caller="mcp").job_spawn(
            command=command,
            cwd=cwd,
            name=name,
            gpu_ids=gpu_ids,
        )
        res["slot"] = normalize_slot(slot)
        return _fmt(res)


@mcp.tool(annotations=_RO_ANNOTATIONS)
def job_list(slot: str = "1") -> str:
    """List all running and finished background jobs on worker `slot`."""
    with mcp_call_span("job_list", slot=slot, summary=f"slot={slot}"):
        settings = _load_settings_for_slot(slot)
        res = WorkerClient(settings, slot=slot, caller="mcp").job_list()
        res["slot"] = normalize_slot(slot)
        return _fmt(res)


@mcp.tool(annotations=_RO_ANNOTATIONS)
def job_logs(
    job_id: str,
    tail_lines: int = 100,
    grep: str = "",
    slot: str = "1",
) -> str:
    """Read tail lines of a background job log on `slot` with automatic `tqdm` (`\\r`) compaction."""
    with mcp_call_span("job_logs", slot=slot, summary=f"{job_id} (tail={tail_lines})"):
        settings = _load_settings_for_slot(slot)
        res = WorkerClient(settings, slot=slot, caller="mcp").job_logs(
            job_id=job_id,
            tail_lines=tail_lines,
            grep=grep,
        )
        res["slot"] = normalize_slot(slot)
        return _fmt(res)


@mcp.tool(annotations=_DESTRUCTIVE_IDEMPOTENT_ANNOTATIONS)
def job_kill(job_id: str, signal: str = "SIGTERM", slot: str = "1") -> str:
    """Send `SIGTERM` or `SIGKILL` to a background job's process group on `slot` and release VRAM."""
    with mcp_call_span("job_kill", slot=slot, summary=f"{job_id} ({signal})"):
        settings = _load_settings_for_slot(slot)
        res = WorkerClient(settings, slot=slot, caller="mcp").job_kill(job_id=job_id, sig=signal)
        res["slot"] = normalize_slot(slot)
        return _fmt(res)


@mcp.tool(annotations=_DESTRUCTIVE_IDEMPOTENT_ANNOTATIONS)
def fs_sync(
    direction: str,
    local_path: str = "",
    remote_path: str = "/kaggle/working",
    slot: str = "1",
    old_text: str = "",
    new_text: str = "",
    expected_sha256: str = "",
    replace_all: bool = False,
    dataset_slug: str = "",
    title: str = "",
    public: bool = False,
) -> str:
    """Sync, atomically patch, or publish files on Kaggle worker `slot`.

    - `direction='push'`: upload `local_path` to `remote_path`.
    - `direction='pull'`: download `remote_path` to `local_path`.
    - `direction='patch_text'`: atomic optimistic-lock edit on `remote_path` using `old_text`, `new_text`, and mandatory 64-hex `expected_sha256` from `fs_inspect(action='read')`.
    - `direction='publish_dataset'`: brokered presigned GCS upload of `remote_path` directly to Kaggle Dataset `dataset_slug` without storing Kaggle secrets on the worker.
    """
    mode = str(direction or "").strip().lower()
    span_summary = (
        f"{mode}: {local_path} <-> {remote_path}"
        if mode in {"push", "pull"}
        else f"{mode}: {remote_path}"
    )
    with mcp_call_span("fs_sync", slot=slot, summary=span_summary):
        norm_slot = normalize_slot(slot)
        if mode == "push":
            if not str(local_path or "").strip():
                raise ValueError("`local_path` is required when direction is 'push'.")
            client = WorkerClient(_load_settings_for_slot(norm_slot), slot=norm_slot, caller="mcp")
            return _fmt(client.fs_push(local_path=local_path, remote_path=remote_path))
        if mode == "pull":
            if not str(local_path or "").strip():
                raise ValueError("`local_path` is required when direction is 'pull'.")
            client = WorkerClient(_load_settings_for_slot(norm_slot), slot=norm_slot, caller="mcp")
            return _fmt(client.fs_pull(remote_path=remote_path, local_path=local_path))
        if mode == "patch_text":
            if not str(remote_path or "").strip():
                raise ValueError("`remote_path` is required when direction is 'patch_text'.")
            if not old_text:
                raise ValueError("`old_text` must be non-empty when direction is 'patch_text'.")
            sha_clean = str(expected_sha256 or "").strip().lower()
            if not _SHA256_HEX_RE.fullmatch(sha_clean):
                raise ValueError(
                    "`expected_sha256` must be a valid 64-character hex SHA-256 digest "
                    "(obtained from `fs_inspect(action='read')`) to prevent stale overwrites."
                )
            client = WorkerClient(_load_settings_for_slot(norm_slot), slot=norm_slot, caller="mcp")
            patch_fn = getattr(client, "fs_patch_text", None)
            if not callable(patch_fn):
                raise RuntimeError(
                    "WorkerClient.fs_patch_text is unavailable in this build; upgrade worker runtime to v1.2+."
                )
            res = patch_fn(
                remote_path=remote_path,
                old_text=old_text,
                new_text=new_text,
                expected_sha256=sha_clean,
                replace_all=bool(replace_all),
            )
            if isinstance(res, dict):
                res.setdefault("slot", norm_slot)
            return _fmt(res)
        if mode == "publish_dataset":
            if not str(remote_path or "").strip():
                raise ValueError("`remote_path` is required when direction is 'publish_dataset'.")
            slug_clean = str(dataset_slug or "").strip()
            if not slug_clean:
                raise ValueError("`dataset_slug` is required when direction is 'publish_dataset'.")
            settings = load_settings()
            client = WorkerClient(settings, slot=norm_slot, caller="mcp")
            from .p2p import publish_remote_file_via_gcs

            res = publish_remote_file_via_gcs(
                settings,
                client,
                remote_path,
                slug_clean,
                title=title,
                public=bool(public),
            )
            if isinstance(res, dict):
                res.setdefault("slot", norm_slot)
            return _fmt(res)
        raise ValueError("`direction` must be 'push', 'pull', 'patch_text', or 'publish_dataset'.")


@mcp.tool(annotations=_RO_ANNOTATIONS)
def fs_inspect(
    action: str = "inspect",
    remote_path: str = "/kaggle/working",
    start_line: int = 1,
    end_line: int = 200,
    name_glob: str = "*",
    slot: str = "1",
) -> str:
    """Inspect remote worker files without noisy shell commands (`list`, `read`, `inspect`, `find`, `du`).

    - `action='list'`: list directory entries under `remote_path`.
    - `action='read'`: read line range `[start_line, end_line]` with full-file `sha256` for `fs_sync(direction='patch_text')`.
    - `action='inspect'`: structured inspection for `.csv`, `.parquet`, `.zip`, `.tar.gz`, `.safetensors`, `.pt`.
    - `action='find'`: search files matching `name_glob` under `remote_path`.
    - `action='du'`: disk usage breakdown under `remote_path`.
    """
    act = str(action or "inspect").strip().lower()
    with mcp_call_span("fs_inspect", slot=slot, summary=f"{act}: {remote_path}"):
        norm_slot = normalize_slot(slot)
        client = WorkerClient(_load_settings_for_slot(norm_slot), slot=norm_slot, caller="mcp")

        if act == "list":
            entries = client.fs_list(remote_path=remote_path)
            return _fmt(
                {
                    "slot": norm_slot,
                    "action": "list",
                    "remote_path": remote_path,
                    "count": len(entries),
                    "entries": entries,
                }
            )
        if act == "read":
            s_line = int(start_line)
            e_line = int(end_line)
            if s_line < 1:
                raise ValueError("`start_line` must be >= 1.")
            if e_line < s_line:
                raise ValueError("`end_line` must be >= `start_line`.")
            read_lines_fn = getattr(client, "fs_read_lines", None)
            if callable(read_lines_fn):
                res = read_lines_fn(remote_path=remote_path, start_line=s_line, end_line=e_line)
            else:
                raw = client.fs_read_text(remote_path=remote_path, max_bytes=262144)
                full_text = str(raw.get("content") or "")
                was_truncated = bool(raw.get("truncated", False))
                lines = full_text.splitlines()
                total_lines = len(lines)
                sliced = lines[s_line - 1 : e_line]
                actual_end = min(e_line, total_lines) if total_lines > 0 else 0
                res = {
                    "path": str(raw.get("path") or remote_path),
                    "content": "\n".join(sliced),
                    "sha256": "" if was_truncated else hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
                    "total_lines": total_lines,
                    "start_line": s_line,
                    "end_line": actual_end,
                    "truncated": was_truncated or (e_line < total_lines),
                }
            if isinstance(res, dict):
                res.setdefault("slot", norm_slot)
                res.setdefault("action", "read")
            return _fmt(res)
        if act == "inspect":
            res = client.fs_inspect(remote_path=remote_path)
            if isinstance(res, dict):
                res.setdefault("slot", norm_slot)
                res.setdefault("action", "inspect")
            return _fmt(res)
        if act == "find":
            res = client.fs_find(root=remote_path, name_glob=name_glob)
            if isinstance(res, dict):
                res.setdefault("slot", norm_slot)
                res.setdefault("action", "find")
            return _fmt(res)
        if act == "du":
            res = client.fs_du(remote_path=remote_path)
            if isinstance(res, dict):
                res.setdefault("slot", norm_slot)
                res.setdefault("action", "du")
            return _fmt(res)
        raise ValueError("`action` must be one of 'list', 'read', 'inspect', 'find', or 'du'.")


@mcp.tool(annotations=_RO_ANNOTATIONS)
def kaggle_hub(
    action: str = "search",
    category: str = "datasets",
    query: str = "",
    ref: str = "",
) -> str:
    """Browse Kaggle Hub datasets, models, competitions, leaderboards, and recent submissions (read-only).

    - `action='search'`: search `category` (`datasets`, `my_datasets`, `competitions`, `models`, `my_kernels`) with `query`.
    - `action='inspect'`: inspect detailed files/variations/info for `ref` in `category`.
    - `action='leaderboard'`: fetch top public leaderboard entries for competition `ref` (or `query`).
    - `action='submissions'`: fetch recent submissions and daily remaining allowance for competition `ref` (or `query`).
    """
    act = str(action or "search").strip().lower()
    cat = str(category or "datasets").strip().lower()
    with mcp_call_span("kaggle_hub", slot="all", summary=f"{act} {cat}: {ref or query}"):
        settings = load_settings()
        if act == "search":
            if cat not in _HUB_CATEGORIES:
                raise ValueError(
                    f"Invalid category {category!r}. Must be one of: {', '.join(sorted(_HUB_CATEGORIES))}."
                )
            rows = search_kaggle_hub(settings, category=cat, query=query)
            return _fmt(
                {
                    "action": "search",
                    "category": cat,
                    "query": query,
                    "count": len(rows),
                    "results": rows,
                }
            )
        if act == "inspect":
            if cat not in _HUB_CATEGORIES:
                raise ValueError(
                    f"Invalid category {category!r}. Must be one of: {', '.join(sorted(_HUB_CATEGORIES))}."
                )
            target_ref = str(ref or query).strip()
            if not target_ref:
                raise ValueError("`ref` is required when action is 'inspect'.")
            res = inspect_kaggle_hub_item(settings, category=cat, ref=target_ref)
            return _fmt({"action": "inspect", **res})
        if act == "leaderboard":
            comp_ref = str(ref or query).strip()
            if not comp_ref:
                raise ValueError("`ref` (competition slug or URL) is required when action is 'leaderboard'.")
            res = fetch_competition_leaderboard(settings, comp_ref)
            return _fmt({"action": "leaderboard", **res})
        if act == "submissions":
            comp_ref = str(ref or query).strip()
            if not comp_ref:
                raise ValueError("`ref` (competition slug or URL) is required when action is 'submissions'.")
            res = fetch_competition_submissions(settings, comp_ref)
            return _fmt({"action": "submissions", **res})
        raise ValueError("`action` must be one of 'search', 'inspect', 'leaderboard', or 'submissions'.")


@mcp.tool(annotations=_DESTRUCTIVE_NON_IDEMPOTENT_ANNOTATIONS)
def kaggle_submit(
    competition: str,
    file_path: str,
    message: str,
    from_remote: bool = False,
    slot: str = "1",
    cv_score: str = "",
    allow_last_submission: bool = False,
) -> str:
    """Validate and submit a prediction CSV to a Kaggle Competition (protected by Submission Gatekeeper).

    - Rejects missing, empty, binary, header-only, ragged, secret, or NaN/Inf/blank-cell CSVs BEFORE uploading.
    - Guards your daily submission quota and blocks consuming the very last remaining daily submission unless `allow_last_submission=True`.
    - Set `from_remote=True` to pull `file_path` directly from worker `slot` into a temporary sandbox before validation and submission.
    """
    with mcp_call_span(
        "kaggle_submit",
        slot=slot if from_remote else "all",
        summary=f"{competition}: {Path(file_path).name} (remote={from_remote})",
    ):
        if not str(file_path or "").strip():
            raise ValueError("`file_path` cannot be empty.")
        settings = load_settings()

        if from_remote:
            if is_secret_file(Path(file_path)):
                raise PermissionError(
                    f"Submission Gatekeeper refused secret/credential file '{Path(file_path).name}'."
                )
            norm_slot = normalize_slot(slot)
            client = WorkerClient(settings, slot=norm_slot, caller="mcp")
            with tempfile.TemporaryDirectory(prefix="kgsh_submit_") as tmp_dir:
                tmp_root = Path(tmp_dir).resolve()
                pull_res = client.fs_pull(remote_path=file_path, local_path=str(tmp_root))
                extracted_count = pull_res.get("extracted_count") if isinstance(pull_res, dict) else None
                sample_files = pull_res.get("sample_files") if isinstance(pull_res, dict) else None
                found = [
                    p.resolve()
                    for p in sorted(tmp_root.rglob("*"))
                    if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(tmp_root)
                ]
                if (
                    len(found) > 1
                    or (isinstance(extracted_count, int) and extracted_count > 1)
                    or (isinstance(sample_files, list) and len(sample_files) > 1)
                ):
                    count = max(
                        len(found),
                        int(extracted_count) if isinstance(extracted_count, int) else 0,
                        len(sample_files) if isinstance(sample_files, list) else 0,
                    )
                    raise ValueError(
                        f"Remote path '{file_path}' downloaded {count} files; specify a single CSV file path."
                    )
                if len(found) != 1:
                    raise FileNotFoundError(
                        f"Could not locate downloaded submission CSV for remote path '{file_path}'."
                    )
                candidate = found[0]
                res = submit_competition_file(
                    settings=settings,
                    competition=competition,
                    local_csv_path=str(candidate),
                    message=message,
                    cv_score=cv_score,
                    allow_last_submission=bool(allow_last_submission),
                )
                res["from_remote"] = True
                res["remote_path"] = file_path
                res["slot"] = norm_slot
                res["file"] = file_path
                return _fmt(res)

        res = submit_competition_file(
            settings=settings,
            competition=competition,
            local_csv_path=file_path,
            message=message,
            cv_score=cv_score,
            allow_last_submission=bool(allow_last_submission),
        )
        res["from_remote"] = False
        return _fmt(res)


@mcp.tool(annotations=_ADDITIVE_NON_IDEMPOTENT_ANNOTATIONS)
def kaggle_wheelhouse(
    packages: list[str],
    slug: str = "wheels",
    python_version: str = "312",
) -> str:
    """Download Linux x86_64 binary `.whl` packages and publish them as a private Kaggle Dataset for offline runs."""
    with mcp_call_span("kaggle_wheelhouse", slot="all", summary=f"{slug}: {','.join(packages[:4])}"):
        settings = load_settings()
        res = build_wheelhouse(settings=settings, packages=packages, slug=slug, python_version=python_version)
        return _fmt(res)


@mcp.tool(annotations=_ADDITIVE_NON_IDEMPOTENT_ANNOTATIONS)
def kaggle_batch_run(
    command: str,
    local_path: str = "",
    accelerator: str = "NvidiaTeslaT4",
    competition: str = "",
    enable_internet: bool = False,
    wheel_datasets: list[str] | None = None,
    mount_datasets: list[str] | None = None,
    mount_models: list[str] | None = None,
    slot: str = "batch-1",
) -> str:
    """Run an offline/competition batch job on high-end Kaggle hardware (`NvidiaL4x4`, `NvidiaRtxPro6000`, `TpuV5E8`).

    Automatically bundles `local_path` into a private code Dataset, installs offline wheels from `wheel_datasets`,
    executes `command` even when `enable_internet=False`, and streams logs via `kaggle_batch_logs`.
    """
    with mcp_call_span("kaggle_batch_run", slot=slot, summary=f"{accelerator}: {command}"):
        settings = load_settings()
        res = submit_offline_batch(
            settings=settings,
            command=command,
            local_path=local_path,
            slot=slot,
            accelerator=accelerator,
            competition=competition or None,
            enable_internet=enable_internet,
            wheel_datasets=wheel_datasets,
            mount_datasets=mount_datasets,
            mount_models=mount_models,
        )
        return _fmt(res)


@mcp.tool(annotations=_RO_ANNOTATIONS)
def kaggle_batch_logs(
    slot: str = "batch-1",
    kernel_ref: str = "",
    tail_lines: int = 100,
    grep: str = "",
    wait_sec: int = 5,
) -> str:
    """Stream live or completed logs from a Kaggle batch/competition kernel via Host SSE (works even with internet OFF)."""
    with mcp_call_span("kaggle_batch_logs", slot=slot, summary=f"slot={slot} tail={tail_lines}"):
        settings = load_settings()
        res = read_batch_logs_windowed(
            settings=settings,
            slot=slot,
            kernel_ref=kernel_ref,
            tail_lines=tail_lines,
            grep=grep,
            wait_sec=float(wait_sec),
        )
        return _fmt(res)


# ---------------------------------------------------------------------------
# MCP Resources (zero-network local context, strictly secret-free)
# ---------------------------------------------------------------------------


@mcp.resource(
    "kgsh://sessions",
    name="kgsh_sessions",
    description="Active local kgsh worker sessions (worker_token and proxy URL tokens strictly redacted).",
    mime_type="application/json",
)
def resource_sessions() -> str:
    """Return allowlist-sanitized active local sessions from sessions.json."""
    sessions = load_all_sessions()
    sanitized = {
        slot_key: _redact_resource_obj(_sanitize_session_for_resource(sessions[slot_key]))
        for slot_key in sorted(sessions.keys())
    }
    return _fmt({"count": len(sanitized), "slots": sanitized})


@mcp.resource(
    "kgsh://quota",
    name="kgsh_quota",
    description="Zero-network active slot summary, cached quota snapshot, and quota instructions.",
    mime_type="application/json",
)
def resource_quota() -> str:
    """Return lightweight (<5ms, zero-network, zero-secret) slot & cached quota summary."""
    sessions = load_all_sessions()
    slots_summary: list[dict[str, Any]] = []
    active_gpu_slots: list[str] = []
    for slot_key in sorted(sessions.keys()):
        sess = sessions[slot_key]
        acc = str(getattr(sess, "accelerator", "") or "")
        slots_summary.append(
            {
                "slot": slot_key,
                "mode": str(getattr(sess, "mode", "live")),
                "accelerator": acc,
                "attached": bool(getattr(sess, "attached", False)),
                "status": redact_proxy_url(str(getattr(sess, "status", ""))),
            }
        )
        if "CPU" not in acc.upper():
            active_gpu_slots.append(slot_key)
    return _fmt(
        {
            "active_slots_count": len(slots_summary),
            "active_gpu_slots_count": len(active_gpu_slots),
            "active_gpu_slots": active_gpu_slots,
            "slots": slots_summary,
            "cached_quota": _LAST_QUOTA_CACHE,
            "hint": "Call tool `kaggle_quota()` to fetch live weekly remaining GPU/TPU hours from Kaggle.",
        }
    )


@mcp.resource(
    "kgsh://project",
    name="kgsh_project",
    description="Parsed kgsh.toml project configuration and deterministic spec_hash (empty {} if absent).",
    mime_type="application/json",
)
def resource_project() -> str:
    """Return parsed kgsh.toml + spec_hash if present in cwd/parents, or `{}` if absent."""
    try:
        from .project import compute_spec_hash, load_project_config
    except ImportError:
        return "{}"
    try:
        cfg = load_project_config(Path.cwd())
    except Exception as exc:
        return _fmt({"error": _KGAT_TOKEN_RE.sub("***REDACTED***", redact_proxy_url(str(exc)))})
    if not cfg:
        return "{}"
    payload = dict(cfg)
    if not payload.get("spec_hash"):
        with contextlib.suppress(Exception):
            payload["spec_hash"] = compute_spec_hash(payload)
    return _fmt(_redact_resource_obj(payload))


# ---------------------------------------------------------------------------
# MCP Prompts (reusable AI Agent GPU & competition playbooks)
# ---------------------------------------------------------------------------


@mcp.prompt(
    name="kgsh_debug_oom",
    description="Playbook to diagnose CUDA VRAM OOM, host cgroup RAM OOM, or working disk exhaustion on a Kaggle worker.",
)
def kgsh_debug_oom(slot: str = "1", job_id: str = "") -> str:
    """Guide an AI agent through diagnosing OOM / disk failures on a Kaggle worker slot."""
    norm_slot = normalize_slot(slot)
    job_step = (
        f"2. Inspect job logs with `job_logs(job_id={job_id!r}, tail_lines=150, grep='OOM|OutOfMemory|Killed|MemoryError|No space|CUDA', slot={norm_slot!r})`."
        if str(job_id or "").strip()
        else f"2. List jobs with `job_list(slot={norm_slot!r})` and inspect failing logs via `job_logs(..., tail_lines=150, grep='OOM|OutOfMemory|Killed|MemoryError|No space|CUDA', slot={norm_slot!r})`."
    )
    return "\n".join(
        [
            f"# Debug OOM / Disk Failure on Kaggle Worker (slot `{norm_slot}`)",
            "",
            "Follow these diagnostic steps in order:",
            f"1. Call `kaggle_status(slot={norm_slot!r})` to inspect GPU VRAM usage, `cgroup_ram_pct`, `disk_working_pct`, and `diagnostics` (`CUDA_VRAM_OOM`, `HOST_RAM_OOM`, `WORKING_DISK_FULL`, `RAM_BRAKE_WARNING`).",
            job_step,
            f"3. Check `/kaggle/working` disk usage with `fs_inspect(action='du', remote_path='/kaggle/working', slot={norm_slot!r})`. If caches or old checkpoints fill the 19.5 GB working volume, run `kgsh clean -s {norm_slot}` or prune stale artifacts.",
            "4. Apply targeted fixes using `fs_inspect(action='read', ...)` + `fs_sync(direction='patch_text', expected_sha256=...)`:",
            "   - **CUDA VRAM OOM**: reduce micro-batch size, enable gradient accumulation, use `bf16`/`fp16` autocast, enable gradient checkpointing, and set `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True`.",
            "   - **Host cgroup RAM OOM (exit 137 / SIGKILL)**: lower DataLoader `num_workers` (`0` or `2`), disable `pin_memory` if tight, stream datasets lazily, and call `gc.collect()` between folds.",
            "   - **Working Disk Full**: keep caches in `/tmp/kgsh_cache` and publish large checkpoints directly via `fs_sync(direction='publish_dataset', ...)`.",
        ]
    )


@mcp.prompt(
    name="kgsh_train_and_monitor",
    description="End-to-end playbook to check quota, sync code, launch detached GPU training, monitor metrics, and shut down safely.",
)
def kgsh_train_and_monitor(script: str = "train.py", slot: str = "1") -> str:
    """Guide an AI agent through a disciplined Kaggle GPU training and cleanup workflow."""
    norm_slot = normalize_slot(slot)
    target_script = str(script or "train.py").strip() or "train.py"
    return "\n".join(
        [
            f"# Train & Monitor `{target_script}` on Kaggle GPU (slot `{norm_slot}`)",
            "",
            "1. Read `kgsh://sessions`, `kgsh://quota`, and `kgsh://project`, then call `kaggle_quota()` to verify remaining weekly GPU hours.",
            f"2. Ensure worker slot `{norm_slot}` is ready via `kaggle_up(slot={norm_slot!r})` (use `transport='direct'` for fast interactive boot or `transport='cloudflare'` for long 12h runs).",
            f"3. Sync project code with `fs_sync(direction='push', local_path='.', remote_path='/kaggle/working', slot={norm_slot!r})` and verify files via `fs_inspect(action='list', remote_path='/kaggle/working', slot={norm_slot!r})`.",
            "4. Never write API tokens (`HF_TOKEN`, `WANDB_API_KEY`, etc.) to files; ask the user to inject them into worker RAM via `kgsh secret set --from-env <VAR>`.",
            f"5. Launch detached training with `job_spawn(command='python3 {target_script}', cwd='/kaggle/working', name='train', slot={norm_slot!r})` (pin `gpu_ids='0'` or `'1'` on Dual-T4 for parallel runs).",
            f"6. Monitor progress with `job_logs(job_id=..., tail_lines=100, slot={norm_slot!r})` and `kaggle_status(slot={norm_slot!r})`. For surgical edits, use `fs_inspect(action='read', ...)` + `fs_sync(direction='patch_text', expected_sha256=...)`.",
            f"7. After completion, retrieve artifacts (`fs_sync(direction='pull', ...)` or `fs_sync(direction='publish_dataset', ...)`) and immediately call `kaggle_down(slot={norm_slot!r})` to preserve weekly GPU quota.",
        ]
    )


@mcp.prompt(
    name="kgsh_competition_submit",
    description="Safe Kaggle competition submission workflow using fs_inspect, kaggle_hub, and the kaggle_submit Gatekeeper.",
)
def kgsh_competition_submit(
    competition: str,
    remote_csv: str = "/kaggle/working/submission.csv",
) -> str:
    """Guide an AI agent through inspecting and safely submitting a competition CSV."""
    comp = str(competition or "").strip()
    csv_path = str(remote_csv or "/kaggle/working/submission.csv").strip()
    return "\n".join(
        [
            f"# Safe Competition Submission for `{comp}`",
            "",
            f"1. Check recent submissions and daily remaining allowance via `kaggle_hub(action='submissions', ref={comp!r})` and benchmark against `kaggle_hub(action='leaderboard', ref={comp!r})`.",
            f"2. Inspect the remote prediction CSV structure via `fs_inspect(action='inspect', remote_path={csv_path!r})` and preview top lines with `fs_inspect(action='read', remote_path={csv_path!r}, start_line=1, end_line=20)`.",
            "3. Verify column names, row count, ID alignment, and zero NaN/Inf/empty prediction cells.",
            f"4. Submit safely using `kaggle_submit(competition={comp!r}, file_path={csv_path!r}, from_remote=True, message='<model & features summary>', cv_score='<local CV score>')`.",
            "   - Note: the built-in Submission Gatekeeper automatically rejects malformed/NaN/empty CSVs and blocks consuming your very last daily submission unless you explicitly pass `allow_last_submission=True`.",
            f"5. Poll `kaggle_hub(action='submissions', ref={comp!r})` to record the public score, then call `kaggle_down()` if no further GPU runs are needed.",
        ]
    )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kgsh",
        description="kgsh (kaggle-shell-mcp) - Multi-Slot Kaggle GPU TUI Cockpit, Shell & MCP Server",
    )
    parser.add_argument("--version", action="version", version=f"kgsh {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("mcp", help="Run stdio MCP server explicitly")

    for ui_alias in ("ui", "top"):
        p_ui = sub.add_parser(ui_alias, help="Open native 60-FPS Rust TUI Cockpit (kgsh-tui)")
        p_ui.add_argument("-s", "--slot", default="1", help="Initial slot to focus (default: 1)")

    p_sh = sub.add_parser("shell", help="Attach interactive SSH-style bash REPL sharing state with MCP Agent")
    p_sh.add_argument("-s", "--slot", default="1", help="Target worker slot (default: 1)")
    p_sh.add_argument("--session", default="default", help="PTY session name")
    p_sh.add_argument("--timeout", type=int, default=300, help="Per-command timeout seconds")

    p_qt = sub.add_parser("quota", help="Display remaining weekly Kaggle GPU & TPU quota")
    p_qt.add_argument("--json", action="store_true", help="Output raw JSON instead of table")

    p_up = sub.add_parser("up", help="Boot 1 or 2 headless Kaggle GPU workers")
    p_up.add_argument("-s", "--slot", default="1", help="Slot ID ('1', '2', or '1,2' for dual parallel VMs)")
    p_up.add_argument("-a", "--acc", default="NvidiaTeslaT4", help="Accelerator (t4, l4, h100, tpuv5e8, cpu)")
    p_up.add_argument("--no-gpu", action="store_true", help="Boot CPU-only instance")
    p_up.add_argument("--idle", type=int, default=0, help="Optional idle auto-shutdown minutes (0 = disabled)")
    p_up.add_argument("--wait", type=int, default=240, help="Max seconds to wait for tunnel readiness")
    p_up.add_argument("--comp", default="", help="Attach competition slug")
    p_up.add_argument("--dataset", action="append", default=[], help="Mount Kaggle dataset owner/slug")
    p_up.add_argument("--model", action="append", default=[], help="Mount Kaggle Hub model slug")
    p_up.add_argument("--chain", action="store_true", help="Mount previous kernel output")
    p_up.add_argument(
        "--transport",
        choices=["auto", "direct", "cloudflare", "tailscale", "iroh"],
        default="auto",
        help="Worker transport (auto, direct, cloudflare, tailscale, iroh)",
    )
    p_up.add_argument(
        "--queue-timeout",
        type=int,
        default=0,
        help="Smart Queue Watchdog timeout in seconds before cancelling & retrying a QUEUED kernel",
    )
    p_up.add_argument(
        "--queue-retries",
        type=int,
        default=0,
        help="Max Smart Queue Watchdog retry attempts (capped at <= 3)",
    )

    p_st = sub.add_parser("status", help="Show kernel status and live GPU telemetry")
    p_st.add_argument("-s", "--slot", default="all", help="Slot ID or 'all' (default)")

    p_down = sub.add_parser("down", help="Gracefully shut down active Kaggle worker(s)")
    p_down.add_argument("-s", "--slot", default="1", help="Slot ID ('1', '2', or 'all')")
    p_down.add_argument("--pull", action="store_true", help="Download committed /kaggle/working outputs")
    p_down.add_argument("--out", default="./kaggle_outputs", help="Local output folder when --pull is set")
    p_down.add_argument("-f", "--force", action="store_true", help="Hard-cancel stuck/queued ephemeral kernel")

    p_exec = sub.add_parser("exec", help="Execute command in persistent remote PTY")
    p_exec.add_argument("command", help="Bash command string")
    p_exec.add_argument("-s", "--slot", default="1", help="Target worker slot")
    p_exec.add_argument("--session", default="default", help="PTY session name")
    p_exec.add_argument("--timeout", type=int, default=60, help="Timeout in seconds")
    p_exec.add_argument("-r", "--raw", action="store_true", help="Print plain output instead of JSON")

    p_spawn = sub.add_parser("spawn", help="Start detached background job")
    p_spawn.add_argument("command", help="Background command to run")
    p_spawn.add_argument("-s", "--slot", default="1", help="Target worker slot")
    p_spawn.add_argument("--gpus", default="", help="Pin CUDA_VISIBLE_DEVICES (e.g. '0' or '1')")
    p_spawn.add_argument("--cwd", default="/kaggle/working", help="Remote working directory")
    p_spawn.add_argument("--name", default="", help="Optional friendly job name")

    p_jobs = sub.add_parser("jobs", help="List background jobs")
    p_jobs.add_argument("-s", "--slot", default="1", help="Target worker slot")

    p_logs = sub.add_parser("logs", help="Tail or follow (-f) logs of a background job")
    p_logs.add_argument("job_id", help="Job identifier")
    p_logs.add_argument("-s", "--slot", default="1", help="Target worker slot")
    p_logs.add_argument("-f", "--follow", action="store_true", help="Stream live logs continuously (tail -f)")
    p_logs.add_argument("--tail", type=int, default=100, help="Number of tail lines")
    p_logs.add_argument("--grep", default="", help="Optional regex filter")

    p_kill = sub.add_parser("kill", help="Stop a running background job")
    p_kill.add_argument("job_id", help="Job identifier")
    p_kill.add_argument("-s", "--slot", default="1", help="Target worker slot")
    p_kill.add_argument("--signal", default="SIGTERM", help="Signal name (SIGTERM or SIGKILL)")

    p_push = sub.add_parser("push", help="Upload local file/directory to Kaggle")
    p_push.add_argument("local_path", help="Local source path")
    p_push.add_argument("remote_path", nargs="?", default="/kaggle/working", help="Remote destination directory")
    p_push.add_argument("-s", "--slot", default="1", help="Target worker slot")

    p_pull = sub.add_parser("pull", help="Download remote file/directory from Kaggle")
    p_pull.add_argument("remote_path", help="Remote source file or directory")
    p_pull.add_argument("local_path", nargs="?", default="./kaggle_pull", help="Local destination directory")
    p_pull.add_argument("-s", "--slot", default="1", help="Target worker slot")

    p_whl = sub.add_parser("wheels", help="Build Linux wheelhouse dataset for offline competitions")
    p_whl.add_argument("packages", nargs="+", help="Packages to bundle (e.g. peft bitsandbytes)")
    p_whl.add_argument("--slug", default="wheels", help="Dataset suffix slug")
    p_whl.add_argument("--py", default="312", help="Target Python version (e.g. 312 or 313)")

    p_brun = sub.add_parser("batch-run", help="Submit offline competition batch job (L4x4 / RTX Pro 6000)")
    p_brun.add_argument("command", help="Command to execute inside competition container")
    p_brun.add_argument("--path", default="", help="Local project folder to bundle as dataset")
    p_brun.add_argument("-s", "--slot", default="batch-1", help="Batch slot name")
    p_brun.add_argument("-a", "--acc", default="NvidiaTeslaT4", help="Accelerator (l4x4, rtx6000, t4, tpuv5e8)")
    p_brun.add_argument("--comp", default="", help="Competition slug")
    p_brun.add_argument("--internet", action="store_true", help="Enable internet (default: False for competitions)")
    p_brun.add_argument("--wheels", action="append", default=[], help="Wheelhouse dataset owner/slug")
    p_brun.add_argument("--dataset", action="append", default=[], help="Extra dataset owner/slug")
    p_brun.add_argument("--model", action="append", default=[], help="Kaggle Hub model slug")

    p_blogs = sub.add_parser("batch-logs", help="Read live Host SSE logs from offline/batch run")
    p_blogs.add_argument("-s", "--slot", default="batch-1", help="Batch slot name")
    p_blogs.add_argument("--kernel", default="", help="Explicit owner/kernel-slug[/version]")
    p_blogs.add_argument("--tail", type=int, default=100, help="Tail lines")
    p_blogs.add_argument("--grep", default="", help="Regex filter")
    p_blogs.add_argument("--wait", type=int, default=5, help="SSE collection window seconds")

    p_att = sub.add_parser(
        "attach",
        help="Attach to an already-running Kaggle Interactive Notebook via Jupyter proxy URL",
    )
    p_att.add_argument("link", help="Kaggle Jupyter Proxy HTTPS URL")
    p_att.add_argument("-s", "--slot", default="1", help="Target slot (default: 1)")
    p_att.add_argument("-f", "--force", action="store_true", help="Replace an existing session in this slot")

    p_init = sub.add_parser("init", help="Setup wizard for Kaggle credentials (.env)")
    p_init.add_argument("--username", default="", help="Kaggle username")
    p_init.add_argument("--key", default="", help="Kaggle API token (KGAT_...) or legacy key")
    p_init.add_argument("--non-interactive", action="store_true", help="Run without interactive prompts")

    p_doc = sub.add_parser("doctor", help="Run 8-layer zero-GPU-cost environment & Kaggle health diagnostic")
    p_doc.add_argument("--comp", default="", help="Optional competition slug to verify rules acceptance")
    p_doc.add_argument("--no-net", action="store_true", help="Skip network reachability checks")
    p_doc.add_argument("--json", action="store_true", help="Output raw JSON report")

    p_setup = sub.add_parser(
        "setup",
        help="Configure MCP client (claude, cursor, windsurf, codex, antigravity)",
    )
    p_setup.add_argument("client", help="Target MCP client name (claude, cursor, windsurf, codex, antigravity)")
    p_setup.add_argument("--dry-run", action="store_true", help="Preview changes without writing to disk")
    p_setup.add_argument("--config", default="", help="Explicit path to target MCP config file")
    p_setup.add_argument(
        "--with-skill",
        action="store_true",
        help="Generate or idempotently update the client's kgsh AI Agent best-practices guide",
    )

    p_run = sub.add_parser("run", help="Sync project and execute a Python script, notebook (.ipynb), or command on GPU")
    p_run.add_argument("target", help="Script (.py), notebook (.ipynb), or command to run on Kaggle")
    p_run.add_argument("-s", "--slot", default="", help="Target worker slot (defaults to kgsh.toml or '1')")
    p_run.add_argument("-d", "--detach", action="store_true", help="Run detached in background and return immediately")
    p_run.add_argument("--gpus", default="", help="Pin CUDA_VISIBLE_DEVICES (e.g. '0' or '1')")
    p_run.add_argument(
        "--pull",
        nargs="?",
        const="./kaggle_outputs",
        default="",
        help="Pull remote outputs after completion (optional local directory, default ./kaggle_outputs)",
    )
    p_run.add_argument("--down", action="store_true", help="Shut down worker slot after command completes")
    p_run.add_argument("--notify", action="store_true", help="Emit completion notification / terminal bell")
    p_run.add_argument("--nb-out", default="", help="Local output path for executed .ipynb notebook")
    p_run.add_argument(
        "extra_args",
        nargs="*",
        help="Extra arguments forwarded to target script (prefix with '--')",
    )

    p_watch = sub.add_parser("watch", help="Watch local folder and delta-sync changed files to Kaggle worker")
    p_watch.add_argument("local_dir", nargs="?", default=".", help="Local directory to watch (default: .)")
    p_watch.add_argument(
        "remote_path",
        nargs="?",
        default="/kaggle/working",
        help="Remote destination directory (default: /kaggle/working)",
    )
    p_watch.add_argument("-s", "--slot", default="1", help="Target worker slot (default: 1)")
    p_watch.add_argument("--interval", type=float, default=0.8, help="Debounce poll interval seconds (default: 0.8)")

    p_fwd = sub.add_parser(
        "forward",
        help="Forward a loopback local port to a remote worker port (TensorBoard/Gradio/vLLM)",
    )
    p_fwd.add_argument("spec", help="Port spec: '<port>' (e.g. 6006) or '<local>:<remote>' (e.g. 8080:6006)")
    p_fwd.add_argument("-s", "--slot", default="1", help="Target worker slot (default: 1)")
    p_fwd.add_argument(
        "--bind",
        default="127.0.0.1",
        help="Loopback bind host only (127.0.0.1, localhost, or ::1; default: 127.0.0.1)",
    )

    p_gc = sub.add_parser("gc", help="Discover and optionally clean stale kgsh-managed Kaggle kernels & temp datasets")
    p_gc.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete candidate managed resources (default is safe dry-run)",
    )
    p_gc.add_argument("--no-datasets", action="store_true", help="Skip managed temporary datasets")
    p_gc.add_argument("--no-kernels", action="store_true", help="Skip managed ephemeral kernels")
    p_gc.add_argument("--json", action="store_true", help="Output raw JSON report")

    p_clean = sub.add_parser("clean", help="Clear worker /tmp/kgsh_cache scratch cache and stale finished logs")
    p_clean.add_argument("-s", "--slot", default="1", help="Target worker slot (default: 1)")

    p_sec = sub.add_parser("secret", help="Manage RAM-only worker secrets vault (never written to disk)")
    p_sec.add_argument("-s", "--slot", default=None, help="Target worker slot (default: 1)")
    sec_sub = p_sec.add_subparsers(dest="secret_cmd", required=True)

    p_sec_set = sec_sub.add_parser("set", help="Store secret env vars in worker RAM vault")
    p_sec_set.add_argument(
        "items",
        nargs="*",
        help="KEY=VALUE pairs or KEY names (prompts securely via getpass/stdin when '=VALUE' omitted)",
    )
    p_sec_set.add_argument(
        "--from-env",
        action="append",
        default=[],
        metavar="NAME",
        help="Read secret value from local environment variable NAME (avoids shell history exposure)",
    )
    p_sec_set.add_argument(
        "--stdin",
        dest="from_stdin",
        metavar="NAME",
        default="",
        help="Read a single secret value for NAME from stdin",
    )
    p_sec_set.add_argument("-s", "--slot", dest="sub_slot", default=None, help="Target worker slot (default: 1)")

    p_sec_list = sec_sub.add_parser("list", help="List secret key names stored in worker RAM vault (never values)")
    p_sec_list.add_argument("-s", "--slot", dest="sub_slot", default=None, help="Target worker slot (default: 1)")

    p_sec_clear = sec_sub.add_parser("clear", help="Clear specific secret keys (or all if omitted)")
    p_sec_clear.add_argument("names", nargs="*", help="Secret key names to remove (omit to clear all)")
    p_sec_clear.add_argument("-s", "--slot", dest="sub_slot", default=None, help="Target worker slot (default: 1)")

    return parser


def _collect_secret_set_map(args: argparse.Namespace) -> dict[str, str]:
    """Build {NAME: VALUE} map from --from-env, --stdin, KEY (getpass/stdin), or KEY=VALUE items."""
    secrets_map: dict[str, str] = {}

    for env_name in args.from_env:
        name = str(env_name or "").strip()
        if not name:
            raise ValueError("--from-env requires a non-empty variable name.")
        val = os.environ.get(name)
        if val is None or val == "":
            raise ValueError(f"Local environment variable '{name}' is unset or empty.")
        secrets_map[name] = val

    if args.from_stdin:
        name = str(args.from_stdin).strip()
        if not name:
            raise ValueError("--stdin requires a non-empty variable name.")
        val = sys.stdin.read().rstrip("\r\n")
        if not val:
            raise ValueError(f"No value read from stdin for secret '{name}'.")
        secrets_map[name] = val

    for item in args.items:
        raw = str(item)
        if "=" in raw:
            name, val = raw.split("=", 1)
            name = name.strip()
            if not name:
                raise ValueError("Secret name must not be empty.")
            secrets_map[name] = val
        else:
            name = raw.strip()
            if not name:
                raise ValueError("Secret name must not be empty.")
            if sys.stdin.isatty():
                val = getpass.getpass(f"Secret value for {name}: ")
            else:
                val = sys.stdin.readline().rstrip("\r\n")
            if not val:
                raise ValueError(f"No value provided for secret '{name}'.")
            secrets_map[name] = val

    if not secrets_map:
        raise ValueError("Provide KEY=VALUE, KEY, --from-env NAME, or --stdin NAME.")
    return secrets_map


def _run_cli(argv: list[str]) -> None:
    parser = _build_cli_parser()
    passthrough_extra: list[str] = []
    parse_argv = list(argv)
    if parse_argv and parse_argv[0] == "run" and "--" in parse_argv:
        sep_idx = parse_argv.index("--")
        passthrough_extra = parse_argv[sep_idx + 1 :]
        parse_argv = parse_argv[:sep_idx]
    args = parser.parse_args(parse_argv)

    if args.cmd == "mcp":
        mcp.run(transport="stdio")
    elif args.cmd in {"ui", "top"}:
        from .tui_bin import ensure_tui_binary

        try:
            exe_path = ensure_tui_binary()
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
        rc = subprocess.run(
            [
                str(exe_path),
                "--slot",
                normalize_slot(args.slot),
                "--state-dir",
                str(config.STATE_DIR),
                "--python",
                sys.executable,
            ],
            check=False,
        ).returncode
        sys.exit(rc)
    elif args.cmd == "shell":
        from .repl import run_interactive_shell

        sys.exit(
            run_interactive_shell(
                settings=_load_settings_for_slot(args.slot),
                slot=args.slot,
                session=args.session,
                timeout_sec=float(args.timeout),
            )
        )
    elif args.cmd == "quota":
        qdata = fetch_quota_summary(load_settings())
        if args.json:
            print(_fmt(qdata))
        else:
            from .repl import render_quota_table

            render_quota_table(qdata)
    elif args.cmd == "up":
        acc = "cpu" if args.no_gpu else args.acc
        print(
            _kaggle_up_impl(
                gpu=not args.no_gpu,
                accelerator=acc,
                slot=args.slot,
                idle_timeout_min=args.idle,
                competition=args.comp,
                mount_datasets=args.dataset or None,
                mount_models=args.model or None,
                chain_previous_output=args.chain,
                wait_ready_sec=args.wait,
                transport=args.transport,
                queue_timeout_sec=args.queue_timeout,
                queue_retries=args.queue_retries,
            )
        )
    elif args.cmd == "attach":
        res = attach_session(link=args.link, slot=args.slot, force=args.force, caller="cli")
        print(_fmt(res))
    elif args.cmd == "init":
        from .onboarding import run_init_wizard

        res = run_init_wizard(
            non_interactive=args.non_interactive,
            username=args.username,
            key=args.key,
        )
        print(_fmt(res))
        if isinstance(res, dict) and res.get("ok") is False:
            sys.exit(1)
    elif args.cmd == "doctor":
        from .onboarding import format_doctor_report, run_doctor

        report = run_doctor(
            check_network=not args.no_net,
            competition=args.comp,
        )
        if args.json:
            print(_fmt(report))
        else:
            print(format_doctor_report(report))
    elif args.cmd == "setup":
        from .onboarding import run_setup_mcp

        cfg_path = Path(args.config).expanduser() if args.config else None
        setup_kwargs: dict[str, Any] = {
            "dry_run": args.dry_run,
            "config_path": cfg_path,
        }
        if args.with_skill:
            setup_kwargs["with_skill"] = True
        else:
            try:
                if "with_skill" in inspect.signature(run_setup_mcp).parameters:
                    setup_kwargs["with_skill"] = False
            except (TypeError, ValueError):
                pass
        res = run_setup_mcp(args.client, **setup_kwargs)
        print(_fmt(res))
        if isinstance(res, dict) and res.get("ok") is False:
            sys.exit(1)
    elif args.cmd == "run":
        from .runner import run_project_command

        extra_args = list(args.extra_args or []) + passthrough_extra
        if extra_args and extra_args[0] == "--":
            extra_args = extra_args[1:]
        settings = _load_settings_for_slot(args.slot or "1")
        res = run_project_command(
            settings,
            args.target,
            extra_args=extra_args or None,
            slot=args.slot,
            detach=args.detach,
            gpu_ids=args.gpus,
            pull_dir=args.pull,
            auto_down=args.down,
            notify=args.notify,
            nb_out=args.nb_out,
        )
        print(_fmt(res))
        if isinstance(res, dict) and res.get("ok") is False:
            rc_val = res.get("exit_code")
            sys.exit(int(rc_val) if isinstance(rc_val, int) and rc_val != 0 else 1)
    elif args.cmd == "watch":
        from .runner import watch_and_sync

        res = watch_and_sync(
            _load_settings_for_slot(args.slot),
            args.local_dir,
            remote_path=args.remote_path,
            slot=args.slot,
            interval_sec=float(args.interval),
        )
        if res is not None:
            print(_fmt(res))
    elif args.cmd == "forward":
        bind_host, local_port, remote_port = _parse_forward_spec(args.spec, default_bind=args.bind)
        from .forward import run_port_forward

        run_port_forward(
            _load_settings_for_slot(args.slot),
            local_port=local_port,
            remote_port=remote_port,
            slot=args.slot,
            bind_host=bind_host,
        )
    elif args.cmd == "gc":
        from .gc import run_gc

        report = run_gc(
            load_settings(),
            dry_run=not args.apply,
            include_datasets=not args.no_datasets,
            include_kernels=not args.no_kernels,
        )
        if args.json:
            print(_fmt(report))
        else:
            print(_format_gc_report(report))
        if isinstance(report, dict) and report.get("ok") is False:
            sys.exit(1)
    elif args.cmd == "clean":
        norm_slot = normalize_slot(args.slot)
        client = WorkerClient(_load_settings_for_slot(norm_slot), slot=norm_slot, caller="cli")
        clean_fn = getattr(client, "clean_cache", None)
        if not callable(clean_fn):
            raise RuntimeError(
                "WorkerClient.clean_cache is unavailable in this build; upgrade worker runtime to v1.2+."
            )
        res = clean_fn()
        if isinstance(res, dict):
            res.setdefault("slot", norm_slot)
        print(_fmt(res))
    elif args.cmd == "secret":
        target_slot = args.sub_slot or args.slot or "1"
        client = WorkerClient(_load_settings_for_slot(target_slot), slot=target_slot, caller="cli")
        if args.secret_cmd == "set":
            secrets_map = _collect_secret_set_map(args)
            try:
                res = client.secrets_set(secrets_map)
            except Exception as exc:
                safe_err = str(exc)
                for secret_val in sorted(
                    (v for v in secrets_map.values() if v),
                    key=len,
                    reverse=True,
                ):
                    safe_err = safe_err.replace(secret_val, "***REDACTED***")
                raise RuntimeError(redact_proxy_url(safe_err)) from None
            print(_fmt(res))
        elif args.secret_cmd == "list":
            print(_fmt(client.secrets_list()))
        elif args.secret_cmd == "clear":
            print(_fmt(client.secrets_clear(args.names or None)))
    elif args.cmd == "status":
        print(kaggle_status(slot=args.slot))
    elif args.cmd == "down":
        print(kaggle_down(slot=args.slot, pull_outputs=args.pull, local_output_dir=args.out, force=args.force))
    elif args.cmd == "exec":
        res = WorkerClient(_load_settings_for_slot(args.slot), slot=args.slot, caller="cli").term_exec(
            command=args.command,
            session=args.session,
            timeout_sec=float(args.timeout),
        )
        res["slot"] = normalize_slot(args.slot)
        if args.raw:
            out = res.get("output") or ""
            if out:
                print(out)
            sys.exit(int(res.get("exit_code") or 0))
        print(_fmt(res))
    elif args.cmd == "spawn":
        res = WorkerClient(_load_settings_for_slot(args.slot), slot=args.slot, caller="cli").job_spawn(
            command=args.command,
            cwd=args.cwd,
            name=args.name,
            gpu_ids=args.gpus,
        )
        res["slot"] = normalize_slot(args.slot)
        print(_fmt(res))
    elif args.cmd == "jobs":
        print(job_list(slot=args.slot))
    elif args.cmd == "logs":
        if args.follow:
            from .repl import stream_job_logs

            sys.exit(stream_job_logs(_load_settings_for_slot(args.slot), job_id=args.job_id, slot=args.slot))
        print(job_logs(job_id=args.job_id, tail_lines=args.tail, grep=args.grep, slot=args.slot))
    elif args.cmd == "kill":
        print(job_kill(job_id=args.job_id, signal=args.signal, slot=args.slot))
    elif args.cmd == "push":
        print(fs_sync(direction="push", local_path=args.local_path, remote_path=args.remote_path, slot=args.slot))
    elif args.cmd == "pull":
        print(fs_sync(direction="pull", local_path=args.local_path, remote_path=args.remote_path, slot=args.slot))
    elif args.cmd == "wheels":
        print(kaggle_wheelhouse(packages=args.packages, slug=args.slug, python_version=args.py))
    elif args.cmd == "batch-run":
        print(
            kaggle_batch_run(
                command=args.command,
                local_path=args.path,
                accelerator=args.acc,
                competition=args.comp,
                enable_internet=args.internet,
                wheel_datasets=args.wheels or None,
                mount_datasets=args.dataset or None,
                mount_models=args.model or None,
                slot=args.slot,
            )
        )
    elif args.cmd == "batch-logs":
        print(
            kaggle_batch_logs(
                slot=args.slot,
                kernel_ref=args.kernel,
                tail_lines=args.tail,
                grep=args.grep,
                wait_sec=args.wait,
            )
        )


def main() -> None:
    argv = sys.argv[1:]
    if not argv:
        mcp.run(transport="stdio")
        return
    if argv[0] == "--cli":
        argv = argv[1:]
    _run_cli(argv)


if __name__ == "__main__":
    main()
