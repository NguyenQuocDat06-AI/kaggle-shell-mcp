"""Zero-to-one onboarding wizard (`kgsh init`), 8-layer diagnostics (`kgsh doctor`), and safe MCP client setup (`kgsh setup`)."""

from __future__ import annotations

import contextlib
import copy
import getpass
import importlib.metadata
import json
import os
import re
import secrets
import shutil
import stat
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values

from . import __version__, config, tui_bin
from .config import Settings
from .launcher import get_kaggle_api, get_kernel_status, protect_stdout, strip_kernel_version
from .quota import fetch_quota_summary

SUPPORTED_MCP_CLIENTS: tuple[str, ...] = (
    "claude",
    "cursor",
    "windsurf",
    "codex",
    "antigravity",
)

_CLIENT_ALIASES: dict[str, str] = {
    "claude": "claude",
    "claude-desktop": "claude",
    "claude_desktop": "claude",
    "cursor": "cursor",
    "windsurf": "windsurf",
    "codex": "codex",
    "antigravity": "antigravity",
}

_MIN_PYTHON = (3, 11, 0)
_MIN_KAGGLE_SDK = (2, 2, 0)

_SECRET_REDACTED = "***REDACTED***"
_KGAT_TOKEN_RE = re.compile(r"KGAT_[A-Za-z0-9_\-]+")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_SAFE_ENV_SCALAR_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]+$")
_SEMVER_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_SECRET_KEY_EXACT = {
    "KAGGLE_KEY",
    "KAGGLE_API_TOKEN",
    "TS_AUTHKEY",
    "WORKER_TOKEN",
    "API_KEY",
    "AUTH_TOKEN",
    "ACCESS_TOKEN",
    "SECRET",
    "TOKEN",
    "PASSWORD",
}
_SECRET_KEY_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_AUTHKEY")
_ACTIVE_KERNEL_STATUSES = {"RUNNING", "QUEUED", "NEW"}
_MAX_KERNEL_STATUS_PROBES = 15

_TOML_KGSH_HEADER_RE = re.compile(
    r"""^\s*\[\s*mcp_servers\.(?:kgsh|"kgsh"|'kgsh')(?:\.(?:env|"env"|'env'))?\s*\]\s*(?:#.*)?$"""
)
_TOML_ANY_HEADER_RE = re.compile(r"^\s*\[")

_CLOUDFLARE_PROBE_URL = "https://trycloudflare.com"


# ---------------------------------------------------------------------------
# Secret redaction & input validation helpers
# ---------------------------------------------------------------------------


def _scrub_secrets(text: str, *extra_secrets: str) -> str:
    """Remove any known secret values and KGAT_* bearer tokens from logs/errors."""
    if not text:
        return ""
    cleaned = _KGAT_TOKEN_RE.sub(_SECRET_REDACTED, str(text))
    candidates: list[str] = list(extra_secrets)
    for env_name in ("KAGGLE_API_TOKEN", "KAGGLE_KEY", "TS_AUTHKEY"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            candidates.append(val)
    # Longest first so partial overlaps don't leave trailing fragments
    for secret in sorted({s for s in candidates if s and len(s) >= 4}, key=len, reverse=True):
        cleaned = cleaned.replace(secret, _SECRET_REDACTED)
    return cleaned


def _is_secret_env_name(name: str) -> bool:
    upper = str(name or "").strip().upper()
    if upper in _SECRET_KEY_EXACT:
        return True
    return any(upper.endswith(suffix) for suffix in _SECRET_KEY_SUFFIXES)


def _collect_secret_values(obj: Any) -> list[str]:
    """Recursively collect non-empty string values stored under secret-like keys."""
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and v and _is_secret_env_name(str(k)):
                found.append(v)
            else:
                found.extend(_collect_secret_values(v))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_collect_secret_values(item))
    return found


def _redact_mapping_secrets(obj: Any, extra_secrets: tuple[str, ...] = ()) -> Any:
    """Deep-copy a JSON/TOML structure with all secret values redacted."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(v, str) and v and _is_secret_env_name(str(k)):
                out[k] = _SECRET_REDACTED
            else:
                out[k] = _redact_mapping_secrets(v, extra_secrets)
        return out
    if isinstance(obj, list):
        return [_redact_mapping_secrets(item, extra_secrets) for item in obj]
    if isinstance(obj, str):
        return _scrub_secrets(obj, *extra_secrets)
    return obj


def _validate_username(username: str) -> str:
    val = (username or "").strip()
    if not val:
        raise ValueError("Kaggle username cannot be empty.")
    if any(ch in val for ch in ("\r", "\n", "\x00")):
        raise ValueError("Kaggle username contains invalid control characters.")
    if not _USERNAME_RE.fullmatch(val):
        raise ValueError(
            f"Invalid Kaggle username {val!r}: use letters, digits, '_', '-', or '.' without spaces."
        )
    return val


def _validate_secret_key(key: str) -> str:
    val = (key or "").strip()
    if not val:
        raise ValueError("Kaggle API token/key cannot be empty.")
    if any(ch in val for ch in ("\r", "\n", "\x00")) or any(ch.isspace() for ch in val):
        raise ValueError("Kaggle API token/key contains invalid whitespace or control characters.")
    return val


def _format_env_value(val: str) -> str:
    if _SAFE_ENV_SCALAR_RE.fullmatch(val):
        return val
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _auth_type_for_key(secret: str) -> str:
    return "kgat" if secret.startswith("KGAT_") else "legacy"


def _env_var_for_key(secret: str) -> str:
    return "KAGGLE_API_TOKEN" if secret.startswith("KGAT_") else "KAGGLE_KEY"


def _parse_version_tuple(raw: str) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.match((raw or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def _clean_competition_slug(raw_ref: str) -> str:
    txt = str(raw_ref or "").strip().rstrip("/")
    for prefix in (
        "https://www.kaggle.com/competitions/",
        "https://www.kaggle.com/c/",
        "http://www.kaggle.com/competitions/",
        "http://www.kaggle.com/c/",
    ):
        if txt.startswith(prefix):
            txt = txt[len(prefix) :]
    return txt.split("/")[0].strip()


def _merge_dotenv_content(
    existing_text: str,
    updates: dict[str, str],
    remove_keys: set[str] | None = None,
) -> tuple[str, list[str]]:
    """Update/remove selected keys in `.env` while preserving comments and unrelated keys."""
    remove_set = set(remove_keys or ())
    seen_updates: set[str] = set()
    preserved_keys: list[str] = []
    out_lines: list[str] = []

    for raw_line in existing_text.splitlines():
        m = _ENV_LINE_RE.match(raw_line)
        if not m:
            out_lines.append(raw_line)
            continue
        key_name = m.group(1)
        if key_name in remove_set:
            continue
        if key_name in updates:
            if key_name not in seen_updates:
                out_lines.append(f"{key_name}={_format_env_value(updates[key_name])}")
                seen_updates.add(key_name)
            continue
        out_lines.append(raw_line)
        if key_name not in preserved_keys:
            preserved_keys.append(key_name)

    for key_name, val in updates.items():
        if key_name not in seen_updates:
            out_lines.append(f"{key_name}={_format_env_value(val)}")
            seen_updates.add(key_name)

    merged = "\n".join(out_lines)
    if merged and not merged.endswith("\n"):
        merged += "\n"
    return merged, preserved_keys


def _is_posix() -> bool:
    return os.name != "nt"


def _write_file_atomic(dest_path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Atomically write bytes to `dest_path` without chmod'ing its parent directory."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    nonce = secrets.token_hex(6)
    tmp_path = dest_path.with_name(f".{dest_path.name}.{os.getpid()}.{threading.get_ident()}.{nonce}.tmp")
    posix_mode = 0o600 if mode is None else (mode & 0o777)
    is_posix = _is_posix()
    try:
        if is_posix:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(str(tmp_path), flags, posix_mode)
            try:
                view = memoryview(data)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError(f"Short write to {tmp_path}: wrote {written}/{len(view)} bytes")
                    written += n
                os.fsync(fd)
            finally:
                os.close(fd)
        else:
            tmp_path.write_bytes(data)
        os.replace(tmp_path, dest_path)
        if is_posix and mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(dest_path, posix_mode)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _check_posix_file_private(path: Path) -> str | None:
    """Return a warning message on POSIX if `path` is group/world-accessible."""
    if not _is_posix() or not path.is_file():
        return None
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None
    if mode & 0o077:
        return f"Permissions {oct(mode)} on {path} are too open; run `chmod 600 {path}`."
    return None


@contextlib.contextmanager
def _temporary_kaggle_env():
    """Snapshot and restore Kaggle auth environment variables unless committed."""
    keys = ("KAGGLE_USERNAME", "KAGGLE_API_TOKEN", "KAGGLE_KEY")
    snapshot = {k: os.environ.get(k) for k in keys}
    committed = False

    def _commit() -> None:
        nonlocal committed
        committed = True

    try:
        yield _commit
    finally:
        if not committed:
            for k, old_val in snapshot.items():
                if old_val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_val


def _read_dotenv_creds(env_path: Path) -> tuple[str, str]:
    if not env_path.is_file():
        return "", ""
    try:
        vals = dotenv_values(env_path)
    except Exception:
        return "", ""
    user = str(vals.get("KAGGLE_USERNAME") or "").strip()
    secret = str(vals.get("KAGGLE_API_TOKEN") or vals.get("KAGGLE_KEY") or "").strip()
    return user, secret


def _detect_shadowing_cwd_env(target_env: Path) -> Path | None:
    """Return `cwd/.env` if it exists, differs from `target_env`, and sets Kaggle auth vars."""
    cwd_env = Path.cwd() / ".env"
    if not cwd_env.is_file():
        return None
    try:
        if cwd_env.resolve() == target_env.resolve():
            return None
    except OSError:
        if str(cwd_env) == str(target_env):
            return None
    cwd_user, cwd_secret = _read_dotenv_creds(cwd_env)
    if cwd_user or cwd_secret:
        return cwd_env
    return None


def _resolve_username_via_api(secret: str) -> str:
    """Best-effort zero-GPU username resolution from Kaggle API (supports KGAT_ bearer tokens)."""
    if not secret or not secret.startswith("KGAT_"):
        return ""
    with _temporary_kaggle_env():
        os.environ["KAGGLE_API_TOKEN"] = secret
        os.environ.pop("KAGGLE_KEY", None)
        try:
            with protect_stdout():
                from kaggle.api.kaggle_api_extended import KaggleApi

                api = KaggleApi()
                # Fast path: kaggle>=2.2.0 token introspection returns username directly
                introspect = getattr(api, "_introspect_token", None)
                if callable(introspect):
                    try:
                        introspected = str(introspect(secret) or "").strip()
                        if introspected and _USERNAME_RE.fullmatch(introspected):
                            return introspected
                    except (Exception, SystemExit):
                        pass

                api.authenticate()

                cfg_user = str(api.get_config_value("username") or "").strip()
                if cfg_user and _USERNAME_RE.fullmatch(cfg_user):
                    return cfg_user

                for listing_fn in (
                    lambda: api.kernels_list(mine=True) or [],
                    lambda: api.dataset_list(mine=True, page=1) or [],
                ):
                    try:
                        items = listing_fn()
                    except (Exception, SystemExit):
                        continue
                    for item in items:
                        if item is None:
                            continue
                        ref = str(getattr(item, "ref", "") or "").strip()
                        if "/" in ref:
                            owner = ref.split("/", 1)[0].strip()
                            if owner and _USERNAME_RE.fullmatch(owner):
                                return owner
        except (Exception, SystemExit):
            return ""
    return ""


def _validate_kaggle_credentials(username: str, secret: str) -> tuple[bool, dict[str, Any] | None, str]:
    """Validate credentials against Kaggle API without spending any GPU quota."""
    temp_settings = Settings(kaggle_username=username, kaggle_secret=secret)
    try:
        api = get_kaggle_api(temp_settings)
        try:
            quota = fetch_quota_summary(temp_settings)
            return True, quota, ""
        except (AttributeError, NotImplementedError):
            with protect_stdout():
                api.kernels_list(mine=True)
            return True, None, ""
    except SystemExit:
        return (
            False,
            None,
            "Kaggle SDK rejected the provided token/credentials (authentication exited).",
        )
    except Exception as exc:
        return False, None, _scrub_secrets(str(exc), secret)


# ---------------------------------------------------------------------------
# 1. Onboarding wizard (`kgsh init`)
# ---------------------------------------------------------------------------


def run_init_wizard(
    non_interactive: bool = False,
    username: str = "",
    key: str = "",
    target_env: Path | None = None,
) -> dict[str, Any]:
    """Guide users through Kaggle credentials setup, validate via API, and write `.env` atomically.

    Never prints or returns raw secret tokens/keys.
    """
    env_path = Path(target_env).expanduser() if target_env is not None else (config.STATE_DIR / ".env")

    # Discover existing candidates without clobbering or mutating os.environ
    fb_user, fb_secret = config._read_kaggle_json_fallback()
    file_user, file_secret = _read_dotenv_creds(env_path)
    env_user = (os.environ.get("KAGGLE_USERNAME") or "").strip()
    env_secret = (os.environ.get("KAGGLE_API_TOKEN") or os.environ.get("KAGGLE_KEY") or "").strip()

    cand_user = env_user or file_user or fb_user
    cand_secret = env_secret or file_secret or fb_secret
    cand_source = ""
    if env_secret:
        cand_source = "environment variables"
    elif file_secret:
        cand_source = str(env_path)
    elif fb_secret:
        cand_source = "~/.kaggle/kaggle.json or access_token"

    resolved_key = (key or "").strip()
    resolved_user = (username or "").strip()

    if not non_interactive:
        print(
            "kgsh onboarding wizard - configure Kaggle API credentials (zero GPU cost)\n"
            "  Recommended : KGAT_... token from https://www.kaggle.com/settings (API -> Create New Token)\n"
            "  Legacy      : ~/.kaggle/kaggle.json (username + hex key)\n",
            file=sys.stderr,
        )
        try:
            if not resolved_key:
                if cand_secret:
                    kind_label = "KGAT_ token" if cand_secret.startswith("KGAT_") else "legacy key"
                    print(
                        f"Detected existing {kind_label} from {cand_source} (press Enter to reuse).",
                        file=sys.stderr,
                    )
                entered_key = getpass.getpass("Kaggle API token (KGAT_...) or legacy key: ").strip()
                resolved_key = entered_key or cand_secret

            if not resolved_key:
                return {
                    "ok": False,
                    "username": "",
                    "auth_type": "",
                    "env_path": str(env_path),
                    "validated": False,
                    "written": False,
                    "error": "No Kaggle API token or key was provided.",
                }

            if not resolved_user:
                if resolved_key.startswith("KGAT_") and resolved_key != cand_secret:
                    auto_user = _resolve_username_via_api(resolved_key) or cand_user
                else:
                    auto_user = cand_user or _resolve_username_via_api(resolved_key)
                if auto_user:
                    entered_user = input(f"Kaggle username [{auto_user}]: ").strip()
                    resolved_user = entered_user or auto_user
                else:
                    resolved_user = input("Kaggle username: ").strip()
        except (EOFError, KeyboardInterrupt):
            return {
                "ok": False,
                "username": "",
                "auth_type": "",
                "env_path": str(env_path),
                "validated": False,
                "written": False,
                "error": "Onboarding cancelled by user.",
            }
    else:
        if not resolved_key:
            resolved_key = cand_secret
        if not resolved_key:
            return {
                "ok": False,
                "username": resolved_user,
                "auth_type": "",
                "env_path": str(env_path),
                "validated": False,
                "written": False,
                "error": (
                    "Missing Kaggle API token/key in non-interactive mode. "
                    "Pass --key or configure KAGGLE_API_TOKEN / KAGGLE_KEY / ~/.kaggle/kaggle.json."
                ),
            }
        if not resolved_user:
            if resolved_key.startswith("KGAT_") and resolved_key != cand_secret:
                resolved_user = _resolve_username_via_api(resolved_key) or cand_user
            else:
                resolved_user = cand_user or _resolve_username_via_api(resolved_key)
        if not resolved_user:
            return {
                "ok": False,
                "username": "",
                "auth_type": _auth_type_for_key(resolved_key),
                "env_path": str(env_path),
                "validated": False,
                "written": False,
                "error": (
                    "Could not auto-resolve Kaggle username in non-interactive mode. "
                    "Pass --username or place ~/.kaggle/kaggle.json."
                ),
            }

    try:
        resolved_user = _validate_username(resolved_user)
        resolved_key = _validate_secret_key(resolved_key)
    except ValueError as exc:
        return {
            "ok": False,
            "username": resolved_user if "\n" not in resolved_user else "",
            "auth_type": _auth_type_for_key(resolved_key) if resolved_key else "",
            "env_path": str(env_path),
            "validated": False,
            "written": False,
            "error": _scrub_secrets(str(exc), resolved_key),
        }

    auth_type = _auth_type_for_key(resolved_key)
    env_key = _env_var_for_key(resolved_key)
    stale_key = "KAGGLE_KEY" if env_key == "KAGGLE_API_TOKEN" else "KAGGLE_API_TOKEN"

    with _temporary_kaggle_env() as commit_env:
        ok_valid, quota, val_err = _validate_kaggle_credentials(resolved_user, resolved_key)
        if not ok_valid:
            return {
                "ok": False,
                "username": resolved_user,
                "auth_type": auth_type,
                "env_key": env_key,
                "env_path": str(env_path),
                "validated": False,
                "written": False,
                "error": f"Kaggle API credential validation failed: {val_err}",
            }

        existing_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
        merged_text, preserved_keys = _merge_dotenv_content(
            existing_text,
            updates={"KAGGLE_USERNAME": resolved_user, env_key: resolved_key},
            remove_keys={stale_key},
        )
        config.write_secure_atomic(env_path, merged_text)
        config.configure_kaggle_env(resolved_user, resolved_key)
        commit_env()

    warnings: list[str] = []
    shadow_path = _detect_shadowing_cwd_env(env_path)
    if shadow_path is not None:
        msg = (
            f"Local {shadow_path} also defines Kaggle credentials and takes precedence over "
            f"{env_path} when running from {Path.cwd()}."
        )
        warnings.append(msg)
        if not non_interactive:
            print(f"[warning] {msg}", file=sys.stderr)

    if not non_interactive:
        print(
            f"[ok] Validated Kaggle account '{resolved_user}' ({auth_type}) and saved credentials to {env_path}.",
            file=sys.stderr,
        )

    result: dict[str, Any] = {
        "ok": True,
        "username": resolved_user,
        "auth_type": auth_type,
        "env_key": env_key,
        "env_path": str(env_path),
        "validated": True,
        "written": True,
        "preserved_keys": preserved_keys,
        "warnings": warnings,
    }
    if quota is not None:
        result["quota"] = quota
    return result


# ---------------------------------------------------------------------------
# 2. 8-layer zero-GPU-cost diagnostics (`kgsh doctor`)
# ---------------------------------------------------------------------------


def _probe_http_endpoint(url: str, timeout: float = 5.0) -> dict[str, Any]:
    """Perform a lightweight HTTPS reachability probe without downloading large bodies."""
    t0 = time.perf_counter()
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            resp = client.head(url)
            if resp.status_code == 405:
                resp = client.get(url)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": True,
            "status_code": resp.status_code,
            "elapsed_ms": elapsed_ms,
            "error": "",
        }
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "status_code": None,
            "elapsed_ms": elapsed_ms,
            "error": _scrub_secrets(str(exc)),
        }


def _detect_credential_source() -> tuple[str, Path | None, list[str]]:
    """Inspect where `config.load_settings()` will load credentials from without mutating env."""
    notes: list[str] = []
    env_user = (os.environ.get("KAGGLE_USERNAME") or "").strip()
    env_secret = (os.environ.get("KAGGLE_API_TOKEN") or os.environ.get("KAGGLE_KEY") or "").strip()
    env_candidates = [
        Path.cwd() / ".env",
        config.STATE_DIR / ".env",
        config.PROJECT_ROOT / ".env",
    ]
    present_cred_envs: list[Path] = []
    seen_resolved: set[str] = set()
    for cand in env_candidates:
        if not cand.is_file():
            continue
        try:
            key = str(cand.resolve())
        except OSError:
            key = str(cand)
        if key in seen_resolved:
            continue
        seen_resolved.add(key)
        u, s = _read_dotenv_creds(cand)
        if u or s:
            present_cred_envs.append(cand)

    if len(present_cred_envs) > 1:
        notes.append(
            f"{present_cred_envs[0]} shadows {present_cred_envs[1]} for Kaggle credentials."
        )

    if env_user and env_secret:
        return "env", None, notes
    if present_cred_envs:
        return f"dotenv ({present_cred_envs[0]})", present_cred_envs[0], notes

    kdir = Path(os.environ.get("KAGGLE_CONFIG_DIR") or (Path.home() / ".kaggle")).expanduser()
    kjson = kdir / "kaggle.json"
    atok = kdir / "access_token"
    if kjson.is_file():
        return f"kaggle.json ({kjson})", kjson, notes
    if atok.is_file():
        return f"access_token ({atok})", atok, notes
    if env_user or env_secret:
        return "partial env", None, notes
    return "none", None, notes


def _make_check(
    check_id: str,
    name: str,
    status: str,
    detail: str,
    hint: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "name": name,
        "status": status,
        "detail": detail,
        "hint": hint,
        "meta": meta or {},
    }


def _check_runtime() -> dict[str, Any]:
    py_tuple = (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)
    py_str = f"{py_tuple[0]}.{py_tuple[1]}.{py_tuple[2]}"
    try:
        kaggle_ver = importlib.metadata.version("kaggle")
    except importlib.metadata.PackageNotFoundError:
        kaggle_ver = ""

    kaggle_tuple = _parse_version_tuple(kaggle_ver) if kaggle_ver else None
    meta = {
        "python": py_str,
        "kaggle": kaggle_ver or None,
        "kgsh": __version__,
    }

    problems: list[str] = []
    if py_tuple < _MIN_PYTHON:
        problems.append(f"Python {py_str} < 3.11")
    if not kaggle_ver:
        problems.append("kaggle package not installed")
    elif kaggle_tuple is None or kaggle_tuple < _MIN_KAGGLE_SDK:
        problems.append(f"kaggle {kaggle_ver} < 2.2.0")

    if problems:
        return _make_check(
            "runtime",
            "Python & Kaggle SDK",
            "fail",
            "; ".join(problems),
            hint="Use Python >= 3.11 and upgrade with: pip install -U 'kaggle>=2.2.0'",
            meta=meta,
        )
    return _make_check(
        "runtime",
        "Python & Kaggle SDK",
        "pass",
        f"Python {py_str}, kaggle {kaggle_ver}, kgsh {__version__}",
        meta=meta,
    )


def _check_credentials(
    settings: Settings | None,
    *,
    check_network: bool = True,
) -> tuple[dict[str, Any], Settings | None, Any]:
    cred_path: Path | None = None
    extra_notes: list[str] = []

    if settings is not None:
        source_label = "provided Settings"
        resolved = settings
    else:
        source_label, cred_path, extra_notes = _detect_credential_source()
        try:
            resolved = config.load_settings()
        except Exception as exc:
            return (
                _make_check(
                    "credentials",
                    "Credentials & Auth",
                    "fail",
                    _scrub_secrets(str(exc)),
                    hint="Run 'kgsh init' to configure Kaggle API credentials.",
                    meta={"source": source_label},
                ),
                None,
                None,
            )

    auth_type = _auth_type_for_key(resolved.kaggle_secret)
    perm_warn = _check_posix_file_private(cred_path) if cred_path is not None else None

    try:
        _validate_username(resolved.kaggle_username)
        _validate_secret_key(resolved.kaggle_secret)
    except ValueError as exc:
        return (
            _make_check(
                "credentials",
                "Credentials & Auth",
                "fail",
                _scrub_secrets(str(exc), resolved.kaggle_secret),
                hint="Run 'kgsh init' to rewrite valid Kaggle credentials.",
                meta={"source": source_label, "auth_type": auth_type},
            ),
            None,
            None,
        )

    api: Any = None
    if check_network:
        try:
            api = get_kaggle_api(resolved)
        except SystemExit:
            return (
                _make_check(
                    "credentials",
                    "Credentials & Auth",
                    "fail",
                    f"Kaggle SDK rejected credentials for '{resolved.kaggle_username}' ({auth_type}).",
                    hint="Run 'kgsh init' to refresh your KGAT_ token or legacy kaggle.json.",
                    meta={"source": source_label, "username": resolved.kaggle_username, "auth_type": auth_type},
                ),
                resolved,
                None,
            )
        except Exception as exc:
            return (
                _make_check(
                    "credentials",
                    "Credentials & Auth",
                    "fail",
                    f"Kaggle auth failed for '{resolved.kaggle_username}': "
                    f"{_scrub_secrets(str(exc), resolved.kaggle_secret)}",
                    hint="Run 'kgsh init' to refresh your KGAT_ token or legacy kaggle.json.",
                    meta={"source": source_label, "username": resolved.kaggle_username, "auth_type": auth_type},
                ),
                resolved,
                None,
            )

    warnings = [w for w in [perm_warn, *extra_notes] if w]
    mode_note = "" if check_network else " [offline check only]"
    detail = f"user='{resolved.kaggle_username}', type={auth_type}, source={source_label}{mode_note}"
    if warnings:
        return (
            _make_check(
                "credentials",
                "Credentials & Auth",
                "warn",
                f"{detail} ({'; '.join(warnings)})",
                hint=warnings[0],
                meta={"source": source_label, "username": resolved.kaggle_username, "auth_type": auth_type},
            ),
            resolved,
            api,
        )
    return (
        _make_check(
            "credentials",
            "Credentials & Auth",
            "pass",
            detail,
            meta={"source": source_label, "username": resolved.kaggle_username, "auth_type": auth_type},
        ),
        resolved,
        api,
    )


def _check_kaggle_api_and_quota(
    settings: Settings | None,
    *,
    check_network: bool,
) -> dict[str, Any]:
    if not check_network:
        return _make_check(
            "kaggle_api",
            "Kaggle API & Quota",
            "skip",
            "Skipped (network checks disabled)",
        )
    if settings is None:
        return _make_check(
            "kaggle_api",
            "Kaggle API & Quota",
            "skip",
            "Skipped (credentials unavailable)",
        )
    try:
        qdata = fetch_quota_summary(settings)
    except SystemExit:
        return _make_check(
            "kaggle_api",
            "Kaggle API & Quota",
            "fail",
            "Kaggle SDK authentication exited during quota check.",
            hint="Kaggle API rejected your credentials. Run 'kgsh init' to update them.",
        )
    except Exception as exc:
        err = _scrub_secrets(str(exc), settings.kaggle_secret)
        low = err.lower()
        if "phone" in low or "verif" in low:
            hint = "Verify your phone number at https://www.kaggle.com/settings to unlock GPU/Internet access."
        elif "401" in low or "unauthorized" in low or "invalid" in low or "token" in low:
            hint = "Kaggle API rejected your credentials. Run 'kgsh init' to update them."
        elif "403" in low or "forbidden" in low:
            hint = "Access denied (403). Check token permissions and phone verification at https://www.kaggle.com/settings."
        else:
            hint = "Verify outbound HTTPS access to kaggle.com and try again."
        return _make_check("kaggle_api", "Kaggle API & Quota", "fail", f"API check failed: {err}", hint=hint)

    gpu = qdata.get("gpu") or {}
    tpu = qdata.get("tpu") or {}
    gpu_rem = float(gpu.get("remaining_hours", 0.0) or 0.0)
    gpu_tot = float(gpu.get("total_hours", 0.0) or 0.0)
    tpu_rem = float(tpu.get("remaining_hours", 0.0) or 0.0)
    tpu_tot = float(tpu.get("total_hours", 0.0) or 0.0)

    if gpu_tot <= 0:
        return _make_check(
            "kaggle_api",
            "Kaggle API & Quota",
            "warn",
            f"API OK, but weekly GPU quota is 0.0h (TPU {tpu_rem:.2f}h/{tpu_tot:.2f}h)",
            hint="Verify your phone number at https://www.kaggle.com/settings to unlock weekly GPU quota.",
            meta={"quota": qdata},
        )
    if bool(gpu.get("over_quota")) or gpu_rem <= 1.0:
        return _make_check(
            "kaggle_api",
            "Kaggle API & Quota",
            "warn",
            f"Low GPU quota: {gpu_rem:.2f}h/{gpu_tot:.2f}h remaining (TPU {tpu_rem:.2f}h/{tpu_tot:.2f}h)",
            hint="Wait for weekly quota reset or run CPU/TPU workloads.",
            meta={"quota": qdata},
        )
    return _make_check(
        "kaggle_api",
        "Kaggle API & Quota",
        "pass",
        f"API OK | GPU {gpu_rem:.2f}h/{gpu_tot:.2f}h remaining | TPU {tpu_rem:.2f}h/{tpu_tot:.2f}h remaining",
        meta={"quota": qdata},
    )


def _check_competition_rules(
    api: Any,
    settings: Settings | None,
    *,
    competition: str,
    check_network: bool,
) -> dict[str, Any]:
    slug = _clean_competition_slug(competition)
    if not slug:
        return _make_check(
            "competition",
            "Competition Rules",
            "skip",
            "No competition specified (pass --comp <slug> to verify rules acceptance)",
        )
    if not check_network:
        return _make_check(
            "competition",
            "Competition Rules",
            "skip",
            f"Skipped '{slug}' (network checks disabled)",
            meta={"competition": slug},
        )
    if api is None:
        return _make_check(
            "competition",
            "Competition Rules",
            "skip",
            f"Skipped '{slug}' (credentials unavailable)",
            meta={"competition": slug},
        )
    secret = settings.kaggle_secret if settings is not None else ""
    try:
        with protect_stdout():
            try:
                api.competition_list_files(slug, page_size=1)
            except TypeError:
                api.competition_list_files(slug)
        return _make_check(
            "competition",
            "Competition Rules",
            "pass",
            f"Rules accepted & files accessible for '{slug}'",
            meta={"competition": slug},
        )
    except SystemExit:
        return _make_check(
            "competition",
            "Competition Rules",
            "fail",
            f"Kaggle SDK authentication exited while checking competition '{slug}'",
            hint="Run 'kgsh init' to refresh your Kaggle credentials.",
            meta={"competition": slug},
        )
    except Exception as exc:
        err = _scrub_secrets(str(exc), secret)
        low = err.lower()
        if "403" in low or "rules" in low or "accept" in low or "forbidden" in low:
            return _make_check(
                "competition",
                "Competition Rules",
                "fail",
                f"Rules not accepted (or access denied) for '{slug}'",
                hint=f"Accept rules at https://www.kaggle.com/competitions/{slug}/rules",
                meta={"competition": slug},
            )
        if "404" in low or "not found" in low:
            return _make_check(
                "competition",
                "Competition Rules",
                "fail",
                f"Competition '{slug}' not found",
                hint="Check the competition slug on https://www.kaggle.com/competitions.",
                meta={"competition": slug},
            )
        return _make_check(
            "competition",
            "Competition Rules",
            "fail",
            f"Competition check failed for '{slug}': {err}",
            meta={"competition": slug},
        )


def _check_cloudflare(settings: Settings | None, *, check_network: bool) -> dict[str, Any]:
    if not check_network:
        return _make_check(
            "cloudflare",
            "Cloudflare Tunnel Connectivity",
            "skip",
            "Skipped (network checks disabled)",
        )
    probe = _probe_http_endpoint(_CLOUDFLARE_PROBE_URL, timeout=5.0)
    has_tailscale = bool(settings and settings.ts_authkey)
    if probe["ok"] and (probe["status_code"] or 0) < 500:
        return _make_check(
            "cloudflare",
            "Cloudflare Tunnel Connectivity",
            "pass",
            f"*.trycloudflare.com reachable (HTTP {probe['status_code']}, {probe['elapsed_ms']}ms)",
            meta=probe,
        )
    status = "warn" if has_tailscale else "fail"
    reason = probe["error"] or f"HTTP {probe['status_code']}"
    hint = (
        "Tailscale TS_AUTHKEY is configured as fallback."
        if has_tailscale
        else "Firewall may block *.trycloudflare.com; configure TS_AUTHKEY (Tailscale) or use 'kgsh attach'."
    )
    return _make_check(
        "cloudflare",
        "Cloudflare Tunnel Connectivity",
        status,
        f"Could not reach {_CLOUDFLARE_PROBE_URL}: {reason}",
        hint=hint,
        meta=probe,
    )


def _check_github_releases(*, check_network: bool) -> dict[str, Any]:
    if not check_network:
        return _make_check(
            "github_releases",
            "GitHub Releases Reachability",
            "skip",
            "Skipped (network checks disabled)",
        )
    repo = (os.environ.get("KGSH_RELEASE_REPO") or tui_bin.DEFAULT_RELEASE_REPO).strip()
    url = f"https://github.com/{repo}/releases"
    probe = _probe_http_endpoint(url, timeout=5.0)
    if probe["ok"] and (probe["status_code"] or 0) < 400:
        return _make_check(
            "github_releases",
            "GitHub Releases Reachability",
            "pass",
            f"Reachable for {repo} (HTTP {probe['status_code']}, {probe['elapsed_ms']}ms)",
            meta={"repo": repo, **probe},
        )
    reason = probe["error"] or f"HTTP {probe['status_code']}"
    return _make_check(
        "github_releases",
        "GitHub Releases Reachability",
        "warn",
        f"GitHub Releases unreachable ({reason})",
        hint="Set KGSH_TUI_BIN=/path/to/kgsh-tui if behind a firewall, or use 'kgsh shell'.",
        meta={"repo": repo, **probe},
    )


def _check_tui_binary() -> dict[str, Any]:
    existing = tui_bin.find_existing_tui_binary()
    if existing is not None:
        return _make_check(
            "tui_binary",
            "kgsh-tui Binary",
            "pass",
            f"Found at {existing}",
            meta={"path": str(existing)},
        )
    pair = tui_bin.detect_platform_asset()
    if pair is not None:
        return _make_check(
            "tui_binary",
            "kgsh-tui Binary",
            "warn",
            f"Not cached locally yet (prebuilt asset '{pair[0]}' available)",
            hint="Run 'kgsh ui' to auto-download, or use 'kgsh shell' for the Python REPL.",
            meta={"path": None, "asset": pair[0]},
        )
    return _make_check(
        "tui_binary",
        "kgsh-tui Binary",
        "warn",
        "Not found and no prebuilt binary for this platform",
        hint="Build locally with `cargo build --release --manifest-path tui/Cargo.toml` or use 'kgsh shell'.",
        meta={"path": None, "asset": None},
    )


def _normalize_status_name(raw_status: Any) -> str:
    if raw_status is None:
        return ""
    text = getattr(raw_status, "name", str(raw_status))
    return str(text).split(".")[-1].strip().upper()


def _check_orphan_kernels(
    api: Any,
    settings: Settings | None,
    *,
    check_network: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not check_network:
        return (
            _make_check(
                "orphan_kernels",
                "Orphan Running GPU Kernels",
                "skip",
                "Skipped (network checks disabled)",
            ),
            [],
        )
    if api is None:
        return (
            _make_check(
                "orphan_kernels",
                "Orphan Running GPU Kernels",
                "skip",
                "Skipped (credentials unavailable)",
            ),
            [],
        )

    tracked_sessions = config.load_all_sessions()
    tracked_refs = {
        strip_kernel_version(sess.kernel_ref).lower()
        for sess in tracked_sessions.values()
        if sess.kernel_ref
    }
    secret = settings.kaggle_secret if settings is not None else ""

    try:
        with protect_stdout():
            kernels = api.kernels_list(mine=True) or []
    except SystemExit:
        return (
            _make_check(
                "orphan_kernels",
                "Orphan Running GPU Kernels",
                "warn",
                "Kaggle SDK authentication exited while listing remote kernels.",
            ),
            [],
        )
    except Exception as exc:
        return (
            _make_check(
                "orphan_kernels",
                "Orphan Running GPU Kernels",
                "warn",
                f"Could not list remote kernels: {_scrub_secrets(str(exc), secret)}",
            ),
            [],
        )

    orphans: list[dict[str, Any]] = []
    probed = 0
    candidates: list[tuple[int, str, Any, bool, bool, bool, bool, str]] = []
    seen_refs: set[str] = set()

    for krn in kernels:
        if krn is None:
            continue
        ref = strip_kernel_version(str(getattr(krn, "ref", "") or ""))
        if not ref or ref.lower() in seen_refs:
            continue
        seen_refs.add(ref.lower())

        is_gpu = bool(getattr(krn, "enable_gpu", False))
        is_tpu = bool(getattr(krn, "enable_tpu", False))
        shape = str(getattr(krn, "machine_shape", "") or "")
        low_shape = shape.lower()
        has_accel = (
            is_gpu
            or is_tpu
            or any(tok in low_shape for tok in ("gpu", "tpu", "t4", "p100", "l4", "h100", "rtx", "v5e", "v6e"))
        )
        is_managed = settings.is_ephemeral_managed_kernel(ref) if settings is not None else False
        # Probe managed and GPU/TPU kernels first so recent CPU notebooks never crowd them out
        priority = 0 if (is_managed and has_accel) else (1 if is_managed else (2 if has_accel else 3))
        candidates.append((priority, ref, krn, is_gpu, is_tpu, has_accel, is_managed, shape))

    candidates.sort(key=lambda item: item[0])

    for _priority, ref, krn, is_gpu, is_tpu, has_accel, is_managed, shape in candidates:
        status_name = _normalize_status_name(getattr(krn, "status", None))
        if not status_name:
            if ref.lower() in tracked_refs:
                continue
            if probed >= _MAX_KERNEL_STATUS_PROBES:
                continue
            if not (is_managed or has_accel or probed < 8):
                continue
            status_name = get_kernel_status(api, ref).get("status", "UNKNOWN")
            probed += 1

        if status_name in _ACTIVE_KERNEL_STATUSES and ref.lower() not in tracked_refs:
            accel_label = shape or ("TPU" if is_tpu else ("GPU" if is_gpu else "CPU/Unknown"))
            orphans.append(
                {
                    "ref": ref,
                    "title": str(getattr(krn, "title", "") or ref),
                    "status": status_name,
                    "accelerator": accel_label,
                    "managed": is_managed,
                    "has_accelerator": has_accel,
                }
            )

    if orphans:
        summary_refs = ", ".join(f"{o['ref']} ({o['status']}, {o['accelerator']})" for o in orphans)
        return (
            _make_check(
                "orphan_kernels",
                "Orphan Running GPU Kernels",
                "warn",
                f"Detected {len(orphans)} active kernel(s) absent from sessions.json: {summary_refs}",
                hint="Stop unused kernels at https://www.kaggle.com/code or run 'kgsh down -s <slot> -f' to protect quota.",
                meta={"orphans": orphans, "tracked_count": len(tracked_refs)},
            ),
            orphans,
        )

    return (
        _make_check(
            "orphan_kernels",
            "Orphan Running GPU Kernels",
            "pass",
            f"No orphan running kernels detected ({len(tracked_refs)} tracked session(s))",
            meta={"orphans": [], "tracked_count": len(tracked_refs)},
        ),
        [],
    )


def run_doctor(
    settings: Settings | None = None,
    *,
    check_network: bool = True,
    competition: str = "",
) -> dict[str, Any]:
    """Run the 8-layer zero-GPU-cost diagnostic suite for `kgsh`."""
    checks: list[dict[str, Any]] = []

    # (a) Python & Kaggle SDK
    checks.append(_check_runtime())

    # (b) Credentials & local auth
    cred_check, resolved_settings, api = _check_credentials(settings, check_network=check_network)
    checks.append(cred_check)

    # (c) Kaggle API / phone verification / quota health
    checks.append(
        _check_kaggle_api_and_quota(
            resolved_settings if api is not None else None,
            check_network=check_network,
        )
    )

    # (d) Optional competition rules acceptance
    checks.append(
        _check_competition_rules(
            api,
            resolved_settings,
            competition=competition,
            check_network=check_network,
        )
    )

    # (e) *.trycloudflare.com / Cloudflare connectivity
    checks.append(_check_cloudflare(resolved_settings, check_network=check_network))

    # (f) GitHub Releases reachability
    checks.append(_check_github_releases(check_network=check_network))

    # (g) kgsh-tui binary check
    checks.append(_check_tui_binary())

    # (h) Orphan running GPU kernels detector
    orphan_check, orphans = _check_orphan_kernels(api, resolved_settings, check_network=check_network)
    checks.append(orphan_check)

    counts = {"pass": 0, "warn": 0, "fail": 0, "skip": 0}
    for chk in checks:
        st = chk.get("status", "fail")
        if st in counts:
            counts[st] += 1

    return {
        "ok": counts["fail"] == 0,
        "summary": {**counts, "total": len(checks)},
        "checks": checks,
        "orphans": orphans,
        "check_network": bool(check_network),
    }


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format a `run_doctor` report into a clean, Windows-cp1252-safe ASCII summary."""
    lines: list[str] = [
        f"kgsh doctor (v{__version__}) - 8-layer zero-GPU diagnostics",
        "=" * 60,
    ]
    badge_map = {
        "pass": "[PASS]",
        "warn": "[WARN]",
        "fail": "[FAIL]",
        "skip": "[SKIP]",
    }
    for chk in report.get("checks", []):
        status = str(chk.get("status") or "fail").lower()
        badge = badge_map.get(status, f"[{status.upper()}]")
        name = str(chk.get("name") or chk.get("id") or "check")
        detail = str(chk.get("detail") or "")
        hint = str(chk.get("hint") or "")
        lines.append(f"{badge} {name}: {detail}")
        if hint:
            lines.append(f"       -> {hint}")

    summary = report.get("summary") or {}
    lines.append("-" * 60)
    overall = "HEALTHY" if report.get("ok") else "ACTION REQUIRED"
    lines.append(
        f"Result: {overall} "
        f"(pass={summary.get('pass', 0)}, warn={summary.get('warn', 0)}, "
        f"fail={summary.get('fail', 0)}, skip={summary.get('skip', 0)})"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 3. Safe MCP client configuration generator/merger (`kgsh setup`)
# ---------------------------------------------------------------------------


def default_mcp_config_path(client: str) -> Path:
    """Return the default MCP config file path for a supported AI client."""
    norm = _CLIENT_ALIASES.get((client or "").strip().lower())
    if norm is None:
        raise ValueError(
            f"Unsupported MCP client {client!r}. Supported clients: {', '.join(SUPPORTED_MCP_CLIENTS)}."
        )
    home = Path.home()
    if norm == "claude":
        if sys.platform == "win32":
            appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
            return appdata / "Claude" / "claude_desktop_config.json"
        if sys.platform == "darwin":
            return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
        return xdg / "Claude" / "claude_desktop_config.json"
    if norm == "cursor":
        return home / ".cursor" / "mcp.json"
    if norm == "windsurf":
        return home / ".codeium" / "windsurf" / "mcp_config.json"
    if norm == "codex":
        return home / ".codex" / "config.toml"
    return home / ".gemini" / "antigravity" / "mcp_config.json"


def _resolve_mcp_command() -> tuple[str, list[str]]:
    if shutil.which("uvx"):
        return "uvx", ["--from", "kaggle-shell-mcp", "kgsh"]
    kgsh_bin = shutil.which("kgsh")
    if kgsh_bin:
        return kgsh_bin, ["mcp"]
    return sys.executable, ["-m", "kaggle_mcp.server", "mcp"]


def _build_mcp_server_entry(
    *,
    username: str = "",
    key: str = "",
    existing_env: dict[str, Any] | None = None,
) -> dict[str, Any]:
    command, args = _resolve_mcp_command()
    env: dict[str, str] = {}
    if isinstance(existing_env, dict):
        for k, v in existing_env.items():
            if isinstance(k, str) and v is not None:
                env[k] = str(v)

    clean_user = (username or "").strip()
    clean_key = (key or "").strip()
    if clean_user:
        env["KAGGLE_USERNAME"] = _validate_username(clean_user)
    if clean_key:
        valid_key = _validate_secret_key(clean_key)
        env_var = _env_var_for_key(valid_key)
        stale_var = "KAGGLE_KEY" if env_var == "KAGGLE_API_TOKEN" else "KAGGLE_API_TOKEN"
        env.pop(stale_var, None)
        env[env_var] = valid_key

    entry: dict[str, Any] = {"command": command, "args": args}
    if env:
        entry["env"] = env
    return entry


def _toml_str(val: str) -> str:
    return json.dumps(str(val), ensure_ascii=False)


_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_key(name: str) -> str:
    return name if _TOML_BARE_KEY_RE.fullmatch(name) else _toml_str(name)


def _format_toml_server_block(entry: dict[str, Any]) -> str:
    args_literal = ", ".join(_toml_str(a) for a in entry.get("args", []))
    lines = [
        "[mcp_servers.kgsh]",
        f"command = {_toml_str(entry['command'])}",
        f"args = [{args_literal}]",
    ]
    env = entry.get("env")
    if isinstance(env, dict) and env:
        lines.append("")
        lines.append("[mcp_servers.kgsh.env]")
        for k, v in env.items():
            lines.append(f"{_toml_key(str(k))} = {_toml_str(str(v))}")
    return "\n".join(lines) + "\n"


def _strip_toml_kgsh_blocks(raw_text: str) -> str:
    """Remove existing `[mcp_servers.kgsh]` and `[mcp_servers.kgsh.env]` blocks preserving everything else."""
    kept: list[str] = []
    skipping = False
    for line in raw_text.splitlines():
        if _TOML_KGSH_HEADER_RE.match(line):
            skipping = True
            continue
        if skipping and _TOML_ANY_HEADER_RE.match(line):
            skipping = False
        if not skipping:
            kept.append(line)
    # Trim trailing blank lines for clean concatenation
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept)


def _merge_toml_mcp_config(
    existing_text: str,
    *,
    username: str,
    key: str,
    dest: Path,
) -> tuple[str, dict[str, Any], list[str], str]:
    parsed_existing: dict[str, Any] = {}
    if existing_text.strip():
        try:
            parsed_existing = tomllib.loads(existing_text)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Existing TOML config {dest} is invalid: {exc}") from exc

    existing_servers = parsed_existing.get("mcp_servers")
    if existing_servers is not None and not isinstance(existing_servers, dict):
        raise ValueError(f"Existing TOML config {dest} has non-table 'mcp_servers'.")
    existing_servers_dict = existing_servers if isinstance(existing_servers, dict) else {}
    existing_kgsh = existing_servers_dict.get("kgsh")
    existing_env = existing_kgsh.get("env") if isinstance(existing_kgsh, dict) else None

    preserved_servers = sorted(str(k) for k in existing_servers_dict if k != "kgsh")
    entry = _build_mcp_server_entry(username=username, key=key, existing_env=existing_env)
    block = _format_toml_server_block(entry)

    prefix = _strip_toml_kgsh_blocks(existing_text)
    merged_text = f"{prefix}\n\n{block}" if prefix else block

    # Validate merged TOML before ever touching disk
    try:
        validated = tomllib.loads(merged_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f"Refusing to write {dest}: merged TOML could not be validated ({exc}). "
            "Check for inline `mcp_servers.kgsh` definitions."
        ) from exc

    # Build redacted preview (never exposes any secret values from any server or top-level key)
    redacted_entry = _redact_mapping_secrets(entry, extra_secrets=(key,) if key else ())
    redacted_block = _format_toml_server_block(redacted_entry)
    extra_secret_vals: list[str] = ([key] if key else []) + _collect_secret_values(parsed_existing)
    redacted_prefix = _scrub_secrets(prefix, *extra_secret_vals)
    preview_text = f"{redacted_prefix}\n\n{redacted_block}" if redacted_prefix else redacted_block

    if validated.get("mcp_servers", {}).get("kgsh", {}).get("command") != entry["command"]:
        raise ValueError(f"Refusing to write {dest}: merged TOML validation mismatch.")
    return merged_text, entry, preserved_servers, preview_text


def _merge_json_mcp_config(
    existing_text: str,
    *,
    username: str,
    key: str,
    dest: Path,
) -> tuple[str, dict[str, Any], list[str], str]:
    root: dict[str, Any] = {}
    if existing_text.strip():
        try:
            loaded = json.loads(existing_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Existing JSON config {dest} is invalid: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Existing JSON config {dest} must contain a JSON object at top level.")
        root = copy.deepcopy(loaded)

    servers = root.get("mcpServers")
    if servers is None:
        servers = {}
        root["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise ValueError(f"Existing JSON config {dest} has non-object 'mcpServers'.")

    existing_kgsh = servers.get("kgsh")
    existing_env = existing_kgsh.get("env") if isinstance(existing_kgsh, dict) else None
    preserved_servers = sorted(str(k) for k in servers if k != "kgsh")

    entry = _build_mcp_server_entry(username=username, key=key, existing_env=existing_env)
    servers["kgsh"] = entry

    merged_text = json.dumps(root, indent=2) + "\n"
    redacted_root = _redact_mapping_secrets(root, extra_secrets=(key,) if key else ())
    preview_text = json.dumps(redacted_root, indent=2) + "\n"
    return merged_text, entry, preserved_servers, preview_text


_SKILL_GUIDE_START = "<!-- kgsh-agent-guide:start -->"
_SKILL_GUIDE_END = "<!-- kgsh-agent-guide:end -->"

_SKILL_FILE_RELPATHS: dict[str, Path] = {
    "claude": Path("CLAUDE.md"),
    "cursor": Path(".cursor") / "rules" / "kgsh.mdc",
    "windsurf": Path(".windsurfrules"),
    "codex": Path("AGENTS.md"),
    "antigravity": Path(".gemini") / "kgsh_guide.md",
}

_CURSOR_MDC_FRONTMATTER = (
    "---\n"
    "description: Best practices for running Kaggle GPU workloads with kgsh MCP tools\n"
    "alwaysApply: true\n"
    "---\n\n"
)


def default_skill_file_path(client: str, project_dir: Path | None = None) -> Path:
    """Return the target AI Agent skill/rules file path for a supported MCP client."""
    norm = _CLIENT_ALIASES.get((client or "").strip().lower())
    if norm is None:
        raise ValueError(
            f"Unsupported MCP client {client!r}. Supported clients: {', '.join(SUPPORTED_MCP_CLIENTS)}."
        )
    base_dir = Path(project_dir).expanduser().resolve() if project_dir is not None else Path.cwd().resolve()
    rel = _SKILL_FILE_RELPATHS[norm]
    resolved = (base_dir / rel).resolve()
    if not resolved.is_relative_to(base_dir):
        raise ValueError(f"Refused unsafe skill file path outside project directory: {resolved}")
    return resolved


def _render_kgsh_skill_block() -> str:
    """Render the marker-bounded `kgsh` AI Agent best-practices guide (strictly secret-free)."""
    body = """## Kaggle GPU & MCP Workflow (`kgsh`)

Follow these rules whenever using the `kgsh` MCP server on Kaggle GPUs/TPUs:

1. **Check quota & active sessions first**:
   - Read local resources `kgsh://sessions`, `kgsh://quota`, and `kgsh://project` (zero GPU cost, zero network).
   - Call `kaggle_quota()` before provisioning GPUs to verify remaining weekly GPU/TPU hours.
   - Reuse an already-running slot instead of booting duplicate VMs (`slot="1"`, `slot="2"`).
2. **Choose the right boot / attach mode**:
   - Use `kaggle_up(transport="direct")` for fast interactive startup, `transport="cloudflare"` (or `"auto"`) for long 12h runs, or `kaggle_attach` for an already-open Kaggle Interactive Notebook.
   - If a competition disables internet, use `kaggle_wheelhouse` + `kaggle_batch_run` + `kaggle_batch_logs`.
3. **Inspect & edit remote files surgically**:
   - Prefer `fs_inspect` (`action="list" | "read" | "inspect" | "find" | "du"`) over dumping large files through shell commands.
   - Use `fs_sync(direction="patch_text", remote_path=..., old_text=..., new_text=..., expected_sha256=...)` with the SHA-256 returned by `fs_inspect(action="read")` for atomic, conflict-safe edits.
   - Use `fs_sync(direction="publish_dataset", ...)` to publish large checkpoints directly from the Kaggle VM without downloading locally.
4. **Keep secrets in RAM-only `SecretsVault` (never on disk)**:
   - Never hardcode or write `KAGGLE_KEY`, `KAGGLE_API_TOKEN`, `KGAT_*`, `HF_TOKEN`, `WANDB_API_KEY`, or `TS_AUTHKEY` into scripts, `.env` uploads, or `kgsh.toml`.
   - Ask the user to inject tokens via `kgsh secret set --from-env <VAR>` so secrets live strictly in worker RAM.
5. **Run long training detached & guard submissions**:
   - Launch training with `job_spawn` (pin `gpu_ids="0"` / `"1"` on Dual-T4 for parallel jobs) and monitor via `job_logs` and `kaggle_status`.
   - Before submitting predictions, inspect the CSV with `fs_inspect(action="inspect")` and submit through `kaggle_submit` (its Submission Gatekeeper rejects empty/NaN/Inf CSVs and protects your last daily submission unless `allow_last_submission=True`).
6. **Shut down when done**:
   - Pull outputs (`fs_sync(direction="pull", ...)`) or publish datasets, then call `kaggle_down(slot=...)` immediately so weekly GPU quota is never wasted."""
    return f"{_SKILL_GUIDE_START}\n{body}\n{_SKILL_GUIDE_END}\n"


def _upsert_skill_guide(
    norm_client: str,
    *,
    project_dir: Path | None,
    dry_run: bool,
    extra_secret: str = "",
) -> dict[str, Any]:
    """Create or idempotently update the client's `kgsh` AI Agent guide without clobbering user content."""
    skill_path = default_skill_file_path(norm_client, project_dir=project_dir)
    rel_path = _SKILL_FILE_RELPATHS[norm_client].as_posix()
    block = _render_kgsh_skill_block()

    existed = skill_path.is_file()
    existing_text = skill_path.read_text(encoding="utf-8") if existed else ""

    if not existed:
        prefix = _CURSOR_MDC_FRONTMATTER if norm_client == "cursor" else ""
        rendered = f"{prefix}{block}"
        action = "create"
    else:
        start_idx = existing_text.find(_SKILL_GUIDE_START)
        end_idx = existing_text.find(_SKILL_GUIDE_END, start_idx + len(_SKILL_GUIDE_START)) if start_idx != -1 else -1
        if start_idx != -1 and end_idx != -1:
            end_after = end_idx + len(_SKILL_GUIDE_END)
            if end_after < len(existing_text) and existing_text[end_after] == "\n":
                end_after += 1
            rendered = existing_text[:start_idx] + block + existing_text[end_after:]
            action = "unchanged" if rendered == existing_text else "update"
        else:
            if not existing_text.strip():
                sep = ""
            elif existing_text.endswith("\n\n"):
                sep = ""
            elif existing_text.endswith("\n"):
                sep = "\n"
            else:
                sep = "\n\n"
            rendered = f"{existing_text}{sep}{block}"
            action = "append"

    preview = _scrub_secrets(rendered, *([extra_secret] if extra_secret else []))
    written = False
    if not dry_run and action != "unchanged":
        mode = 0o644 if _is_posix() else None
        _write_file_atomic(skill_path, rendered.encode("utf-8"), mode=mode)
        written = True

    return {
        "path": str(skill_path),
        "relative_path": rel_path,
        "action": action,
        "written": written,
        "dry_run": bool(dry_run),
        "preview": preview,
    }


def run_setup_mcp(
    client: str,
    *,
    dry_run: bool = False,
    config_path: Path | None = None,
    username: str = "",
    key: str = "",
    with_skill: bool = False,
    project_dir: Path | None = None,
) -> dict[str, Any]:
    """Safely generate or merge the `kgsh` MCP server config for supported AI clients.

    - Supports `claude`, `cursor`, `windsurf`, `codex`, `antigravity`.
    - Preserves all existing `mcpServers` / TOML tables and top-level config keys.
    - Creates an atomic `0600` `.bak` backup before overwriting an existing file.
    - Enforces `0600` POSIX permissions on newly created or secret-bearing configs without
      altering parent directory permissions.
    - When `with_skill=True`, generates or idempotently updates the client's `kgsh` AI Agent guide.
    - Never writes secrets to stdout/stderr or returns unredacted tokens in the result dict.
    """
    norm_client = _CLIENT_ALIASES.get((client or "").strip().lower())
    if norm_client is None:
        raise ValueError(
            f"Unsupported MCP client {client!r}. Supported clients: {', '.join(SUPPORTED_MCP_CLIENTS)}."
        )

    dest = Path(config_path).expanduser() if config_path is not None else default_mcp_config_path(norm_client)
    is_toml = dest.suffix.lower() == ".toml"
    existed = dest.is_file()
    existing_bytes = dest.read_bytes() if existed else b""
    existing_text = existing_bytes.decode("utf-8") if existing_bytes else ""

    if is_toml:
        merged_text, entry, preserved_servers, preview_text = _merge_toml_mcp_config(
            existing_text,
            username=username,
            key=key,
            dest=dest,
        )
        fmt = "toml"
    else:
        merged_text, entry, preserved_servers, preview_text = _merge_json_mcp_config(
            existing_text,
            username=username,
            key=key,
            dest=dest,
        )
        fmt = "json"

    redacted_entry = _redact_mapping_secrets(entry, extra_secrets=(key,) if key else ())

    if dry_run:
        res_dry: dict[str, Any] = {
            "ok": True,
            "client": norm_client,
            "config_path": str(dest),
            "backup_path": None,
            "dry_run": True,
            "written": False,
            "format": fmt,
            "preserved_servers": preserved_servers,
            "entry": redacted_entry,
            "preview": preview_text,
        }
        if with_skill:
            res_dry["skill_file"] = _upsert_skill_guide(
                norm_client,
                project_dir=project_dir,
                dry_run=True,
                extra_secret=key,
            )
        return res_dry

    backup_path: Path | None = None
    existing_mode: int | None = None
    is_posix = _is_posix()
    if existed:
        if is_posix:
            with contextlib.suppress(OSError):
                existing_mode = stat.S_IMODE(dest.stat().st_mode)
        backup_path = dest.with_name(f"{dest.name}.bak")
        _write_file_atomic(backup_path, existing_bytes, mode=0o600)

    has_secret_env = any(_is_secret_env_name(k) for k in (entry.get("env") or {}))
    target_mode: int | None
    if is_posix:
        target_mode = 0o600 if (not existed or has_secret_env or existing_mode is None) else existing_mode
    else:
        target_mode = None

    _write_file_atomic(dest, merged_text.encode("utf-8"), mode=target_mode)

    result: dict[str, Any] = {
        "ok": True,
        "client": norm_client,
        "config_path": str(dest),
        "backup_path": str(backup_path) if backup_path is not None else None,
        "dry_run": False,
        "written": True,
        "format": fmt,
        "preserved_servers": preserved_servers,
        "entry": redacted_entry,
        "preview": preview_text,
    }
    if with_skill:
        result["skill_file"] = _upsert_skill_guide(
            norm_client,
            project_dir=project_dir,
            dry_run=False,
            extra_secret=key,
        )
    return result
