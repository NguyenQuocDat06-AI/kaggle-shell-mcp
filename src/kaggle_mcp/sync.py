"""Fast filtered tar.gz archive helpers for syncing local <-> Kaggle files."""

from __future__ import annotations

import fnmatch
import hashlib
import io
import os
import stat
import tarfile
from pathlib import Path
from typing import Any

IGNORE_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".kaggle_mcp",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "kaggle_pull",
    "kaggle_outputs",
    "kaggle_downloads",
    "wandb",
    "target",
}
IGNORE_SUFFIXES = {".pyc", ".pyo"}
SECRET_FILENAMES = {
    ".env",
    "kaggle.json",
    "access_token",
    ".netrc",
    "id_rsa",
    "id_ed25519",
}
SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx"}
SAFE_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
MAX_EXTRACT_BYTES = 2 * 1024 * 1024 * 1024          # 2 GiB in-memory Tar Bomb ceiling
MAX_STREAM_EXTRACT_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB disk-backed Tar Bomb ceiling


def is_secret_file(path: Path) -> bool:
    """Return True if `path` looks like a local secret/credential file that must not sync by default."""
    name_low = path.name.lower()
    if name_low in SAFE_ENV_TEMPLATES:
        return False
    if name_low in SECRET_FILENAMES:
        return True
    if name_low.startswith(".env."):
        return True
    if path.suffix.lower() in SECRET_SUFFIXES:
        return True
    return False


def _should_skip(path: Path, *, include_secrets: bool = False) -> bool:
    if path.name in IGNORE_DIRS:
        return True
    if path.suffix in IGNORE_SUFFIXES:
        return True
    if not include_secrets and is_secret_file(path):
        return True
    return False


def _ensure_no_symlink_escape(dest_root: Path, rel_path: str) -> Path:
    """Validate every path component under `dest_root` without following intermediate symlinks."""
    norm_parts = Path(rel_path).parts
    for p in norm_parts:
        if p in {"..", "/", "\\"} or ":" in p:
            raise ValueError(f"Blocked path traversal in downloaded archive: {rel_path}")
    cur = dest_root
    for part in norm_parts[:-1]:
        if part in {"", "."}:
            continue
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Blocked extraction through symlink directory: {cur}")
    leaf = cur / norm_parts[-1] if norm_parts else dest_root
    if leaf != dest_root and leaf.is_symlink():
        raise ValueError(f"Blocked overwrite of existing symlink: {leaf}")
    resolved = leaf.resolve()
    if resolved != dest_root and not resolved.is_relative_to(dest_root):
        raise ValueError(f"Blocked path traversal in downloaded archive: {rel_path}")
    return resolved


def _validate_pack_source(local_path: Path, *, include_secrets: bool = False) -> Path:
    resolved = local_path.expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Local path does not exist: {resolved}")
    if resolved.is_file() and not include_secrets and is_secret_file(resolved):
        raise PermissionError(
            f"Refused to pack credential file '{resolved.name}' by default to prevent secret leakage."
        )
    return resolved


def estimate_local_sync_bytes(
    local_path: Path,
    *,
    include_secrets: bool = False,
    stop_above: int = 0,
) -> int:
    """Estimate total payload bytes for a file or filtered directory without reading file data."""
    src = _validate_pack_source(local_path, include_secrets=include_secrets)
    if src.is_file():
        return src.stat().st_size
    total = 0
    for root, dirs, files in os.walk(src):
        root_p = Path(root)
        dirs[:] = [d for d in dirs if not _should_skip(root_p / d, include_secrets=include_secrets)]
        for fname in files:
            fpath = root_p / fname
            if _should_skip(fpath, include_secrets=include_secrets) or fpath.is_symlink():
                continue
            try:
                total += fpath.stat().st_size
            except OSError:
                continue
            if stop_above > 0 and total > stop_above:
                return total
    return total


def _write_tar_gz_members(
    tf: tarfile.TarFile,
    local_path: Path,
    *,
    include_secrets: bool = False,
) -> None:
    if local_path.is_file():
        tf.add(str(local_path), arcname=local_path.name)
    else:
        # Keep the top-level folder name so push(proj -> /kaggle/working) yields /kaggle/working/proj/...
        base = Path(local_path.name)
        for root, dirs, files in os.walk(local_path):
            root_p = Path(root)
            dirs[:] = [d for d in dirs if not _should_skip(root_p / d, include_secrets=include_secrets)]
            rel_dir = base / root_p.relative_to(local_path)
            tf.add(str(root_p), arcname=rel_dir.as_posix(), recursive=False)
            for fname in files:
                fpath = root_p / fname
                if _should_skip(fpath, include_secrets=include_secrets) or fpath.is_symlink():
                    continue
                tf.add(str(fpath), arcname=(rel_dir / fname).as_posix(), recursive=False)


def pack_tar_gz(local_path: Path, *, include_secrets: bool = False) -> bytes:
    """Pack a local file or directory into a compressed tar.gz byte buffer."""
    src = _validate_pack_source(local_path, include_secrets=include_secrets)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=4) as tf:
        _write_tar_gz_members(tf, src, include_secrets=include_secrets)
    return buf.getvalue()


def pack_tar_gz_to_file(
    local_path: Path,
    dest_tar: Path,
    *,
    include_secrets: bool = False,
    compresslevel: int = 1,
) -> int:
    """Stream a filtered file or directory directly to a .tar.gz file on disk (zero RAM bloat)."""
    src = _validate_pack_source(local_path, include_secrets=include_secrets)
    dest_tar = dest_tar.expanduser().resolve()
    dest_tar.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(dest_tar, mode="w:gz", compresslevel=compresslevel) as tf:
            _write_tar_gz_members(tf, src, include_secrets=include_secrets)
        return dest_tar.stat().st_size
    except Exception:
        dest_tar.unlink(missing_ok=True)
        raise


def _extract_tarfile_safe(
    tf: tarfile.TarFile,
    dest_dir: Path,
    *,
    max_bytes: int,
) -> list[str]:
    dest_dir = dest_dir.expanduser().resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    total_written = 0

    for member in tf:
        if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
            continue
        target = _ensure_no_symlink_escape(dest_dir, member.name)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            extracted.append(member.name)
            continue
        if not member.isfile():
            continue
        if member.size < 0 or member.size > max_bytes or total_written + member.size > max_bytes:
            raise ValueError(f"Archive exceeds maximum safe extraction limit ({max_bytes} bytes).")
        target.parent.mkdir(parents=True, exist_ok=True)
        src = tf.extractfile(member)
        if src is None:
            continue
        with src, open(target, "wb") as out_f:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > max_bytes:
                    out_f.close()
                    target.unlink(missing_ok=True)
                    raise ValueError(f"Archive exceeds maximum safe extraction limit ({max_bytes} bytes).")
                out_f.write(chunk)
        extracted.append(member.name)
    return extracted


def unpack_tar_gz(tar_bytes: bytes, dest_dir: Path, *, max_bytes: int = MAX_EXTRACT_BYTES) -> list[str]:
    """Safely extract tar.gz bytes into dest_dir and return extracted relative names."""
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        return _extract_tarfile_safe(tf, dest_dir, max_bytes=max_bytes)


def unpack_tar_gz_file(
    tar_path: Path,
    dest_dir: Path,
    *,
    max_bytes: int = MAX_STREAM_EXTRACT_BYTES,
) -> list[str]:
    """Safely extract a .tar.gz file from disk into dest_dir without loading the archive in RAM."""
    with tarfile.open(tar_path, mode="r:gz") as tf:
        return _extract_tarfile_safe(tf, dest_dir, max_bytes=max_bytes)


DEFAULT_MANIFEST_MAX_HASH_BYTES = 16 * 1024 * 1024  # 16 MiB cap so checkpoints never stall hashing


def load_kgshignore(root: Path) -> list[str]:
    """Load ignore patterns from `<root>/.kgshignore` (comments, blank lines, and `!` negations stripped)."""
    base = Path(root).expanduser().resolve()
    ignore_file = base / ".kgshignore"
    if not ignore_file.is_file() or ignore_file.is_symlink():
        return []
    patterns: list[str] = []
    try:
        raw_lines = ignore_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        patterns.append(line)
    return patterns


def _matches_ignore_pattern(rel_posix: str, name: str, *, is_dir: bool, pattern: str) -> bool:
    pat = str(pattern or "").strip()
    if not pat or pat.startswith("#") or pat.startswith("!"):
        return False
    dir_only = pat.endswith("/")
    clean = pat.lstrip("/").rstrip("/")
    if clean.startswith("./"):
        clean = clean[2:]
    if not clean:
        return False

    parts = [p for p in rel_posix.split("/") if p]
    if dir_only:
        if is_dir:
            if "/" in clean:
                return rel_posix == clean or fnmatch.fnmatch(rel_posix, clean)
            return fnmatch.fnmatch(name, clean) or any(fnmatch.fnmatch(p, clean) for p in parts)
        # For files, check if any parent directory matches the dir-only pattern
        parent_parts = parts[:-1]
        if "/" in clean:
            parent_rel = "/".join(parent_parts)
            return parent_rel == clean or parent_rel.startswith(clean + "/") or fnmatch.fnmatch(parent_rel, clean)
        return any(fnmatch.fnmatch(p, clean) for p in parent_parts)

    if "/" in clean:
        return (
            rel_posix == clean
            or rel_posix.startswith(clean + "/")
            or fnmatch.fnmatch(rel_posix, clean)
        )
    return (
        fnmatch.fnmatch(name, clean)
        or fnmatch.fnmatch(rel_posix, clean)
        or any(fnmatch.fnmatch(p, clean) for p in parts)
    )


def _matches_any_ignore(rel_posix: str, name: str, *, is_dir: bool, patterns: list[str]) -> bool:
    return any(
        _matches_ignore_pattern(rel_posix, name, is_dir=is_dir, pattern=pat)
        for pat in patterns
    )


def _hash_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as rf:
        while True:
            chunk = rf.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_local_manifest(
    root: Path,
    *,
    extra_ignores: list[str] | None = None,
    max_file_hash_bytes: int = DEFAULT_MANIFEST_MAX_HASH_BYTES,
) -> dict[str, dict[str, Any]]:
    """Build `{rel_posix: {size, mtime, sha256}}` respecting `.kgshignore` and ALWAYS excluding secrets."""
    src = Path(root).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Local path does not exist: {src}")
    if src.is_symlink():
        raise PermissionError(f"Refused to build manifest for symlink root: {src}")
    if src.is_file():
        if is_secret_file(src):
            raise PermissionError(
                f"Refused to include credential file '{src.name}' in sync manifest."
            )
        st = os.lstat(src)
        if not stat.S_ISREG(st.st_mode):
            return {}
        sha = _hash_file_sha256(src) if st.st_size <= max_file_hash_bytes else ""
        return {
            src.name: {
                "size": st.st_size,
                "mtime": round(st.st_mtime, 3),
                "sha256": sha,
            }
        }

    patterns = load_kgshignore(src)
    if extra_ignores:
        patterns.extend(
            str(p).strip()
            for p in extra_ignores
            if isinstance(p, str) and p.strip() and not p.strip().startswith(("!", "#"))
        )

    manifest: dict[str, dict[str, Any]] = {}
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        dp = Path(dirpath)
        keep_dirs: list[str] = []
        for dname in sorted(dirnames):
            child_dir = dp / dname
            if child_dir.is_symlink():
                continue
            if _should_skip(child_dir, include_secrets=False):
                continue
            rel_dir = child_dir.relative_to(src).as_posix()
            if _matches_any_ignore(rel_dir, dname, is_dir=True, patterns=patterns):
                continue
            keep_dirs.append(dname)
        dirnames[:] = keep_dirs

        for fname in sorted(filenames):
            fpath = dp / fname
            if fpath.is_symlink():
                continue
            # Unconditional secret & default ignore enforcement (never bypassed by .kgshignore)
            if is_secret_file(fpath) or _should_skip(fpath, include_secrets=False):
                continue
            rel_posix = fpath.relative_to(src).as_posix()
            if _matches_any_ignore(rel_posix, fname, is_dir=False, patterns=patterns):
                continue
            try:
                st = os.lstat(fpath)
                if not stat.S_ISREG(st.st_mode):
                    continue
                sha = _hash_file_sha256(fpath) if st.st_size <= max_file_hash_bytes else ""
            except OSError:
                continue
            manifest[rel_posix] = {
                "size": st.st_size,
                "mtime": round(st.st_mtime, 3),
                "sha256": sha,
            }
    return manifest


def compute_delta_files(
    local_manifest: dict[str, dict[str, Any]],
    remote_manifest: dict[str, Any],
) -> list[str]:
    """Return sorted relative POSIX paths present locally that are missing or changed on remote."""
    if (
        isinstance(remote_manifest, dict)
        and "files" in remote_manifest
        and isinstance(remote_manifest["files"], dict)
        and ("root" in remote_manifest or "truncated" in remote_manifest)
    ):
        remote_files: dict[str, Any] = remote_manifest["files"]
    elif isinstance(remote_manifest, dict):
        remote_files = remote_manifest
    else:
        remote_files = {}

    changed: list[str] = []
    for rel_path in sorted(local_manifest.keys()):
        lmeta = local_manifest[rel_path]
        rmeta = remote_files.get(rel_path)
        if not isinstance(rmeta, dict):
            changed.append(rel_path)
            continue
        if int(lmeta.get("size", -1)) != int(rmeta.get("size", -2)):
            changed.append(rel_path)
            continue
        lsha = str(lmeta.get("sha256") or "").strip().lower()
        rsha = str(rmeta.get("sha256") or "").strip().lower()
        if lsha and rsha:
            if lsha != rsha:
                changed.append(rel_path)
        else:
            lmtime = float(lmeta.get("mtime", 0.0))
            rmtime = float(rmeta.get("mtime", 0.0))
            if abs(lmtime - rmtime) > 1.0:
                changed.append(rel_path)
    return changed


def pack_selected_files_tar_gz(
    root: Path,
    rel_paths: list[str],
    *,
    prefix: str = "",
) -> bytes:
    """Pack only selected relative paths under `root` into a compressed tar.gz buffer (secret-safe)."""
    src = Path(root).expanduser().resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"Local root directory does not exist: {src}")

    clean_prefix = str(prefix or "").replace("\\", "/").strip("/")
    if clean_prefix:
        for part in clean_prefix.split("/"):
            if part in {"", ".", ".."} or ":" in part or "\x00" in part:
                raise ValueError(f"Invalid archive prefix: {prefix!r}")

    seen: set[str] = set()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=4) as tf:
        for raw_rel in rel_paths:
            norm_rel = str(raw_rel or "").replace("\\", "/").strip()
            if not norm_rel:
                continue
            if norm_rel.startswith("/") or "\x00" in norm_rel:
                raise ValueError(f"Invalid relative path in selection: {raw_rel!r}")
            target = _ensure_no_symlink_escape(src, norm_rel)
            if not target.exists():
                raise FileNotFoundError(f"Selected file does not exist: {target}")
            if target.is_symlink():
                raise PermissionError(f"Refused to pack symlink file: {raw_rel!r}")
            st = os.lstat(target)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Selected path is not a regular file: {raw_rel!r}")
            if is_secret_file(target):
                raise PermissionError(
                    f"Refused to pack credential file '{target.name}' to prevent secret leakage."
                )
            rel_posix = target.relative_to(src).as_posix()
            if rel_posix in seen:
                continue
            seen.add(rel_posix)
            arcname = f"{clean_prefix}/{rel_posix}" if clean_prefix else rel_posix
            tf.add(str(target), arcname=arcname, recursive=False)
    return buf.getvalue()
