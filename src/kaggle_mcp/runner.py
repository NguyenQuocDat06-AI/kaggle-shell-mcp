"""High-level CLI runners: `kgsh run` (scripts, commands, `.ipynb`) and `kgsh watch` delta sync."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from . import launcher
from . import sync as sync_mod
from .attach import redact_proxy_url
from .client import WorkerClient
from .config import Settings, load_active_session, normalize_slot
from .project import (
    _validate_remote_dir,
    is_path_ignored,
    load_kgshignore_patterns,
    load_project_config,
)
from .sync import IGNORE_DIRS, IGNORE_SUFFIXES, is_secret_file

# Static stdlib-only notebook runner script uploaded to the remote worker.
# All paths and extra args are passed strictly via sys.argv (zero code/shell interpolation).
_NOTEBOOK_RUNNER_SCRIPT = '''"""Standalone stdlib Jupyter .ipynb executor for kgsh run."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import sys
import traceback
from pathlib import Path


class _TeeStream(io.TextIOBase):
    def __init__(self, primary, buf: io.StringIO) -> None:
        self._primary = primary
        self._buf = buf

    def write(self, s: str) -> int:
        if not isinstance(s, str):
            s = str(s)
        self._buf.write(s)
        try:
            self._primary.write(s)
            self._primary.flush()
        except Exception:
            pass
        return len(s)

    def flush(self) -> None:
        self._buf.flush()
        try:
            self._primary.flush()
        except Exception:
            pass


def _split_lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def execute_notebook(in_path: Path, out_path: Path, extra_args: list[str]) -> int:
    nb = json.loads(in_path.read_text(encoding="utf-8"))
    cells = nb.get("cells")
    if not isinstance(cells, list):
        raise ValueError("Invalid .ipynb structure: missing 'cells' list.")

    orig_cwd = os.getcwd()
    orig_argv = list(sys.argv)
    if in_path.parent.is_dir():
        os.chdir(str(in_path.parent))
    sys.argv = [str(in_path), *extra_args]

    ns: dict[str, object] = {
        "__name__": "__main__",
        "__file__": str(in_path),
    }
    exec_count = 0
    had_error = False

    try:
        for cell in cells:
            if not isinstance(cell, dict) or cell.get("cell_type") != "code":
                continue

            raw_src = cell.get("source", "")
            src = "".join(raw_src) if isinstance(raw_src, list) else str(raw_src)

            exec_count += 1
            cell["execution_count"] = exec_count
            outputs: list[dict[str, object]] = []
            cell["outputs"] = outputs

            if not src.strip():
                continue

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            tee_out = _TeeStream(sys.stdout, out_buf)
            tee_err = _TeeStream(sys.stderr, err_buf)

            expr_result = None
            has_expr_result = False
            exc_info: tuple[str, str, list[str]] | None = None

            with contextlib.redirect_stdout(tee_out), contextlib.redirect_stderr(tee_err):
                try:
                    tree = ast.parse(src, filename=f"<cell-{exec_count}>", mode="exec")
                    if tree.body and isinstance(tree.body[-1], ast.Expr):
                        last_expr = tree.body.pop()
                        if tree.body:
                            mod = ast.Module(body=tree.body, type_ignores=[])
                            ast.fix_missing_locations(mod)
                            exec(compile(mod, f"<cell-{exec_count}>", "exec"), ns, ns)
                        expr = ast.Expression(body=last_expr.value)
                        ast.fix_missing_locations(expr)
                        expr_result = eval(compile(expr, f"<cell-{exec_count}>", "eval"), ns, ns)
                        has_expr_result = True
                    else:
                        exec(compile(tree, f"<cell-{exec_count}>", "exec"), ns, ns)
                except Exception as exc:
                    tb_lines = traceback.format_exc().splitlines()
                    exc_info = (type(exc).__name__, str(exc), tb_lines)

            stdout_text = out_buf.getvalue()
            if stdout_text:
                outputs.append(
                    {
                        "output_type": "stream",
                        "name": "stdout",
                        "text": _split_lines(stdout_text),
                    }
                )
            stderr_text = err_buf.getvalue()
            if stderr_text:
                outputs.append(
                    {
                        "output_type": "stream",
                        "name": "stderr",
                        "text": _split_lines(stderr_text),
                    }
                )

            if exc_info is not None:
                ename, evalue, tb_lines = exc_info
                outputs.append(
                    {
                        "output_type": "error",
                        "ename": ename,
                        "evalue": evalue,
                        "traceback": tb_lines,
                    }
                )
                sys.stderr.write("\\n".join(tb_lines) + "\\n")
                sys.stderr.flush()
                had_error = True
                break

            if has_expr_result and expr_result is not None:
                outputs.append(
                    {
                        "output_type": "execute_result",
                        "execution_count": exec_count,
                        "data": {"text/plain": _split_lines(repr(expr_result))},
                        "metadata": {},
                    }
                )
    finally:
        sys.argv = orig_argv
        with contextlib.suppress(OSError):
            os.chdir(orig_cwd)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(json.dumps(nb, indent=1, ensure_ascii=False) + "\\n", encoding="utf-8")
        os.replace(tmp_path, out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return 1 if had_error else 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.stderr.write("Usage: _kgsh_nb_runner.py <in.ipynb> <out.ipynb> [extra_args...]\\n")
        sys.exit(2)
    sys.exit(execute_notebook(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:]))
'''


def _scrub_secret_values(text: str, values: list[str]) -> str:
    out = redact_proxy_url(text)
    for val in sorted((v for v in values if isinstance(v, str) and len(v) >= 4), key=len, reverse=True):
        if val in out:
            out = out.replace(val, "***REDACTED***")
        stripped = val.strip()
        if len(stripped) >= 4 and stripped in out:
            out = out.replace(stripped, "***REDACTED***")
    return out


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as rf:
        while True:
            chunk = rf.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _safe_rel_under_root(root: Path, rel_posix: str) -> Path | None:
    """Resolve `rel_posix` strictly inside `root`, rejecting traversal, symlinks, and secret files."""
    if not rel_posix or any(ch in rel_posix for ch in ("\x00", "\r", "\n")):
        return None
    parts = Path(rel_posix).parts
    if not parts or any(p in {"..", "/", "\\"} or ":" in p for p in parts):
        return None
    cur = root
    for part in parts[:-1]:
        if part in {"", "."}:
            continue
        cur = cur / part
        if cur.is_symlink():
            return None
    leaf = cur / parts[-1]
    if leaf.is_symlink() or not leaf.is_file():
        return None
    if is_secret_file(leaf):
        return None
    try:
        resolved = leaf.resolve()
        if not resolved.is_relative_to(root.resolve()):
            return None
    except OSError:
        return None
    return leaf


def _build_local_manifest(
    root: Path,
    *,
    extra_ignores: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build `{rel_posix: {size, mtime, sha256}}` while unconditionally excluding symlinks & secrets."""
    root_resolved = Path(root).expanduser().resolve()
    if hasattr(sync_mod, "build_local_manifest"):
        raw_manifest = sync_mod.build_local_manifest(root_resolved, extra_ignores=extra_ignores)
        # Defense-in-depth: never allow secrets or symlinks even if an external helper missed one
        cleaned: dict[str, dict[str, Any]] = {}
        for rel_posix, meta in raw_manifest.items():
            if _safe_rel_under_root(root_resolved, rel_posix) is not None:
                cleaned[rel_posix] = meta
        return cleaned

    patterns = load_kgshignore_patterns(root_resolved)
    if extra_ignores:
        patterns.extend(extra_ignores)

    manifest: dict[str, dict[str, Any]] = {}
    for cur_root, dirs, files in os.walk(root_resolved, followlinks=False):
        cur_p = Path(cur_root)
        kept_dirs: list[str] = []
        for dname in sorted(dirs):
            dpath = cur_p / dname
            if dpath.is_symlink():
                continue
            if dname in IGNORE_DIRS:
                continue
            if is_path_ignored(root_resolved, dpath, patterns, is_dir=True):
                continue
            kept_dirs.append(dname)
        dirs[:] = kept_dirs

        for fname in sorted(files):
            fpath = cur_p / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            if fpath.suffix in IGNORE_SUFFIXES:
                continue
            # Evaluate `.kgshignore` AND enforce hardcoded secret denylist unconditionally after
            if is_path_ignored(root_resolved, fpath, patterns, is_dir=False):
                continue
            if is_secret_file(fpath):
                continue
            try:
                st = fpath.stat()
                rel_posix = fpath.relative_to(root_resolved).as_posix()
                manifest[rel_posix] = {
                    "size": int(st.st_size),
                    "mtime": round(float(st.st_mtime), 3),
                    "sha256": _sha256_file(fpath),
                }
            except OSError:
                continue
    return manifest


def _compute_delta_files(
    local_manifest: dict[str, dict[str, Any]],
    remote_manifest: dict[str, Any],
) -> list[str]:
    remote_files = (
        remote_manifest.get("files", {})
        if isinstance(remote_manifest, dict) and isinstance(remote_manifest.get("files"), dict)
        else (remote_manifest if isinstance(remote_manifest, dict) else {})
    )
    if hasattr(sync_mod, "compute_delta_files"):
        return list(sync_mod.compute_delta_files(local_manifest, remote_files))

    changed: list[str] = []
    for rel_posix in sorted(local_manifest.keys()):
        lmeta = local_manifest[rel_posix]
        rmeta = remote_files.get(rel_posix)
        if not isinstance(rmeta, dict):
            changed.append(rel_posix)
            continue
        rsha = rmeta.get("sha256")
        lsha = lmeta.get("sha256")
        if rsha and lsha:
            if rsha != lsha:
                changed.append(rel_posix)
        elif rmeta.get("size") != lmeta.get("size"):
            changed.append(rel_posix)
    return changed


def _pack_selected_files_tar_gz(
    root: Path,
    rel_paths: list[str],
    *,
    prefix: str = "",
) -> bytes:
    """Pack ONLY validated non-secret, non-symlink files into a tar.gz buffer."""
    root_resolved = Path(root).expanduser().resolve()
    safe_rels: list[str] = []
    for rel in rel_paths:
        rel_norm = str(rel).replace("\\", "/").lstrip("/")
        if _safe_rel_under_root(root_resolved, rel_norm) is not None:
            safe_rels.append(rel_norm)

    if hasattr(sync_mod, "pack_selected_files_tar_gz"):
        sig = inspect.signature(sync_mod.pack_selected_files_tar_gz)
        if "prefix" in sig.parameters:
            return sync_mod.pack_selected_files_tar_gz(root_resolved, safe_rels, prefix=prefix)
        if not prefix:
            return sync_mod.pack_selected_files_tar_gz(root_resolved, safe_rels)

    buf = io.BytesIO()
    clean_prefix = prefix.strip("/")
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=4) as tf:
        for rel_norm in safe_rels:
            fpath = _safe_rel_under_root(root_resolved, rel_norm)
            if fpath is None:
                continue
            arcname = f"{clean_prefix}/{rel_norm}" if clean_prefix else rel_norm
            tf.add(str(fpath), arcname=arcname, recursive=False)
    return buf.getvalue()


def _push_tar_bytes(client: Any, tar_bytes: bytes, remote_path: str) -> dict[str, Any]:
    if hasattr(client, "fs_push_tar_bytes"):
        return dict(client.fs_push_tar_bytes(tar_bytes, remote_path=remote_path))
    return dict(client._legacy_fs_push_bytes(tar_bytes, remote_path))


def _resolve_remote_project_paths(sync_root: Path, remote_dir: str) -> tuple[str, str]:
    """Align delta-sync target dir and fallback `client.fs_push` parent dir to the exact same remote path."""
    clean_remote = _validate_remote_dir(remote_dir)
    proj_name = sync_root.name or "workspace"
    if (
        clean_remote not in {"/kaggle/working", "/tmp"}
        and posixpath.basename(clean_remote) == proj_name
    ):
        remote_project_dir = clean_remote
        fs_push_parent = posixpath.dirname(clean_remote)
    else:
        remote_project_dir = posixpath.join(clean_remote, proj_name)
        fs_push_parent = clean_remote
    return remote_project_dir, fs_push_parent


def _sync_workspace(
    client: Any,
    sync_root: Path,
    remote_dir: str,
) -> tuple[str, dict[str, Any]]:
    """Sync `sync_root` via delta manifest when available, gracefully falling back to `client.fs_push`."""
    remote_project_dir, fs_push_parent = _resolve_remote_project_paths(sync_root, remote_dir)

    if hasattr(client, "fs_manifest"):
        try:
            remote_manifest = client.fs_manifest(remote_project_dir)
            local_manifest = _build_local_manifest(sync_root)
            delta = _compute_delta_files(local_manifest, remote_manifest)
            if not delta:
                return remote_project_dir, {
                    "mode": "delta",
                    "remote_dir": remote_project_dir,
                    "changed_files": 0,
                    "files": [],
                    "up_to_date": True,
                }
            tar_bytes = _pack_selected_files_tar_gz(sync_root, delta, prefix="")
            push_res = _push_tar_bytes(client, tar_bytes, remote_project_dir)
            return remote_project_dir, {
                "mode": "delta",
                "remote_dir": remote_project_dir,
                "changed_files": len(delta),
                "files": delta[:50],
                "uploaded_kb": push_res.get("uploaded_kb", round(len(tar_bytes) / 1024, 1)),
            }
        except Exception as exc:
            low = str(exc).lower()
            # Only fall back to full fs_push if worker does not implement /fs/manifest
            if "http 404" not in low and "not implemented" not in low and "attributeerror" not in low:
                raise

    push_res = client.fs_push(str(sync_root), fs_push_parent)
    return remote_project_dir, {
        "mode": "full_push",
        "remote_dir": remote_project_dir,
        "uploaded_kb": push_res.get("uploaded_kb"),
        "chunked": push_res.get("chunked", False),
    }


def _call_launch_worker_compat(
    settings: Settings,
    *,
    slot: str,
    worker_cfg: dict[str, Any],
    spec_hash: str,
) -> dict[str, Any]:
    """Call `launcher.launch_worker` passing v1.2 kwargs only when supported by its signature."""
    acc = str(worker_cfg.get("accelerator") or "NvidiaTeslaT4")
    is_gpu = acc.strip().lower() not in {"cpu", "none", "off", "false", "no"}
    desired: dict[str, Any] = {
        "gpu": is_gpu,
        "accelerator": acc,
        "slot": slot,
        "idle_timeout_min": int(worker_cfg.get("idle_timeout_min", 0) or 0),
        "mount_datasets": worker_cfg.get("datasets") or None,
        "mount_models": worker_cfg.get("models") or None,
        "competition": worker_cfg.get("competition") or None,
        "transport": str(worker_cfg.get("transport") or "auto"),
        "queue_timeout_sec": int(worker_cfg.get("queue_timeout_sec", 0) or 0),
        "queue_retries": int(worker_cfg.get("queue_retries", 0) or 0),
        "spec_hash": spec_hash,
    }
    sig = inspect.signature(launcher.launch_worker)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    filtered = {k: v for k, v in desired.items() if has_var_kw or k in sig.parameters}
    return dict(launcher.launch_worker(settings, **filtered))


def _emit_notification(title: str, body: str) -> bool:
    """Emit terminal bell + best-effort shell-free desktop notification (never uses shell=True)."""
    safe_title = "".join(ch for ch in str(title) if 32 <= ord(ch) < 127)[:80] or "kgsh"
    safe_body = "".join(ch for ch in str(body) if 32 <= ord(ch) < 127)[:140] or "Done"

    with contextlib.suppress(Exception):
        sys.stdout.write("\a")
        sys.stdout.flush()

    if sys.platform == "darwin" and shutil.which("osascript"):
        script = (
            "on run argv\n"
            "  display notification (item 2 of argv) with title (item 1 of argv)\n"
            "end run"
        )
        with contextlib.suppress(Exception):
            subprocess.run(
                ["osascript", "-e", script, "--", safe_title, safe_body],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
    elif sys.platform.startswith("linux") and shutil.which("notify-send"):
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["notify-send", "--", safe_title, safe_body],
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
    return True


def _stream_job_until_exit(
    client: Any,
    job_id: str,
    *,
    poll_sec: float = 0.5,
    stream_output: bool = True,
) -> tuple[int, str, dict[str, Any]]:
    """Poll `client.job_logs_chunk` until job finishes, returning `(exit_code, output, final_job)`."""
    offset = 0
    printed_fallback = ""
    chunks: list[str] = []
    final_job: dict[str, Any] = {}

    while True:
        res = client.job_logs_chunk(job_id=job_id, offset=offset)
        chunk = str(res.get("chunk") or "")
        if res.get("fallback"):
            if chunk != printed_fallback:
                delta = chunk[len(printed_fallback) :] if chunk.startswith(printed_fallback) else chunk
                if delta:
                    chunks.append(delta)
                    if stream_output:
                        sys.stdout.write(delta + ("" if delta.endswith("\n") else "\n"))
                        sys.stdout.flush()
                printed_fallback = chunk
        elif chunk:
            chunks.append(chunk)
            if stream_output:
                sys.stdout.write(chunk)
                sys.stdout.flush()
            offset = int(res.get("next_offset", offset + len(chunk.encode("utf-8"))))

        job = res.get("job") or {}
        if isinstance(job, dict):
            final_job = job
        status = str(final_job.get("status", "running")).lower()
        if status != "running":
            raw_ec = final_job.get("exit_code")
            if raw_ec is None:
                exit_code = 0 if status in {"completed", "done", "succeeded"} else 1
            else:
                exit_code = int(raw_ec)
            return exit_code, "".join(chunks), final_job

        time.sleep(max(0.01, float(poll_sec)))


def _pull_single_remote_file_to_dest(
    client: Any,
    remote_file_path: str,
    local_dest_file: Path,
) -> Path:
    """Pull a remote file using `client.fs_pull` (dir-based) and atomically move it to `local_dest_file`."""
    dest = local_dest_file.expanduser().resolve()
    if dest.exists() and dest.is_dir():
        raise ValueError(f"Notebook output destination must be a file path, not a directory: {dest}")
    if dest.is_symlink():
        raise PermissionError(f"Refused to overwrite symlink destination: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)

    expected_name = posixpath.basename(remote_file_path)
    with tempfile.TemporaryDirectory(prefix="kgsh_nb_pull_", dir=str(dest.parent)) as tmp_dir:
        tmp_path = Path(tmp_dir)
        client.fs_pull(remote_file_path, str(tmp_path))
        candidate = tmp_path / expected_name
        if not candidate.is_file():
            # Fallback if archive preserved nested path
            matches = [
                p
                for p in tmp_path.rglob("*")
                if p.is_file() and not p.is_symlink() and p.name == expected_name
            ]
            if not matches:
                matches = [p for p in tmp_path.rglob("*.ipynb") if p.is_file() and not p.is_symlink()]
            if not matches:
                raise FileNotFoundError(
                    f"Executed notebook '{expected_name}' was not found in downloaded artifacts."
                )
            candidate = matches[0]
        if candidate.is_symlink():
            raise PermissionError(f"Refused symlink artifact from remote worker: {candidate.name}")
        os.replace(candidate, dest)
    return dest


def _prepare_command_and_notebook(
    client: Any,
    target: str,
    *,
    extra_args: list[str],
    work_dir: Path,
    sync_root: Path,
    remote_project_dir: str,
    nb_out: str,
) -> tuple[str, str, str, Path | None, str]:
    """Return `(command, job_name, remote_nb_out, local_nb_out, remote_runner_script)`."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError("target must be a non-empty script path, notebook path, or command.")
    if any(ch in target for ch in ("\x00", "\r", "\n")):
        raise ValueError("target contains forbidden control characters.")

    raw_target = target.strip()
    clean_args = list(extra_args)
    if clean_args and clean_args[0] == "--":
        clean_args = clean_args[1:]

    local_candidate = Path(raw_target).expanduser()
    if not local_candidate.is_absolute():
        local_candidate = work_dir / local_candidate
    local_file = local_candidate.resolve() if local_candidate.is_file() else None

    is_notebook = raw_target.lower().endswith(".ipynb") and not any(ch.isspace() for ch in raw_target)
    if local_file is not None and local_file.suffix.lower() == ".ipynb":
        is_notebook = True

    if is_notebook:
        uid = uuid.uuid4().hex[:8]
        runner_remote = f"/tmp/_kgsh_nb_runner_{uid}.py"

        if local_file is not None:
            try:
                rel_nb = local_file.relative_to(sync_root.resolve()).as_posix()
                remote_nb_in = posixpath.join(remote_project_dir, rel_nb)
            except ValueError:
                client.fs_push(str(local_file), remote_project_dir)
                remote_nb_in = posixpath.join(remote_project_dir, local_file.name)
            default_local_out = local_file.with_name(f"{local_file.stem}_executed.ipynb")
        elif raw_target.startswith("/"):
            remote_nb_in = _validate_remote_dir(raw_target)
            default_local_out = work_dir / f"{Path(remote_nb_in).stem}_executed.ipynb"
        else:
            rel_clean = raw_target.replace("\\", "/")
            while rel_clean.startswith("./"):
                rel_clean = rel_clean[2:]
            if not rel_clean or any(part == ".." for part in rel_clean.split("/")):
                raise ValueError(f"Notebook target must not contain '..' path traversal: {target!r}")
            remote_nb_in = posixpath.normpath(posixpath.join(remote_project_dir, rel_clean))
            _validate_remote_dir(remote_nb_in)
            if remote_nb_in != remote_project_dir and not remote_nb_in.startswith(
                remote_project_dir + "/"
            ):
                raise ValueError(f"Notebook target escapes remote project directory: {target!r}")
            default_local_out = work_dir / f"{Path(rel_clean).stem}_executed.ipynb"

        if nb_out:
            out_cand = Path(nb_out).expanduser()
            local_nb_out = out_cand.resolve() if out_cand.is_absolute() else (work_dir / out_cand).resolve()
        else:
            local_nb_out = default_local_out.resolve()

        nb_parent = posixpath.dirname(remote_nb_in)
        if not (nb_parent.startswith("/kaggle/working") or nb_parent.startswith("/tmp")):
            nb_parent = remote_project_dir
        remote_nb_out = posixpath.join(nb_parent, f"{Path(remote_nb_in).stem}_executed_{uid}.ipynb")

        # Upload static runner only after all paths are validated
        client.fs_write_text(runner_remote, _NOTEBOOK_RUNNER_SCRIPT)
        argv_parts = ["python3", runner_remote, remote_nb_in, remote_nb_out, *clean_args]
        cmd = " ".join(shlex.quote(p) for p in argv_parts)
        return cmd, f"nb:{Path(remote_nb_in).name}", remote_nb_out, local_nb_out, runner_remote

    if local_file is not None:
        try:
            rel_target = local_file.relative_to(sync_root.resolve()).as_posix()
        except ValueError:
            client.fs_push(str(local_file), remote_project_dir)
            rel_target = local_file.name
        suf = local_file.suffix.lower()
        if suf == ".py":
            cmd = " ".join(shlex.quote(p) for p in ["python3", rel_target, *clean_args])
        elif suf == ".sh":
            cmd = " ".join(shlex.quote(p) for p in ["bash", rel_target, *clean_args])
        else:
            cmd = " ".join(shlex.quote(p) for p in [rel_target, *clean_args])
        return cmd, local_file.name, "", None, ""

    if not any(ch.isspace() for ch in raw_target):
        low = raw_target.lower()
        if low.endswith(".py"):
            cmd = " ".join(shlex.quote(p) for p in ["python3", raw_target, *clean_args])
            return cmd, Path(raw_target).name, "", None, ""
        if low.endswith(".sh"):
            cmd = " ".join(shlex.quote(p) for p in ["bash", raw_target, *clean_args])
            return cmd, Path(raw_target).name, "", None, ""

    cmd = raw_target
    if clean_args:
        cmd = f"{raw_target} " + " ".join(shlex.quote(a) for a in clean_args)
    job_name = raw_target.split()[0][:32]
    return cmd, job_name, "", None, ""


def run_project_command(
    settings: Settings,
    target: str,
    *,
    extra_args: list[str] | None = None,
    slot: str = "",
    detach: bool = False,
    gpu_ids: str = "",
    pull_dir: str = "",
    auto_down: bool = False,
    notify: bool = False,
    nb_out: str = "",
    cwd: Path | str | None = None,
    poll_sec: float = 0.5,
    stream_output: bool = True,
) -> dict[str, Any]:
    """End-to-end project runner: load `kgsh.toml`, check `spec_hash`, boot, inject secrets, delta-sync, execute, pull, notify."""
    work_dir = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    proj_cfg = load_project_config(work_dir)
    worker_cfg = (proj_cfg or {}).get("worker", {})
    secrets_cfg = (proj_cfg or {}).get("secrets", {})

    effective_slot = normalize_slot(slot or worker_cfg.get("slot") or "1")
    remote_dir = str(worker_cfg.get("remote_dir") or "/kaggle/working")
    sync_root = Path(proj_cfg["root"]).resolve() if proj_cfg else work_dir
    desired_spec_hash = str(proj_cfg.get("spec_hash") or "") if proj_cfg else ""

    warnings: list[str] = []
    if detach and auto_down:
        warn = "Ignoring --down (auto_down=True) because --detach was set; shutting down now would kill the detached job."
        warnings.append(warn)
        print(f"Warning: {warn}", file=sys.stderr)

    existing = load_active_session(effective_slot)
    existing_spec_hash = str(getattr(existing, "spec_hash", "") or "") if existing else ""

    booted_new = False
    reused_existing = False
    is_live = False
    if existing and existing.mode == "live" and existing.base_url:
        if launcher.probe_worker_ping(existing.base_url, existing.session_id):
            is_live = True
            reused_existing = True

    if not is_live:
        launch_res = _call_launch_worker_compat(
            settings,
            slot=effective_slot,
            worker_cfg=worker_cfg,
            spec_hash=desired_spec_hash,
        )
        if launch_res.get("ready") is False:
            raise RuntimeError(
                str(launch_res.get("message") or f"Worker slot '{effective_slot}' is not ready yet.")
            )
        reused_existing = bool(launch_res.get("reused_existing", False))
        booted_new = not reused_existing

    if (
        reused_existing
        and desired_spec_hash
        and existing_spec_hash
        and existing_spec_hash != desired_spec_hash
    ):
        warn = (
            f"Spec mismatch on slot '{effective_slot}': active worker spec_hash={existing_spec_hash} "
            f"differs from kgsh.toml spec_hash={desired_spec_hash} (accelerator/datasets/models/competition changed). "
            f"Run `kgsh down -s {effective_slot}` and `kgsh up` to apply the updated spec."
        )
        warnings.append(warn)
        print(f"Warning: {warn}", file=sys.stderr)

    client = WorkerClient(settings, slot=effective_slot, caller="cli")

    # Auto-inject secrets referenced in [secrets].from_env (NEVER log values!)
    env_names = list(secrets_cfg.get("from_env") or [])
    secrets_to_inject: dict[str, str] = {}
    missing_secrets: list[str] = []
    for name in env_names:
        val = os.environ.get(name)
        if val is not None and val != "":
            secrets_to_inject[name] = val
        else:
            missing_secrets.append(name)

    remote_project_dir = ""
    sync_result: dict[str, Any] = {}
    setup_results: list[dict[str, Any]] = []
    cmd = ""
    runner_remote = ""
    exit_code: int | None = None
    output_text = ""
    job_meta: dict[str, Any] = {}
    pull_result: dict[str, Any] | None = None
    down_result: dict[str, Any] | None = None
    pulled_nb_path = ""
    notified = False

    try:
        if secrets_to_inject:
            try:
                client.secrets_set(secrets_to_inject)
            except Exception as exc:
                safe_msg = _scrub_secret_values(str(exc), list(secrets_to_inject.values()))
                raise RuntimeError(f"Failed to inject project secrets: {safe_msg}") from None

        # Sync workspace via delta manifest (with fallback to client.fs_push)
        remote_project_dir, sync_result = _sync_workspace(client, sync_root, remote_dir)

        # Execute optional [worker].setup commands on fresh worker boot
        if booted_new and worker_cfg.get("setup"):
            for setup_cmd in worker_cfg["setup"]:
                full_setup = f"cd {shlex.quote(remote_project_dir)} && {setup_cmd}"
                sres = client.term_exec(full_setup, session="default", timeout_sec=300.0)
                setup_results.append(
                    {
                        "command": setup_cmd,
                        "exit_code": int(sres.get("exit_code") or 0),
                    }
                )
                if int(sres.get("exit_code") or 0) != 0:
                    raise RuntimeError(
                        f"Setup command failed (exit={sres.get('exit_code')}): {setup_cmd}"
                    )

        cmd, job_name, remote_nb_out, local_nb_out, runner_remote = _prepare_command_and_notebook(
            client,
            target,
            extra_args=list(extra_args or []),
            work_dir=work_dir,
            sync_root=sync_root,
            remote_project_dir=remote_project_dir,
            nb_out=nb_out,
        )

        job_meta = client.job_spawn(
            command=cmd,
            cwd=remote_project_dir,
            name=job_name,
            gpu_ids=gpu_ids,
        )
        job_id = str(job_meta.get("job_id") or "")

        if detach:
            if auto_down:
                down_result = {"skipped": True, "reason": "detach=True"}
            return {
                "ok": True,
                "slot": effective_slot,
                "target": target,
                "command": cmd,
                "remote_cwd": remote_project_dir,
                "detached": True,
                "job_id": job_id,
                "exit_code": None,
                "output": "",
                "spec_hash": desired_spec_hash,
                "warnings": warnings,
                "booted": booted_new,
                "setup_results": setup_results,
                "injected_secrets": sorted(secrets_to_inject.keys()),
                "missing_secrets": missing_secrets,
                "sync": sync_result,
                "notebook_output": "",
                "pulled": None,
                "auto_down": down_result,
                "notified": False,
            }

        exit_code, output_text, final_job = _stream_job_until_exit(
            client,
            job_id,
            poll_sec=poll_sec,
            stream_output=stream_output,
        )
        if final_job:
            job_meta = final_job

        # Pull executed notebook even if a cell raised an error (notebook contains error outputs!)
        if remote_nb_out and local_nb_out is not None:
            try:
                pulled = _pull_single_remote_file_to_dest(client, remote_nb_out, local_nb_out)
                pulled_nb_path = str(pulled)
            except Exception as exc:
                if exit_code == 0:
                    raise
                warnings.append(f"Could not pull executed notebook after failure: {redact_proxy_url(str(exc))}")

        if pull_dir:
            pull_result = client.fs_pull(remote_project_dir, pull_dir)
    finally:
        if runner_remote and not detach:
            with contextlib.suppress(Exception):
                client.fs_delete(runner_remote)
        if auto_down and not detach:
            down_result = launcher.shutdown_slot(settings, slot=effective_slot, caller="cli")

    if notify and not detach:
        status_label = "succeeded" if exit_code == 0 else f"failed (exit {exit_code})"
        notified = _emit_notification(
            f"kgsh run {status_label}",
            f"slot={effective_slot} target={Path(target).name}",
        )

    return {
        "ok": exit_code == 0,
        "slot": effective_slot,
        "target": target,
        "command": cmd,
        "remote_cwd": remote_project_dir,
        "detached": False,
        "job_id": str(job_meta.get("job_id") or ""),
        "exit_code": exit_code,
        "output": output_text,
        "spec_hash": desired_spec_hash,
        "warnings": warnings,
        "booted": booted_new,
        "setup_results": setup_results,
        "injected_secrets": sorted(secrets_to_inject.keys()),
        "missing_secrets": missing_secrets,
        "sync": sync_result,
        "notebook_output": pulled_nb_path,
        "pulled": pull_result,
        "auto_down": down_result,
        "notified": notified,
    }


def watch_and_sync(
    settings: Settings,
    local_dir: Path | str,
    *,
    remote_path: str = "/kaggle/working",
    slot: str = "1",
    interval_sec: float = 0.8,
    once: bool = False,
) -> dict[str, Any]:
    """Debounced cross-platform watcher pushing ONLY changed non-secret files via delta sync."""
    root = Path(local_dir).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Watch directory does not exist: {root}")
    clean_remote = _validate_remote_dir(remote_path)
    effective_slot = normalize_slot(slot)
    interval = max(0.05, float(interval_sec))

    client = WorkerClient(settings, slot=effective_slot, caller="cli")

    synced_manifest: dict[str, dict[str, Any]] = {}
    if hasattr(client, "fs_manifest"):
        try:
            rm = client.fs_manifest(clean_remote)
            if isinstance(rm, dict) and isinstance(rm.get("files"), dict):
                synced_manifest = dict(rm["files"])
        except Exception:
            synced_manifest = {}

    scans = 0
    pushes = 0
    all_pushed_files: list[str] = []
    stopped_reason = "once" if once else "stopped"

    try:
        while True:
            scans += 1
            local_manifest = _build_local_manifest(root)
            changed = _compute_delta_files(local_manifest, synced_manifest)

            if changed and not once:
                # Brief debounce window so rapid multi-file saves coalesce into one delta upload
                time.sleep(min(0.25, interval / 2.0))
                local_manifest = _build_local_manifest(root)
                changed = _compute_delta_files(local_manifest, synced_manifest)

            if changed:
                tar_bytes = _pack_selected_files_tar_gz(root, changed, prefix="")
                _push_tar_bytes(client, tar_bytes, clean_remote)
                pushes += 1
                all_pushed_files.extend(changed)
                for rel in changed:
                    if rel in local_manifest:
                        synced_manifest[rel] = local_manifest[rel]

            if once:
                stopped_reason = "once"
                break

            time.sleep(interval)
    except KeyboardInterrupt:
        stopped_reason = "interrupted"

    return {
        "ok": True,
        "slot": effective_slot,
        "local_dir": str(root),
        "remote_path": clean_remote,
        "scans": scans,
        "pushes": pushes,
        "files_pushed": all_pushed_files,
        "stopped_reason": stopped_reason,
    }
