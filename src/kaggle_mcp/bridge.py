"""JSON stdin/stdout CLI bridge exposing Kaggle SDK & launcher helpers to the native Rust TUI."""

from __future__ import annotations

import contextlib
import ctypes
import inspect
import io
import json
import os
import re
import signal
import sys
import urllib.parse
from typing import Any, BinaryIO

from . import attach as _attach
from . import launcher as _launcher
from .attach import redact_proxy_url
from .batch import read_batch_logs_windowed
from .client import WorkerClient, WorkerSessionStoppedError
from .config import (
    Settings,
    load_active_session,
    load_settings,
    normalize_slot,
)
from .kaggle_hub import (
    delete_kaggle_kernel,
    download_kaggle_hub_item,
    fetch_kernel_logs,
    inspect_kaggle_hub_item,
    search_kaggle_hub,
    submit_competition_file,
)
from .launcher import launch_workers_multi, normalize_str_list, shutdown_slot
from .quota import fetch_quota_summary

_VALID_TRANSPORTS = frozenset({"auto", "direct", "cloudflare", "tailscale", "iroh"})
_LINK_PATH_TOKEN_RE = re.compile(r"/k/[^/\s?#]+/([^/\s?#]+)")


def _extract_link_secrets(link: str) -> tuple[str, ...]:
    """Extract proxy path/query tokens from a raw URL for defense-in-depth redaction."""
    raw = str(link or "").strip()
    if not raw:
        return ()
    found: list[str] = []
    parsed = urllib.parse.urlsplit(raw)
    m = _LINK_PATH_TOKEN_RE.search(parsed.path or "")
    if m and m.group(1):
        found.append(m.group(1))
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        if k.lower() in {"token", "access_token", "auth", "key"} and v:
            found.append(v)
    return tuple(found)


def _redact_data(obj: Any, *, extra_secrets: tuple[str, ...] = ()) -> Any:
    """Recursively scrub proxy tokens and worker_token from JSON-like bridge payloads."""
    if isinstance(obj, str):
        return redact_proxy_url(obj, extra_secrets=extra_secrets)
    if isinstance(obj, dict):
        return {
            k: _redact_data(v, extra_secrets=extra_secrets)
            for k, v in obj.items()
            if str(k).lower() != "worker_token"
        }
    if isinstance(obj, list):
        return [_redact_data(v, extra_secrets=extra_secrets) for v in obj]
    if isinstance(obj, tuple):
        return [_redact_data(v, extra_secrets=extra_secrets) for v in obj]
    return obj


def _supported_boot_kwargs(fn: Any) -> set[str] | None:
    """Return accepted keyword arg names for `launch_workers_multi`, or None if `**kwargs`."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return set()
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if fn is _launcher.launch_workers_multi:
        try:
            worker_sig = inspect.signature(_launcher.launch_worker)
        except (TypeError, ValueError):
            return None if has_var_kw else set(params.keys())
        worker_params = worker_sig.parameters
        worker_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in worker_params.values())
        if has_var_kw and worker_var_kw:
            return None
        if worker_var_kw:
            return set(params.keys())
        if has_var_kw:
            return set(worker_params.keys()) | {"slots"}
        return (set(params.keys()) & set(worker_params.keys())) | {"slots"}
    if has_var_kw:
        return None
    return set(params.keys())


def _parse_nonneg_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, str) and not val.strip():
        return 0
    return max(0, int(val))


def dispatch_bridge_action(action: str, payload: dict[str, Any]) -> Any:
    """Execute a Kaggle platform action cleanly and return a JSON-serializable result."""
    act = str(action or "").strip().lower()
    if act == "__ping__":
        return {"pong": True, "pid": os.getpid()}

    if act == "refresh_endpoint":
        slot = normalize_slot(str(payload.get("slot") or "1"))
        sess = load_active_session(slot)
        if not sess:
            return {"stopped": True, "message": f"No active session for slot '{slot}'."}
        if getattr(sess, "attached", False):
            return {"stopped": False, "updated": False}
        settings = load_settings()
        try:
            updated = WorkerClient(settings, slot=slot, caller="tui", session_override=sess)._refresh_endpoint(sess)
        except WorkerSessionStoppedError as exc:
            return {"stopped": True, "message": str(exc)}
        if updated is None:
            return {"stopped": False, "updated": False}
        return {
            "stopped": False,
            "updated": True,
            "tunnel_url": updated.tunnel_url,
            "ts_url": updated.ts_url,
            "base_url": updated.base_url,
        }

    if act == "attach":
        link = str(payload.get("link") or "").strip()
        if not link:
            raise ValueError("Attach link must not be empty.")
        slot = normalize_slot(str(payload.get("slot") or "1"))
        force = bool(payload.get("force", False))
        extra_secrets = _extract_link_secrets(link)
        attach_fn = _attach.attach_session
        attach_kwargs: dict[str, Any] = {
            "slot": slot,
            "force": force,
        }
        try:
            attach_sig = inspect.signature(attach_fn)
            attach_params = attach_sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in attach_params.values())
        except (TypeError, ValueError):
            attach_params = {}
            accepts_var_kw = False
        if accepts_var_kw or "caller" in attach_params:
            attach_kwargs["caller"] = "tui"
        if payload.get("wait_ready_sec") is not None and (
            accepts_var_kw or "wait_ready_sec" in attach_params
        ):
            attach_kwargs["wait_ready_sec"] = max(5.0, float(payload["wait_ready_sec"]))
        try:
            res = attach_fn(link, **attach_kwargs)
        except ValueError as exc:
            raise ValueError(redact_proxy_url(str(exc), extra_secrets=extra_secrets)) from None
        except Exception as exc:
            raise RuntimeError(redact_proxy_url(str(exc), extra_secrets=extra_secrets)) from None
        return _redact_data(res, extra_secrets=extra_secrets)

    if act == "down":
        slot = normalize_slot(str(payload.get("slot") or "1"))
        force = bool(payload.get("force", False))
        sess = load_active_session(slot)
        try:
            settings = load_settings()
        except RuntimeError:
            if getattr(sess, "attached", False):
                settings = Settings(kaggle_username="attached", kaggle_secret="")
            else:
                raise
        return shutdown_slot(settings, slot, force=force, caller="tui")

    settings = load_settings()

    if act == "quota":
        return fetch_quota_summary(settings)

    if act == "boot":
        slots_raw = payload.get("slots") or "1"
        if isinstance(slots_raw, str):
            slots = [s.strip() for s in slots_raw.split(",") if s.strip()] or ["1"]
        else:
            slots = [str(s).strip() for s in slots_raw if str(s).strip()] or ["1"]
        acc = str(payload.get("accelerator") or "NvidiaTeslaT4")
        ds = normalize_str_list(payload.get("datasets"))
        mdls = normalize_str_list(payload.get("models"))
        comp = str(payload.get("competition") or "").strip() or None
        idle = max(0, int(payload.get("idle_timeout_min") or 0))
        chain = bool(payload.get("chain_previous_output", False))
        wait_sec = max(30, int(payload.get("wait_ready_sec") or 240))
        boot_kwargs: dict[str, Any] = {
            "settings": settings,
            "slots": slots,
            "gpu": acc.lower() != "cpu",
            "accelerator": acc,
            "idle_timeout_min": idle,
            "mount_datasets": ds or None,
            "mount_models": mdls or None,
            "competition": comp,
            "chain_previous_output": chain,
            "wait_ready_sec": wait_sec,
        }
        optional_boot: dict[str, Any] = {}
        raw_transport = str(payload.get("transport") or "").strip().lower()
        if raw_transport:
            if raw_transport not in _VALID_TRANSPORTS:
                raise ValueError(f"Unsupported transport: {raw_transport!r}")
            optional_boot["transport"] = raw_transport
        if "queue_timeout_sec" in payload and payload.get("queue_timeout_sec") is not None:
            optional_boot["queue_timeout_sec"] = _parse_nonneg_int(payload.get("queue_timeout_sec"))
        if "queue_retries" in payload and payload.get("queue_retries") is not None:
            optional_boot["queue_retries"] = min(3, _parse_nonneg_int(payload.get("queue_retries")))

        supported = _supported_boot_kwargs(launch_workers_multi)
        for key, val in optional_boot.items():
            if supported is None or key in supported:
                boot_kwargs[key] = val

        try:
            res = launch_workers_multi(**boot_kwargs)
        except ValueError as exc:
            raise ValueError(redact_proxy_url(str(exc))) from None
        except Exception as exc:
            raise RuntimeError(redact_proxy_url(str(exc))) from None
        return _redact_data(res)

    if act == "hub_search":
        return search_kaggle_hub(
            settings,
            category=str(payload.get("category") or "datasets"),
            query=str(payload.get("query") or ""),
        )

    if act == "hub_inspect":
        return inspect_kaggle_hub_item(
            settings,
            category=str(payload.get("category") or "datasets"),
            ref=str(payload.get("ref") or ""),
        )

    if act == "hub_download":
        dest = download_kaggle_hub_item(
            settings,
            category=str(payload.get("category") or "datasets"),
            ref=str(payload.get("ref") or ""),
            base_dir=str(payload.get("base_dir") or "./kaggle_downloads"),
        )
        return {"ok": True, "dest": dest}

    if act == "hub_kernel_logs":
        text = fetch_kernel_logs(
            settings,
            kernel_ref=str(payload.get("kernel_ref") or ""),
            tail_lines=int(payload.get("tail_lines") or 120),
        )
        return {"logs": text}

    if act == "hub_kernel_delete":
        return delete_kaggle_kernel(settings, kernel_ref=str(payload.get("kernel_ref") or ""))

    if act == "submit_csv":
        return submit_competition_file(
            settings,
            competition=str(payload.get("competition") or ""),
            local_csv_path=str(payload.get("local_csv_path") or ""),
            message=str(payload.get("message") or "Submitted via kgsh"),
        )

    if act == "batch_logs":
        slot = normalize_slot(str(payload.get("slot") or "1"))
        return read_batch_logs_windowed(
            settings,
            slot=slot,
            tail_lines=int(payload.get("tail_lines") or 80),
            wait_sec=float(payload.get("wait_sec") or 2.0),
        )

    raise ValueError(f"Unknown bridge action: {action!r}")


def _set_parent_death_signal() -> bool:
    """Ask Linux kernel to SIGTERM us when parent exits; returns False if parent already died."""
    if not sys.platform.startswith("linux"):
        return True
    orig_ppid = os.getppid()
    try:
        libc = ctypes.CDLL(None)
        pr_set_pdeathsig = 1
        libc.prctl(pr_set_pdeathsig, int(signal.SIGTERM))
    except Exception:
        return True
    return os.getppid() == orig_ppid


def _detach_rpc_stdout() -> io.RawIOBase:
    """Duplicate fd 1 for raw NDJSON RPC output and redirect fd 1 -> fd 2 (stderr)."""
    with contextlib.suppress(Exception):
        sys.stdout.flush()
    with contextlib.suppress(Exception):
        sys.stderr.flush()
    rpc_fd = os.dup(1)
    with contextlib.suppress(OSError):
        os.set_inheritable(rpc_fd, False)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(rpc_fd, "wb", buffering=0)


def _write_all(stream: Any, data: bytes) -> None:
    """Write every byte in `data` to an unbuffered or buffered binary stream."""
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = stream.write(view[written:])
        if not n:
            raise BrokenPipeError("RPC stdout closed before full frame was written")
        written += n
    flush = getattr(stream, "flush", None)
    if callable(flush):
        flush()


def run_daemon(
    in_stream: BinaryIO | None = None,
    out_stream: Any | None = None,
    *,
    detach_fds: bool = True,
) -> int:
    """Run persistent NDJSON-RPC loop reading one JSON request per line until stdin EOF."""
    own_out = False
    if out_stream is not None:
        rpc_out = out_stream
    elif detach_fds:
        if not _set_parent_death_signal():
            return 0
        if hasattr(signal, "SIGTERM"):
            with contextlib.suppress(Exception):
                signal.signal(signal.SIGTERM, lambda *_args: os._exit(0))
        rpc_out = _detach_rpc_stdout()
        own_out = True
    else:
        rpc_out = sys.stdout.buffer

    stdin_bin = in_stream if in_stream is not None else sys.stdin.buffer
    try:
        while True:
            try:
                raw_line = stdin_bin.readline()
            except OSError:
                break
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            req_id: Any = None
            try:
                req = json.loads(line)
                if not isinstance(req, dict):
                    raise ValueError("Bridge daemon request must be a JSON object.")
                req_id = req.get("id")
                action = req.get("action")
                if not isinstance(action, str) or not action.strip():
                    raise ValueError("Bridge daemon request missing non-empty 'action'.")
                payload = req.get("payload")
                if payload is None:
                    payload = {}
                elif not isinstance(payload, dict):
                    raise ValueError("Bridge daemon 'payload' must be a JSON object.")
                data = dispatch_bridge_action(action, payload)
                resp: dict[str, Any] = {"id": req_id, "ok": True, "data": data}
                encoded = (json.dumps(resp, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
            except Exception as exc:
                safe_err = redact_proxy_url(f"{type(exc).__name__}: {exc}")
                err_resp = {"id": req_id, "ok": False, "error": safe_err}
                encoded = (json.dumps(err_resp, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")

            try:
                _write_all(rpc_out, encoded)
            except (BrokenPipeError, OSError):
                break
        return 0
    finally:
        if own_out:
            with contextlib.suppress(OSError):
                rpc_out.close()


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if args and args[0] == "--daemon":
        return run_daemon()

    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if not args:
        sys.stdout.write(json.dumps({"ok": False, "error": "Missing bridge action"}, ensure_ascii=True) + "\n")
        return 2

    action = args[0]
    raw_in = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    try:
        payload = json.loads(raw_in) if raw_in else {}
        if not isinstance(payload, dict):
            raise ValueError("Bridge stdin payload must be a JSON object.")
    except Exception as exc:
        sys.stdout.write(
            json.dumps({"ok": False, "error": f"Invalid JSON stdin: {exc}"}, ensure_ascii=True) + "\n"
        )
        return 2

    real_stdout = sys.stdout
    buf = io.StringIO()
    try:
        # Isolate stdout so noisy third-party SDK prints never corrupt the single-line JSON contract
        with contextlib.redirect_stdout(buf):
            data = dispatch_bridge_action(action, payload)
        real_stdout.write(json.dumps({"ok": True, "data": data}, ensure_ascii=True) + "\n")
        real_stdout.flush()
        return 0
    except Exception as exc:
        safe_err = redact_proxy_url(f"{type(exc).__name__}: {exc}")
        real_stdout.write(
            json.dumps({"ok": False, "error": safe_err}, ensure_ascii=True) + "\n"
        )
        real_stdout.flush()
        return 1


if __name__ == "__main__":
    _is_daemon = len(sys.argv) > 1 and sys.argv[1] == "--daemon"
    _rc = main()
    if _is_daemon:
        with contextlib.suppress(Exception):
            sys.stderr.flush()
        os._exit(_rc)
    raise SystemExit(_rc)
