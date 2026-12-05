"""Project-level `kgsh.toml` discovery, schema/security validation, `spec_hash`, and `.kgshignore` helpers."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import posixpath
import re
import tomllib
from pathlib import Path
from typing import Any

from .accelerators import resolve_accelerator
from .config import normalize_slot
from .sync import IGNORE_DIRS, IGNORE_SUFFIXES, is_secret_file

PROJECT_CONFIG_FILENAME = "kgsh.toml"
KGSHIGNORE_FILENAME = ".kgshignore"

ALLOWED_TOP_LEVEL_SECTIONS = frozenset({"worker", "secrets"})
ALLOWED_WORKER_KEYS = frozenset(
    {
        "slot",
        "accelerator",
        "transport",
        "idle_timeout_min",
        "datasets",
        "models",
        "competition",
        "setup",
        "queue_timeout_sec",
        "queue_retries",
        "remote_dir",
    }
)
ALLOWED_TRANSPORTS = frozenset({"auto", "direct", "cloudflare", "tailscale", "iroh"})
MAX_QUEUE_RETRIES = 3

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SECRET_KEY_HINT_RE = re.compile(
    r"(secret|token|key|passw|pwd|cred|auth|webhook|cookie|bearer|private)",
    re.IGNORECASE,
)
_KNOWN_SECRET_PREFIXES = (
    "sk-",
    "hf_",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "github_pat_",
    "KGAT_",
    "kgat_",
    "tskey-",
    "AIza",
    "xoxb-",
    "xoxp-",
    "AKIA",
    "glpat-",
    "wandb_v1_",
)
PROTECTED_SECRET_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "PS1",
        "IFS",
        "ENV",
        "BASH_ENV",
        "PROMPT_COMMAND",
        "CDPATH",
        "GLOBIGNORE",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONHOME",
        "PYTHONINSPECT",
        "PYTHONUSERBASE",
        "PYTHONCOERCECLOCALE",
        "PYTHONBREAKPOINT",
        "TMPDIR",
        "TEMP",
        "TMP",
        "PWD",
        "OLDPWD",
        "KAGGLE_API_TOKEN",
        "KAGGLE_KEY",
        "KAGGLE_USERNAME",
        "TS_AUTHKEY",
        "WORKER_TOKEN",
        "KGSH_JOB_ID",
    }
)
PROTECTED_SECRET_ENV_PREFIXES = ("LD_", "DYLD_", "BASH_FUNC_", "KGSH_WORKER_", "KAGGLE_MCP_")


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _validate_str_list(val: Any, field_name: str) -> list[str]:
    if not isinstance(val, list):
        raise ValueError(f"[worker].{field_name} in kgsh.toml must be a list of strings.")
    out: list[str] = []
    seen: set[str] = set()
    for item in val:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"[worker].{field_name} entries in kgsh.toml must be non-empty strings.")
        cleaned = item.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _validate_remote_dir(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("[worker].remote_dir in kgsh.toml must be a non-empty string.")
    path = raw.strip().replace("\\", "/")
    if any(ch in path for ch in ("\x00", "\r", "\n")):
        raise ValueError("[worker].remote_dir contains forbidden control characters.")
    if not path.startswith("/"):
        raise ValueError("[worker].remote_dir must be an absolute POSIX path under /kaggle/working or /tmp.")
    raw_parts = [p for p in path.split("/") if p]
    if any(p == ".." for p in raw_parts):
        raise ValueError("[worker].remote_dir must not contain '..' path traversal segments.")
    norm = posixpath.normpath(path)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    if norm == "/tmp/kaggle_mcp_runtime" or norm.startswith("/tmp/kaggle_mcp_runtime/"):
        raise ValueError("[worker].remote_dir cannot target internal runtime path '/tmp/kaggle_mcp_runtime'.")
    allowed = (
        norm == "/kaggle/working"
        or norm.startswith("/kaggle/working/")
        or norm == "/tmp"
        or norm.startswith("/tmp/")
    )
    if not allowed:
        raise ValueError(
            f"[worker].remote_dir ({norm!r}) must be inside '/kaggle/working' or '/tmp'."
        )
    return norm


def _validate_worker_section(raw_worker: Any) -> dict[str, Any]:
    if not isinstance(raw_worker, dict):
        raise ValueError("[worker] in kgsh.toml must be a TOML table.")

    unknown = sorted(set(raw_worker.keys()) - ALLOWED_WORKER_KEYS)
    if unknown:
        if any(_SECRET_KEY_HINT_RE.search(k) for k in unknown):
            raise ValueError(
                f"SECURITY ERROR: Refusing forbidden secret-like key(s) in [worker] of kgsh.toml: {unknown}. "
                'Never put credentials or tokens in kgsh.toml; list env var names under `[secrets] from_env = ["VAR_NAME"]`.'
            )
        raise ValueError(
            f"Unknown key(s) in [worker] of kgsh.toml: {unknown}. "
            f"Allowed keys: {sorted(ALLOWED_WORKER_KEYS)}."
        )

    slot_raw = raw_worker.get("slot", "1")
    if not isinstance(slot_raw, str):
        raise ValueError("[worker].slot in kgsh.toml must be a string.")
    slot = normalize_slot(slot_raw or "1")

    acc_raw = raw_worker.get("accelerator", "NvidiaTeslaT4")
    if not isinstance(acc_raw, str) or not acc_raw.strip():
        raise ValueError("[worker].accelerator in kgsh.toml must be a non-empty string.")
    accelerator = acc_raw.strip()

    transport_raw = raw_worker.get("transport", "auto")
    if not isinstance(transport_raw, str):
        raise ValueError("[worker].transport in kgsh.toml must be a string.")
    transport = (transport_raw.strip().lower() or "auto")
    if transport not in ALLOWED_TRANSPORTS:
        raise ValueError(
            f"[worker].transport={transport!r} is invalid; expected one of {sorted(ALLOWED_TRANSPORTS)}."
        )

    idle_raw = raw_worker.get("idle_timeout_min", 0)
    if not _is_strict_int(idle_raw) or idle_raw < 0:
        raise ValueError("[worker].idle_timeout_min in kgsh.toml must be a non-negative integer.")

    datasets = _validate_str_list(raw_worker.get("datasets", []), "datasets")
    models = _validate_str_list(raw_worker.get("models", []), "models")

    comp_raw = raw_worker.get("competition", "")
    competition: str | list[str]
    if isinstance(comp_raw, str):
        competition = comp_raw.strip()
    elif isinstance(comp_raw, list):
        competition = _validate_str_list(comp_raw, "competition")
    else:
        raise ValueError("[worker].competition in kgsh.toml must be a string or list of strings.")

    setup_raw = raw_worker.get("setup", [])
    if isinstance(setup_raw, str):
        setup = [setup_raw.strip()] if setup_raw.strip() else []
    elif isinstance(setup_raw, list):
        setup = _validate_str_list(setup_raw, "setup")
    else:
        raise ValueError("[worker].setup in kgsh.toml must be a string or list of strings.")

    qt_raw = raw_worker.get("queue_timeout_sec", 0)
    if not _is_strict_int(qt_raw) or qt_raw < 0:
        raise ValueError("[worker].queue_timeout_sec in kgsh.toml must be a non-negative integer.")

    qr_raw = raw_worker.get("queue_retries", 0)
    if not _is_strict_int(qr_raw) or qr_raw < 0 or qr_raw > MAX_QUEUE_RETRIES:
        raise ValueError(
            f"[worker].queue_retries in kgsh.toml must be an integer between 0 and {MAX_QUEUE_RETRIES}."
        )

    remote_dir = _validate_remote_dir(raw_worker.get("remote_dir", "/kaggle/working"))

    return {
        "slot": slot,
        "accelerator": accelerator,
        "transport": transport,
        "idle_timeout_min": int(idle_raw),
        "datasets": datasets,
        "models": models,
        "competition": competition,
        "setup": setup,
        "queue_timeout_sec": int(qt_raw),
        "queue_retries": int(qr_raw),
        "remote_dir": remote_dir,
    }


def _validate_secrets_section(raw_secrets: Any) -> dict[str, list[str]]:
    if not isinstance(raw_secrets, dict):
        raise ValueError(
            "SECURITY ERROR: [secrets] in kgsh.toml must be a TOML table containing only `from_env = [...]`."
        )

    forbidden_keys = sorted(set(raw_secrets.keys()) - {"from_env"})
    if forbidden_keys:
        raise ValueError(
            f"SECURITY ERROR: Refusing forbidden key(s) in [secrets] of kgsh.toml: {forbidden_keys}. "
            "Never store literal secret values in kgsh.toml (it may be committed to git). "
            'Use `[secrets] from_env = ["ENV_VAR_NAME"]` or `kgsh secret set --from-env ENV_VAR_NAME`.'
        )

    raw_from_env = raw_secrets.get("from_env", [])
    if not isinstance(raw_from_env, list):
        raise ValueError(
            "SECURITY ERROR: [secrets].from_env in kgsh.toml must be a list of environment variable NAMES "
            '(not a dict or literal value), e.g. `from_env = ["HF_TOKEN", "WANDB_API_KEY"]`.'
        )

    env_names: list[str] = []
    seen: set[str] = set()
    for entry in raw_from_env:
        if not isinstance(entry, str):
            raise ValueError(
                "SECURITY ERROR: [secrets].from_env entries must be environment variable name strings only."
            )
        name = entry.strip()
        if "=" in name or ":" in name or any(ch.isspace() for ch in name):
            # Never echo anything after '=' or ':' so accidental literal secrets are not printed
            safe_prefix = name.split("=", 1)[0].split(":", 1)[0][:32]
            raise ValueError(
                f"SECURITY ERROR: [secrets].from_env entry starting with {safe_prefix!r} looks like a literal "
                "secret assignment. List environment variable NAMES only (e.g. 'HF_TOKEN'), never values."
            )
        if any(name.startswith(pfx) for pfx in _KNOWN_SECRET_PREFIXES):
            raise ValueError(
                f"SECURITY ERROR: [secrets].from_env entry starting with {name[:4]!r}... looks like a literal "
                "API token! List environment variable NAMES only, never secret tokens."
            )
        if not _ENV_VAR_NAME_RE.match(name):
            masked = f"{name[:4]}..." if len(name) > 4 else name
            raise ValueError(
                f"SECURITY ERROR: Invalid environment variable name in [secrets].from_env (starting with {masked!r}). "
                "Expected a valid POSIX env var identifier (letters, digits, underscore, not starting with a digit)."
            )
        upper = name.upper()
        if upper in PROTECTED_SECRET_ENV_NAMES or any(
            upper.startswith(pfx) for pfx in PROTECTED_SECRET_ENV_PREFIXES
        ):
            raise ValueError(
                f"SECURITY ERROR: Refusing protected system/credential variable {name!r} in [secrets].from_env."
            )
        if name not in seen:
            seen.add(name)
            env_names.append(name)

    return {"from_env": env_names}


def _normalize_slug_list(val: Any) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        items = [s.strip().lower() for s in val.split(",") if s.strip()]
    elif isinstance(val, (list, tuple, set)):
        items = [str(s).strip().lower() for s in val if str(s).strip()]
    else:
        items = [str(val).strip().lower()] if str(val).strip() else []
    return sorted(set(items))


def compute_spec_hash(cfg: dict[str, Any]) -> str:
    """Compute a deterministic 12-hex-char SHA-256 hash over canonicalized worker hardware & mounts."""
    if not isinstance(cfg, dict):
        raise TypeError("cfg must be a dict.")
    worker = cfg.get("worker") if isinstance(cfg.get("worker"), dict) else cfg

    raw_acc = worker.get("accelerator")
    acc_str = str(raw_acc).strip() if raw_acc is not None else ""
    acc_label = resolve_accelerator(acc_str or "NvidiaTeslaT4", gpu=True).label

    datasets = _normalize_slug_list(worker.get("datasets") or worker.get("mount_datasets"))
    models = _normalize_slug_list(worker.get("models") or worker.get("mount_models"))
    competition = _normalize_slug_list(worker.get("competition"))

    canonical = {
        "accelerator": acc_label,
        "competition": competition,
        "datasets": datasets,
        "models": models,
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def find_project_config(cwd: Path | None = None) -> Path | None:
    """Walk upward from `cwd` to find `kgsh.toml`, stopping at the git root or user home directory."""
    start = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    if start.is_file():
        start = start.parent
    home = Path.home().resolve()

    cur = start
    while True:
        candidate = cur / PROJECT_CONFIG_FILENAME
        if candidate.is_file():
            return candidate
        if (cur / ".git").exists() or cur == home or cur.parent == cur:
            return None
        cur = cur.parent


def load_project_config(cwd: Path | None = None) -> dict[str, Any] | None:
    """Discover, parse, and strictly validate `kgsh.toml` walking upward from `cwd`."""
    toml_path = find_project_config(cwd)
    if toml_path is None:
        return None

    try:
        raw_text = toml_path.read_text(encoding="utf-8")
        parsed = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid TOML syntax in {toml_path}: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError(f"Unexpected root TOML structure in {toml_path}.")

    unknown_top = sorted(set(parsed.keys()) - ALLOWED_TOP_LEVEL_SECTIONS)
    if unknown_top:
        if any(_SECRET_KEY_HINT_RE.search(k) for k in unknown_top):
            raise ValueError(
                f"SECURITY ERROR: Refusing forbidden top-level key(s) in {toml_path.name}: {unknown_top}. "
                'Never store secrets directly in kgsh.toml; use `[secrets] from_env = ["VAR_NAME"]`.'
            )
        raise ValueError(
            f"Unknown top-level section/key(s) in {toml_path.name}: {unknown_top}. "
            f"Allowed sections: {sorted(ALLOWED_TOP_LEVEL_SECTIONS)}."
        )

    worker = _validate_worker_section(parsed.get("worker", {}))
    secrets_cfg = _validate_secrets_section(parsed.get("secrets", {}))

    result: dict[str, Any] = {
        "path": str(toml_path),
        "root": str(toml_path.parent),
        "worker": worker,
        "secrets": secrets_cfg,
    }
    result["spec_hash"] = compute_spec_hash(result)
    return result


def load_kgshignore_patterns(root: Path) -> list[str]:
    """Read `.kgshignore` glob patterns from `root` (skipping blank lines and `#` comments)."""
    root_resolved = Path(root).expanduser().resolve()
    ignore_file = root_resolved / KGSHIGNORE_FILENAME
    if not ignore_file.is_file():
        return []
    patterns: list[str] = []
    for raw_line in ignore_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _match_ignore_rule(rel_posix: str, parts: tuple[str, ...], pattern: str, *, is_dir: bool) -> bool:
    dir_only = pattern.endswith("/")
    pat = pattern.rstrip("/")
    if not pat:
        return False
    anchored = pat.startswith("/")
    pat = pat.lstrip("/")

    if dir_only:
        # Match either the directory itself or any file nested beneath a matching directory
        if anchored:
            return rel_posix == pat or rel_posix.startswith(pat + "/")
        if "/" in pat:
            return fnmatch.fnmatch(rel_posix, pat) or rel_posix.startswith(pat + "/")
        # Directory name match at any depth (all ancestors for files, or self if is_dir)
        check_parts = parts if is_dir else parts[:-1]
        return any(fnmatch.fnmatch(seg, pat) for seg in check_parts)

    if anchored or "/" in pat:
        return fnmatch.fnmatch(rel_posix, pat) or rel_posix.startswith(pat + "/")
    return fnmatch.fnmatch(parts[-1], pat) or any(fnmatch.fnmatch(seg, pat) for seg in parts[:-1])


def is_path_ignored(
    root: Path,
    path: Path,
    ignore_patterns: list[str] | None = None,
    *,
    is_dir: bool | None = None,
) -> bool:
    """Return True if `path` under `root` must be skipped (secrets are ALWAYS ignored unconditionally)."""
    # Hardcoded secret denylist ALWAYS wins, even if `.kgshignore` contains `!*.env` or `!kaggle.json`.
    if is_secret_file(path):
        return True

    if path.name in IGNORE_DIRS:
        return True
    if path.suffix in IGNORE_SUFFIXES:
        return True

    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        return True

    parts = rel.parts
    if not parts:
        return False
    if any(seg in IGNORE_DIRS for seg in parts):
        return True

    dir_flag = path.is_dir() if is_dir is None else is_dir
    rel_posix = rel.as_posix()
    ignored = False
    for raw_pat in ignore_patterns or []:
        pat = raw_pat.strip()
        if not pat or pat.startswith("#"):
            continue
        negated = pat.startswith("!")
        body = pat[1:] if negated else pat
        if not body:
            continue
        if _match_ignore_rule(rel_posix, parts, body, is_dir=dir_flag):
            ignored = not negated
    return ignored
