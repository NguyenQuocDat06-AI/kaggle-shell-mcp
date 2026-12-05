#!/usr/bin/env python3
"""Self-contained Kaggle GPU worker: PTY shell, detached jobs, tunnel & watchdogs.

Runs directly inside the Kaggle Kernel Python runtime so CUDA/Conda environment
variables are preserved 100% without needing openssh-server or root apt packages.
"""

from __future__ import annotations

import base64
import csv
import difflib
import errno
import fcntl
import fnmatch
import gzip
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import math
import os
import pty
import re
import select
import shutil
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tarfile
import termios
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BOOTSTRAP_CONFIG_B64 = "__BOOTSTRAP_CONFIG_B64__"

CFG = json.loads(base64.b64decode(BOOTSTRAP_CONFIG_B64.encode("ascii")).decode("utf-8"))
SESSION_ID: str = CFG["session_id"]
WORKER_TOKEN: str = CFG["worker_token"]
ATTACHED: bool = bool(CFG.get("attached", False))
TRANSPORT: str = str(CFG.get("transport", "cloudflare") or "cloudflare").strip().lower()
ZERO_SECRET: bool = bool(CFG.get("zero_secret", False))
DUMBPIPE_URL: str = str(CFG.get("dumbpipe_url", "") or "").strip()
KAGGLE_USERNAME: str = str(CFG.get("kaggle_username", ""))
KAGGLE_SECRET: str = "" if ZERO_SECRET else str(CFG.get("kaggle_secret", ""))
STATE_DATASET_REF: str = "" if ZERO_SECRET else str(CFG.get("state_dataset_ref", ""))
TS_AUTHKEY: str = str(CFG.get("ts_authkey", ""))
TS_HOSTNAME: str = str(CFG.get("ts_hostname", "kaggle-mcp-worker"))
IDLE_TIMEOUT_SEC: int = int(CFG.get("idle_timeout_sec", 0))
MAX_LIFETIME_SEC: int = int(CFG.get("max_lifetime_sec", 10**9 if ATTACHED else 42000))  # 11h40m
DRAIN_AT_SEC: int = int(CFG.get("drain_at_sec", 10**9 if ATTACHED else 41700))          # 11h35m
RPC_PORT: int = int(CFG.get("rpc_port", 8765))

WORKING_DIR = Path("/kaggle/working") if Path("/kaggle/working").exists() else Path.cwd()
LOG_DIR = WORKING_DIR / "mcp_logs"
TMP_DIR = Path("/tmp/kaggle_mcp_runtime")
CACHE_DIR = Path("/tmp/kgsh_cache")
LOG_DIR.mkdir(parents=True, exist_ok=True)
TMP_DIR.mkdir(parents=True, exist_ok=True)
for _sub in ("pip", "hf", "torch"):
    try:
        (CACHE_DIR / _sub).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

START_MONO = time.monotonic()
START_WALL = time.time()
SHUTDOWN_EVENT = threading.Event()

ANSI_CURSOR_RE = re.compile(r"\x1b\[[0-9;?]*[ABCDEFGHJKSTfhlm]")
TRYCF_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def fixup_cuda_env() -> None:
    extra_bins = ["/opt/bin", "/usr/local/nvidia/bin", "/usr/local/cuda/bin", "/opt/conda/bin"]
    cur_path = os.environ.get("PATH", "")
    parts = [p for p in cur_path.split(":") if p]
    for b in extra_bins:
        if os.path.isdir(b) and b not in parts:
            parts.insert(0, b)
    os.environ["PATH"] = ":".join(parts)

    extra_libs = ["/usr/local/nvidia/lib64", "/usr/local/cuda/lib64"]
    cur_ld = os.environ.get("LD_LIBRARY_PATH", "")
    ld_parts = [p for p in cur_ld.split(":") if p]
    for lib in extra_libs:
        if os.path.isdir(lib) and lib not in ld_parts:
            ld_parts.insert(0, lib)
    os.environ["LD_LIBRARY_PATH"] = ":".join(ld_parts)
    os.environ["PYTHONUNBUFFERED"] = "1"


def clean_tqdm(text: str) -> str:
    """Collapse carriage-return progress bar updates so Agent context stays compact."""
    text = text.replace("\r\n", "\n")
    cleaned_lines: list[str] = []
    for raw_line in text.split("\n"):
        if "\r" in raw_line:
            segments = [s for s in raw_line.split("\r") if s != ""]
            raw_line = segments[-1] if segments else ""
        cleaned_lines.append(ANSI_CURSOR_RE.sub("", raw_line))
    return "\n".join(cleaned_lines)


def query_gpus() -> list[dict]:
    try:
        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            return []
        gpus = []
        for line in res.stdout.strip().splitlines():
            cols = [c.strip() for c in line.split(",")]
            if len(cols) >= 6:
                gpus.append(
                    {
                        "index": int(cols[0]),
                        "name": cols[1],
                        "util_pct": float(cols[2]) if cols[2].replace(".", "").isdigit() else 0.0,
                        "vram_used_mb": float(cols[3]) if cols[3].replace(".", "").isdigit() else 0.0,
                        "vram_total_mb": float(cols[4]) if cols[4].replace(".", "").isdigit() else 0.0,
                        "temp_c": float(cols[5]) if cols[5].replace(".", "").isdigit() else 0.0,
                    }
                )
        return gpus
    except Exception:
        return []


def query_gpu_processes() -> list[dict]:
    """Return active CUDA compute processes via nvidia-smi."""
    try:
        idx_res = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        uuid_to_idx: dict[str, str] = {}
        if idx_res.returncode == 0:
            for line in idx_res.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2:
                    uuid_to_idx[parts[1]] = parts[0]

        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,gpu_uuid,process_name,used_memory",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if res.returncode != 0:
            return []
        procs: list[dict] = []
        for line in res.stdout.strip().splitlines():
            line = line.strip()
            if not line or "No running processes" in line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 4:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            gpu_uuid = parts[1]
            proc_name = parts[2]
            try:
                used_mb = int(float(parts[3]))
            except ValueError:
                used_mb = 0
            procs.append(
                {
                    "pid": pid,
                    "gpu_index": uuid_to_idx.get(gpu_uuid, "?"),
                    "process_name": Path(proc_name).name or proc_name,
                    "full_name": proc_name,
                    "used_mb": used_mb,
                }
            )
        procs.sort(key=lambda item: item["used_mb"], reverse=True)
        return procs
    except Exception:
        return []


def query_tpu() -> dict | None:
    accel_devs = sorted(Path("/dev").glob("accel[0-9]*"))
    vfio_devs = [p for p in sorted(Path("/dev/vfio").glob("[0-9]*")) if p.name.isdigit()] if Path("/dev/vfio").is_dir() else []
    tpu_env = os.environ.get("TPU_ACCELERATOR_TYPE") or os.environ.get("TPU_NAME") or ""
    count = len(accel_devs) or len(vfio_devs)
    if not count and not tpu_env:
        return None
    return {
        "type": tpu_env or "Cloud TPU VM",
        "device_nodes": count or 8,
        "driver": "accel" if accel_devs else ("vfio" if vfio_devs else "env"),
    }


def query_ram_gb() -> dict:
    info: dict[str, float] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith(("MemTotal:", "MemAvailable:")):
                k, v = line.split(":", 1)
                kb = float(v.strip().split()[0])
                info[k] = round(kb / (1024 * 1024), 2)
        total = info.get("MemTotal", 0.0)
        avail = info.get("MemAvailable", 0.0)
        return {"used_gb": round(max(0.0, total - avail), 2), "total_gb": total}
    except Exception:
        return {"used_gb": 0.0, "total_gb": 0.0}


def query_disk_gb(path: Path) -> dict:
    try:
        u = shutil.disk_usage(path)
        gb = 1024 ** 3
        return {
            "used_gb": round(u.used / gb, 2),
            "free_gb": round(u.free / gb, 2),
            "total_gb": round(u.total / gb, 2),
        }
    except Exception:
        return {"used_gb": 0.0, "free_gb": 0.0, "total_gb": 0.0}


def compute_disk_pct(disk_info: dict) -> float:
    try:
        used = float(disk_info.get("used_gb") or 0.0)
        total = float(disk_info.get("total_gb") or 0.0)
        if total > 0.0 and math.isfinite(used) and math.isfinite(total):
            return round(max(0.0, min(100.0, (used / total) * 100.0)), 1)
    except Exception:
        pass
    return 0.0


def _read_proc_meminfo_bytes(meminfo_path: Path = Path("/proc/meminfo")) -> tuple[int, int]:
    """Return (mem_total_bytes, mem_available_bytes) from /proc/meminfo, or (0, 0)."""
    total_kb = 0
    avail_kb = 0
    try:
        for line in meminfo_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = int(line.split(":", 1)[1].strip().split()[0])
            elif line.startswith("MemAvailable:"):
                avail_kb = int(line.split(":", 1)[1].strip().split()[0])
    except Exception:
        return 0, 0
    return max(0, total_kb * 1024), max(0, avail_kb * 1024)


def query_cgroup_ram(
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    meminfo_path: Path = Path("/proc/meminfo"),
) -> dict:
    """Read cgroup v2/v1 memory pressure with safe fallback to /proc/meminfo (always finite 0..100%)."""
    mem_total, mem_avail = _read_proc_meminfo_bytes(meminfo_path)
    meminfo_used = max(0, mem_total - mem_avail) if mem_total > 0 else 0
    unlimited_sentinel = 1 << 60  # cgroup v1 unlimited limit (~9e18)

    def _meminfo_fallback(source: str = "proc_meminfo") -> dict:
        if mem_total > 0:
            pct = round(max(0.0, min(100.0, (meminfo_used / mem_total) * 100.0)), 1)
            return {
                "used_bytes": meminfo_used,
                "limit_bytes": mem_total,
                "pct": pct if math.isfinite(pct) else 0.0,
                "source": source,
            }
        return {"used_bytes": 0, "limit_bytes": 0, "pct": 0.0, "source": "unavailable"}

    # 1. Cgroup v2
    v2_cur = cgroup_root / "memory.current"
    v2_max = cgroup_root / "memory.max"
    if v2_cur.is_file() and v2_max.is_file():
        try:
            used_b = int(v2_cur.read_text(encoding="utf-8").strip())
            raw_max = v2_max.read_text(encoding="utf-8").strip().lower()
            if raw_max == "max":
                return _meminfo_fallback("proc_meminfo")
            limit_b = int(raw_max)
            if limit_b <= 0 or limit_b >= unlimited_sentinel:
                return _meminfo_fallback("proc_meminfo")
            eff_limit = min(limit_b, mem_total) if mem_total > 0 else limit_b
            pct = round(max(0.0, min(100.0, (used_b / eff_limit) * 100.0)), 1)
            return {
                "used_bytes": max(0, used_b),
                "limit_bytes": eff_limit,
                "pct": pct if math.isfinite(pct) else 0.0,
                "source": "cgroup_v2",
            }
        except Exception:
            pass

    # 2. Cgroup v1
    v1_cur = cgroup_root / "memory" / "memory.usage_in_bytes"
    v1_max = cgroup_root / "memory" / "memory.limit_in_bytes"
    if v1_cur.is_file() and v1_max.is_file():
        try:
            used_b = int(v1_cur.read_text(encoding="utf-8").strip())
            limit_b = int(v1_max.read_text(encoding="utf-8").strip())
            if limit_b <= 0 or limit_b >= unlimited_sentinel:
                return _meminfo_fallback("proc_meminfo")
            eff_limit = min(limit_b, mem_total) if mem_total > 0 else limit_b
            pct = round(max(0.0, min(100.0, (used_b / eff_limit) * 100.0)), 1)
            return {
                "used_bytes": max(0, used_b),
                "limit_bytes": eff_limit,
                "pct": pct if math.isfinite(pct) else 0.0,
                "source": "cgroup_v1",
            }
        except Exception:
            pass

    return _meminfo_fallback("proc_meminfo")


def classify_job_failure(
    exit_code: int | None,
    log_tail: str = "",
    *,
    cgroup_ram_pct: float = 0.0,
    disk_working_pct: float = 0.0,
    killed_by_user: bool = False,
) -> dict | None:
    """Classify non-zero job failures into actionable OOM/Disk diagnostic objects."""
    if exit_code is None or exit_code == 0 or killed_by_user:
        return None
    tail = str(log_tail or "")
    if re.search(
        r"(?:CUDA out of memory|torch\.OutOfMemoryError|OutOfMemoryError:\s*CUDA|"
        r"CUBLAS_STATUS_ALLOC_FAILED|HIP out of memory|CUDA error:\s*out of memory)",
        tail,
        re.IGNORECASE,
    ):
        return {
            "code": "CUDA_VRAM_OOM",
            "severity": "critical",
            "message": (
                "CUDA GPU VRAM exhausted (OutOfMemoryError). Reduce batch size, "
                "enable gradient checkpointing, or use mixed precision."
            ),
        }
    if disk_working_pct >= 98.0 or re.search(
        r"(?:No space left on device|\[Errno 28\]|\bENOSPC\b)",
        tail,
        re.IGNORECASE,
    ):
        return {
            "code": "WORKING_DISK_FULL",
            "severity": "critical",
            "message": (
                f"/kaggle/working disk full ({disk_working_pct:.1f}%). "
                "Run `kgsh clean` or delete large intermediate checkpoints."
            ),
        }
    if (
        exit_code in {137, -9}
        and (
            cgroup_ram_pct >= 80.0
            or re.search(r"(?:\bKilled\b|Out of memory|oom-killer|Cannot allocate memory)", tail, re.IGNORECASE)
        )
    ) or re.search(r"(?:\bMemoryError\b|Cannot allocate memory|oom-killer)", tail, re.IGNORECASE):
        return {
            "code": "HOST_RAM_OOM",
            "severity": "critical",
            "message": (
                f"Process killed by host RAM OOM (exit={exit_code}, cgroup RAM={cgroup_ram_pct:.1f}%). "
                "Reduce DataLoader num_workers or in-RAM dataset caching."
            ),
        }
    return None


_SCRUBBED_SECRET_ENV_KEYS = ("KAGGLE_API_TOKEN", "KAGGLE_KEY", "TS_AUTHKEY")
_PUBLISH_LOCK = threading.Lock()


class SecretsVault:
    """Thread-safe RAM-only secrets store with longest-first automatic output redaction."""

    NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    PROTECTED_NAMES = frozenset(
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
    PROTECTED_PREFIXES = ("LD_", "BASH_FUNC_")
    MIN_REDACT_LEN = 6
    MAX_VALUE_LEN = 65536
    MAX_SECRETS = 256
    PLACEHOLDER = "***REDACTED***"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._secrets: dict[str, str] = {}
        self._pattern: re.Pattern[str] | None = None
        self._version: int = 0

    def __repr__(self) -> str:
        with self._lock:
            return f"<SecretsVault keys={len(self._secrets)}>"

    @classmethod
    def validate_name(cls, name: str) -> str:
        if not isinstance(name, str) or not cls.NAME_RE.fullmatch(name):
            raise ValueError(
                f"Invalid secret name {name!r}: must match [A-Za-z_][A-Za-z0-9_]* (1-128 chars)."
            )
        upper = name.upper()
        if upper in cls.PROTECTED_NAMES or any(upper.startswith(p) for p in cls.PROTECTED_PREFIXES):
            raise PermissionError(f"Refused to override protected system variable: {name}")
        return name

    def _rebuild_pattern_locked(self) -> None:
        candidates: set[str] = set()
        for val in self._secrets.values():
            if len(val) >= self.MIN_REDACT_LEN:
                candidates.add(val)
            stripped = val.strip()
            if len(stripped) >= self.MIN_REDACT_LEN:
                candidates.add(stripped)
        if not candidates:
            self._pattern = None
            return
        ordered = sorted(candidates, key=len, reverse=True)
        self._pattern = re.compile("|".join(re.escape(v) for v in ordered))

    def set_many(self, secrets_map: dict[str, str]) -> list[str]:
        if not isinstance(secrets_map, dict) or not secrets_map:
            raise ValueError("secrets must be a non-empty JSON object of {name: value}.")
        validated: dict[str, str] = {}
        for raw_k, raw_v in secrets_map.items():
            k = self.validate_name(raw_k)
            if not isinstance(raw_v, str):
                raise ValueError(f"Secret value for '{k}' must be a string.")
            if "\x00" in raw_v:
                raise ValueError(f"Secret value for '{k}' must not contain NUL bytes.")
            if len(raw_v) > self.MAX_VALUE_LEN:
                raise ValueError(
                    f"Secret value for '{k}' exceeds maximum length ({self.MAX_VALUE_LEN} bytes)."
                )
            validated[k] = raw_v
        with self._lock:
            if len(set(self._secrets) | set(validated)) > self.MAX_SECRETS:
                raise ValueError(f"SecretsVault limit exceeded (max {self.MAX_SECRETS} secrets).")
            self._secrets.update(validated)
            self._version += 1
            self._rebuild_pattern_locked()
            return sorted(validated.keys())

    def list_keys(self) -> list[str]:
        with self._lock:
            return sorted(self._secrets.keys())

    def count(self) -> int:
        with self._lock:
            return len(self._secrets)

    def clear(self, names: list[str] | None = None) -> list[str]:
        with self._lock:
            if names is None:
                cleared = sorted(self._secrets.keys())
                self._secrets.clear()
            else:
                if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                    raise ValueError("names must be a list of secret key strings.")
                cleared = []
                for n in names:
                    if n in self._secrets:
                        self._secrets.pop(n, None)
                        cleared.append(n)
                cleared.sort()
            if cleared:
                self._version += 1
                self._rebuild_pattern_locked()
            return cleared

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._secrets)

    def version_and_snapshot(self) -> tuple[int, dict[str, str]]:
        with self._lock:
            return self._version, dict(self._secrets)

    def has_redactable_secrets(self) -> bool:
        with self._lock:
            return self._pattern is not None

    def redact(self, text: str) -> str:
        if not text or not isinstance(text, str):
            return text
        with self._lock:
            pat = self._pattern
        if pat is None:
            return text
        return pat.sub(self.PLACEHOLDER, text)


def _scrubbed_child_env() -> dict[str, str]:
    """Return a copy of os.environ with account/tunnel secrets stripped, /tmp caches set, and vault injected."""
    env = os.environ.copy()
    for k in _SCRUBBED_SECRET_ENV_KEYS:
        env.pop(k, None)
    # Route pip/HuggingFace/PyTorch caches to /tmp so 19.5 GB /kaggle/working never fills up
    env.setdefault("PIP_CACHE_DIR", "/tmp/kgsh_cache/pip")
    env.setdefault("HF_HOME", "/tmp/kgsh_cache/hf")
    env.setdefault("TORCH_HOME", "/tmp/kgsh_cache/torch")
    st = globals().get("STATE")
    vault = getattr(st, "vault", None) if st is not None else None
    if vault is not None:
        env.update(vault.snapshot())
    return env


class PtySession:
    """Persistent bash PTY preserving cwd, shell variables, and virtualenvs."""

    def __init__(self, name: str, cwd: Path = WORKING_DIR) -> None:
        self.name = name
        self.cwd = str(cwd)
        self.lock = threading.Lock()
        self._live_lock = threading.Lock()
        self._live_running = False
        self._live_cmd = ""
        self._live_started = 0.0
        self._live_sentinel = ""
        self._live_buf = bytearray()
        self._vault_version: int = -1
        self._vault_keys: set[str] = set()
        self.master_fd: int = -1
        self.proc: subprocess.Popen | None = None
        self._spawn()

    def _spawn(self) -> None:
        master_fd, slave_fd = pty.openpty()
        # 40 rows x 160 cols prevents command output wrapping
        winsize = struct.pack("HHHH", 40, 160, 0, 0)
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)

        env = _scrubbed_child_env()
        st = globals().get("STATE")
        vault = getattr(st, "vault", None) if st is not None else None
        if vault is not None:
            ver, snap = vault.version_and_snapshot()
            env.update(snap)
            self._vault_version = ver
            self._vault_keys = set(snap.keys())
        env["TERM"] = "dumb"
        env["PS1"] = ""

        self.proc = subprocess.Popen(
            ["/bin/bash", "--norc", "--noprofile"],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=self.cwd if os.path.isdir(self.cwd) else str(WORKING_DIR),
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)
        fl = fcntl.fcntl(master_fd, fcntl.F_GETFL)
        fcntl.fcntl(master_fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
        self.master_fd = master_fd

        # Disable input echo and bash history so sent commands/secrets never echo or accumulate in history
        os.write(self.master_fd, b"stty -echo; set +o history; unset HISTFILE\n")
        time.sleep(0.15)
        self._drain_nonblocking()

    def _drain_nonblocking(self, wait_sec: float = 0.02) -> None:
        while True:
            r, _, _ = select.select([self.master_fd], [], [], wait_sec)
            if not r:
                break
            try:
                if not os.read(self.master_fd, 65536):
                    break
            except OSError:
                break

    def ensure_alive(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            try:
                if self.master_fd >= 0:
                    os.close(self.master_fd)
            except OSError:
                pass
            self._spawn()

    @staticmethod
    def _escape_bash_dollar_char(ch: str) -> str:
        o = ord(ch)
        if ch == "\\":
            return "\\\\"
        if ch == "'":
            return "\\'"
        if ch == "\n":
            return "\\n"
        if ch == "\r":
            return "\\r"
        if ch == "\t":
            return "\\t"
        if o < 0x20 or o == 0x7F:
            return f"\\x{o:02x}"
        return ch

    @classmethod
    def _bash_dollar_quote(cls, val: str) -> str:
        """Encode any string as a single-line ANSI-C bash $'...' literal safe against injection/newlines."""
        return "$'" + "".join(cls._escape_bash_dollar_char(ch) for ch in val) + "'"

    @classmethod
    def _build_vault_sync_lines(
        cls,
        removed_keys: list[str],
        secrets_snap: dict[str, str],
        *,
        max_line_bytes: int = 2048,
    ) -> list[str]:
        """Build newline-separated bash export/unset commands strictly bounded below Linux MAX_CANON (4096B)."""
        cap = max(256, min(3072, int(max_line_bytes)))
        lines: list[str] = ["stty -echo; set +o history; unset HISTFILE"]
        for removed in sorted(removed_keys):
            lines.append(f"unset {removed}")
        for k, v in sorted(secrets_snap.items()):
            if v == "":
                lines.append(f"export {k}=''")
                continue
            first_prefix = f"export {k}=$'"
            cont_prefix = f"{k}+=$'"
            suffix = "'"
            cur_prefix = first_prefix
            cur_parts: list[str] = []
            cur_bytes = len(cur_prefix.encode("utf-8")) + len(suffix)
            for ch in v:
                esc = cls._escape_bash_dollar_char(ch)
                esc_len = len(esc.encode("utf-8"))
                if cur_parts and cur_bytes + esc_len > cap:
                    lines.append(cur_prefix + "".join(cur_parts) + suffix)
                    cur_prefix = cont_prefix
                    cur_parts = [esc]
                    cur_bytes = len(cur_prefix.encode("utf-8")) + len(suffix) + esc_len
                else:
                    cur_parts.append(esc)
                    cur_bytes += esc_len
            if cur_parts or cur_prefix == first_prefix:
                lines.append(cur_prefix + "".join(cur_parts) + suffix)
        return lines

    def _write_all(
        self,
        data: bytes,
        timeout_sec: float = 5.0,
        read_sink: bytearray | None = None,
    ) -> bool:
        """Write all bytes to non-blocking PTY master_fd using select, draining reads to avoid deadlock."""
        view = memoryview(data)
        sent = 0
        deadline = time.monotonic() + max(0.5, float(timeout_sec))
        while sent < len(view):
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            r, w, _ = select.select([self.master_fd], [self.master_fd], [], min(0.1, rem))
            if r:
                try:
                    got = os.read(self.master_fd, 65536)
                    if got and read_sink is not None:
                        read_sink.extend(got)
                        if len(read_sink) > 8192:
                            del read_sink[:-8192]
                except OSError:
                    pass
            if not w:
                if self.proc and self.proc.poll() is not None:
                    return False
                continue
            try:
                n = os.write(self.master_fd, view[sent:])
                if n <= 0:
                    return False
                sent += n
            except BlockingIOError:
                continue
            except OSError:
                return False
        return True

    def _sync_vault_env(self, vault: SecretsVault) -> None:
        """Silently apply vault export/unset delta to live PTY before starting user command."""
        ver, snap = vault.version_and_snapshot()
        if ver == self._vault_version:
            return
        removed_keys = sorted(self._vault_keys - set(snap.keys()))
        if not removed_keys and not snap:
            self._vault_version = ver
            self._vault_keys = set()
            return
        sync_lines = self._build_vault_sync_lines(removed_keys, snap)
        uid = uuid.uuid4().hex
        half = len(uid) // 2
        marker = f"__MCP_ENV_{uid}__"
        sync_lines.append(f"printf '\\n__MCP_ENV_%s__\\n' '{uid[:half]}''{uid[half:]}'")

        pre_buf = bytearray()
        for ln in sync_lines:
            if not self._write_all(
                (ln + "\n").encode("utf-8", errors="replace"),
                timeout_sec=3.0,
                read_sink=pre_buf,
            ):
                self._drain_nonblocking(0.0)
                return

        buf = pre_buf.decode("utf-8", errors="replace")[-4096:]
        marker_seen = marker in buf
        deadline = time.monotonic() + max(2.0, min(10.0, 0.05 * len(sync_lines) + 2.0))
        while not marker_seen and time.monotonic() < deadline:
            rem = max(0.01, deadline - time.monotonic())
            r, _, _ = select.select([self.master_fd], [], [], min(0.1, rem))
            if not r:
                if self.proc and self.proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(self.master_fd, 65536)
                if not chunk:
                    break
                buf = (buf + chunk.decode("utf-8", errors="replace"))[-4096:]
                if marker in buf:
                    marker_seen = True
                    break
            except BlockingIOError:
                continue
            except OSError:
                break
        self._drain_nonblocking(0.0)
        if marker_seen:
            self._vault_version = ver
            self._vault_keys = set(snap.keys())

    def exec_command(self, command: str, timeout_sec: float = 60.0) -> dict:
        with self.lock:
            self.ensure_alive()
            self._drain_nonblocking(0.0)

            st = globals().get("STATE")
            vault = getattr(st, "vault", None) if st is not None else None
            if vault is not None:
                self._sync_vault_env(vault)

            uid = uuid.uuid4().hex
            half = len(uid) // 2
            # Split token across adjacent quotes so even echoed input can never match sentinel
            sentinel_prefix = f"__MCP_END_{uid}__:"
            payload = (
                f"{command}\n"
                f"__mcp_ec=$?; printf '\\n__MCP_END_%s__:%d:%s\\n' "
                f"'{uid[:half]}''{uid[half:]}' \"$__mcp_ec\" \"$PWD\"\n"
            )

            t0 = time.monotonic()
            with self._live_lock:
                self._live_running = True
                self._live_cmd = command
                self._live_started = t0
                self._live_sentinel = sentinel_prefix
                self._live_buf.clear()

            os.write(self.master_fd, payload.encode("utf-8", errors="replace"))

            head_buf = bytearray()
            tail_buf = bytearray()
            total_seen = 0
            head_cap = 32768
            tail_cap = 98304
            buf_tail = ""
            exit_code = -1
            timed_out = False
            deadline = t0 + max(1.0, float(timeout_sec))

            try:
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        timed_out = True
                        # Interrupt hung foreground command so PTY stays reusable
                        try:
                            os.write(self.master_fd, b"\x03\n")
                            time.sleep(0.2)
                            self._drain_nonblocking()
                        except OSError:
                            pass
                        break

                    r, _, _ = select.select([self.master_fd], [], [], min(0.25, rem))
                    if not r:
                        if self.proc and self.proc.poll() is not None:
                            break
                        continue

                    try:
                        data = os.read(self.master_fd, 65536)
                        if not data:
                            break
                        if len(head_buf) < head_cap:
                            need = head_cap - len(head_buf)
                            head_buf.extend(data[:need])
                            rem_data = data[need:]
                        else:
                            rem_data = data
                        if rem_data:
                            tail_buf.extend(rem_data)
                            if len(tail_buf) > tail_cap:
                                del tail_buf[:-tail_cap]
                        total_seen += len(data)
                        with self._live_lock:
                            self._live_buf.extend(data)
                            if len(self._live_buf) > 24576:
                                del self._live_buf[:-24576]
                        buf_tail = (buf_tail + data.decode("utf-8", errors="replace"))[-4096:]
                        if sentinel_prefix in buf_tail:
                            m = re.search(
                                rf"{re.escape(sentinel_prefix)}(-?\d+):([^\r\n]*)",
                                buf_tail,
                            )
                            if m:
                                exit_code = int(m.group(1))
                                self.cwd = m.group(2).strip() or self.cwd
                                break
                    except BlockingIOError:
                        continue
                    except OSError:
                        break
            finally:
                with self._live_lock:
                    self._live_running = False
                    self._live_cmd = ""
                    self._live_sentinel = ""
                    self._live_buf.clear()

            if total_seen <= head_cap + len(tail_buf):
                combined = bytes(head_buf) + bytes(tail_buf)
                raw_text = combined.decode("utf-8", errors="replace")
            else:
                raw_text = (
                    head_buf.decode("utf-8", errors="replace")
                    + "\n\n... [truncated middle stream] ...\n\n"
                    + tail_buf.decode("utf-8", errors="replace")
                )
            idx = raw_text.find(sentinel_prefix)
            if idx != -1:
                raw_text = raw_text[:idx]

            cleaned = clean_tqdm(raw_text).strip("\n")
            if vault is not None:
                cleaned = vault.redact(cleaned)
            if len(cleaned) > 60000:
                cleaned = (
                    cleaned[:15000]
                    + "\n\n... [truncated middle output] ...\n\n"
                    + cleaned[-40000:]
                )

            return {
                "session": self.name,
                "exit_code": exit_code,
                "cwd": self.cwd,
                "timed_out": timed_out,
                "duration_sec": round(time.monotonic() - t0, 3),
                "output": cleaned,
            }

    def live_snapshot(self) -> dict | None:
        with self._live_lock:
            if not self._live_running:
                return None
            cmd = self._live_cmd
            elapsed = round(time.monotonic() - self._live_started, 1)
            raw = bytes(self._live_buf)
            sent = self._live_sentinel
        txt = raw.decode("utf-8", errors="replace")
        if sent:
            idx = txt.find(sent)
            if idx != -1:
                txt = txt[:idx]
        cleaned = clean_tqdm(txt).strip("\n")
        st = globals().get("STATE")
        vault = getattr(st, "vault", None) if st is not None else None
        if vault is not None:
            cleaned = vault.redact(cleaned)
            cmd = vault.redact(cmd)
        lines = cleaned.splitlines()[-60:]
        tail = "\n".join(lines)[-8000:]
        return {
            "running": True,
            "session": self.name,
            "command": cmd,
            "elapsed_sec": elapsed,
            "output": tail,
        }

    def interrupt(self) -> bool:
        with self._live_lock:
            if not self._live_running or self.master_fd < 0:
                return False
            fd = self.master_fd
        try:
            os.write(fd, b"\x03")
            return True
        except OSError:
            return False

    def close(self) -> None:
        try:
            if self.proc and self.proc.poll() is None:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except Exception:
            pass
        try:
            if self.master_fd >= 0:
                os.close(self.master_fd)
        except OSError:
            pass


class PtyManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, PtySession] = {}

    def get(self, name: str = "default") -> PtySession:
        with self._lock:
            if name not in self._sessions:
                self._sessions[name] = PtySession(name)
            return self._sessions[name]

    def names(self) -> list[str]:
        with self._lock:
            return list(self._sessions.keys())

    def live_snapshot(self) -> dict | None:
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            snap = s.live_snapshot()
            if snap is not None:
                return snap
        return None

    def live_snapshots_by_session(self) -> dict[str, dict]:
        with self._lock:
            items = list(self._sessions.items())
        out: dict[str, dict] = {}
        for name, sess in items:
            snap = sess.live_snapshot()
            if snap is not None:
                out[name] = snap
        return out

    def interrupt(self, name: str = "default") -> bool:
        with self._lock:
            target = self._sessions.get(name)
        if target is not None and target.interrupt():
            return True
        return False

    def close_all(self) -> None:
        with self._lock:
            for s in self._sessions.values():
                s.close()
            self._sessions.clear()


class JobManager:
    """Detached GPU/CPU process manager writing persistent logs to /kaggle/working/mcp_logs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._log_handles: dict[str, io.BufferedWriter] = {}

    def spawn(self, command: str, cwd: str = "", name: str = "", gpu_ids: str = "") -> dict:
        with self._lock:
            job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            work_cwd = cwd if (cwd and os.path.isdir(cwd)) else str(WORKING_DIR)
            log_path = LOG_DIR / f"{job_id}.log"
            fh = open(log_path, "wb")

            job_env = _scrubbed_child_env()
            job_env.setdefault("TORCH_NCCL_ASYNC_ERROR_HANDLING", "1")
            job_env["KGSH_JOB_ID"] = job_id
            gpu_ids_clean = str(gpu_ids or "").strip()
            if gpu_ids_clean:
                job_env["CUDA_VISIBLE_DEVICES"] = gpu_ids_clean

            proc = subprocess.Popen(
                ["/bin/bash", "-c", command],
                cwd=work_cwd,
                env=job_env,
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

            meta = {
                "job_id": job_id,
                "name": name or job_id,
                "command": command,
                "cwd": work_cwd,
                "gpu_ids": gpu_ids_clean,
                "pid": proc.pid,
                "status": "running",
                "exit_code": None,
                "started_at": time.time(),
                "ended_at": None,
                "log_path": str(log_path),
                "diagnostics": None,
                "_killed_by_user": False,
            }
            self._jobs[job_id] = meta
            self._procs[job_id] = proc
            self._log_handles[job_id] = fh
            self._persist_index()
            return self._redacted_meta(meta)

    @staticmethod
    def _redacted_meta(meta: dict) -> dict:
        item = {k: v for k, v in meta.items() if not k.startswith("_")}
        st = globals().get("STATE")
        vault = getattr(st, "vault", None) if st is not None else None
        if vault is not None and item.get("command"):
            item["command"] = vault.redact(str(item["command"]))
        return item

    def _refresh_locked(self) -> None:
        changed = False
        classify_fn = globals().get("classify_job_failure")
        cgroup_fn = globals().get("query_cgroup_ram")
        disk_fn = globals().get("query_disk_gb")
        disk_pct_fn = globals().get("compute_disk_pct")
        for job_id, proc in list(self._procs.items()):
            rc = proc.poll()
            meta = self._jobs[job_id]
            if rc is not None and meta["status"] == "running":
                meta["status"] = "completed" if rc == 0 else "failed"
                meta["exit_code"] = rc
                meta["ended_at"] = time.time()
                fh = self._log_handles.pop(job_id, None)
                if fh:
                    try:
                        fh.flush()
                        fh.close()
                    except Exception:
                        pass
                if rc != 0 and callable(classify_fn):
                    tail_txt = ""
                    try:
                        lp = Path(meta["log_path"])
                        if lp.is_file():
                            sz = lp.stat().st_size
                            with open(lp, "rb") as rf:
                                if sz > 32768:
                                    rf.seek(sz - 32768)
                                tail_txt = rf.read(32768).decode("utf-8", errors="replace")
                    except OSError:
                        pass
                    ram_pct = float(cgroup_fn().get("pct", 0.0)) if callable(cgroup_fn) else 0.0
                    if callable(disk_fn) and callable(disk_pct_fn):
                        wdir_obj = globals().get("WORKING_DIR", Path("/kaggle/working"))
                        d_pct = float(disk_pct_fn(disk_fn(wdir_obj)))
                    else:
                        d_pct = 0.0
                    diag = classify_fn(
                        rc,
                        tail_txt,
                        cgroup_ram_pct=ram_pct,
                        disk_working_pct=d_pct,
                        killed_by_user=bool(meta.get("_killed_by_user", False)),
                    )
                    meta["diagnostics"] = diag
                    if diag:
                        st = globals().get("STATE")
                        ev_bus = getattr(st, "events", None) if st is not None else None
                        if ev_bus is not None:
                            ev_bus.push(
                                caller="worker",
                                kind="diagnostic",
                                summary=f"{diag['code']}: {meta['name']} (exit={rc})",
                                detail=diag.get("message", ""),
                                exit_code=rc,
                            )
                changed = True
        if changed:
            self._persist_index()

    def latest_failure_diagnostic(self) -> dict | None:
        with self._lock:
            self._refresh_locked()
            failed = [
                m
                for m in self._jobs.values()
                if m.get("status") == "failed" and isinstance(m.get("diagnostics"), dict)
            ]
            if not failed:
                return None
            newest = max(failed, key=lambda m: float(m.get("ended_at") or 0.0))
            return dict(newest["diagnostics"])

    def active_log_paths(self) -> set[Path]:
        with self._lock:
            self._refresh_locked()
            out: set[Path] = set()
            for m in self._jobs.values():
                if m.get("status") == "running" and m.get("log_path"):
                    try:
                        out.add(Path(m["log_path"]).resolve())
                    except OSError:
                        pass
            return out

    def _persist_index(self) -> None:
        try:
            idx_file = LOG_DIR / "jobs_index.json"
            safe_jobs = [self._redacted_meta(m) for m in self._jobs.values()]
            idx_file.write_text(json.dumps(safe_jobs, indent=2), encoding="utf-8")
        except Exception:
            pass

    def list_jobs(self) -> list[dict]:
        with self._lock:
            self._refresh_locked()
            now = time.time()
            out = []
            for meta in self._jobs.values():
                item = self._redacted_meta(meta)
                end_t = item["ended_at"] or now
                item["runtime_sec"] = round(end_t - item["started_at"], 1)
                lp = Path(item["log_path"])
                item["log_size_kb"] = round(lp.stat().st_size / 1024, 1) if lp.exists() else 0.0
                out.append(item)
            return out

    def active_count(self) -> int:
        with self._lock:
            self._refresh_locked()
            return sum(1 for m in self._jobs.values() if m["status"] == "running")

    def read_logs(self, job_id: str, tail_lines: int = 100, grep: str = "") -> dict:
        with self._lock:
            self._refresh_locked()
            if job_id not in self._jobs:
                raise KeyError(f"Unknown job_id: {job_id}")
            meta = self._redacted_meta(self._jobs[job_id])
            fh = self._log_handles.get(job_id)
            if fh:
                try:
                    fh.flush()
                except Exception:
                    pass

        lp = Path(meta["log_path"])
        if not lp.is_file():
            return {"job": meta, "logs": ""}

        size = lp.stat().st_size
        max_tail_bytes = 2 * 1024 * 1024
        with open(lp, "rb") as rf:
            if size > max_tail_bytes:
                rf.seek(size - max_tail_bytes)
            raw = rf.read(max_tail_bytes)
        cleaned = clean_tqdm(raw.decode("utf-8", errors="replace"))
        st = globals().get("STATE")
        vault = getattr(st, "vault", None) if st is not None else None
        if vault is not None:
            cleaned = vault.redact(cleaned)
        lines = cleaned.splitlines()
        if grep:
            try:
                pat = re.compile(grep, re.IGNORECASE)
            except re.error:
                pat = re.compile(re.escape(grep), re.IGNORECASE)
            lines = [ln for ln in lines if pat.search(ln)]
        tail = lines[-max(1, int(tail_lines)) :]
        return {"job": meta, "logs": "\n".join(tail), "returned_lines": len(tail)}

    def read_logs_chunk(self, job_id: str, offset: int = 0, max_bytes: int = 65536) -> dict:
        with self._lock:
            self._refresh_locked()
            if job_id not in self._jobs:
                raise KeyError(f"Unknown job_id: {job_id}")
            meta = self._redacted_meta(self._jobs[job_id])
            fh = self._log_handles.get(job_id)
            if fh:
                try:
                    fh.flush()
                except Exception:
                    pass

        lp = Path(meta["log_path"])
        if not lp.is_file():
            return {"job": meta, "chunk": "", "next_offset": 0}

        size = lp.stat().st_size
        start = max(0, int(offset))
        if start == 0 and size > max_bytes:
            start = size - max_bytes
        if start >= size:
            return {"job": meta, "chunk": "", "next_offset": size}

        with open(lp, "rb") as rf:
            rf.seek(start)
            data = rf.read(max(1024, int(max_bytes)))

        st = globals().get("STATE")
        vault = getattr(st, "vault", None) if st is not None else None
        has_secrets = vault is not None and vault.has_redactable_secrets()
        if has_secrets and offset == 0 and start > 0:
            first_nl = data.find(b"\n")
            if first_nl != -1 and first_nl + 1 < len(data):
                start += first_nl + 1
                data = data[first_nl + 1 :]
        if has_secrets and (start + len(data)) < size:
            last_nl = data.rfind(b"\n")
            if last_nl > 0:
                data = data[: last_nl + 1]

        next_off = start + len(data)
        cleaned = clean_tqdm(data.decode("utf-8", errors="replace"))
        if vault is not None:
            cleaned = vault.redact(cleaned)
        return {"job": meta, "chunk": cleaned, "next_offset": next_off}

    def kill_job(self, job_id: str, sig_name: str = "SIGTERM") -> dict:
        sig = getattr(signal, sig_name.upper(), signal.SIGTERM)
        with self._lock:
            self._refresh_locked()
            if job_id not in self._jobs:
                raise KeyError(f"Unknown job_id: {job_id}")
            self._jobs[job_id]["_killed_by_user"] = True
            proc = self._procs.get(job_id)
            if proc and proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), sig)
                except ProcessLookupError:
                    pass
        time.sleep(0.4)
        with self._lock:
            self._refresh_locked()
            return self._redacted_meta(self._jobs[job_id])

    def terminate_all_running(self) -> None:
        with self._lock:
            self._refresh_locked()
            running_ids = [jid for jid, m in self._jobs.items() if m["status"] == "running"]
        for jid in running_ids:
            try:
                self.kill_job(jid, "SIGTERM")
            except Exception:
                pass
        if running_ids:
            time.sleep(0.8)
            with self._lock:
                self._refresh_locked()
                still_running = [jid for jid in running_ids if self._jobs.get(jid, {}).get("status") == "running"]
            for jid in still_running:
                try:
                    self.kill_job(jid, "SIGKILL")
                except Exception:
                    pass
        if hasattr(os, "sync"):
            try:
                os.sync()
            except OSError:
                pass


class EventBus:
    """Thread-safe ring buffer capturing all MCP/CLI/TUI operations for live terminal visibility."""

    def __init__(self, maxlen: int = 250, redactor=None) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._items: deque[dict] = deque(maxlen=maxlen)
        self._redactor = redactor

    def push(
        self,
        caller: str,
        kind: str,
        summary: str,
        detail: str = "",
        exit_code: int | None = None,
        duration_sec: float | None = None,
    ) -> dict:
        redactor = self._redactor
        if redactor is None:
            st = globals().get("STATE")
            vault = getattr(st, "vault", None) if st is not None else None
            redactor = vault.redact if vault is not None else None
        clean_summary = redactor(summary) if (redactor is not None and summary) else summary
        if detail:
            bounded_detail = detail[:65536]
            clean_detail = (redactor(bounded_detail) if redactor is not None else bounded_detail)[:1500]
        else:
            clean_detail = ""
        with self._lock:
            self._seq += 1
            ev = {
                "seq": self._seq,
                "ts": round(time.time(), 3),
                "caller": caller or "mcp",
                "kind": kind,
                "summary": clean_summary,
                "detail": clean_detail,
                "exit_code": exit_code,
                "duration_sec": duration_sec,
            }
            self._items.append(ev)
            return ev

    def since(self, after_seq: int = 0) -> tuple[int, list[dict]]:
        with self._lock:
            items = [dict(e) for e in self._items if e["seq"] > after_seq]
            return self._seq, items


class IdempotencyRegistry:
    """Bounded deduplication cache preventing duplicate job/PTY execution on network retries."""

    def __init__(self, maxlen: int = 512, ttl_sec: float = 900.0) -> None:
        self._lock = threading.Lock()
        self._maxlen = maxlen
        self._ttl_sec = ttl_sec
        self._cache: dict[str, tuple[float, int, dict]] = {}

    def get(self, key: str) -> tuple[int, dict] | None:
        if not key:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._cache.get(key)
            if item is None:
                return None
            ts, code, data = item
            if now - ts > self._ttl_sec:
                self._cache.pop(key, None)
                return None
            return code, dict(data)

    def put(self, key: str, code: int, data: dict) -> None:
        if not key:
            return
        now = time.monotonic()
        with self._lock:
            if len(self._cache) >= self._maxlen:
                oldest = min(self._cache, key=lambda k: self._cache[k][0])
                self._cache.pop(oldest, None)
            self._cache[key] = (now, code, dict(data))


class UploadConflictError(Exception):
    """Raised on out-of-order, parameter-mismatched, or conflicting upload/patch ops (HTTP 409)."""

    def __init__(
        self,
        message: str,
        *,
        expected_chunk_index: int | None = None,
        current_sha256: str | None = None,
        expected_sha256: str | None = None,
    ) -> None:
        super().__init__(message)
        self.expected_chunk_index = expected_chunk_index
        self.current_sha256 = current_sha256
        self.expected_sha256 = expected_sha256


class PatchConflictError(UploadConflictError):
    """Raised when POST /fs/patch_text detects a stale expected_sha256 (HTTP 409 Conflict)."""


class TooManyRequestsError(Exception):
    """Raised when a bounded concurrency guard (e.g. /forward/proxy) is saturated (HTTP 429)."""

    _http_status = 429


class PayloadTooLargeError(Exception):
    """Raised when a chunk or aggregate transfer exceeds size limits (HTTP 413)."""


class InsufficientDiskError(Exception):
    """Raised when free disk space is below the safety margin (HTTP 507)."""


def _nearest_existing_dir(path: Path) -> Path:
    cur = path
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur if cur.exists() else Path("/")


def _atomic_move_file(src: Path, dst: Path, tag: str = "") -> None:
    """Atomically move src -> dst, safely handling cross-device EXDEV mounts."""
    try:
        os.replace(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    tmp_dst = dst.parent / f".{dst.name}.{tag or uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(src, "rb") as rf, open(tmp_dst, "wb") as wf:
            shutil.copyfileobj(rf, wf, length=1024 * 1024)
            wf.flush()
            os.fsync(wf.fileno())
        os.replace(tmp_dst, dst)
        src.unlink(missing_ok=True)
    except Exception:
        tmp_dst.unlink(missing_ok=True)
        raise


class ChunkUploadManager:
    """Resumable sequential chunked upload manager with SHA-256 verification and disk caps."""

    ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
    SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
    MAX_CHUNK_BYTES = 32 * 1024 * 1024         # 32 MiB per chunk (under Cloudflare 100 MB cap)
    MAX_TOTAL_BYTES = 19 * 1024 * 1024 * 1024  # 19 GiB hard cap
    MAX_CHUNKS = 4096
    MAX_CONCURRENT = 16
    STALE_TTL_SEC = 1800.0                     # 30 minutes
    COMPLETED_TTL_SEC = 600.0                  # 10 minutes retry cache
    MIN_FREE_DISK_BYTES = 256 * 1024 * 1024    # 256 MiB free disk safety margin

    def __init__(
        self,
        uploads_dir: Path | None = None,
        *,
        max_total_bytes: int = MAX_TOTAL_BYTES,
        max_chunk_bytes: int = MAX_CHUNK_BYTES,
        stale_ttl_sec: float = STALE_TTL_SEC,
        min_free_bytes: int = MIN_FREE_DISK_BYTES,
    ) -> None:
        self._uploads_dir = uploads_dir
        self._max_total_bytes = int(max_total_bytes)
        self._max_chunk_bytes = int(max_chunk_bytes)
        self._stale_ttl_sec = float(stale_ttl_sec)
        self._min_free_bytes = int(min_free_bytes)
        self._lock = threading.Lock()
        self._id_locks: dict[str, threading.Lock] = {}
        self._sessions: dict[str, dict] = {}
        self._completed: dict[str, tuple[float, str, dict]] = {}

    def _dir(self) -> Path:
        if self._uploads_dir is not None:
            return self._uploads_dir
        runtime_dir = globals().get("TMP_DIR", Path("/tmp/kaggle_mcp_runtime"))
        return Path(runtime_dir) / "uploads"

    def _get_id_lock(self, upload_id: str) -> threading.Lock:
        with self._lock:
            lk = self._id_locks.get(upload_id)
            if lk is None:
                lk = threading.Lock()
                self._id_locks[upload_id] = lk
            return lk

    @classmethod
    def validate_upload_id(cls, upload_id: str) -> str:
        if not isinstance(upload_id, str) or not cls.ID_RE.fullmatch(upload_id):
            raise ValueError(
                f"Invalid upload_id {upload_id!r}: must match ^[A-Za-z0-9_-]{{8,64}}$."
            )
        return upload_id

    @staticmethod
    def validate_filename(filename: str) -> str:
        if not isinstance(filename, str) or not filename or len(filename) > 255:
            raise ValueError(f"Invalid upload filename: {filename!r}")
        if filename in {".", ".."}:
            raise ValueError(f"Invalid upload filename: {filename!r}")
        if any(ch in filename for ch in ("/", "\\", ":", "\x00")) or any(ord(c) < 32 for c in filename):
            raise ValueError(f"Invalid upload filename: {filename!r}")
        if Path(filename).name != filename:
            raise ValueError(f"Invalid upload filename: {filename!r}")
        return filename

    def cleanup_stale(self, now_mono: float | None = None, now_wall: float | None = None) -> int:
        mono = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        with self._lock:
            return self._cleanup_stale_locked(mono, wall)

    def _cleanup_stale_locked(self, now_mono: float, now_wall: float) -> int:
        removed = 0
        for uid in list(self._sessions.keys()):
            sess = self._sessions[uid]
            lk = self._id_locks.get(uid)
            if lk is not None and lk.locked():
                continue
            if now_mono - sess["updated_mono"] > self._stale_ttl_sec:
                try:
                    sess["part_path"].unlink(missing_ok=True)
                except OSError:
                    pass
                self._sessions.pop(uid, None)
                removed += 1

        for uid in list(self._completed.keys()):
            done_mono, _, _ = self._completed[uid]
            if now_mono - done_mono > self.COMPLETED_TTL_SEC:
                self._completed.pop(uid, None)

        active_ids = set(self._sessions.keys()) | set(self._completed.keys())
        for uid in list(self._id_locks.keys()):
            if uid not in active_ids and not self._id_locks[uid].locked():
                self._id_locks.pop(uid, None)

        udir = self._dir()
        if udir.is_dir():
            for fp in udir.glob("*.part"):
                stem = fp.stem
                if stem in self._sessions:
                    continue
                try:
                    if now_wall - fp.stat().st_mtime > self._stale_ttl_sec:
                        fp.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    pass
        return removed

    def _check_free_disk(self, target_dir: Path, needed_bytes: int) -> None:
        probe = _nearest_existing_dir(target_dir)
        try:
            free_b = shutil.disk_usage(probe).free
        except OSError:
            return
        if free_b - max(0, needed_bytes) < self._min_free_bytes:
            raise InsufficientDiskError(
                f"Insufficient free disk space at {probe}: {free_b} bytes free, "
                f"need {needed_bytes} + {self._min_free_bytes} safety margin."
            )

    def receive_chunk(
        self,
        *,
        upload_id: str,
        chunk_index: int,
        total_chunks: int,
        chunk_sha256: str,
        remote_path: str,
        mode: str = "tar",
        filename: str = "",
        data: bytes,
        expected_total_size: int | None = None,
    ) -> dict:
        uid = self.validate_upload_id(upload_id)
        mode_clean = (mode or "tar").strip().lower()
        if mode_clean not in {"tar", "file"}:
            raise ValueError(f"Invalid upload mode {mode!r}: expected 'tar' or 'file'.")
        if not isinstance(total_chunks, int) or not (1 <= total_chunks <= self.MAX_CHUNKS):
            raise ValueError(f"Invalid total_chunks {total_chunks!r}: must be 1..{self.MAX_CHUNKS}.")
        if not isinstance(chunk_index, int) or not (0 <= chunk_index < total_chunks):
            raise ValueError(f"Invalid chunk_index {chunk_index!r} for total_chunks={total_chunks}.")
        if not isinstance(chunk_sha256, str) or not self.SHA256_RE.fullmatch(chunk_sha256):
            raise ValueError("Invalid chunk_sha256: expected 64 hex characters.")
        if len(data) > self._max_chunk_bytes:
            raise PayloadTooLargeError(
                f"Chunk size {len(data)} exceeds maximum chunk limit ({self._max_chunk_bytes} bytes)."
            )
        if expected_total_size is not None:
            if not isinstance(expected_total_size, int) or expected_total_size < 0:
                raise ValueError(f"Invalid total_size: {expected_total_size!r}")
            if expected_total_size > self._max_total_bytes:
                raise PayloadTooLargeError(
                    f"Declared total_size {expected_total_size} exceeds limit ({self._max_total_bytes} bytes)."
                )

        fname_clean = ""
        dest_dir = _assert_writable_path(remote_path, allow_root=True)
        if mode_clean == "file":
            fname_clean = self.validate_filename(filename)
            pre_target = _assert_no_symlink_parents(dest_dir, fname_clean)
            _assert_writable_path(str(pre_target))

        actual_sha = hashlib.sha256(data).hexdigest()
        if not hmac.compare_digest(actual_sha, chunk_sha256.lower()):
            raise ValueError(f"Chunk {chunk_index} SHA-256 mismatch.")

        id_lock = self._get_id_lock(uid)
        with id_lock:
            now_mono = time.monotonic()
            now_wall = time.time()
            with self._lock:
                self._cleanup_stale_locked(now_mono, now_wall)
                if uid in self._completed:
                    _, last_sha, cached_resp = self._completed[uid]
                    if (
                        chunk_index == int(cached_resp.get("total_chunks", total_chunks)) - 1
                        and hmac.compare_digest(actual_sha, last_sha)
                    ):
                        return {**cached_resp, "duplicate": True}
                    raise UploadConflictError(f"Upload {uid} is already completed.")

                sess = self._sessions.get(uid)
                udir = self._dir()
                udir.mkdir(parents=True, exist_ok=True)
                agg_bytes = sum(s["bytes_received"] for s in self._sessions.values())

                if sess is None:
                    if chunk_index != 0:
                        raise UploadConflictError(
                            f"Out-of-order chunk: expected 0, got {chunk_index}.",
                            expected_chunk_index=0,
                        )
                    if len(self._sessions) >= self.MAX_CONCURRENT:
                        raise UploadConflictError(
                            f"Too many concurrent uploads (max {self.MAX_CONCURRENT})."
                        )
                    projected = max(len(data), expected_total_size or 0)
                    if agg_bytes + projected > self._max_total_bytes:
                        raise PayloadTooLargeError(
                            f"Aggregate upload size exceeds limit ({self._max_total_bytes} bytes)."
                        )
                    self._check_free_disk(udir, projected)
                    part_path = (udir / f"{uid}.part").resolve()
                    if not part_path.is_relative_to(udir.resolve()):
                        raise PermissionError("Upload staging path escaped uploads directory.")
                    part_path.write_bytes(b"")
                    sess = {
                        "upload_id": uid,
                        "part_path": part_path,
                        "dest_dir": str(dest_dir),
                        "mode": mode_clean,
                        "filename": fname_clean,
                        "total_chunks": total_chunks,
                        "expected_total_size": expected_total_size,
                        "next_index": 0,
                        "bytes_received": 0,
                        "chunks_sha": [],
                        "hasher": hashlib.sha256(),
                        "updated_mono": now_mono,
                    }
                    self._sessions[uid] = sess
                else:
                    if (
                        sess["dest_dir"] != str(dest_dir)
                        or sess["mode"] != mode_clean
                        or sess["filename"] != fname_clean
                        or sess["total_chunks"] != total_chunks
                        or (
                            sess["expected_total_size"] is not None
                            and expected_total_size is not None
                            and sess["expected_total_size"] != expected_total_size
                        )
                    ):
                        raise UploadConflictError(
                            f"Upload {uid} parameters mismatch initial chunk metadata."
                        )
                    if chunk_index < sess["next_index"]:
                        prev_sha = sess["chunks_sha"][chunk_index]
                        if hmac.compare_digest(actual_sha, prev_sha):
                            sess["updated_mono"] = now_mono
                            return {
                                "ok": True,
                                "completed": False,
                                "duplicate": True,
                                "upload_id": uid,
                                "chunk_index": chunk_index,
                                "received_chunks": sess["next_index"],
                                "total_chunks": total_chunks,
                                "bytes_received": sess["bytes_received"],
                            }
                        raise UploadConflictError(
                            f"Chunk {chunk_index} SHA-256 conflicts with already received chunk.",
                            expected_chunk_index=sess["next_index"],
                        )
                    if chunk_index > sess["next_index"]:
                        raise UploadConflictError(
                            f"Out-of-order chunk: expected {sess['next_index']}, got {chunk_index}.",
                            expected_chunk_index=sess["next_index"],
                        )
                    if agg_bytes + len(data) > self._max_total_bytes:
                        raise PayloadTooLargeError(
                            f"Aggregate upload size exceeds limit ({self._max_total_bytes} bytes)."
                        )
                    self._check_free_disk(udir, len(data))

            # Append sequentially at exact offset (safe against partial short writes)
            part_path = sess["part_path"]
            write_offset = sess["bytes_received"]
            try:
                with open(part_path, "r+b") as wf:
                    wf.seek(write_offset)
                    if data:
                        wf.write(data)
                    wf.truncate(write_offset + len(data))
                    wf.flush()
            except Exception:
                try:
                    with open(part_path, "r+b") as wf:
                        wf.truncate(write_offset)
                except OSError:
                    pass
                raise

            sess["hasher"].update(data)
            sess["chunks_sha"].append(actual_sha)
            sess["bytes_received"] += len(data)
            sess["next_index"] += 1
            sess["updated_mono"] = time.monotonic()

            if sess["next_index"] < total_chunks:
                return {
                    "ok": True,
                    "completed": False,
                    "upload_id": uid,
                    "chunk_index": chunk_index,
                    "received_chunks": sess["next_index"],
                    "total_chunks": total_chunks,
                    "bytes_received": sess["bytes_received"],
                }

            # Finalize upload under per-upload id_lock so concurrent retries wait cleanly
            total_bytes = sess["bytes_received"]
            overall_sha = sess["hasher"].hexdigest()
            exp_size = sess["expected_total_size"]
            try:
                if exp_size is not None and total_bytes != exp_size:
                    raise ValueError(
                        f"Total upload size mismatch: expected {exp_size}, got {total_bytes}."
                    )
                final_dest_dir = _assert_writable_path(sess["dest_dir"], allow_root=True)
                self._check_free_disk(final_dest_dir, total_bytes)
                if mode_clean == "file":
                    final_dest_dir.mkdir(parents=True, exist_ok=True)
                    target = _assert_no_symlink_parents(final_dest_dir, fname_clean)
                    _assert_writable_path(str(target))
                    if target.exists() and target.is_dir():
                        raise ValueError(f"Destination path is an existing directory: {target}")
                    _atomic_move_file(part_path, target, tag=uid)
                    result = {
                        "ok": True,
                        "completed": True,
                        "upload_id": uid,
                        "mode": "file",
                        "remote_path": str(target),
                        "size_bytes": total_bytes,
                        "extracted_entries": 1,
                        "total_chunks": total_chunks,
                        "sha256": overall_sha,
                    }
                else:
                    extracted = safe_extract_tar_file(
                        part_path,
                        final_dest_dir,
                        max_bytes=self._max_total_bytes,
                    )
                    result = {
                        "ok": True,
                        "completed": True,
                        "upload_id": uid,
                        "mode": "tar",
                        "remote_path": str(final_dest_dir),
                        "size_bytes": total_bytes,
                        "extracted_entries": extracted,
                        "total_chunks": total_chunks,
                        "sha256": overall_sha,
                    }
            finally:
                part_path.unlink(missing_ok=True)
                with self._lock:
                    self._sessions.pop(uid, None)

            with self._lock:
                if len(self._completed) >= 64:
                    oldest = min(self._completed, key=lambda k: self._completed[k][0])
                    self._completed.pop(oldest, None)
                self._completed[uid] = (time.monotonic(), actual_sha, dict(result))
            return result


class ChunkDownloadManager:
    """Zero-BytesIO ranged file downloader and disk-backed tar.gz streamer for directories."""

    ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
    MAX_RANGE_BYTES = 24 * 1024 * 1024         # 24 MiB cap per HTTP range
    DEFAULT_RANGE_BYTES = 16 * 1024 * 1024     # 16 MiB default chunk
    MAX_ARCHIVE_BYTES = 19 * 1024 * 1024 * 1024
    MAX_PREPARED = 8
    STALE_TTL_SEC = 1800.0                     # 30 minutes
    MIN_FREE_DISK_BYTES = 256 * 1024 * 1024

    def __init__(
        self,
        downloads_dir: Path | None = None,
        *,
        stale_ttl_sec: float = STALE_TTL_SEC,
        max_prepared: int = MAX_PREPARED,
        max_range_bytes: int = MAX_RANGE_BYTES,
        max_archive_bytes: int = MAX_ARCHIVE_BYTES,
        min_free_bytes: int = MIN_FREE_DISK_BYTES,
    ) -> None:
        self._downloads_dir = downloads_dir
        self._stale_ttl_sec = float(stale_ttl_sec)
        self._max_prepared = int(max_prepared)
        self._max_range_bytes = int(max_range_bytes)
        self._max_archive_bytes = int(max_archive_bytes)
        self._min_free_bytes = int(min_free_bytes)
        self._lock = threading.Lock()
        self._prepared: dict[str, dict] = {}

    def _dir(self) -> Path:
        if self._downloads_dir is not None:
            return self._downloads_dir
        runtime_dir = globals().get("TMP_DIR", Path("/tmp/kaggle_mcp_runtime"))
        return Path(runtime_dir) / "downloads"

    @classmethod
    def validate_download_id(cls, download_id: str) -> str:
        if not isinstance(download_id, str) or not cls.ID_RE.fullmatch(download_id):
            raise ValueError(
                f"Invalid download_id {download_id!r}: must match ^[A-Za-z0-9_-]{{8,64}}$."
            )
        return download_id

    @staticmethod
    def _runtime_root() -> Path:
        runtime_dir_obj = globals().get("TMP_DIR")
        return (
            Path(runtime_dir_obj).resolve()
            if runtime_dir_obj is not None
            else Path("/tmp/kaggle_mcp_runtime").resolve()
        )

    @classmethod
    def assert_readable_path(cls, raw_path: str) -> Path:
        raw = str(raw_path or "").strip()
        if not raw:
            raise ValueError("Empty remote_path.")
        target = Path(raw).resolve()
        rt_root = cls._runtime_root()
        if target == rt_root or target.is_relative_to(rt_root):
            raise PermissionError(f"Refused read inside protected worker runtime dir: {target}")
        if not target.exists():
            raise FileNotFoundError(f"Remote path not found: {target}")
        return target

    def cleanup_stale(self, now_mono: float | None = None, now_wall: float | None = None) -> int:
        mono = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        with self._lock:
            return self._cleanup_stale_locked(mono, wall)

    def _cleanup_stale_locked(self, now_mono: float, now_wall: float) -> int:
        removed = 0
        for did in list(self._prepared.keys()):
            entry = self._prepared[did]
            if now_mono - entry["updated_mono"] > self._stale_ttl_sec:
                try:
                    entry["path"].unlink(missing_ok=True)
                except OSError:
                    pass
                self._prepared.pop(did, None)
                removed += 1

        ddir = self._dir()
        if ddir.is_dir():
            for fp in ddir.glob("*.tar.gz"):
                did = fp.name[: -len(".tar.gz")]
                if did in self._prepared:
                    continue
                try:
                    if now_wall - fp.stat().st_mtime > self._stale_ttl_sec:
                        fp.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    pass
        return removed

    def release(self, download_id: str) -> bool:
        did = self.validate_download_id(download_id)
        with self._lock:
            entry = self._prepared.pop(did, None)
            if entry is not None:
                try:
                    entry["path"].unlink(missing_ok=True)
                except OSError:
                    pass
                return True
        return False

    def _prepare_tar_archive(self, targets: list[Path]) -> dict:
        ddir = self._dir()
        ddir.mkdir(parents=True, exist_ok=True)
        probe = _nearest_existing_dir(ddir)
        try:
            free_b = shutil.disk_usage(probe).free
        except OSError:
            free_b = self._min_free_bytes + 1
        if free_b < self._min_free_bytes:
            raise InsufficientDiskError(
                f"Insufficient free disk space to prepare archive at {probe} ({free_b} bytes free)."
            )

        with self._lock:
            self._cleanup_stale_locked(time.monotonic(), time.time())
            while len(self._prepared) >= self._max_prepared:
                oldest = min(self._prepared, key=lambda k: self._prepared[k]["updated_mono"])
                old_entry = self._prepared.pop(oldest, None)
                if old_entry is not None:
                    try:
                        old_entry["path"].unlink(missing_ok=True)
                    except OSError:
                        pass

        dl_id = uuid.uuid4().hex
        arc_path = (ddir / f"{dl_id}.tar.gz").resolve()
        if not arc_path.is_relative_to(ddir.resolve()):
            raise PermissionError("Archive path escaped downloads directory.")

        rt_root = self._runtime_root()
        used_arcs: set[str] = set()
        try:
            with tarfile.open(arc_path, mode="w:gz", compresslevel=1, dereference=False) as tf:
                for idx, target in enumerate(targets):
                    top_arc = target.name or f"item_{idx}"
                    if top_arc in used_arcs:
                        top_arc = f"{idx}_{top_arc}"
                    used_arcs.add(top_arc)

                    if target.is_file():
                        st = os.lstat(target)
                        if not stat.S_ISREG(st.st_mode):
                            raise ValueError(f"Refused to archive non-regular file: {target}")
                        tf.add(str(target), arcname=top_arc, recursive=False)
                        continue

                    # Walk directory without following symlinks and skipping FIFOs/devices/TMP_DIR
                    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                        dp = Path(dirpath)
                        rel_dir = dp.relative_to(target)
                        arc_dir = (
                            top_arc
                            if str(rel_dir) in {"", "."}
                            else f"{top_arc}/{rel_dir.as_posix()}"
                        )
                        try:
                            dp_resolved = dp.resolve()
                            if dp_resolved == rt_root or dp_resolved.is_relative_to(rt_root):
                                dirnames[:] = []
                                continue
                        except OSError:
                            dirnames[:] = []
                            continue
                        tf.add(str(dp), arcname=arc_dir, recursive=False)

                        safe_dirs: list[str] = []
                        for dname in dirnames:
                            child = dp / dname
                            try:
                                lst = os.lstat(child)
                                if not stat.S_ISDIR(lst.st_mode):
                                    continue
                                cres = child.resolve()
                                if cres == rt_root or cres.is_relative_to(rt_root):
                                    continue
                                safe_dirs.append(dname)
                            except OSError:
                                continue
                        dirnames[:] = safe_dirs

                        for fname in filenames:
                            fpath = dp / fname
                            try:
                                lst = os.lstat(fpath)
                                # Strictly regular files only (blocks symlinks, FIFOs, sockets, device nodes)
                                if not stat.S_ISREG(lst.st_mode):
                                    continue
                                fres = fpath.resolve()
                                if fres == rt_root or fres.is_relative_to(rt_root):
                                    continue
                                tf.add(str(fpath), arcname=f"{arc_dir}/{fname}", recursive=False)
                            except OSError:
                                continue
                        if arc_path.exists() and arc_path.stat().st_size > self._max_archive_bytes:
                            raise PayloadTooLargeError(
                                f"Prepared download archive exceeds limit ({self._max_archive_bytes} bytes)."
                            )

            st_arc = arc_path.stat()
            if st_arc.st_size > self._max_archive_bytes:
                raise PayloadTooLargeError(
                    f"Prepared download archive exceeds limit ({self._max_archive_bytes} bytes)."
                )
        except Exception:
            arc_path.unlink(missing_ok=True)
            raise

        fname = f"{targets[0].name}.tar.gz" if len(targets) == 1 else "bundle.tar.gz"
        entry = {
            "download_id": dl_id,
            "path": arc_path,
            "size": st_arc.st_size,
            "filename": fname,
            "mtime": round(st_arc.st_mtime, 3),
            "updated_mono": time.monotonic(),
        }
        with self._lock:
            self._prepared[dl_id] = entry
        return entry

    @staticmethod
    def _read_file_slice(
        file_path: Path,
        *,
        offset: int,
        length: int,
        mode: str,
        filename: str,
        download_id: str = "",
    ) -> tuple[bytes, dict[str, str]]:
        st = file_path.stat()
        total_size = st.st_size
        mtime = round(st.st_mtime, 3)
        if offset >= total_size:
            data = b""
            eof = True
        else:
            with open(file_path, "rb") as rf:
                rf.seek(offset)
                data = rf.read(length)
            eof = (offset + len(data)) >= total_size
        chunk_sha = hashlib.sha256(data).hexdigest()
        headers = {
            "Content-Type": "application/octet-stream",
            "X-Total-Size": str(total_size),
            "X-Chunk-Sha256": chunk_sha,
            "X-Chunk-Offset": str(offset),
            "X-Chunk-Length": str(len(data)),
            "X-EOF": "true" if eof else "false",
            "X-Mode": mode,
            "X-Filename": urllib.parse.quote(filename, safe=""),
            "X-File-Mtime": str(mtime),
        }
        if download_id:
            headers["X-Download-Id"] = download_id
        return data, headers

    def read_range(
        self,
        *,
        remote_path: str = "",
        remote_paths: list[str] | None = None,
        offset: int = 0,
        length: int = DEFAULT_RANGE_BYTES,
        download_id: str = "",
    ) -> tuple[bytes, dict[str, str]]:
        if not isinstance(offset, int) or offset < 0:
            raise ValueError(f"Invalid offset {offset!r}: must be >= 0.")
        if not isinstance(length, int) or length <= 0:
            raise ValueError(f"Invalid length {length!r}: must be > 0.")
        req_len = min(length, self._max_range_bytes)

        self.cleanup_stale()

        if download_id:
            did = self.validate_download_id(download_id)
            with self._lock:
                entry = self._prepared.get(did)
                if entry is None or not entry["path"].is_file():
                    raise FileNotFoundError(f"Unknown or expired download_id: {did}")
                entry["updated_mono"] = time.monotonic()
                arc_path = entry["path"]
                fname = entry["filename"]
            return self._read_file_slice(
                arc_path,
                offset=offset,
                length=req_len,
                mode="tar",
                filename=fname,
                download_id=did,
            )

        if remote_paths:
            if not isinstance(remote_paths, list):
                raise ValueError("remote_paths must be a list of path strings.")
            targets = [self.assert_readable_path(p) for p in remote_paths]
            entry = self._prepare_tar_archive(targets)
            return self._read_file_slice(
                entry["path"],
                offset=offset,
                length=req_len,
                mode="tar",
                filename=entry["filename"],
                download_id=entry["download_id"],
            )

        target = self.assert_readable_path(remote_path)
        st = target.stat()
        if stat.S_ISDIR(st.st_mode):
            entry = self._prepare_tar_archive([target])
            return self._read_file_slice(
                entry["path"],
                offset=offset,
                length=req_len,
                mode="tar",
                filename=entry["filename"],
                download_id=entry["download_id"],
            )
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refused to stream non-regular file: {target}")
        return self._read_file_slice(
            target,
            offset=offset,
            length=req_len,
            mode="file",
            filename=target.name,
        )


class WorkerState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_rpc_mono = time.monotonic()
        self.tunnel_url = ""
        self.ts_url = ""
        self.iroh_ticket = ""
        self.first_rpc_received = False
        self._ram_brake_event_mono = 0.0
        self._webhook_last_sent: dict[str, float] = {}
        self.kaggle_sdk_ready = False
        self.vault = SecretsVault()
        self.uploads = ChunkUploadManager()
        self.downloads = ChunkDownloadManager()
        self.pty_mgr = PtyManager()
        self.job_mgr = JobManager()
        self.events = EventBus()
        self.idempotency = IdempotencyRegistry()
        self.gpu_util_window: deque[float] = deque(maxlen=6)

    def touch_rpc(self) -> None:
        with self.lock:
            self.last_rpc_mono = time.monotonic()

    def idle_sec(self) -> float:
        with self.lock:
            return time.monotonic() - self.last_rpc_mono


STATE = WorkerState()


_HS1_VERSION = b"\x01"
_HS1_MAX_PT_BYTES = 16 * 1024
_HS1_LINE_RE = re.compile(r"\[kgsh-hs1\]\s+([A-Za-z0-9_-]+=*)")
_IROH_TICKET_CMD_RE = re.compile(r"connect-tcp\s+([A-Za-z0-9][A-Za-z0-9_-]{15,4096})")
_IROH_TICKET_NODE_RE = re.compile(r"\b(node[a-z2-7]{30,4096})\b")


def seal_handshake_payload(worker_token: str, payload: dict) -> str:
    """Encrypt+MAC a JSON handshake payload into `[kgsh-hs1] <urlsafe_b64>` (SHAKE256-CTR + HMAC-SHA256)."""
    if not isinstance(worker_token, str) or not worker_token:
        raise ValueError("worker_token must be a non-empty string.")
    if not isinstance(payload, dict):
        raise ValueError("Handshake payload must be a JSON object.")
    pt = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(pt) > _HS1_MAX_PT_BYTES:
        raise ValueError(f"Handshake payload exceeds {_HS1_MAX_PT_BYTES} byte cap.")
    nonce = os.urandom(16)
    tok_b = worker_token.encode("utf-8")
    enc_key = hmac.new(tok_b, b"kgsh-hs1:enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(tok_b, b"kgsh-hs1:mac:" + nonce, hashlib.sha256).digest()

    ks = bytearray()
    ctr = 0
    while len(ks) < len(pt):
        ks.extend(
            hashlib.shake_256(
                b"kgsh-hs1:ctr:" + enc_key + nonce + struct.pack(">I", ctr)
            ).digest(64)
        )
        ctr += 1
    ct = bytes(a ^ b for a, b in zip(pt, ks[: len(pt)], strict=True))
    tag = hmac.new(mac_key, b"kgsh-hs1:tag:" + _HS1_VERSION + nonce + ct, hashlib.sha256).digest()
    blob = _HS1_VERSION + nonce + ct + tag
    return f"[kgsh-hs1] {base64.urlsafe_b64encode(blob).decode('ascii')}"


def open_handshake_payload(worker_token: str, text: str) -> dict | None:
    """Verify-then-decrypt a `[kgsh-hs1] <urlsafe_b64>` line using `worker_token`."""
    if not isinstance(worker_token, str) or not worker_token:
        raise ValueError("worker_token must be a non-empty string.")
    if not isinstance(text, str) or "[kgsh-hs1]" not in text:
        return None
    tok_b = worker_token.encode("utf-8")
    for m in _HS1_LINE_RE.finditer(text):
        b64_part = m.group(1)
        pad = (-len(b64_part)) % 4
        try:
            blob = base64.urlsafe_b64decode((b64_part + ("=" * pad)).encode("ascii"))
        except Exception:
            continue
        if len(blob) < 49 or len(blob) > (1 + 16 + _HS1_MAX_PT_BYTES + 32):
            continue
        if blob[:1] != _HS1_VERSION:
            continue
        nonce = blob[1:17]
        ct = blob[17:-32]
        tag = blob[-32:]
        mac_key = hmac.new(tok_b, b"kgsh-hs1:mac:" + nonce, hashlib.sha256).digest()
        expected_tag = hmac.new(
            mac_key,
            b"kgsh-hs1:tag:" + _HS1_VERSION + nonce + ct,
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(tag, expected_tag):
            continue
        enc_key = hmac.new(tok_b, b"kgsh-hs1:enc:" + nonce, hashlib.sha256).digest()
        ks = bytearray()
        ctr = 0
        while len(ks) < len(ct):
            ks.extend(
                hashlib.shake_256(
                    b"kgsh-hs1:ctr:" + enc_key + nonce + struct.pack(">I", ctr)
                ).digest(64)
            )
            ctr += 1
        pt = bytes(a ^ b for a, b in zip(ct, ks[: len(ct)], strict=True))
        try:
            obj = json.loads(pt.decode("utf-8"))
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def emit_sealed_handshake() -> str:
    """Seal current worker endpoints into `[kgsh-hs1]` and flush immediately to stdout."""
    payload = {
        "session_id": SESSION_ID,
        "transport": str(globals().get("TRANSPORT", "cloudflare")),
        "tunnel_url": STATE.tunnel_url,
        "ts_url": STATE.ts_url,
        "iroh_ticket": STATE.iroh_ticket,
        "ts": int(time.time()),
    }
    line = seal_handshake_payload(WORKER_TOKEN, payload)
    print(line, flush=True)
    return line


def ensure_kaggle_sdk_for_publish() -> None:
    if (
        bool(globals().get("ATTACHED", False))
        or bool(globals().get("ZERO_SECRET", False))
        or not KAGGLE_SECRET
        or STATE.kaggle_sdk_ready
    ):
        return
    if KAGGLE_SECRET.startswith("KGAT_"):
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-U", "kaggle>=2.2.0", "six"],
            check=False,
        )
    STATE.kaggle_sdk_ready = True


def _with_ephemeral_kaggle_auth(fn):
    """Temporarily set Kaggle env vars inside _PUBLISH_LOCK, scrubbing them immediately afterwards."""
    if bool(globals().get("ZERO_SECRET", False)) or not KAGGLE_SECRET:
        raise PermissionError("Kaggle API credentials are disabled in zero_secret mode.")
    with _PUBLISH_LOCK:
        ensure_kaggle_sdk_for_publish()
        os.environ["KAGGLE_USERNAME"] = KAGGLE_USERNAME
        if KAGGLE_SECRET.startswith("KGAT_"):
            os.environ["KAGGLE_API_TOKEN"] = KAGGLE_SECRET
            os.environ.pop("KAGGLE_KEY", None)
        else:
            os.environ["KAGGLE_KEY"] = KAGGLE_SECRET
        try:
            return fn()
        finally:
            os.environ.pop("KAGGLE_API_TOKEN", None)
            os.environ.pop("KAGGLE_KEY", None)


def publish_state(status: str = "running") -> None:
    """Publish current endpoint via sealed `[kgsh-hs1]` (zero_secret) or private Kaggle Dataset."""
    if bool(globals().get("ATTACHED", False)):
        return
    is_zero = bool(globals().get("ZERO_SECRET", False)) or not KAGGLE_SECRET or not STATE_DATASET_REF
    if is_zero:
        if status == "running" and (STATE.tunnel_url or STATE.ts_url or STATE.iroh_ticket):
            try:
                emit_sealed_handshake()
            except Exception as exc:
                print(f"[worker] handshake seal warning: {exc}", flush=True)
        return
    try:
        ds_dir = TMP_DIR / "state_ds"
        ds_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "title": STATE_DATASET_REF.split("/")[-1],
            "id": STATE_DATASET_REF,
            "licenses": [{"name": "CC0-1.0"}],
        }
        (ds_dir / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

        state_payload = {
            "session_id": SESSION_ID,
            "status": status,
            "transport": str(globals().get("TRANSPORT", "cloudflare")),
            "tunnel_url": STATE.tunnel_url,
            "ts_url": STATE.ts_url,
            "iroh_ticket": STATE.iroh_ticket,
            "started_at": START_WALL,
            "updated_at": time.time(),
            "gpus": query_gpus(),
        }
        (ds_dir / "state.json").write_text(json.dumps(state_payload, indent=2), encoding="utf-8")

        def _do_pub() -> None:
            from kaggle.api.kaggle_api_extended import KaggleApi

            api = KaggleApi()
            api.authenticate()
            try:
                api.dataset_create_version(
                    folder=str(ds_dir),
                    version_notes=f"{status}:{SESSION_ID[:8]}",
                    quiet=True,
                    convert_to_csv=False,
                    dir_mode="skip",
                )
            except Exception:
                api.dataset_create_new(
                    folder=str(ds_dir),
                    public=False,
                    quiet=True,
                    convert_to_csv=False,
                    dir_mode="skip",
                )

        _with_ephemeral_kaggle_auth(_do_pub)
        print(f"[worker] published state ({status}) -> {STATE_DATASET_REF}", flush=True)
    except Exception as exc:
        print(f"[worker] publish_state error: {exc}", flush=True)


def iroh_supervisor() -> None:
    """Download/run `dumbpipe listen-tcp --host 127.0.0.1:<RPC_PORT>` and emit/publish its ticket."""
    if bool(globals().get("ATTACHED", False)):
        return
    dp_bin = TMP_DIR / "dumbpipe"
    default_url = (
        "https://github.com/n0-computer/dumbpipe/releases/latest/download/"
        "dumbpipe-x86_64-unknown-linux-musl.tar.gz"
    )
    dl_url = str(globals().get("DUMBPIPE_URL") or "").strip() or default_url
    if not dl_url.startswith("https://github.com/n0-computer/dumbpipe/"):
        dl_url = default_url

    while not SHUTDOWN_EVENT.is_set():
        if not dp_bin.is_file() or dp_bin.stat().st_size < 100 * 1024:
            dl_tmp = TMP_DIR / f"dumbpipe.{os.getpid()}.dl"
            ext_dir = TMP_DIR / f"dumbpipe_ext_{os.getpid()}"
            try:
                urllib.request.urlretrieve(dl_url, dl_tmp)
                if dl_url.endswith((".tar.gz", ".tgz")):
                    ext_dir.mkdir(parents=True, exist_ok=True)
                    safe_extract_tar_file(dl_tmp, ext_dir, max_bytes=128 * 1024 * 1024)
                    found = next((p for p in ext_dir.rglob("dumbpipe") if p.is_file()), None)
                    if found is None:
                        raise FileNotFoundError("dumbpipe binary not found in downloaded archive.")
                    found.chmod(0o755)
                    os.replace(found, dp_bin)
                else:
                    dl_tmp.chmod(0o755)
                    os.replace(dl_tmp, dp_bin)
            except Exception as exc:
                print(f"[worker] dumbpipe download retry warning: {exc}", flush=True)
                time.sleep(3.0)
                continue
            finally:
                dl_tmp.unlink(missing_ok=True)
                shutil.rmtree(ext_dir, ignore_errors=True)

        proc = subprocess.Popen(
            [str(dp_bin), "listen-tcp", "--host", f"127.0.0.1:{RPC_PORT}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if SHUTDOWN_EVENT.is_set():
                    break
                m = _IROH_TICKET_CMD_RE.search(line) or _IROH_TICKET_NODE_RE.search(line)
                if m:
                    ticket = m.group(1).strip()
                    if ticket and ticket != STATE.iroh_ticket:
                        STATE.iroh_ticket = ticket
                        print("[worker] iroh dumbpipe listener ready", flush=True)
                        # Always emit sealed [kgsh-hs1] for SSE discovery, and also publish_state if configured
                        if not bool(globals().get("ZERO_SECRET", False)):
                            try:
                                emit_sealed_handshake()
                            except Exception:
                                pass
                        publish_state("running")
        except Exception as exc:
            print(f"[worker] dumbpipe stream error: {exc}", flush=True)
        finally:
            if proc.poll() is None:
                proc.terminate()
        if not SHUTDOWN_EVENT.is_set():
            time.sleep(2.0)


def start_tailscale_if_configured() -> None:
    if bool(globals().get("ATTACHED", False)) or not TS_AUTHKEY:
        return
    try:
        ts_dir = TMP_DIR / "ts"
        ts_dir.mkdir(parents=True, exist_ok=True)
        tgz = ts_dir / "ts.tgz"
        urllib.request.urlretrieve(
            "https://pkgs.tailscale.com/stable/tailscale_latest_amd64.tgz",
            tgz,
        )
        subprocess.run(["tar", "-xzf", str(tgz), "-C", str(ts_dir)], check=True)
        extracted = next(ts_dir.glob("tailscale_*_amd64"))
        sock = str(TMP_DIR / "tailscaled.sock")
        state_dir = str(TMP_DIR / "ts-state")

        subprocess.Popen(
            [
                str(extracted / "tailscaled"),
                "--tun=userspace-networking",
                f"--statedir={state_dir}",
                f"--socket={sock}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(2.0)
        subprocess.run(
            [
                str(extracted / "tailscale"),
                f"--socket={sock}",
                "up",
                f"--auth-key={TS_AUTHKEY}",
                f"--hostname={TS_HOSTNAME}",
                "--accept-dns=false",
            ],
            check=True,
            timeout=30,
        )
        ip_res = subprocess.run(
            [str(extracted / "tailscale"), f"--socket={sock}", "ip", "-4"],
            capture_output=True,
            text=True,
            check=True,
        )
        ts_ip = ip_res.stdout.strip().splitlines()[0].strip()
        if ts_ip:
            STATE.ts_url = f"http://{ts_ip}:{RPC_PORT}"
            print(f"[worker] tailscale ready: {STATE.ts_url}", flush=True)
            publish_state("running")
    except Exception as exc:
        print(f"[worker] tailscale setup warning: {exc}", flush=True)


def cloudflared_supervisor() -> None:
    if bool(globals().get("ATTACHED", False)):
        return
    cf_bin = TMP_DIR / "cloudflared"
    quic_failures = 0

    while not SHUTDOWN_EVENT.is_set():
        if not cf_bin.is_file() or cf_bin.stat().st_size < 1024 * 1024:
            cf_tmp = TMP_DIR / f"cloudflared.{os.getpid()}.tmp"
            try:
                urllib.request.urlretrieve(
                    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
                    cf_tmp,
                )
                cf_tmp.chmod(0o755)
                os.replace(cf_tmp, cf_bin)
            except Exception as exc:
                cf_tmp.unlink(missing_ok=True)
                print(f"[worker] cloudflared download retry warning: {exc}", flush=True)
                time.sleep(3.0)
                continue

        # Prefer QUIC UDP edge connection; switch permanently to HTTP/2 after 2 quick QUIC failures
        use_quic = quic_failures < 2
        proto_args = ["--protocol", "quic"] if use_quic else ["--protocol", "http2"]
        proc = subprocess.Popen(
            [
                str(cf_bin),
                "tunnel",
                "--no-autoupdate",
                *proto_args,
                "--url",
                f"http://127.0.0.1:{RPC_PORT}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        t_start = time.monotonic()
        got_url = False
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if SHUTDOWN_EVENT.is_set():
                    break
                m = TRYCF_URL_RE.search(line)
                if m:
                    got_url = True
                    url = m.group(0)
                    if url != STATE.tunnel_url:
                        STATE.tunnel_url = url
                        print(f"[worker] cloudflared tunnel ready: {url}", flush=True)
                        publish_state("running")
        except Exception as exc:
            print(f"[worker] cloudflared stream error: {exc}", flush=True)
        finally:
            if proc.poll() is None:
                proc.terminate()
        if not SHUTDOWN_EVENT.is_set():
            if use_quic and (not got_url or time.monotonic() - t_start < 8.0):
                quic_failures += 1
            time.sleep(2.0)


def _assert_no_symlink_parents(dest_dir: Path, rel_name: str) -> Path:
    parts = Path(rel_name).parts
    for p in parts:
        if p in {"..", "/", "\\"} or ":" in p:
            raise ValueError(f"Blocked path traversal in archive: {rel_name}")
    cur = dest_dir
    for p in parts[:-1]:
        if p in {"", "."}:
            continue
        cur = cur / p
        if cur.is_symlink():
            raise ValueError(f"Blocked extraction through symlink directory: {cur}")
    leaf = cur / parts[-1] if parts else dest_dir
    if leaf != dest_dir and leaf.is_symlink():
        raise ValueError(f"Blocked overwrite of existing symlink: {leaf}")
    target = leaf.resolve()
    if target != dest_dir and not target.is_relative_to(dest_dir):
        raise ValueError(f"Blocked path traversal in archive: {rel_name}")
    return target


def safe_extract_tar(tar_bytes: bytes, dest_dir: Path) -> int:
    dest_dir = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        for member in tf:
            if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                continue
            _assert_no_symlink_parents(dest_dir, member.name)
            tf.extract(member, path=dest_dir, filter="data")
            count += 1
    return count


def safe_extract_tar_file(
    tar_path: Path,
    dest_dir: Path,
    max_bytes: int = 19 * 1024 * 1024 * 1024,
) -> int:
    dest_dir = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    total_extracted = 0
    with tarfile.open(tar_path, mode="r:*") as tf:
        for member in tf:
            if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                continue
            target = _assert_no_symlink_parents(dest_dir, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                count += 1
                continue
            if not member.isfile():
                continue
            if member.size < 0 or member.size > max_bytes or total_extracted + member.size > max_bytes:
                raise ValueError(f"Archive exceeds maximum safe extraction limit ({max_bytes} bytes).")
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with src, open(target, "wb") as out_f:
                while True:
                    buf = src.read(65536)
                    if not buf:
                        break
                    total_extracted += len(buf)
                    if total_extracted > max_bytes:
                        out_f.close()
                        target.unlink(missing_ok=True)
                        raise ValueError(
                            f"Archive exceeds maximum safe extraction limit ({max_bytes} bytes)."
                        )
                    out_f.write(buf)
            count += 1
    return count


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> int:
    dest_dir = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                continue
            _assert_no_symlink_parents(dest_dir, info.filename)
            zf.extract(info, path=dest_dir)
            count += 1
    return count


def _assert_writable_path(raw_path: str, *, allow_root: bool = False) -> Path:
    raw = str(raw_path or "").strip()
    if not raw:
        raise PermissionError("Empty remote path.")
    target = Path(raw).resolve()
    runtime_dir_obj = globals().get("TMP_DIR")
    runtime_root = (
        Path(runtime_dir_obj).resolve()
        if runtime_dir_obj is not None
        else Path("/tmp/kaggle_mcp_runtime").resolve()
    )
    if target == runtime_root or target.is_relative_to(runtime_root):
        raise PermissionError(f"Refused modification inside protected worker runtime dir: {target}")
    roots = [WORKING_DIR.resolve(), Path("/tmp").resolve()]
    for root in roots:
        if target == root:
            if allow_root:
                return target
            raise PermissionError(f"Refused operation on sandbox root itself: {target}")
        if target.is_relative_to(root):
            return target
    raise PermissionError(f"Path outside writable sandbox (/kaggle/working, /tmp): {target}")


def _assert_strict_writable_file(raw_path: str) -> Path:
    """Validate path inside writable sandbox AND reject leaf or intermediate symlinks."""
    raw = str(raw_path or "").strip()
    if not raw or "\x00" in raw:
        raise PermissionError("Invalid or empty remote path.")
    raw_p = Path(raw)
    if not raw_p.is_absolute():
        raw_p = Path.cwd() / raw_p
    if raw_p.is_symlink():
        raise PermissionError(f"Refused operation on symlink target: {raw_p}")
    target = _assert_writable_path(str(raw_p), allow_root=False)
    # Check lexical path components beneath matched root so intermediate symlinks cannot escape
    for root_raw in (WORKING_DIR, Path("/tmp")):
        root_res = root_raw.resolve()
        if not target.is_relative_to(root_res):
            continue
        for candidate_root in (root_raw, root_res):
            try:
                rel = raw_p.relative_to(candidate_root)
            except ValueError:
                continue
            cur = candidate_root
            for part in rel.parts:
                cur = cur / part
                if cur.is_symlink():
                    raise PermissionError(f"Refused operation through symlink path: {cur}")
            break
        break
    return target


_PATCH_LOCK_GUARD = threading.Lock()
_PATCH_PATH_LOCKS: dict[str, threading.Lock] = {}
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
MAX_PATCH_FILE_BYTES = 10 * 1024 * 1024


def _get_patch_lock(path_key: str) -> threading.Lock:
    with _PATCH_LOCK_GUARD:
        lk = _PATCH_PATH_LOCKS.get(path_key)
        if lk is None:
            lk = threading.Lock()
            _PATCH_PATH_LOCKS[path_key] = lk
        return lk


def patch_text_file(
    raw_path: str,
    old_text: str,
    new_text: str,
    expected_sha256: str,
    *,
    replace_all: bool = False,
    max_bytes: int = MAX_PATCH_FILE_BYTES,
) -> dict:
    """Atomically patch UTF-8 file under writable sandbox with mandatory SHA-256 optimistic lock."""
    if not isinstance(old_text, str) or old_text == "":
        raise ValueError("old_text must be a non-empty string.")
    if not isinstance(new_text, str):
        raise ValueError("new_text must be a string.")
    if not isinstance(expected_sha256, str) or not _SHA256_HEX_RE.fullmatch(expected_sha256.strip()):
        raise ValueError(
            "expected_sha256 is required and must be a 64-character hex SHA-256 digest."
        )
    exp_sha = expected_sha256.strip().lower()
    fp = _assert_strict_writable_file(raw_path)

    with _get_patch_lock(str(fp)):
        if not fp.exists():
            raise FileNotFoundError(f"File not found: {fp}")
        if fp.is_symlink():
            raise PermissionError(f"Refused to patch symlink target: {fp}")
        st = os.lstat(fp)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Target path is not a regular file: {fp}")
        if st.st_size > max_bytes:
            raise PayloadTooLargeError(
                f"File {fp.name} ({st.st_size} bytes) exceeds maximum patch size ({max_bytes} bytes)."
            )
        raw_bytes = fp.read_bytes()
        if len(raw_bytes) > max_bytes:
            raise PayloadTooLargeError(
                f"File {fp.name} ({len(raw_bytes)} bytes) exceeds maximum patch size ({max_bytes} bytes)."
            )
        old_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        if not hmac.compare_digest(old_sha256, exp_sha):
            raise PatchConflictError(
                f"SHA-256 conflict on {fp.name}: expected {exp_sha[:12]}..., current {old_sha256[:12]}...",
                current_sha256=old_sha256,
                expected_sha256=exp_sha,
            )
        try:
            content = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Target file is not valid UTF-8 text: {fp.name}") from exc

        count = content.count(old_text)
        if count == 0:
            raise ValueError("old_text not found in file.")
        if count > 1 and not replace_all:
            raise ValueError(
                f"old_text matched {count} times; pass replace_all=True or include more surrounding context."
            )
        updated = content.replace(old_text, new_text) if replace_all else content.replace(old_text, new_text, 1)
        replacements = count if replace_all else 1
        updated_bytes = updated.encode("utf-8")
        new_sha256 = hashlib.sha256(updated_bytes).hexdigest()

        tmp_fp = fp.parent / f".{fp.name}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with open(tmp_fp, "wb") as wf:
                wf.write(updated_bytes)
                wf.flush()
                os.fsync(wf.fileno())
            try:
                shutil.copymode(fp, tmp_fp)
            except OSError:
                pass
            os.replace(tmp_fp, fp)
        except Exception:
            tmp_fp.unlink(missing_ok=True)
            raise

    diff_preview = "".join(
        difflib.unified_diff(
            content.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{fp.name}",
            tofile=f"b/{fp.name}",
            n=2,
        )
    )[:4000]
    st_obj = globals().get("STATE")
    vault = getattr(st_obj, "vault", None) if st_obj is not None else None
    if vault is not None and diff_preview:
        diff_preview = vault.redact(diff_preview)
    return {
        "ok": True,
        "path": str(fp),
        "old_sha256": old_sha256,
        "new_sha256": new_sha256,
        "replacements": replacements,
        "diff_preview": diff_preview,
    }


def read_file_lines(
    raw_path: str,
    start_line: int = 1,
    end_line: int = 200,
    *,
    max_bytes: int = 262144,
    max_file_bytes: int = 32 * 1024 * 1024,
) -> dict:
    """Read 1-indexed inclusive line slice alongside full-file SHA-256 for atomic patching."""
    fp = ChunkDownloadManager.assert_readable_path(raw_path)
    st = fp.stat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Path is not a regular file: {fp}")
    if st.st_size > max_file_bytes:
        raise PayloadTooLargeError(
            f"File {fp.name} ({st.st_size} bytes) exceeds read_lines size cap ({max_file_bytes} bytes)."
        )
    raw = fp.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8", errors="replace")
    try:
        log_dir = globals().get("LOG_DIR")
        st_obj = globals().get("STATE")
        vault = getattr(st_obj, "vault", None) if st_obj is not None else None
        if log_dir is not None and vault is not None and fp.resolve().is_relative_to(Path(log_dir).resolve()):
            text = vault.redact(text)
    except Exception:
        pass
    lines = text.splitlines()
    total_lines = len(lines)
    s_line = max(1, int(start_line))
    e_line = max(s_line, int(end_line))
    if total_lines == 0 or s_line > total_lines:
        return {
            "path": str(fp),
            "content": "",
            "sha256": sha256,
            "total_lines": total_lines,
            "start_line": s_line,
            "end_line": 0,
            "truncated": False,
        }
    actual_end = min(e_line, total_lines)
    joined = "\n".join(lines[s_line - 1 : actual_end])
    byte_truncated = len(joined) > max_bytes
    if byte_truncated:
        joined = joined[:max_bytes]
    return {
        "path": str(fp),
        "content": joined,
        "sha256": sha256,
        "total_lines": total_lines,
        "start_line": s_line,
        "end_line": actual_end,
        "truncated": byte_truncated or (actual_end < total_lines),
    }


def build_remote_manifest(
    raw_path: str = "",
    *,
    max_entries: int = 5000,
    max_sec: float = 5.0,
    max_file_hash_bytes: int = 16 * 1024 * 1024,
    max_total_hash_bytes: int = 128 * 1024 * 1024,
) -> dict:
    """Walk writable directory skipping symlinks/caches and return bounded `{root, files, truncated}`."""
    target_str = str(raw_path or "").strip() or str(WORKING_DIR)
    root = _assert_writable_path(target_str, allow_root=True)
    if not root.exists():
        return {"root": str(root), "files": {}, "truncated": False}
    if not root.is_dir():
        raise ValueError(f"Manifest target is not a directory: {root}")

    entry_cap = max(1, min(50000, int(max_entries)))
    deadline = time.monotonic() + max(0.2, min(15.0, float(max_sec)))
    rt_root = ChunkDownloadManager._runtime_root()
    skip_dirs = {
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }

    files: dict[str, dict] = {}
    truncated = False
    total_hashed = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        safe_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in skip_dirs:
                continue
            child = dp / dname
            try:
                if child.is_symlink():
                    continue
                cres = child.resolve()
                if cres == rt_root or cres.is_relative_to(rt_root):
                    continue
                safe_dirs.append(dname)
            except OSError:
                continue
        dirnames[:] = safe_dirs

        for fname in sorted(filenames):
            if len(files) >= entry_cap or time.monotonic() >= deadline:
                truncated = True
                break
            fpath = dp / fname
            try:
                if fpath.is_symlink():
                    continue
                lst = os.lstat(fpath)
                if not stat.S_ISREG(lst.st_mode):
                    continue
                fres = fpath.resolve()
                if fres == rt_root or fres.is_relative_to(rt_root):
                    continue
                sha = ""
                if lst.st_size <= max_file_hash_bytes and (total_hashed + lst.st_size) <= max_total_hash_bytes:
                    h = hashlib.sha256()
                    with open(fpath, "rb") as rf:
                        while True:
                            chunk = rf.read(65536)
                            if not chunk:
                                break
                            h.update(chunk)
                    sha = h.hexdigest()
                    total_hashed += lst.st_size
                rel_posix = fpath.relative_to(root).as_posix()
                files[rel_posix] = {
                    "size": lst.st_size,
                    "mtime": round(lst.st_mtime, 3),
                    "sha256": sha,
                }
            except OSError:
                continue
        if truncated:
            break

    return {"root": str(root), "files": files, "truncated": truncated}


def clean_worker_cache(
    *,
    max_log_age_sec: float = 3600.0,
    clear_old_logs: bool = True,
) -> dict:
    """Safely clear `/tmp/kgsh_cache` (never following symlinks) and old finished job logs."""
    cache_dir = Path(globals().get("CACHE_DIR", Path("/tmp/kgsh_cache")))
    rt_root = ChunkDownloadManager._runtime_root()
    freed_bytes = 0
    removed_entries = 0
    cleaned_logs = 0

    def _safe_remove_tree_no_symlinks(path_obj: Path) -> tuple[int, int]:
        """Recursively remove files/dirs without ever following a symlink."""
        b_freed = 0
        n_rem = 0
        try:
            lst = os.lstat(path_obj)
        except OSError:
            return 0, 0
        if stat.S_ISLNK(lst.st_mode):
            try:
                path_obj.unlink()
                return 0, 1
            except OSError:
                return 0, 0
        if stat.S_ISDIR(lst.st_mode):
            try:
                children = list(path_obj.iterdir())
            except OSError:
                children = []
            for ch in children:
                cb, cn = _safe_remove_tree_no_symlinks(ch)
                b_freed += cb
                n_rem += cn
            try:
                path_obj.rmdir()
                n_rem += 1
            except OSError:
                pass
            return b_freed, n_rem
        try:
            sz = lst.st_size
            path_obj.unlink()
            return sz, 1
        except OSError:
            return 0, 0

    if cache_dir.exists() and not cache_dir.is_symlink():
        c_res = cache_dir.resolve()
        if c_res != rt_root and not c_res.is_relative_to(rt_root):
            try:
                top_items = list(cache_dir.iterdir())
            except OSError:
                top_items = []
            for item in top_items:
                fb, nr = _safe_remove_tree_no_symlinks(item)
                freed_bytes += fb
                removed_entries += nr
    for sub in ("pip", "hf", "torch"):
        try:
            (cache_dir / sub).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    st_obj = globals().get("STATE")
    if clear_old_logs:
        log_dir = Path(globals().get("LOG_DIR", WORKING_DIR / "mcp_logs"))
        active_logs: set[Path] = set()
        if st_obj is not None and hasattr(st_obj, "job_mgr"):
            active_logs = st_obj.job_mgr.active_log_paths()
        now_wall = time.time()
        age_threshold = max(0.0, float(max_log_age_sec))
        if log_dir.is_dir() and not log_dir.is_symlink():
            for fp in list(log_dir.glob("job_*.log")):
                try:
                    if fp.is_symlink():
                        continue
                    fres = fp.resolve()
                    if fres in active_logs:
                        continue
                    lst = os.lstat(fp)
                    if not stat.S_ISREG(lst.st_mode):
                        continue
                    if (now_wall - lst.st_mtime) >= age_threshold:
                        sz = lst.st_size
                        fp.unlink()
                        freed_bytes += sz
                        cleaned_logs += 1
                except OSError:
                    continue

    if st_obj is not None:
        try:
            st_obj.uploads.cleanup_stale()
            st_obj.downloads.cleanup_stale()
        except Exception:
            pass

    return {
        "ok": True,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "removed_entries": removed_entries,
        "cleaned_logs": cleaned_logs,
        "cache_dir": str(cache_dir),
    }


_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_PREFIX = ipaddress.ip_network("64:ff9b:1::/48")
_CGNAT_PREFIX = ipaddress.ip_network("100.64.0.0/10")
_DNS_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_NUMERIC_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")
_BLOCKED_EXACT_HOSTS = frozenset(
    {
        "localhost",
        "metadata",
        "metadata.goog",
        "metadata.google.internal",
        "instance-data",
    }
)
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".arpa",
    ".home.arpa",
    ".localdomain",
    ".metadata.goog",
)


def _is_public_ip(ip_str: str) -> bool:
    """Return True strictly for globally routable public IPs (blocks private/loopback/CGNAT/NAT64/mapped)."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public_ip(str(ip.ipv4_mapped))
        if ip in _NAT64_PREFIX or ip in _NAT64_LOCAL_PREFIX:
            return False
        if ip.sixtofour is not None and not _is_public_ip(str(ip.sixtofour)):
            return False
        if ip.teredo is not None and (
            not _is_public_ip(str(ip.teredo[0])) or not _is_public_ip(str(ip.teredo[1]))
        ):
            return False
    elif isinstance(ip, ipaddress.IPv4Address):
        if ip in _CGNAT_PREFIX:
            return False
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        )
    )


def _resolve_and_pin_https_url(
    url: str,
    *,
    allowed_host_check=None,
) -> tuple[str, str, int, str]:
    """Validate an HTTPS URL, verify ALL resolved IPs are public, and return (host, pinned_ip, 443, target)."""
    if not isinstance(url, str) or not url.strip():
        raise PermissionError("URL must be a non-empty HTTPS string.")
    clean = url.strip()
    if any(ch in clean for ch in ("\r", "\n", "\x00", " ", "\t", "\\")) or any(
        ord(c) < 0x20 or ord(c) == 0x7F for c in clean
    ):
        raise PermissionError("URL contains forbidden whitespace, backslash, or control characters.")
    try:
        parsed = urllib.parse.urlsplit(clean)
        port = parsed.port
    except ValueError as exc:
        raise PermissionError("Malformed HTTPS URL or invalid port.") from exc
    if parsed.scheme.lower() != "https":
        raise PermissionError("Only https:// URLs are permitted.")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise PermissionError("URL credentials/userinfo are not permitted.")
    if port not in (None, 443):
        raise PermissionError("Only HTTPS port 443 is permitted.")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or not _DNS_HOST_RE.fullmatch(host):
        raise PermissionError("Invalid HTTPS hostname (must be a multi-label DNS name).")
    labels = host.split(".")
    if all(_NUMERIC_LABEL_RE.fullmatch(lbl) for lbl in labels) or _NUMERIC_LABEL_RE.fullmatch(labels[-1]):
        raise PermissionError("Numeric/octal/hex IP-like hostnames are not permitted.")
    try:
        ipaddress.ip_address(host)
        raise PermissionError("Raw IP literal URLs are not permitted.")
    except ValueError:
        pass
    if host in _BLOCKED_EXACT_HOSTS or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise PermissionError("Local/internal/metadata hostnames are not permitted.")
    if allowed_host_check is not None and not allowed_host_check(host):
        raise PermissionError(f"Hostname is not in allowed domain set: {host}")

    try:
        addr_infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise PermissionError(f"DNS resolution failed for host {host}") from exc
    resolved_ips: list[str] = []
    for info in addr_infos:
        ip_s = str(info[4][0]).split("%", 1)[0]
        if ip_s not in resolved_ips:
            resolved_ips.append(ip_s)
    if not resolved_ips:
        raise PermissionError(f"No IP addresses resolved for host {host}")
    for ip_s in resolved_ips:
        if not _is_public_ip(ip_s):
            raise PermissionError("Refused non-public IP address (SSRF protection).")

    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    return host, resolved_ips[0], 443, target


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinning TCP connect to a pre-verified IP while validating TLS SNI for `sni_host`."""

    def __init__(
        self,
        pinned_ip: str,
        sni_host: str,
        port: int = 443,
        *,
        timeout: float = 30.0,
        context: ssl.SSLContext | None = None,
    ) -> None:
        self._pinned_ip = pinned_ip
        self._sni_host = sni_host
        ctx = context or ssl.create_default_context()
        super().__init__(sni_host, port=port, timeout=timeout, context=ctx)

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_host)


def _is_allowed_gcs_host(host: str) -> bool:
    return host == "storage.googleapis.com" or host.endswith(".googleapis.com")


def stream_file_to_gcs(
    raw_path: str,
    create_url: str,
    *,
    content_type: str = "application/octet-stream",
    timeout: float = 120.0,
) -> dict:
    """Stream a sandbox file directly from disk to a verified presigned GCS URL (zero RAM buffer, no redirects)."""
    fp = _assert_strict_writable_file(raw_path)

    ct = str(content_type or "application/octet-stream").strip()
    if any(ch in ct for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid content_type header.")

    host, pinned_ip, port, target = _resolve_and_pin_https_url(
        create_url,
        allowed_host_check=_is_allowed_gcs_host,
    )

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(fp, open_flags)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Remote path not found: {fp}") from exc
    except OSError as exc:
        if exc.errno == getattr(errno, "ELOOP", -1):
            raise PermissionError(f"Refused to open symlink target: {fp}") from exc
        raise

    hasher = hashlib.sha256()
    bytes_sent = 0
    conn_cls = globals().get("_PinnedHTTPSConnection", _PinnedHTTPSConnection)
    conn = None
    with os.fdopen(fd, "rb") as rf:
        st_fd = os.fstat(rf.fileno())
        if not stat.S_ISREG(st_fd.st_mode):
            raise ValueError(f"Remote path is not a regular file: {fp}")
        file_size = int(st_fd.st_size)

        conn = conn_cls(pinned_ip, host, port, timeout=max(5.0, min(300.0, float(timeout))))
        try:
            conn.putrequest("PUT", target, skip_host=True)
            conn.putheader("Host", host)
            conn.putheader("Content-Length", str(file_size))
            conn.putheader("Content-Type", ct)
            conn.putheader("Connection", "close")
            conn.endheaders()
            remaining = file_size
            while remaining > 0:
                chunk = rf.read(min(262144, remaining))
                if not chunk:
                    raise RuntimeError("Source file shrank mid-upload during GCS stream.")
                hasher.update(chunk)
                conn.send(chunk)
                bytes_sent += len(chunk)
                remaining -= len(chunk)
            resp = conn.getresponse()
            resp.read(1024)
            status_code = int(resp.status)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    if 300 <= status_code < 400:
        raise PermissionError(
            f"Refused HTTP {status_code} redirect from presigned GCS upload endpoint (host={host})."
        )
    if not (200 <= status_code < 300):
        raise RuntimeError(f"GCS upload failed with HTTP {status_code} (host={host}).")
    return {
        "ok": True,
        "remote_path": str(fp),
        "bytes_uploaded": bytes_sent,
        "sha256": hasher.hexdigest(),
        "status_code": status_code,
    }


_FORWARD_PROXY_SEM = threading.BoundedSemaphore(16)
_FORWARD_ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
    }
)
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
MAX_FORWARD_BODY_BYTES = 16 * 1024 * 1024


def proxy_loopback_http(
    port: int,
    method: str,
    path: str,
    headers: dict | None = None,
    body_b64: str = "",
    *,
    timeout: float = 30.0,
) -> dict:
    """Strictly proxy a single HTTP request to `127.0.0.1:<port>` with SSRF, CRLF, concurrency & size guards."""
    rpc_port = int(globals().get("RPC_PORT", 8765))
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError(f"Invalid port: {port!r}")
    if not (1024 <= port <= 65535) or port == rpc_port:
        raise PermissionError(
            f"Refused forward proxy to disallowed port {port} (must be 1024..65535 and != {rpc_port})."
        )
    method_clean = str(method or "GET").strip().upper()
    if method_clean not in _FORWARD_ALLOWED_METHODS:
        raise ValueError(f"Unsupported HTTP method for forward proxy: {method!r}")

    req_path = str(path if path is not None else "/")
    if (
        not req_path.startswith("/")
        or req_path.startswith("//")
        or len(req_path) > 8192
        or any(ch in req_path for ch in (" ", "\t", "\r", "\n", "\x00"))
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in req_path)
    ):
        raise ValueError("Invalid forward proxy request path.")

    if headers is not None and not isinstance(headers, dict):
        raise ValueError("headers must be a JSON object.")
    conn_listed: set[str] = set()
    for hk, hv in (headers or {}).items():
        if not isinstance(hk, str) or not isinstance(hv, str):
            raise ValueError("Header names and values must be strings.")
        if not _HEADER_NAME_RE.fullmatch(hk):
            raise ValueError(f"Invalid HTTP header name: {hk!r}")
        if any(ch in hv for ch in ("\r", "\n", "\x00")) or any(
            ord(c) < 0x20 or ord(c) == 0x7F for c in hv
        ):
            raise ValueError(f"Forbidden control character in header {hk!r}.")
        if hk.lower() == "connection":
            for tok in hv.split(","):
                t = tok.strip().lower()
                if t:
                    conn_listed.add(t)

    clean_req_headers: dict[str, str] = {}
    for hk, hv in (headers or {}).items():
        low = hk.lower()
        if low in _HOP_BY_HOP_HEADERS or low in conn_listed or low == "content-length":
            continue
        clean_req_headers[hk] = hv
    clean_req_headers["Host"] = f"127.0.0.1:{port}"
    clean_req_headers["Connection"] = "close"

    raw_body = b""
    if body_b64:
        if not isinstance(body_b64, str):
            raise ValueError("body_b64 must be a base64 string.")
        max_b64_len = ((MAX_FORWARD_BODY_BYTES * 4) // 3) + 16
        if len(body_b64) > max_b64_len:
            raise PayloadTooLargeError(
                f"Forward request body exceeds maximum limit ({MAX_FORWARD_BODY_BYTES} bytes)."
            )
        try:
            raw_body = base64.b64decode(body_b64.encode("ascii"), validate=True)
        except Exception as exc:
            raise ValueError("Invalid base64 encoding in body_b64.") from exc
        if len(raw_body) > MAX_FORWARD_BODY_BYTES:
            raise PayloadTooLargeError(
                f"Forward request body exceeds maximum limit ({MAX_FORWARD_BODY_BYTES} bytes)."
            )
    if raw_body:
        clean_req_headers["Content-Length"] = str(len(raw_body))

    sem = globals().get("_FORWARD_PROXY_SEM", _FORWARD_PROXY_SEM)
    if not sem.acquire(timeout=0.5):
        raise TooManyRequestsError("Forward proxy concurrency limit (16) reached.")
    try:
        conn = http.client.HTTPConnection(
            "127.0.0.1",
            port,
            timeout=max(1.0, min(60.0, float(timeout))),
        )
        try:
            conn.request(method_clean, req_path, body=raw_body or None, headers=clean_req_headers)
            resp = conn.getresponse()
            resp_conn_listed: set[str] = set()
            raw_resp_hdrs = resp.getheaders()
            for hk, hv in raw_resp_hdrs:
                if hk.lower() == "connection":
                    for tok in hv.split(","):
                        t = tok.strip().lower()
                        if t:
                            resp_conn_listed.add(t)

            resp_headers_list: list[list[str]] = []
            resp_headers_dict: dict[str, str] = {}
            for hk, hv in raw_resp_hdrs:
                low = hk.lower()
                if low in _HOP_BY_HOP_HEADERS or low in resp_conn_listed:
                    continue
                if any(ch in hk or ch in hv for ch in ("\r", "\n", "\x00")):
                    continue
                resp_headers_list.append([hk, hv])
                if hk in resp_headers_dict and low != "set-cookie":
                    resp_headers_dict[hk] = f"{resp_headers_dict[hk]}, {hv}"
                else:
                    resp_headers_dict[hk] = hv

            resp_buf = bytearray()
            if method_clean != "HEAD":
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if len(resp_buf) + len(chunk) > MAX_FORWARD_BODY_BYTES:
                        raise PayloadTooLargeError(
                            f"Proxied response exceeds maximum size ({MAX_FORWARD_BODY_BYTES} bytes)."
                        )
                    resp_buf.extend(chunk)
            status_code = int(resp.status)
        except (OSError, http.client.HTTPException) as exc:
            err_msg = f"Loopback upstream 127.0.0.1:{port} unreachable ({type(exc).__name__})."
            return {
                "ok": False,
                "status": 502,
                "headers": {"Content-Type": "text/plain; charset=utf-8"},
                "headers_list": [["Content-Type", "text/plain; charset=utf-8"]],
                "body_b64": base64.b64encode(err_msg.encode("utf-8")).decode("ascii"),
            }
        finally:
            try:
                conn.close()
            except Exception:
                pass
    finally:
        sem.release()

    return {
        "ok": True,
        "status": status_code,
        "headers": resp_headers_dict,
        "headers_list": resp_headers_list,
        "body_b64": base64.b64encode(bytes(resp_buf)).decode("ascii") if resp_buf else "",
    }


def dispatch_webhook_if_configured(
    code: str,
    payload: dict,
    *,
    cooldown_sec: float = 300.0,
) -> bool:
    """Optionally send a JSON alert to `KGSH_WEBHOOK_URL` from SecretsVault (strict HTTPS public host, never logged)."""
    st_obj = globals().get("STATE")
    if st_obj is None:
        return False
    vault = getattr(st_obj, "vault", None)
    if vault is None:
        return False
    webhook_url = vault.snapshot().get("KGSH_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return False

    now_mono = time.monotonic()
    with st_obj.lock:
        last_map = getattr(st_obj, "_webhook_last_sent", None)
        if last_map is None:
            last_map = {}
            st_obj._webhook_last_sent = last_map
        last_t = float(last_map.get(code, 0.0))
        if last_t > 0.0 and (now_mono - last_t) < max(1.0, float(cooldown_sec)):
            return False

    try:
        host, pinned_ip, port, target = _resolve_and_pin_https_url(webhook_url)
    except Exception:
        return False

    with st_obj.lock:
        st_obj._webhook_last_sent[code] = now_mono

    body_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    conn_cls = globals().get("_PinnedHTTPSConnection", _PinnedHTTPSConnection)

    def _send_bg() -> None:
        conn = None
        try:
            conn = conn_cls(pinned_ip, host, port, timeout=5.0)
            conn.putrequest("POST", target, skip_host=True)
            conn.putheader("Host", host)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body_bytes)))
            conn.putheader("Connection", "close")
            conn.endheaders()
            conn.send(body_bytes)
            resp = conn.getresponse()
            resp.read(256)
        except Exception:
            # Never log webhook_url or exception details that could contain it
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    threading.Thread(target=_send_bg, daemon=True).start()
    return True


def evaluate_telemetry_and_brake(
    cgroup_ram_pct: float,
    disk_working_pct: float,
    *,
    event_cooldown_sec: float = 60.0,
    webhook_cooldown_sec: float = 300.0,
) -> dict | None:
    """Evaluate RAM/disk pressure, trigger 88% RAM brake event/webhook, and return active diagnostic."""
    ram_pct = float(cgroup_ram_pct) if math.isfinite(float(cgroup_ram_pct)) else 0.0
    disk_pct = float(disk_working_pct) if math.isfinite(float(disk_working_pct)) else 0.0
    st_obj = globals().get("STATE")

    if ram_pct >= 88.0:
        sev = "critical" if ram_pct >= 95.0 else "warning"
        msg = (
            f"Host cgroup RAM at {ram_pct:.1f}% (>=88% brake threshold). "
            "Save checkpoints or reduce worker/RAM usage to avoid SIGKILL OOM."
        )
        diag_ram = {"code": "RAM_BRAKE_WARNING", "severity": sev, "message": msg}
        if st_obj is not None:
            now_mono = time.monotonic()
            emit_ev = False
            with st_obj.lock:
                last_ev = float(getattr(st_obj, "_ram_brake_event_mono", 0.0))
                if last_ev <= 0.0 or (now_mono - last_ev) >= max(1.0, float(event_cooldown_sec)):
                    st_obj._ram_brake_event_mono = now_mono
                    emit_ev = True
            if emit_ev and hasattr(st_obj, "events"):
                st_obj.events.push(
                    caller="worker",
                    kind="ram_brake",
                    summary=f"RAM_BRAKE_WARNING: cgroup RAM {ram_pct:.1f}% (>=88%)",
                    detail=msg,
                )
            dispatch_fn = globals().get("dispatch_webhook_if_configured")
            if callable(dispatch_fn):
                dispatch_fn(
                    "RAM_BRAKE_WARNING",
                    {
                        "event": "RAM_BRAKE_WARNING",
                        "content": f"[kgsh] RAM_BRAKE_WARNING ({ram_pct:.1f}%) on session {globals().get('SESSION_ID', '')}",
                        "text": f"[kgsh] RAM_BRAKE_WARNING ({ram_pct:.1f}%) on session {globals().get('SESSION_ID', '')}",
                        "session_id": str(globals().get("SESSION_ID", "")),
                        "cgroup_ram_pct": ram_pct,
                        "disk_working_pct": disk_pct,
                        "diagnostics": diag_ram,
                        "ts": int(time.time()),
                    },
                    cooldown_sec=webhook_cooldown_sec,
                )
        if disk_pct < 98.0:
            return diag_ram

    if disk_pct >= 98.0:
        return {
            "code": "WORKING_DISK_FULL",
            "severity": "critical",
            "message": (
                f"/kaggle/working disk critically full ({disk_pct:.1f}%). "
                "Run `kgsh clean` or remove large files immediately."
            ),
        }
    if disk_pct >= 85.0:
        return {
            "code": "DISK_HIGH_WARNING",
            "severity": "warning",
            "message": (
                f"/kaggle/working disk usage at {disk_pct:.1f}% (>=85%). "
                "Run `kgsh clean` or prune old checkpoints."
            ),
        }
    if st_obj is not None and hasattr(st_obj, "job_mgr") and hasattr(st_obj.job_mgr, "latest_failure_diagnostic"):
        return st_obj.job_mgr.latest_failure_diagnostic()
    return None


def compute_disk_usage(root_path: Path, max_sec: float = 3.0, max_entries: int = 20000) -> dict:
    root_path = root_path.resolve()
    if not root_path.exists():
        raise FileNotFoundError(f"Path not found: {root_path}")
    if root_path.is_file():
        sz = root_path.stat().st_size
        return {
            "path": str(root_path),
            "total_bytes": sz,
            "partial": False,
            "scanned_entries": 1,
            "children": [
                {
                    "name": root_path.name,
                    "path": str(root_path),
                    "is_dir": False,
                    "size_bytes": sz,
                    "pct": 100.0,
                }
            ],
        }

    deadline = time.monotonic() + max(0.2, min(10.0, float(max_sec)))
    budget_left = [max(100, int(max_entries))]
    partial = [False]

    def _dir_size(path_obj: Path) -> int:
        total = 0
        stack = [path_obj]
        while stack:
            if time.monotonic() >= deadline or budget_left[0] <= 0:
                partial[0] = True
                break
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        budget_left[0] -= 1
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            else:
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
                        if budget_left[0] <= 0 or time.monotonic() >= deadline:
                            partial[0] = True
                            break
            except OSError:
                continue
        return total

    children: list[dict] = []
    try:
        with os.scandir(root_path) as it:
            top_entries = list(it)
    except OSError:
        top_entries = []

    for entry in top_entries:
        if time.monotonic() >= deadline or budget_left[0] <= 0:
            partial[0] = True
            break
        budget_left[0] -= 1
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
            sz = _dir_size(Path(entry.path)) if is_dir else entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        children.append(
            {
                "name": entry.name,
                "path": str(Path(entry.path)),
                "is_dir": is_dir,
                "size_bytes": sz,
                "pct": 0.0,
            }
        )

    children.sort(key=lambda c: c["size_bytes"], reverse=True)
    total_bytes = sum(c["size_bytes"] for c in children)
    denom = max(1, total_bytes)
    for c in children:
        c["pct"] = round((c["size_bytes"] / denom) * 100.0, 1)

    return {
        "path": str(root_path),
        "total_bytes": total_bytes,
        "partial": partial[0],
        "scanned_entries": max(100, int(max_entries)) - max(0, budget_left[0]),
        "children": children[:100],
    }


def inspect_remote_file(fp: Path) -> dict:
    fp = fp.resolve()
    if not fp.is_file():
        raise FileNotFoundError(f"File not found: {fp}")
    size = fp.stat().st_size
    lower = fp.name.lower()
    ext = fp.suffix.lower()

    if ext in {".csv", ".tsv"}:
        delim = "\t" if ext == ".tsv" else ","
        columns: list[str] = []
        rows: list[list[str]] = []
        row_count = 0
        estimated = False
        with open(fp, encoding="utf-8", errors="replace", newline="") as cf:
            reader = csv.reader(cf, delimiter=delim)
            try:
                columns = [str(c) for c in next(reader)]
            except StopIteration:
                columns = []
            for r in reader:
                row_count += 1
                if len(rows) < 25:
                    rows.append([str(v) for v in r[:40]])
                if size > 15 * 1024 * 1024 and row_count >= 2000:
                    pos = cf.buffer.tell() if hasattr(cf, "buffer") else 0
                    if pos > 0:
                        row_count = int((row_count / pos) * size)
                    estimated = True
                    break
        return {
            "path": str(fp),
            "kind": "table",
            "format": ext.lstrip("."),
            "size_bytes": size,
            "columns": columns[:40],
            "rows": rows,
            "row_count": row_count,
            "estimated": estimated,
        }

    if ext == ".parquet":
        try:
            import pyarrow.parquet as pq  # type: ignore

            pf = pq.ParquetFile(fp)
            row_count = pf.metadata.num_rows
            columns = list(pf.schema_arrow.names)[:40]
            rows: list[list[str]] = []
            batch = next(pf.iter_batches(batch_size=25, columns=columns or None), None)
            if batch is not None:
                py_dict = batch.to_pydict()
                n_rows = len(next(iter(py_dict.values()), []))
                for idx in range(min(25, n_rows)):
                    rows.append([str(py_dict[col][idx]) for col in columns])
            return {
                "path": str(fp),
                "kind": "table",
                "format": "parquet",
                "size_bytes": size,
                "columns": columns,
                "rows": rows,
                "row_count": row_count,
                "estimated": False,
            }
        except ImportError:
            pass
        if size < 50 * 1024 * 1024:
            try:
                import pandas as pd  # type: ignore

                df = pd.read_parquet(fp)
                columns = [str(c) for c in list(df.columns)[:40]]
                rows = [[str(v) for v in row] for row in df[columns].head(25).values.tolist()]
                return {
                    "path": str(fp),
                    "kind": "table",
                    "format": "parquet",
                    "size_bytes": size,
                    "columns": columns,
                    "rows": rows,
                    "row_count": len(df),
                    "estimated": False,
                }
            except Exception as exc:
                return {
                    "path": str(fp),
                    "kind": "binary_info",
                    "format": "parquet",
                    "size_bytes": size,
                    "note": f"Parquet preview unavailable: {exc}",
                }
        return {
            "path": str(fp),
            "kind": "binary_info",
            "format": "parquet",
            "size_bytes": size,
            "note": "pyarrow not installed and file >= 50 MB; skipped full read.",
        }

    if ext == ".zip":
        entries: list[dict] = []
        with zipfile.ZipFile(fp, "r") as zf:
            infos = zf.infolist()
            for info in infos[:200]:
                entries.append(
                    {
                        "name": info.filename,
                        "size_bytes": info.file_size,
                        "is_dir": info.is_dir(),
                    }
                )
            total_entries = len(infos)
        return {
            "path": str(fp),
            "kind": "archive",
            "format": "zip",
            "size_bytes": size,
            "total_entries": total_entries,
            "truncated": total_entries > 200,
            "entries": entries,
        }

    if lower.endswith((".tar.gz", ".tgz", ".tar")):
        entries = []
        total_entries = 0
        with tarfile.open(fp, "r:*") as tf:
            for member in tf:
                total_entries += 1
                if len(entries) < 200:
                    entries.append(
                        {
                            "name": member.name,
                            "size_bytes": member.size,
                            "is_dir": member.isdir(),
                        }
                    )
        return {
            "path": str(fp),
            "kind": "archive",
            "format": "tar",
            "size_bytes": size,
            "total_entries": total_entries,
            "truncated": total_entries > 200,
            "entries": entries,
        }

    if ext == ".safetensors":
        with open(fp, "rb") as sf:
            len_raw = sf.read(8)
            if len(len_raw) < 8:
                raise ValueError("Invalid safetensors file (<8 bytes).")
            header_len = struct.unpack("<Q", len_raw)[0]
            if header_len > 4 * 1024 * 1024:
                return {
                    "path": str(fp),
                    "kind": "binary_info",
                    "format": "safetensors",
                    "size_bytes": size,
                    "note": f"Header size {header_len} bytes exceeds 4 MB cap.",
                }
            header = json.loads(sf.read(header_len).decode("utf-8"))
        meta = header.get("__metadata__", {}) if isinstance(header, dict) else {}
        tensors: list[dict] = []
        all_keys = [k for k in header.keys() if k != "__metadata__"] if isinstance(header, dict) else []
        for k in all_keys[:400]:
            info = header[k]
            if isinstance(info, dict):
                tensors.append(
                    {
                        "name": k,
                        "dtype": info.get("dtype", "?"),
                        "shape": info.get("shape", []),
                    }
                )
        return {
            "path": str(fp),
            "kind": "tensors",
            "format": "safetensors",
            "size_bytes": size,
            "total_tensors": len(all_keys),
            "truncated": len(all_keys) > 400,
            "metadata": meta,
            "tensors": tensors,
        }

    if ext in {".pt", ".pth", ".bin"}:
        if zipfile.is_zipfile(fp):
            entries = []
            with zipfile.ZipFile(fp, "r") as zf:
                infos = zf.infolist()
                for info in infos[:200]:
                    entries.append(
                        {
                            "name": info.filename,
                            "size_bytes": info.file_size,
                            "is_dir": info.is_dir(),
                        }
                    )
                total_entries = len(infos)
            return {
                "path": str(fp),
                "kind": "archive",
                "format": "pytorch_zip",
                "size_bytes": size,
                "total_entries": total_entries,
                "truncated": total_entries > 200,
                "entries": entries,
            }
        return {
            "path": str(fp),
            "kind": "binary_info",
            "format": ext.lstrip("."),
            "size_bytes": size,
            "note": (
                "Legacy/raw binary checkpoint (non-zip). "
                "torch.load skipped automatically for memory/pickle safety."
            ),
        }

    return {
        "path": str(fp),
        "kind": "binary_info",
        "format": ext.lstrip(".") or "file",
        "size_bytes": size,
        "note": "No structured inspector for this extension.",
    }


def build_tar_bytes(target_path: Path) -> bytes:
    target_path = target_path.resolve()
    if not target_path.exists():
        raise FileNotFoundError(f"Remote path not found: {target_path}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(str(target_path), arcname=target_path.name)
    return buf.getvalue()


class FastHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class WorkerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Enable TCP_NODELAY immediately on every accepted socket (cuts 40-200ms Nagle stalls)
    disable_nagle_algorithm = True

    def log_message(self, fmt: str, *args) -> None:
        return

    def _send_json(self, code: int, data: dict) -> None:
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        use_gzip = (
            not bool(globals().get("ATTACHED", False))
            and len(body) >= 512
            and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        )
        if use_gzip:
            body = gzip.compress(body, compresslevel=4)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        if self.close_connection:
            # RFC 9112 graceful teardown: half-close write side and briefly drain bounded unread bytes
            # so the OS TCP stack sends FIN instead of RST wiping the 4xx/413 response.
            try:
                self.connection.shutdown(1)
            except OSError:
                pass
            try:
                self.connection.settimeout(0.15)
                drained = 0
                while drained < 65536:
                    chunk = self.connection.recv(8192)
                    if not chunk:
                        break
                    drained += len(chunk)
            except OSError:
                pass

    @staticmethod
    def _redact(text: str) -> str:
        st = globals().get("STATE")
        vault = getattr(st, "vault", None) if st is not None else None
        if vault is not None and text:
            return vault.redact(text)
        return text

    def _read_exact_body(self, max_bytes: int) -> bytes:
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if raw_len == "":
            length = 0
        else:
            try:
                length = int(raw_len)
            except ValueError as exc:
                self.close_connection = True
                raise ValueError(f"Invalid Content-Length header: {raw_len!r}") from exc
        if length < 0:
            self.close_connection = True
            raise ValueError(f"Negative Content-Length header: {length}")
        if length > max_bytes:
            self.close_connection = True
            raise PayloadTooLargeError(
                f"Request body {length} bytes exceeds maximum allowed ({max_bytes} bytes)."
            )
        if length == 0:
            return b""
        buf = bytearray()
        remaining = length
        while remaining > 0:
            part = self.rfile.read(min(65536, remaining))
            if not part:
                self.close_connection = True
                raise ValueError(f"Incomplete request body: expected {length} bytes, got {len(buf)}.")
            buf.extend(part)
            remaining -= len(part)
        return bytes(buf)

    def _check_auth(self, touch_idle: bool = True) -> bool:
        auth = self.headers.get("Authorization", "")
        expected = f"Bearer {WORKER_TOKEN}"
        if not hmac.compare_digest(auth, expected):
            self._send_json(401, {"error": "Unauthorized"})
            return False
        if hasattr(STATE, "first_rpc_received"):
            STATE.first_rpc_received = True
        if touch_idle:
            STATE.touch_rpc()
        return True

    def _caller(self) -> str:
        return (self.headers.get("X-Kgsh-Caller") or "mcp").strip().lower()[:16]

    _hw_lock = threading.Lock()
    _hw_cache_ts: float = 0.0
    _hw_cache: dict = {}

    def _build_status_dict(self) -> dict:
        uptime = time.monotonic() - START_MONO
        now_mono = time.monotonic()
        with WorkerHandler._hw_lock:
            if now_mono - WorkerHandler._hw_cache_ts >= 1.2 or not WorkerHandler._hw_cache:
                try:
                    cores = max(1, os.cpu_count() or 1)
                    cpu_pct = round(min(100.0, (os.getloadavg()[0] / cores) * 100.0), 1)
                except Exception:
                    cpu_pct = 0.0
                ram_info = query_ram_gb()
                disk_working = query_disk_gb(WORKING_DIR)
                cgroup_fn = globals().get("query_cgroup_ram")
                if callable(cgroup_fn):
                    cgroup_ram_pct = float(cgroup_fn().get("pct", 0.0))
                else:
                    r_tot = float(ram_info.get("total_gb") or 0.0)
                    r_used = float(ram_info.get("used_gb") or 0.0)
                    cgroup_ram_pct = round(max(0.0, min(100.0, (r_used / r_tot) * 100.0)), 1) if r_tot > 0 else 0.0
                disk_pct_fn = globals().get("compute_disk_pct")
                if callable(disk_pct_fn):
                    disk_working_pct = float(disk_pct_fn(disk_working))
                else:
                    d_tot = float(disk_working.get("total_gb") or 0.0)
                    d_used = float(disk_working.get("used_gb") or 0.0)
                    disk_working_pct = round(max(0.0, min(100.0, (d_used / d_tot) * 100.0)), 1) if d_tot > 0 else 0.0
                WorkerHandler._hw_cache = {
                    "cpu_pct": cpu_pct,
                    "gpus": query_gpus(),
                    "gpu_processes": query_gpu_processes(),
                    "tpu": query_tpu(),
                    "ram": ram_info,
                    "cgroup_ram_pct": cgroup_ram_pct,
                    "disk_working": disk_working,
                    "disk_working_pct": disk_working_pct,
                    "disk_tmp": query_disk_gb(Path("/tmp")),
                }
                WorkerHandler._hw_cache_ts = now_mono
            hw = dict(WorkerHandler._hw_cache)
        eval_fn = globals().get("evaluate_telemetry_and_brake")
        if callable(eval_fn):
            diagnostics = eval_fn(hw.get("cgroup_ram_pct", 0.0), hw.get("disk_working_pct", 0.0))
        else:
            diagnostics = None
        return {
            "session_id": SESSION_ID,
            "attached": bool(globals().get("ATTACHED", False)),
            "transport": str(globals().get("TRANSPORT", "cloudflare")),
            "uptime_sec": round(uptime, 1),
            "remaining_before_drain_sec": round(max(0.0, MAX_LIFETIME_SEC - uptime), 1),
            "idle_sec": round(STATE.idle_sec(), 1),
            "idle_timeout_sec": IDLE_TIMEOUT_SEC,
            "tunnel_url": STATE.tunnel_url,
            "ts_url": STATE.ts_url,
            "iroh_ticket": getattr(STATE, "iroh_ticket", ""),
            **hw,
            "diagnostics": diagnostics,
            "active_jobs": STATE.job_mgr.active_count(),
            "pty_sessions": STATE.pty_mgr.names(),
        }

    def _read_json(self) -> dict:
        raw = self._read_exact_body(32 * 1024 * 1024)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object.")
        return data

    def do_GET(self) -> None:
        route = urllib.parse.urlsplit(self.path).path
        if route == "/ping":
            self._send_json(
                200,
                {
                    "ok": True,
                    "session_id": SESSION_ID,
                    "uptime_sec": round(time.monotonic() - START_MONO, 1),
                },
            )
            return

        if not self._check_auth():
            return

        if route == "/status":
            self._send_json(200, self._build_status_dict())
            return

        if route == "/jobs/list":
            self._send_json(200, {"jobs": STATE.job_mgr.list_jobs()})
            return

        if route == "/secrets/list":
            keys = STATE.vault.list_keys()
            self._send_json(200, {"ok": True, "keys": keys, "count": len(keys)})
            return

        self._send_json(404, {"error": f"Unknown path: {route}"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        is_monitor = route in {"/monitor", "/fs/list", "/fs/read_text", "/fs/du", "/fs/inspect", "/fs/find"}
        if not self._check_auth(touch_idle=not is_monitor):
            return

        caller = self._caller()

        def _param(header_name: str, query_name: str, default: str = "") -> str:
            hv = self.headers.get(header_name)
            if hv is not None and hv != "":
                return hv
            qv = query.get(query_name)
            if qv and qv[0] != "":
                return qv[0]
            return default

        try:
            if route == "/fs/list":
                req = self._read_json()
                target_dir = Path(req.get("path") or str(WORKING_DIR))
                if not target_dir.is_dir():
                    self._send_json(200, {"path": str(target_dir), "entries": []})
                    return
                entries = []
                for child in sorted(target_dir.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
                    try:
                        st = child.stat()
                        entries.append(
                            {
                                "name": child.name,
                                "path": str(child),
                                "is_dir": child.is_dir(),
                                "size_bytes": 0 if child.is_dir() else st.st_size,
                                "mtime": round(st.st_mtime, 2),
                            }
                        )
                    except OSError:
                        continue
                self._send_json(200, {"path": str(target_dir), "entries": entries})
                return

            if route == "/fs/read_text":
                req = self._read_json()
                fp = Path(req["path"])
                max_b = min(524288, max(1024, int(req.get("max_bytes", 32768))))
                if not fp.is_file():
                    self._send_json(404, {"error": f"File not found: {fp}"})
                    return
                size = fp.stat().st_size
                with open(fp, "rb") as rf:
                    raw_b = rf.read(max_b)
                is_binary = b"\x00" in raw_b[:8192]
                text_content = raw_b.decode("utf-8", errors="replace")
                try:
                    if fp.resolve().is_relative_to(LOG_DIR.resolve()):
                        text_content = self._redact(text_content)
                except Exception:
                    pass
                self._send_json(
                    200,
                    {
                        "path": str(fp),
                        "size_bytes": size,
                        "truncated": size > max_b,
                        "is_binary": is_binary,
                        "content": text_content,
                    },
                )
                return

            if route == "/fs/write_text":
                req = self._read_json()
                fp = _assert_writable_path(req["path"])
                raw_bytes = str(req.get("content", "")).encode("utf-8")
                if (
                    fp.is_file()
                    and fp.stat().st_size > 65536
                    and len(raw_bytes) <= 65536
                    and not bool(req.get("allow_overwrite_large", False))
                ):
                    self._send_json(
                        412,
                        {
                            "error": (
                                f"Refused to overwrite {fp} ({fp.stat().st_size} bytes) with <=64KB buffer "
                                "without allow_overwrite_large=True (prevents file truncation)."
                            )
                        },
                    )
                    return
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(raw_bytes)
                STATE.events.push(
                    caller=caller,
                    kind="fs_write",
                    summary=f"fs_write -> {fp} ({round(len(raw_bytes)/1024, 1)} KB)",
                )
                self._send_json(
                    200,
                    {"ok": True, "path": str(fp), "size_bytes": len(raw_bytes)},
                )
                return

            if route == "/fs/mkdir":
                req = self._read_json()
                dp = _assert_writable_path(req["path"])
                dp.mkdir(parents=True, exist_ok=True)
                self._send_json(200, {"ok": True, "path": str(dp)})
                return

            if route == "/fs/delete":
                req = self._read_json()
                target = _assert_writable_path(req["path"])
                if not target.exists():
                    self._send_json(404, {"error": f"Not found: {target}"})
                    return
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                STATE.events.push(
                    caller=caller,
                    kind="fs_delete",
                    summary=f"fs_delete {target}",
                )
                self._send_json(200, {"ok": True, "path": str(target)})
                return

            if route == "/fs/rename":
                req = self._read_json()
                src_p = _assert_writable_path(req["src"])
                dst_p = _assert_writable_path(req["dst"])
                if not src_p.exists():
                    raise FileNotFoundError(f"Source not found: {src_p}")
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src_p), str(dst_p))
                STATE.events.push(
                    caller=caller,
                    kind="fs_rename",
                    summary=f"fs_rename {src_p.name} -> {dst_p}",
                )
                self._send_json(200, {"ok": True, "src": str(src_p), "dst": str(dst_p)})
                return

            if route == "/fs/copy":
                req = self._read_json()
                src_p = Path(req["src"]).resolve()
                dst_p = _assert_writable_path(req["dst"])
                if not src_p.exists():
                    raise FileNotFoundError(f"Source not found: {src_p}")
                if src_p.is_dir():
                    if dst_p == src_p or dst_p.is_relative_to(src_p):
                        raise PermissionError("Cannot copy directory into itself.")
                    shutil.copytree(src_p, dst_p, dirs_exist_ok=True)
                else:
                    dst_p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_p, dst_p)
                STATE.events.push(
                    caller=caller,
                    kind="fs_copy",
                    summary=f"fs_copy {src_p.name} -> {dst_p}",
                )
                self._send_json(200, {"ok": True, "src": str(src_p), "dst": str(dst_p)})
                return

            if route == "/fs/du":
                req = self._read_json()
                target = Path(req.get("path") or str(WORKING_DIR)).resolve()
                result = compute_disk_usage(
                    target,
                    max_sec=float(req.get("max_sec", 3.0)),
                    max_entries=int(req.get("max_entries", 20000)),
                )
                self._send_json(200, result)
                return

            if route == "/fs/inspect":
                req = self._read_json()
                fp = Path(req["path"])
                self._send_json(200, inspect_remote_file(fp))
                return

            if route == "/fs/extract":
                req = self._read_json()
                src_p = Path(req["src"]).resolve()
                if not src_p.is_file():
                    raise FileNotFoundError(f"Archive not found: {src_p}")
                raw_dest = str(req.get("dest_dir") or "").strip()
                if not raw_dest:
                    stem = src_p.name
                    for suf in (".tar.gz", ".tgz", ".tar", ".zip"):
                        if stem.lower().endswith(suf):
                            stem = stem[: -len(suf)]
                            break
                    raw_dest = str(src_p.parent / (stem or "extracted"))
                dest_p = _assert_writable_path(raw_dest, allow_root=True)
                if src_p.name.lower().endswith(".zip"):
                    count = safe_extract_zip(src_p, dest_p)
                elif src_p.name.lower().endswith((".tar.gz", ".tgz", ".tar")):
                    count = safe_extract_tar_file(src_p, dest_p)
                else:
                    raise ValueError(f"Unsupported archive format: {src_p.name}")
                STATE.events.push(
                    caller=caller,
                    kind="fs_extract",
                    summary=f"fs_extract {src_p.name} -> {dest_p} ({count} entries)",
                )
                self._send_json(200, {"ok": True, "src": str(src_p), "dest_dir": str(dest_p), "count": count})
                return

            if route == "/fs/archive":
                req = self._read_json()
                raw_paths = req.get("paths") or []
                if not raw_paths:
                    raise ValueError("paths must not be empty.")
                sources: list[Path] = []
                for rp in raw_paths:
                    sp = Path(rp).resolve()
                    if not sp.exists():
                        raise FileNotFoundError(f"Not found: {sp}")
                    sources.append(sp)
                default_dest = str(WORKING_DIR / f"bundle_{time.strftime('%Y%m%d_%H%M%S')}.tar.gz")
                dest_p = _assert_writable_path(str(req.get("dest_path") or default_dest))
                dest_p.parent.mkdir(parents=True, exist_ok=True)
                used_arcs: set[str] = set()
                with tarfile.open(dest_p, "w:gz") as tf:
                    for idx, sp in enumerate(sources):
                        arc = sp.name or f"item_{idx}"
                        if arc in used_arcs:
                            arc = f"{idx}_{arc}"
                        used_arcs.add(arc)
                        tf.add(str(sp), arcname=arc)
                sz = dest_p.stat().st_size
                STATE.events.push(
                    caller=caller,
                    kind="fs_archive",
                    summary=f"fs_archive {len(sources)} items -> {dest_p.name} ({round(sz / 1024, 1)} KB)",
                )
                self._send_json(
                    200,
                    {"ok": True, "path": str(dest_p), "size_bytes": sz, "count": len(sources)},
                )
                return

            if route == "/fs/find":
                req = self._read_json()
                root = Path(req.get("root") or str(WORKING_DIR)).resolve()
                if not root.exists():
                    self._send_json(200, {"root": str(root), "matches": [], "truncated": False})
                    return
                name_glob = str(req.get("name_glob") or "").strip()
                content_regex = str(req.get("content_regex") or "").strip()
                max_results = min(300, max(1, int(req.get("max_results", 150))))
                if content_regex:
                    try:
                        rx = re.compile(content_regex, re.IGNORECASE)
                    except re.error:
                        rx = re.compile(re.escape(content_regex), re.IGNORECASE)
                else:
                    rx = None
                skip_dirs = {".git", "__pycache__", "node_modules", ".venv"}
                matches: list[dict] = []
                truncated = False
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                    for fn in filenames:
                        if name_glob and not fnmatch.fnmatch(fn.lower(), name_glob.lower()):
                            continue
                        fp = Path(dirpath) / fn
                        try:
                            st = fp.stat()
                        except OSError:
                            continue
                        if rx is None:
                            matches.append(
                                {
                                    "path": str(fp),
                                    "name": fn,
                                    "is_dir": False,
                                    "size_bytes": st.st_size,
                                    "line": 0,
                                    "snippet": "",
                                }
                            )
                        else:
                            if st.st_size > 2 * 1024 * 1024:
                                continue
                            try:
                                with open(fp, "rb") as rf:
                                    head = rf.read(4096)
                                if b"\x00" in head:
                                    continue
                                with open(fp, encoding="utf-8", errors="replace") as tf:
                                    for lno, line_txt in enumerate(tf, 1):
                                        if rx.search(line_txt):
                                            matches.append(
                                                {
                                                    "path": str(fp),
                                                    "name": fn,
                                                    "is_dir": False,
                                                    "size_bytes": st.st_size,
                                                    "line": lno,
                                                    "snippet": line_txt.strip()[:160],
                                                }
                                            )
                                            break
                            except OSError:
                                continue
                        if len(matches) >= max_results:
                            truncated = True
                            break
                    if truncated:
                        break
                self._send_json(
                    200,
                    {"root": str(root), "matches": matches, "truncated": truncated},
                )
                return

            if route == "/fs/publish_dataset":
                req = self._read_json()
                src_dir = Path(req["source_dir"]).resolve()
                if not src_dir.is_dir():
                    raise FileNotFoundError(f"Directory not found: {src_dir}")
                raw_slug = str(req.get("slug") or src_dir.name).lower()
                slug = re.sub(r"[^a-z0-9-]+", "-", raw_slug).strip("-") or "kaggle-dataset"
                title = str(req.get("title") or slug).strip()
                notes = str(req.get("version_notes") or "Published via kgsh").strip()
                public = bool(req.get("public", False))
                ds_ref = f"{KAGGLE_USERNAME}/{slug}"

                stage_dir = TMP_DIR / f"pub_{uuid.uuid4().hex[:8]}"
                stage_dir.mkdir(parents=True, exist_ok=True)
                try:
                    for item in src_dir.iterdir():
                        if item.name == "dataset-metadata.json":
                            continue
                        dst_item = stage_dir / item.name
                        if item.is_dir():
                            shutil.copytree(item, dst_item, dirs_exist_ok=True)
                        else:
                            try:
                                os.link(item, dst_item)
                            except OSError:
                                shutil.copy2(item, dst_item)
                    meta = {
                        "title": title,
                        "id": ds_ref,
                        "licenses": [{"name": "CC0-1.0"}],
                    }
                    (stage_dir / "dataset-metadata.json").write_text(
                        json.dumps(meta, indent=2),
                        encoding="utf-8",
                    )

                    def _do_pub_ds() -> None:
                        from kaggle.api.kaggle_api_extended import KaggleApi

                        api = KaggleApi()
                        api.authenticate()
                        try:
                            api.dataset_create_version(
                                folder=str(stage_dir),
                                version_notes=notes,
                                quiet=True,
                                convert_to_csv=False,
                                dir_mode="zip",
                            )
                        except Exception:
                            api.dataset_create_new(
                                folder=str(stage_dir),
                                public=public,
                                quiet=True,
                                convert_to_csv=False,
                                dir_mode="zip",
                            )

                    _with_ephemeral_kaggle_auth(_do_pub_ds)
                finally:
                    shutil.rmtree(stage_dir, ignore_errors=True)

                STATE.events.push(
                    caller=caller,
                    kind="fs_publish",
                    summary=f"publish_dataset {src_dir.name} -> {ds_ref}",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "dataset_ref": ds_ref,
                        "url": f"https://www.kaggle.com/datasets/{ds_ref}",
                    },
                )
                return

            if route == "/proc/kill":
                req = self._read_json()
                pid = int(req["pid"])
                sig_name = str(req.get("sig") or "SIGTERM").strip().upper()
                if pid <= 1 or pid == os.getpid():
                    raise PermissionError(f"Refused signal to protected PID {pid}")
                sig_num = getattr(signal, "SIGKILL", signal.SIGTERM) if sig_name == "SIGKILL" else signal.SIGTERM
                os.kill(pid, sig_num)
                STATE.events.push(
                    caller=caller,
                    kind="proc_kill",
                    summary=f"proc_kill PID {pid} ({sig_name})",
                )
                self._send_json(200, {"ok": True, "pid": pid, "sig": sig_name})
                return

            if route == "/monitor":
                req = self._read_json()
                latest_seq, new_events = STATE.events.since(int(req.get("since_seq", 0)))
                log_chunk = None
                log_jid = str(req.get("log_job_id") or "").strip()
                if log_jid:
                    try:
                        log_chunk = STATE.job_mgr.read_logs_chunk(
                            job_id=log_jid,
                            offset=int(req.get("log_offset", 0)),
                        )
                    except KeyError:
                        log_chunk = None
                self._send_json(
                    200,
                    {
                        "status": self._build_status_dict(),
                        "jobs": STATE.job_mgr.list_jobs(),
                        "latest_seq": latest_seq,
                        "events": new_events,
                        "log_chunk": log_chunk,
                        "pty_live": STATE.pty_mgr.live_snapshot(),
                        "pty_sessions_live": STATE.pty_mgr.live_snapshots_by_session(),
                    },
                )
                return

            if route == "/term/exec":
                idem_key = (self.headers.get("X-Idempotency-Key") or "").strip()
                cached = STATE.idempotency.get(idem_key)
                if cached is not None:
                    self._send_json(cached[0], cached[1])
                    return
                req = self._read_json()
                res = STATE.pty_mgr.get(req.get("session", "default")).exec_command(
                    command=req["command"],
                    timeout_sec=float(req.get("timeout_sec", 60.0)),
                )
                STATE.events.push(
                    caller=caller,
                    kind="term_exec",
                    summary=f"$ {req['command']}",
                    detail=res.get("output", ""),
                    exit_code=res.get("exit_code"),
                    duration_sec=res.get("duration_sec"),
                )
                STATE.idempotency.put(idem_key, 200, res)
                self._send_json(200, res)
                return

            if route == "/term/interrupt":
                req = self._read_json()
                sess_name = str(req.get("session") or "default")
                sent = STATE.pty_mgr.interrupt(sess_name)
                if sent:
                    STATE.events.push(
                        caller=caller,
                        kind="term_interrupt",
                        summary=f"^C interrupt ({sess_name})",
                    )
                self._send_json(
                    200,
                    {"ok": True, "interrupted": sent, "session": sess_name},
                )
                return

            if route == "/jobs/spawn":
                idem_key = (self.headers.get("X-Idempotency-Key") or "").strip()
                cached = STATE.idempotency.get(idem_key)
                if cached is not None:
                    self._send_json(cached[0], cached[1])
                    return
                req = self._read_json()
                meta = STATE.job_mgr.spawn(
                    command=req["command"],
                    cwd=req.get("cwd", ""),
                    name=req.get("name", ""),
                    gpu_ids=str(req.get("gpu_ids", "")),
                )
                gpu_tag = f" [gpu={meta['gpu_ids']}]" if meta.get("gpu_ids") else ""
                STATE.events.push(
                    caller=caller,
                    kind="job_spawn",
                    summary=f"job_spawn ({meta['name']}){gpu_tag}: {req['command']}",
                    detail=f"job_id={meta['job_id']} pid={meta['pid']}",
                )
                STATE.idempotency.put(idem_key, 200, meta)
                self._send_json(200, meta)
                return

            if route == "/jobs/logs":
                req = self._read_json()
                res = STATE.job_mgr.read_logs(
                    job_id=req["job_id"],
                    tail_lines=int(req.get("tail_lines", 100)),
                    grep=req.get("grep", ""),
                )
                self._send_json(200, res)
                return

            if route == "/jobs/logs_chunk":
                req = self._read_json()
                res = STATE.job_mgr.read_logs_chunk(
                    job_id=req["job_id"],
                    offset=int(req.get("offset", 0)),
                    max_bytes=int(req.get("max_bytes", 65536)),
                )
                self._send_json(200, res)
                return

            if route == "/jobs/kill":
                req = self._read_json()
                meta = STATE.job_mgr.kill_job(
                    job_id=req["job_id"],
                    sig_name=req.get("signal", "SIGTERM"),
                )
                STATE.events.push(
                    caller=caller,
                    kind="job_kill",
                    summary=f"job_kill {req['job_id']} ({req.get('signal', 'SIGTERM')})",
                )
                self._send_json(200, meta)
                return

            if route == "/secrets/set":
                req = self._read_json()
                keys = STATE.vault.set_many(req.get("secrets"))
                preview = ", ".join(keys[:10]) + ("..." if len(keys) > 10 else "")
                STATE.events.push(
                    caller=caller,
                    kind="secrets_set",
                    summary=f"secrets_set ({len(keys)} key(s): {preview})",
                )
                self._send_json(
                    200,
                    {"ok": True, "keys": keys, "total_count": STATE.vault.count()},
                )
                return

            if route == "/secrets/clear":
                req = self._read_json()
                names = req.get("names", None)
                cleared = STATE.vault.clear(names)
                STATE.events.push(
                    caller=caller,
                    kind="secrets_clear",
                    summary=f"secrets_clear ({len(cleared)} key(s))",
                )
                self._send_json(
                    200,
                    {"ok": True, "cleared": cleared, "remaining": STATE.vault.count()},
                )
                return

            if route == "/fs/upload_chunk":
                try:
                    upload_id = _param("X-Upload-Id", "upload_id")
                    chunk_index = int(_param("X-Chunk-Index", "chunk_index"))
                    total_chunks = int(_param("X-Total-Chunks", "total_chunks"))
                    chunk_sha256 = _param("X-Chunk-Sha256", "chunk_sha256")
                    remote_path = _param("X-Remote-Path", "remote_path", str(WORKING_DIR))
                    mode = _param("X-Upload-Mode", "mode", "tar")
                    filename_b64 = _param("X-Upload-Filename-B64", "filename_b64", "")
                    if filename_b64:
                        try:
                            filename = base64.b64decode(
                                filename_b64.encode("ascii"),
                                validate=True,
                            ).decode("utf-8")
                        except Exception as exc:
                            raise ValueError("Invalid X-Upload-Filename-B64 header.") from exc
                    else:
                        filename = _param("X-Upload-Filename", "filename", "")
                    total_size_raw = _param("X-Total-Size", "total_size", "")
                    expected_total_size = int(total_size_raw) if total_size_raw != "" else None
                except Exception:
                    self.close_connection = True
                    raise
                body = self._read_exact_body(STATE.uploads._max_chunk_bytes)
                res = STATE.uploads.receive_chunk(
                    upload_id=upload_id,
                    chunk_index=chunk_index,
                    total_chunks=total_chunks,
                    chunk_sha256=chunk_sha256,
                    remote_path=remote_path,
                    mode=mode,
                    filename=filename,
                    data=body,
                    expected_total_size=expected_total_size,
                )
                if res.get("completed") and not res.get("duplicate"):
                    STATE.events.push(
                        caller=caller,
                        kind="fs_push",
                        summary=(
                            f"fs_push (chunked {res['mode']}) -> {res['remote_path']} "
                            f"({round(res['size_bytes']/1024, 1)} KB)"
                        ),
                    )
                self._send_json(200, res)
                return

            if route == "/fs/download_range":
                req = self._read_json()
                if bool(req.get("release", False)):
                    dl_id = str(req.get("download_id") or "").strip()
                    released = STATE.downloads.release(dl_id)
                    self._send_json(200, {"ok": True, "released": released, "download_id": dl_id})
                    return
                offset = int(req.get("offset", 0))
                length = int(req.get("length", ChunkDownloadManager.DEFAULT_RANGE_BYTES))
                download_id = str(req.get("download_id") or "").strip()
                remote_path = str(req.get("remote_path") or "").strip()
                remote_paths = req.get("remote_paths")
                data, resp_headers = STATE.downloads.read_range(
                    remote_path=remote_path,
                    remote_paths=remote_paths,
                    offset=offset,
                    length=length,
                    download_id=download_id,
                )
                if resp_headers.get("X-EOF") == "true":
                    total_kb = round(int(resp_headers.get("X-Total-Size", "0")) / 1024, 1)
                    STATE.events.push(
                        caller=caller,
                        kind="fs_pull",
                        summary=(
                            f"fs_pull (range {resp_headers.get('X-Mode')}) <- "
                            f"{remote_path or download_id} ({total_kb} KB)"
                        ),
                    )
                self.send_response(200)
                for hk, hv in resp_headers.items():
                    self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)
                return

            if route == "/fs/upload":
                remote_dest = _assert_writable_path(
                    self.headers.get("X-Remote-Path", str(WORKING_DIR)),
                    allow_root=True,
                )
                tar_bytes = self._read_exact_body(128 * 1024 * 1024)
                extracted = safe_extract_tar(tar_bytes, remote_dest)
                STATE.events.push(
                    caller=caller,
                    kind="fs_push",
                    summary=f"fs_push -> {remote_dest} ({extracted} files, {round(len(tar_bytes)/1024, 1)} KB)",
                )
                self._send_json(
                    200,
                    {"ok": True, "extracted_entries": extracted, "remote_path": str(remote_dest)},
                )
                return

            if route == "/fs/download":
                req = self._read_json()
                target = ChunkDownloadManager.assert_readable_path(req["remote_path"])
                tar_bytes = build_tar_bytes(target)
                STATE.events.push(
                    caller=caller,
                    kind="fs_pull",
                    summary=f"fs_pull <- {target} ({round(len(tar_bytes)/1024, 1)} KB)",
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(len(tar_bytes)))
                self.send_header("X-Target-Name", target.name)
                self.end_headers()
                self.wfile.write(tar_bytes)
                return

            if route == "/fs/clean_cache":
                req = self._read_json()
                res = clean_worker_cache(
                    max_log_age_sec=float(req.get("max_log_age_sec", 3600.0)),
                    clear_old_logs=bool(req.get("clear_old_logs", True)),
                )
                STATE.events.push(
                    caller=caller,
                    kind="clean_cache",
                    summary=f"clean_cache freed {res['freed_mb']} MB ({res['removed_entries']} cache, {res['cleaned_logs']} logs)",
                )
                self._send_json(200, res)
                return

            if route == "/fs/patch_text":
                req = self._read_json()
                res = patch_text_file(
                    raw_path=req.get("path", ""),
                    old_text=req.get("old_text", ""),
                    new_text=req.get("new_text", ""),
                    expected_sha256=req.get("expected_sha256", ""),
                    replace_all=bool(req.get("replace_all", False)),
                )
                STATE.events.push(
                    caller=caller,
                    kind="fs_patch",
                    summary=f"fs_patch -> {res['path']} ({res['replacements']} replacement(s))",
                )
                self._send_json(200, res)
                return

            if route == "/fs/read_lines":
                req = self._read_json()
                res = read_file_lines(
                    raw_path=req.get("path", ""),
                    start_line=int(req.get("start_line", 1)),
                    end_line=int(req.get("end_line", 200)),
                    max_bytes=min(524288, max(1024, int(req.get("max_bytes", 262144)))),
                )
                self._send_json(200, res)
                return

            if route == "/fs/manifest":
                req = self._read_json()
                res = build_remote_manifest(
                    raw_path=str(req.get("path") or str(WORKING_DIR)),
                    max_entries=int(req.get("max_entries", 5000)),
                    max_sec=float(req.get("max_sec", 5.0)),
                )
                self._send_json(200, res)
                return

            if route == "/fs/gcs_put":
                req = self._read_json()
                raw_url = str(req.get("create_url") or "")
                try:
                    res = stream_file_to_gcs(
                        raw_path=str(req.get("remote_path") or ""),
                        create_url=raw_url,
                        content_type=str(req.get("content_type") or "application/octet-stream"),
                    )
                except Exception as gcs_exc:
                    # Scrub presigned URL & query signature from any raised error
                    msg = str(gcs_exc)
                    if raw_url and raw_url in msg:
                        msg = msg.replace(raw_url, "***REDACTED_URL***")
                    try:
                        q = urllib.parse.urlsplit(raw_url).query if raw_url else ""
                    except ValueError:
                        q = ""
                    if q and q in msg:
                        msg = msg.replace(q, "***")
                    if isinstance(
                        gcs_exc,
                        (PermissionError, ValueError, FileNotFoundError, PayloadTooLargeError, RuntimeError),
                    ):
                        raise type(gcs_exc)(msg) from None
                    raise RuntimeError(f"{type(gcs_exc).__name__}: {msg}") from None
                STATE.events.push(
                    caller=caller,
                    kind="fs_gcs_put",
                    summary=(
                        f"fs_gcs_put {Path(res['remote_path']).name} "
                        f"({round(res['bytes_uploaded'] / 1024, 1)} KB)"
                    ),
                )
                self._send_json(200, res)
                return

            if route == "/forward/proxy":
                req = self._read_json()
                res = proxy_loopback_http(
                    port=req.get("port"),
                    method=str(req.get("method") or "GET"),
                    path=str(req.get("path") or "/"),
                    headers=req.get("headers"),
                    body_b64=str(req.get("body_b64") or ""),
                    timeout=float(req.get("timeout", 30.0)),
                )
                STATE.touch_rpc()
                self._send_json(200, res)
                return

            if route == "/shutdown":
                STATE.events.push(caller=caller, kind="shutdown", summary="Graceful worker shutdown triggered")
                STATE.job_mgr.terminate_all_running()
                self._send_json(200, {"ok": True, "shutting_down": True})
                threading.Timer(0.5, SHUTDOWN_EVENT.set).start()
                return

            self._send_json(404, {"error": f"Unknown path: {route}"})
        except UploadConflictError as exc:
            payload: dict[str, object] = {"error": self._redact(str(exc))}
            if exc.expected_chunk_index is not None:
                payload["expected_chunk_index"] = exc.expected_chunk_index
            if getattr(exc, "current_sha256", None) is not None:
                payload["current_sha256"] = exc.current_sha256
            if getattr(exc, "expected_sha256", None) is not None:
                payload["expected_sha256"] = exc.expected_sha256
            self._send_json(409, payload)
        except PayloadTooLargeError as exc:
            self._send_json(413, {"error": self._redact(str(exc))})
        except InsufficientDiskError as exc:
            self._send_json(507, {"error": self._redact(str(exc))})
        except ValueError as exc:
            self._send_json(400, {"error": self._redact(str(exc))})
        except PermissionError as exc:
            self._send_json(403, {"error": self._redact(str(exc))})
        except (FileNotFoundError, KeyError) as exc:
            self._send_json(404, {"error": self._redact(str(exc))})
        except Exception as exc:
            http_status = getattr(exc, "_http_status", None)
            if isinstance(http_status, int) and 400 <= http_status < 600:
                self._send_json(http_status, {"error": self._redact(str(exc))})
            else:
                self._send_json(500, {"error": self._redact(f"{type(exc).__name__}: {exc}")})


def main() -> None:
    fixup_cuda_env()
    for sub in ("pip", "hf", "torch"):
        try:
            (CACHE_DIR / sub).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    attached = bool(globals().get("ATTACHED", False))
    transport = str(globals().get("TRANSPORT", "cloudflare") or "cloudflare").strip().lower()
    zero_secret = bool(globals().get("ZERO_SECRET", False))
    print(
        f"[worker] booting session={SESSION_ID} on port {RPC_PORT} "
        f"attached={attached} transport={transport} zero_secret={zero_secret}",
        flush=True,
    )

    if not attached and not zero_secret and KAGGLE_SECRET:
        # Pre-warm Kaggle SDK upgrade in parallel with tunnel startup
        sdk_thread = threading.Thread(target=ensure_kaggle_sdk_for_publish, daemon=True)
        sdk_thread.start()

    # Bind strictly to 127.0.0.1 for attached, direct, iroh, and pure cloudflare;
    # only expose 0.0.0.0 when Tailscale needs userspace/interface routing.
    need_wildcard = not attached and (
        transport == "tailscale" or (transport == "cloudflare" and bool(TS_AUTHKEY))
    )
    bind_host = "0.0.0.0" if need_wildcard else "127.0.0.1"
    httpd = FastHTTPServer((bind_host, RPC_PORT), WorkerHandler)
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    if not attached:
        if transport == "tailscale":
            if TS_AUTHKEY:
                ts_thread = threading.Thread(target=start_tailscale_if_configured, daemon=True)
                ts_thread.start()
        elif transport == "iroh":
            iroh_thread = threading.Thread(target=iroh_supervisor, daemon=True)
            iroh_thread.start()
        elif transport == "direct":
            pass
        else:
            cf_thread = threading.Thread(target=cloudflared_supervisor, daemon=True)
            cf_thread.start()
            if TS_AUTHKEY:
                ts_thread = threading.Thread(target=start_tailscale_if_configured, daemon=True)
                ts_thread.start()

    drained = False
    last_gpu_sample = 0.0
    last_hs_emit = 0.0
    disable_auto_exit = MAX_LIFETIME_SEC >= 10**8

    try:
        while not SHUTDOWN_EVENT.wait(5.0):
            now_mono = time.monotonic()
            elapsed = now_mono - START_MONO

            # Proactive 88% cgroup RAM brake & disk telemetry check every 5s
            try:
                ram_pct = float(query_cgroup_ram().get("pct", 0.0))
                disk_pct = compute_disk_pct(query_disk_gb(WORKING_DIR))
                evaluate_telemetry_and_brake(ram_pct, disk_pct)
            except Exception:
                pass

            # Re-emit fresh-nonce sealed [kgsh-hs1] every 10s until first authenticated RPC arrives
            if (
                not attached
                and (zero_secret or transport == "iroh")
                and not STATE.first_rpc_received
                and (STATE.tunnel_url or STATE.ts_url or STATE.iroh_ticket)
                and (now_mono - last_hs_emit >= 10.0)
            ):
                last_hs_emit = now_mono
                try:
                    emit_sealed_handshake()
                except Exception:
                    pass

            # Sample GPU utilization every 60s for idle quota protection
            if now_mono - last_gpu_sample >= 60.0:
                last_gpu_sample = now_mono
                gpus = query_gpus()
                max_u = max((g["util_pct"] for g in gpus), default=0.0)
                STATE.gpu_util_window.append(max_u)

            if disable_auto_exit:
                continue

            # 11h35m checkpoint drain signal
            if not drained and elapsed >= DRAIN_AT_SEC:
                drained = True
                print("[worker] 11h35m reached: sending SIGTERM to running jobs for checkpoint flush", flush=True)
                STATE.job_mgr.terminate_all_running()

            # 11h40m hard exit(0) so Kaggle commits /kaggle/working cleanly before 12h timeout
            if elapsed >= MAX_LIFETIME_SEC:
                print("[worker] 11h40m safe lifetime cap reached; exiting cleanly (0).", flush=True)
                break

            # Idle watchdog: protect weekly 30h GPU quota
            if (
                IDLE_TIMEOUT_SEC > 0
                and STATE.idle_sec() >= IDLE_TIMEOUT_SEC
                and STATE.job_mgr.active_count() == 0
            ):
                avg_gpu = (
                    sum(STATE.gpu_util_window) / len(STATE.gpu_util_window)
                    if STATE.gpu_util_window
                    else 0.0
                )
                if avg_gpu < 3.0:
                    print(
                        f"[worker] idle for {STATE.idle_sec():.0f}s with 0 active jobs & GPU<3%; auto-shutting down.",
                        flush=True,
                    )
                    break
    finally:
        STATE.job_mgr.terminate_all_running()
        STATE.pty_mgr.close_all()
        if not attached and not zero_secret:
            publish_state("stopped")
        httpd.shutdown()
        print("[worker] clean exit(0).", flush=True)


if __name__ == "__main__":
    main()
    sys.exit(0)
