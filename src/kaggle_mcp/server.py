"""kaggle-shell-mcp (`kgsh`) Server & CLI entrypoint exposing 14 MCP tools + TUI Cockpit & REPL."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import subprocess
import sys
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

from . import __version__, config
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
from .launcher import (
    TERMINAL_KERNEL_STATUSES,
    fetch_remote_state,
    get_kaggle_api,
    get_kernel_status,
    launch_workers_multi,
    shutdown_slot,
)
from .quota import fetch_quota_summary

logging.getLogger("httpx").setLevel(logging.WARNING)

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

mcp = _MCPServerClass(
    "kaggle-shell-mcp",
    instructions=(
        "Control up to 2 concurrent headless Kaggle GPU sessions (`slot='1'`, `slot='2'`), attach to "
        "running Kaggle Interactive Notebooks (`kaggle_attach`), or run offline Competition GPUs "
        "(`NvidiaL4x4`, `NvidiaRtxPro6000`). Check weekly GPU/TPU allowance first via `kaggle_quota`. "
        "Use `kaggle_up` / `kaggle_attach` + `term_exec` / `job_spawn` / `fs_sync` for interactive GPU "
        "sessions with internet; use `kaggle_wheelhouse` + `kaggle_batch_run` + `kaggle_batch_logs` when "
        "competition hardware forces `enable_internet=False`. Call `kaggle_down` when finished to "
        "preserve weekly GPU quota (or safely detach an attached notebook)."
    ),
)


def _fmt(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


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
    with mcp_call_span("kaggle_quota", slot="all", summary="weekly GPU/TPU quota"):
        settings = load_settings()
        return _fmt(fetch_quota_summary(settings))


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
    progress_cb: Callable[[float, float | None, str], None] | None = None,
) -> str:
    with mcp_call_span("kaggle_up", slot=slot, summary=f"acc={accelerator} slot={slot}"):
        settings = load_settings()
        slots = [s.strip() for s in slot.split(",") if s.strip()] or ["1"]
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
    ctx: Context | None = None,
) -> str:
    """Provision 1 or 2 concurrent headless Kaggle GPU workers (stays alive up to 11h40m; 8h40m on TPU).

    - `slot`: `'1'` (default), `'2'` for a second parallel GPU VM, or `'1,2'` to boot both GPU VMs simultaneously!
    - `accelerator`: `'NvidiaTeslaT4'` (default 2x15GB), `'NvidiaL4'`, `'NvidiaH100'`, `'TpuV5E8'`, or `'cpu'`.
    - `idle_timeout_min`: `0` = disabled by default; set e.g. `30` for optional idle auto-shutdown.
    - `competition`: competition slug to attach (`competition_sources`). Note: if the competition forces internet OFF, use `kaggle_batch_run` instead.
    - `mount_datasets` / `mount_models`: attach Kaggle Datasets or Kaggle Hub Models at `/kaggle/input`.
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
    local_path: str,
    remote_path: str = "/kaggle/working",
    slot: str = "1",
) -> str:
    """Synchronize files or directories between local machine and Kaggle worker `slot` (`push` or `pull`)."""
    with mcp_call_span("fs_sync", slot=slot, summary=f"{direction}: {local_path} <-> {remote_path}"):
        settings = _load_settings_for_slot(slot)
        client = WorkerClient(settings, slot=slot, caller="mcp")
        mode = direction.strip().lower()
        if mode == "push":
            return _fmt(client.fs_push(local_path=local_path, remote_path=remote_path))
        if mode == "pull":
            return _fmt(client.fs_pull(remote_path=remote_path, local_path=local_path))
        raise ValueError("`direction` must be 'push' or 'pull'.")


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


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kgsh",
        description="kgsh (kaggle-shell-mcp) — Multi-Slot Kaggle GPU TUI Cockpit, Shell & MCP Server",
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
    args = parser.parse_args(argv)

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

        try:
            settings: Settings | None = load_settings()
        except Exception:
            settings = None
        report = run_doctor(
            settings,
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
        res = run_setup_mcp(
            args.client,
            dry_run=args.dry_run,
            config_path=cfg_path,
        )
        print(_fmt(res))
        if isinstance(res, dict) and res.get("ok") is False:
            sys.exit(1)
    elif args.cmd == "secret":
        target_slot = args.sub_slot or args.slot or "1"
        client = WorkerClient(_load_settings_for_slot(target_slot), slot=target_slot, caller="cli")
        if args.secret_cmd == "set":
            secrets_map = _collect_secret_set_map(args)
            try:
                res = client.secrets_set(secrets_map)
            except Exception as exc:
                safe_err = str(exc)
                for secret_val in secrets_map.values():
                    if secret_val:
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
