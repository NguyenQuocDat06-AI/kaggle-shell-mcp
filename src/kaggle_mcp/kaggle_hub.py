"""Kaggle Platform Hub helpers & Submission Gatekeeper (Datasets, Competitions, Models, Kernels)."""

from __future__ import annotations

import csv
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .launcher import get_kaggle_api, get_kernel_status, protect_stdout
from .sync import is_secret_file

_NON_FINITE_TOKENS = frozenset(
    {
        "nan",
        "+nan",
        "-nan",
        "inf",
        "+inf",
        "-inf",
        "infinity",
        "+infinity",
        "-infinity",
    }
)
_FAILED_SUBMISSION_STATUSES = frozenset({"ERROR", "FAILED", "CANCELLED"})


def _fmt_bytes(num_bytes: int | float | None) -> str:
    val = float(num_bytes or 0)
    if val <= 0:
        return "--"
    if val < 1024:
        return f"{int(val)} B"
    if val < 1024**2:
        return f"{val / 1024:.1f} KB"
    if val < 1024**3:
        return f"{val / (1024**2):.1f} MB"
    return f"{val / (1024**3):.2f} GB"


def clean_competition_slug(raw_ref: str) -> str:
    """Normalize either a full Kaggle competition URL or a slug into a clean slug."""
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


def search_kaggle_hub(
    settings: Settings,
    category: str = "datasets",
    query: str = "",
) -> list[dict[str, Any]]:
    """Search Kaggle Datasets, My Datasets, Competitions, Models, or My Kernels."""
    api = get_kaggle_api(settings)
    q = query.strip() or None
    rows: list[dict[str, Any]] = []

    if category in {"datasets", "my_datasets"}:
        mine = category == "my_datasets"
        with protect_stdout():
            items = api.dataset_list(search=q, mine=mine, page=1) or []
        for ds in items[:25]:
            if ds is None:
                continue
            ref = str(getattr(ds, "ref", "") or "")
            title = str(getattr(ds, "title", "") or ref)
            votes = int(getattr(ds, "vote_count", 0) or 0)
            priv = "🔒 Private" if getattr(ds, "is_private", False) else f"▲ {votes}"
            rows.append(
                {
                    "category": category,
                    "ref": ref,
                    "title": title,
                    "info": priv,
                    "metric": _fmt_bytes(getattr(ds, "total_bytes", 0)),
                }
            )
        return rows

    if category == "competitions":
        with protect_stdout():
            resp = api.competitions_list(search=q, page_size=25)
        comp_list = (
            getattr(resp, "competitions", resp) if resp is not None else []
        ) or []
        for comp in comp_list[:25]:
            if comp is None:
                continue
            slug = clean_competition_slug(getattr(comp, "ref", ""))
            title = str(getattr(comp, "title", "") or slug)
            reward = str(getattr(comp, "reward", "") or getattr(comp, "category", "") or "--")
            dl_raw = getattr(comp, "deadline", None)
            dl_str = str(dl_raw)[:10] if dl_raw else "--"
            entered = "✓ Joined · " if getattr(comp, "user_has_entered", False) else ""
            rows.append(
                {
                    "category": "competitions",
                    "ref": slug,
                    "title": title,
                    "info": f"{entered}{reward}",
                    "metric": f"Due {dl_str}",
                }
            )
        return rows

    if category == "models":
        with protect_stdout():
            models = api.model_list(search=q, page_size=25) or []
        for mdl in models[:25]:
            if mdl is None:
                continue
            ref = str(getattr(mdl, "ref", "") or "")
            title = str(getattr(mdl, "title", "") or ref)
            author = str(getattr(mdl, "author", "") or "")
            votes = int(getattr(mdl, "vote_count", 0) or 0)
            rows.append(
                {
                    "category": "models",
                    "ref": ref,
                    "title": title,
                    "info": author or "Kaggle Model",
                    "metric": f"▲ {votes}",
                }
            )
        return rows

    if category == "my_kernels":
        with protect_stdout():
            kernels = api.kernels_list(mine=True, search=q, page_size=20) or []
        for idx, krn in enumerate(kernels[:20]):
            if krn is None:
                continue
            ref = str(getattr(krn, "ref", "") or "")
            title = str(getattr(krn, "title", "") or ref)
            shape = str(getattr(krn, "machine_shape", "") or "")
            if not shape:
                if getattr(krn, "enable_tpu", False):
                    shape = "TPU"
                elif getattr(krn, "enable_gpu", False):
                    shape = "GPU"
                else:
                    shape = "CPU"
            # Fetch live status for top 6 recent kernels to keep listing snappy
            if idx < 6 and ref:
                st = get_kernel_status(api, ref).get("status", "")
            else:
                st = f"v{getattr(krn, 'current_version_number', '?')}"
            last_run = str(getattr(krn, "last_run_time", "") or "")[:16]
            rows.append(
                {
                    "category": "my_kernels",
                    "ref": ref,
                    "title": title,
                    "info": f"{shape} · {st}",
                    "metric": last_run or "--",
                }
            )
        return rows

    return rows


def inspect_kaggle_hub_item(
    settings: Settings,
    category: str,
    ref: str,
) -> dict[str, Any]:
    """Fetch detailed info (files, leaderboard + my submissions, variations, or kernel status)."""
    api = get_kaggle_api(settings)
    lines: list[str] = []
    stage_kind: str | None = None
    stage_value: str = ref
    can_download = False

    if category in {"datasets", "my_datasets"}:
        stage_kind = "dataset"
        can_download = True
        lines.append(f"Dataset Ref : {ref}")
        lines.append(f"Kaggle URL  : https://www.kaggle.com/datasets/{ref}")
        lines.append("")
        lines.append("── Files inside Dataset ──────────────────────────────────────")
        try:
            with protect_stdout():
                f_resp = api.dataset_list_files(ref, page_size=40)
            files = getattr(f_resp, "dataset_files", None) or getattr(f_resp, "files", None) or []
            if not files:
                lines.append("  (No files returned)")
            for f in files[:40]:
                fname = getattr(f, "name", "") or getattr(f, "ref", "")
                fsize = _fmt_bytes(getattr(f, "total_bytes", 0))
                lines.append(f"  • {fname:<44}  {fsize:>10}")
        except Exception as exc:
            lines.append(f"  [Could not list files: {exc}]")

    elif category == "competitions":
        slug = clean_competition_slug(ref)
        stage_kind = "competition"
        stage_value = slug
        can_download = True
        lines.append(f"Competition : {slug}")
        lines.append(f"Kaggle URL  : https://www.kaggle.com/competitions/{slug}")
        lines.append("")
        lines.append("── My Recent Submissions ─────────────────────────────────────")
        try:
            with protect_stdout():
                subs = api.competition_submissions(slug, page_size=8) or []
            if not subs:
                lines.append("  (No submissions yet for this account)")
            for s in subs[:8]:
                if s is None:
                    continue
                dt = str(getattr(s, "date", ""))[:16]
                fn = str(getattr(s, "file_name", ""))[:24]
                pub = str(getattr(s, "public_score", "--") or "--")
                priv = str(getattr(s, "private_score", "--") or "--")
                st = str(getattr(s, "status", "")).split(".")[-1]
                lines.append(f"  {dt:<16}  {fn:<24}  Pub: {pub:<10}  Priv: {priv:<10}  [{st}]")
        except Exception as exc:
            lines.append(f"  [Submissions unavailable — ensure competition rules accepted: {exc}]")

        lines.append("")
        lines.append("── Public Leaderboard (Top 15) ───────────────────────────────")
        try:
            with protect_stdout():
                lb = api.competition_leaderboard_view(slug, page_size=15) or []
            if not lb:
                lines.append("  (Leaderboard empty or unavailable)")
            for rank, row in enumerate(lb[:15], start=1):
                if row is None:
                    continue
                team = str(getattr(row, "team_name", ""))[:32]
                score = str(getattr(row, "score", ""))
                dt = str(getattr(row, "submission_date", ""))[:10]
                lines.append(f"  #{rank:<3}  {team:<34}  Score: {score:<12}  ({dt})")
        except Exception as exc:
            lines.append(f"  [Leaderboard unavailable: {exc}]")

    elif category == "models":
        stage_kind = "model"
        lines.append(f"Model Ref   : {ref}")
        lines.append(f"Kaggle URL  : https://www.kaggle.com/models/{ref}")
        lines.append("")
        lines.append("── Mountable Model Variations (use in Boot Wizard F5) ────────")
        try:
            with protect_stdout():
                mdl = api.model_get(ref)
            insts = getattr(mdl, "instances", None) or []
            if not insts:
                lines.append(
                    f"  Tip: format as '{ref}/<framework>/<variation>' (e.g. {ref}/transformers/default)"
                )
            for idx, inst in enumerate(insts[:25]):
                fw = getattr(inst, "framework", "") or ""
                slug = getattr(inst, "slug", "") or ""
                fw_clean = str(fw).split(".")[-1].lower()
                mount_id = f"{ref}/{fw_clean}/{slug}" if (fw_clean and slug) else str(getattr(inst, "url", ref))
                if idx == 0 and "/" in mount_id and not mount_id.startswith("http"):
                    stage_value = mount_id
                lines.append(f"  • {mount_id}")
        except Exception as exc:
            lines.append(f"  [Variation lookup note: {exc}]")
            lines.append(f"  Format in F5 Boot Wizard: {ref}/<framework>/<variation>")

    elif category == "my_kernels":
        can_download = True
        st_info = get_kernel_status(api, ref)
        lines.append(f"Kernel Ref  : {ref}")
        lines.append(f"Kaggle URL  : https://www.kaggle.com/code/{ref}")
        lines.append(f"Live Status : {st_info.get('status', 'UNKNOWN')}")
        if st_info.get("failure_message"):
            lines.append(f"Failure Msg : {st_info['failure_message']}")
        lines.append("")
        lines.append("Tip: Click 'Download to ./kaggle_downloads' below to pull saved Kernel outputs.")

    return {
        "category": category,
        "ref": ref,
        "text": "\n".join(lines),
        "stage_kind": stage_kind,
        "stage_value": stage_value,
        "can_download": can_download,
    }


def download_kaggle_hub_item(
    settings: Settings,
    category: str,
    ref: str,
    base_dir: str = "./kaggle_downloads",
) -> str:
    """Download a Kaggle Dataset, Competition archive, or Kernel output into `./kaggle_downloads`."""
    api = get_kaggle_api(settings)
    safe_sub = ref.replace("/", "__").strip("_") or "item"
    dest = Path(base_dir).resolve() / safe_sub
    dest.mkdir(parents=True, exist_ok=True)

    if category in {"datasets", "my_datasets"}:
        with protect_stdout():
            api.dataset_download_files(ref, path=str(dest), force=True, quiet=True, unzip=True)
        return str(dest)

    if category == "competitions":
        slug = clean_competition_slug(ref)
        with protect_stdout():
            api.competition_download_files(slug, path=str(dest), force=True, quiet=True)
        return str(dest)

    if category == "my_kernels":
        with protect_stdout():
            api.kernels_output(ref, path=str(dest), force=True, quiet=True)
        return str(dest)

    raise ValueError(f"Download not supported for category '{category}'")


def fetch_kernel_logs(settings: Settings, kernel_ref: str, tail_lines: int = 120) -> str:
    """Fetch last execution logs of a Kaggle Kernel (`username/slug`)."""
    ref = str(kernel_ref or "").strip()
    if not ref:
        raise ValueError("Kernel ref cannot be empty.")
    api = get_kaggle_api(settings)
    with protect_stdout():
        raw = api.kernels_logs(ref)

    text = ""
    if isinstance(raw, dict):
        text = str(raw.get("log") or raw.get("output") or json.dumps(raw, indent=2))
    elif isinstance(raw, list):
        parts = []
        for entry in raw:
            if isinstance(entry, dict):
                t = entry.get("time", "")
                d = entry.get("data", "")
                parts.append(f"[{t}] {d}" if t else str(d))
            else:
                parts.append(str(entry))
        text = "".join(parts)
    else:
        raw_str = str(raw or "")
        stripped = raw_str.strip()
        if stripped.startswith(("[", "{")):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    lines_out = []
                    for entry in parsed:
                        if isinstance(entry, dict):
                            lines_out.append(str(entry.get("data", entry)))
                        else:
                            lines_out.append(str(entry))
                    text = "".join(lines_out)
                elif isinstance(parsed, dict) and "log" in parsed:
                    text = str(parsed["log"])
                else:
                    text = raw_str
            except Exception:
                text = raw_str
        else:
            text = raw_str

    lines = [ln.rstrip("\r") for ln in text.splitlines() if ln.strip() != ""]
    if not lines:
        return "(No execution logs available for this kernel.)"
    if tail_lines > 0 and len(lines) > tail_lines:
        lines = lines[-tail_lines:]
    return "\n".join(lines)


def delete_kaggle_kernel(settings: Settings, kernel_ref: str) -> dict[str, Any]:
    """Delete/cancel a Kaggle Kernel owned by the current account (`no_confirm=True`)."""
    ref = str(kernel_ref or "").strip()
    if not ref:
        raise ValueError("Kernel ref cannot be empty.")
    api = get_kaggle_api(settings)
    with protect_stdout():
        api.kernels_delete(ref, no_confirm=True)
    return {"ok": True, "ref": ref}


def fetch_competition_leaderboard(
    settings: Settings,
    competition: str,
    *,
    page_size: int = 20,
) -> dict[str, Any]:
    """Fetch structured public leaderboard rows for a Kaggle Competition."""
    slug = clean_competition_slug(competition)
    if not slug:
        raise ValueError("Competition slug cannot be empty.")
    limit = max(1, min(100, int(page_size)))
    api = get_kaggle_api(settings)
    with protect_stdout():
        try:
            lb = api.competition_leaderboard_view(slug, page_size=limit) or []
        except TypeError:
            lb = api.competition_leaderboard_view(slug) or []

    entries: list[dict[str, Any]] = []
    for rank, row in enumerate(lb[:limit], start=1):
        if row is None:
            continue
        entries.append(
            {
                "rank": rank,
                "team_name": str(getattr(row, "team_name", "") or ""),
                "score": str(getattr(row, "score", "") or ""),
                "submission_date": str(getattr(row, "submission_date", "") or "")[:19],
            }
        )
    return {
        "competition": slug,
        "count": len(entries),
        "entries": entries,
    }


def check_daily_submission_allowance(api: Any, competition_slug: str) -> dict[str, Any]:
    """Check remaining daily submission allowance for a competition when exposed by Kaggle SDK."""
    slug = clean_competition_slug(competition_slug)
    if not slug:
        return {
            "available": False,
            "source": "unavailable",
            "submitted_today": None,
            "remaining_today": None,
            "max_daily": None,
            "limited_by_total": False,
        }

    # Primary path: kaggle>=2.2.0 native `competition_get_submission_limits`
    no_team_reason = False
    limits_fn = getattr(api, "competition_get_submission_limits", None)
    if callable(limits_fn):
        try:
            with protect_stdout():
                lim = limits_fn(slug)
            if lim is not None:
                num_allowed_now = getattr(lim, "num_allowed_now", None)
                if num_allowed_now is not None:
                    nt = int(getattr(lim, "num_today", 0) or 0)
                    ntot = int(getattr(lim, "num_total", 0) or 0)
                    rem = int(num_allowed_now)
                    limited_by_total = bool(getattr(lim, "limited_by_total", False))
                    # Kaggle SDK returns all zeros when user has not joined/formed a team yet;
                    # fall through to competitions_list + submissions fallback before giving up.
                    if nt == 0 and ntot == 0 and rem == 0 and not limited_by_total:
                        no_team_reason = True
                    else:
                        return {
                            "available": True,
                            "source": "submission_limits",
                            "submitted_today": nt,
                            "total_submissions": ntot,
                            "remaining_today": rem,
                            "max_daily": (nt + rem) if not limited_by_total else None,
                            "limited_by_total": limited_by_total,
                        }
        except Exception:
            pass

    # Fallback path: inspect `max_daily_submissions` on competition metadata + UTC submissions today
    list_fn = getattr(api, "competitions_list", None)
    subs_fn = getattr(api, "competition_submissions", None)
    if callable(list_fn) and callable(subs_fn):
        try:
            with protect_stdout():
                try:
                    resp = list_fn(search=slug, page_size=20)
                except TypeError:
                    resp = list_fn(search=slug)
            comps = (getattr(resp, "competitions", resp) if resp is not None else []) or []
            matched = next(
                (c for c in comps if c is not None and clean_competition_slug(getattr(c, "ref", "")) == slug),
                None,
            )
            max_daily_raw = getattr(matched, "max_daily_submissions", None) if matched is not None else None
            if max_daily_raw is not None and int(max_daily_raw) > 0:
                max_daily = int(max_daily_raw)
                with protect_stdout():
                    try:
                        subs = subs_fn(slug, page_size=50) or []
                    except TypeError:
                        subs = subs_fn(slug) or []
                today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
                submitted_today = 0
                for sub in subs:
                    if sub is None:
                        continue
                    dt_str = str(getattr(sub, "date", "") or "").strip()
                    st_name = str(getattr(sub, "status", "") or "").split(".")[-1].strip().upper()
                    if dt_str.startswith(today_utc) and st_name not in _FAILED_SUBMISSION_STATUSES:
                        submitted_today += 1
                remaining = max(0, max_daily - submitted_today)
                return {
                    "available": True,
                    "source": "competitions_list_and_submissions",
                    "submitted_today": submitted_today,
                    "remaining_today": remaining,
                    "max_daily": max_daily,
                    "limited_by_total": False,
                }
        except Exception:
            pass

    out_unavail: dict[str, Any] = {
        "available": False,
        "source": "submission_limits" if no_team_reason else "unavailable",
        "submitted_today": 0 if no_team_reason else None,
        "remaining_today": None,
        "max_daily": None,
        "limited_by_total": False,
    }
    if no_team_reason:
        out_unavail["reason"] = "no_team_or_uninitialized_limits"
    return out_unavail


def fetch_competition_submissions(
    settings: Settings,
    competition: str,
    *,
    page_size: int = 20,
) -> dict[str, Any]:
    """Fetch structured recent submissions and daily allowance for a Kaggle Competition."""
    slug = clean_competition_slug(competition)
    if not slug:
        raise ValueError("Competition slug cannot be empty.")
    limit = max(1, min(100, int(page_size)))
    api = get_kaggle_api(settings)
    with protect_stdout():
        try:
            subs = api.competition_submissions(slug, page_size=limit) or []
        except TypeError:
            subs = api.competition_submissions(slug) or []

    rows: list[dict[str, Any]] = []
    for sub in subs[:limit]:
        if sub is None:
            continue
        rows.append(
            {
                "date": str(getattr(sub, "date", "") or "")[:19],
                "file_name": str(getattr(sub, "file_name", "") or ""),
                "description": str(getattr(sub, "description", "") or ""),
                "public_score": str(getattr(sub, "public_score", "--") or "--"),
                "private_score": str(getattr(sub, "private_score", "--") or "--"),
                "status": str(getattr(sub, "status", "") or "").split(".")[-1],
                "ref": str(getattr(sub, "ref", "") or ""),
            }
        )
    allowance = check_daily_submission_allowance(api, slug)
    return {
        "competition": slug,
        "count": len(rows),
        "submissions": rows,
        "daily_allowance": allowance,
    }


def validate_submission_csv(
    local_csv_path: str | Path,
    *,
    max_check_rows: int = 500_000,
) -> dict[str, Any]:
    """Submission Gatekeeper CSV validator.

    Verifies:
    - File exists and is non-empty (>0 bytes)
    - Valid UTF-8 text (no NUL bytes / binary payload)
    - Non-empty header row without blank or duplicate column names
    - At least 1 data row, uniform column counts across rows
    - Zero empty/blank cells and zero NaN / +/-Inf / non-finite prediction values
    """
    raw_path = Path(local_csv_path).expanduser()
    csv_path = raw_path.resolve()
    base: dict[str, Any] = {
        "valid": False,
        "exists": False,
        "path": str(csv_path),
        "size_bytes": 0,
        "columns": [],
        "num_columns": 0,
        "row_count": 0,
        "checked_rows": 0,
        "truncated_check": False,
        "empty_cell_count": 0,
        "non_finite_count": 0,
        "ragged_row_count": 0,
        "errors": [],
    }
    if not csv_path.is_file():
        base["errors"] = [f"Submission file not found: {csv_path}"]
        return base

    base["exists"] = True
    if is_secret_file(raw_path) or is_secret_file(csv_path):
        base["errors"] = [
            f"Refused secret/credential file '{csv_path.name}' as a competition submission."
        ]
        return base

    size_bytes = csv_path.stat().st_size
    base["size_bytes"] = size_bytes
    if size_bytes <= 0:
        base["errors"] = ["Submission CSV is empty (0 bytes)."]
        return base

    with open(csv_path, "rb") as bf:
        head = bf.read(8192)
    if b"\x00" in head:
        base["errors"] = ["Submission file appears to be binary (contains NUL bytes), not a valid CSV."]
        return base

    errors: list[str] = []
    max_error_samples = 20

    def _add_err(msg: str) -> None:
        if len(errors) < max_error_samples:
            errors.append(msg)

    row_count = 0
    checked_rows = 0
    truncated_check = False
    empty_cell_count = 0
    non_finite_count = 0
    ragged_row_count = 0
    columns: list[str] = []

    try:
        with open(csv_path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            raw_header = next(reader, None)
            if raw_header is None or not raw_header:
                _add_err("Submission CSV has no header row.")
            else:
                columns = [c.strip() for c in raw_header]
                if any(not col for col in columns):
                    _add_err("Submission CSV header contains empty column name(s).")
                if len(set(columns)) != len(columns):
                    _add_err(f"Submission CSV header contains duplicate column names: {columns}.")

                expected_cols = len(columns)
                pred_start_idx = 1 if expected_cols >= 2 else 0

                for row in reader:
                    row_count += 1
                    if max_check_rows > 0 and checked_rows >= max_check_rows:
                        truncated_check = True
                        continue
                    checked_rows += 1

                    if not row:
                        ragged_row_count += 1
                        _add_err(f"Row {row_count}: blank/empty line in CSV.")
                        continue

                    if len(row) != expected_cols:
                        ragged_row_count += 1
                        _add_err(
                            f"Row {row_count}: expected {expected_cols} columns, got {len(row)}."
                        )
                        continue

                    for col_idx, raw_cell in enumerate(row):
                        cell = raw_cell.strip()
                        col_name = columns[col_idx] or f"col_{col_idx}"
                        if cell == "":
                            empty_cell_count += 1
                            _add_err(f"Row {row_count}, column '{col_name}': empty prediction/value cell.")
                            continue
                        low = cell.lower()
                        if low in _NON_FINITE_TOKENS:
                            non_finite_count += 1
                            _add_err(
                                f"Row {row_count}, column '{col_name}': non-finite value {raw_cell!r}."
                            )
                            continue
                        if col_idx >= pred_start_idx:
                            try:
                                num = float(cell)
                            except ValueError:
                                continue
                            if not math.isfinite(num):
                                non_finite_count += 1
                                _add_err(
                                    f"Row {row_count}, column '{col_name}': non-finite numeric value {raw_cell!r}."
                                )

                if row_count == 0:
                    _add_err("Submission CSV contains only a header and 0 data rows.")
    except UnicodeDecodeError as exc:
        _add_err(f"Submission CSV is not valid UTF-8 text: {exc}")
    except csv.Error as exc:
        _add_err(f"Submission CSV parsing error: {exc}")

    base.update(
        {
            "valid": len(errors) == 0,
            "columns": columns,
            "num_columns": len(columns),
            "row_count": row_count,
            "checked_rows": checked_rows,
            "truncated_check": truncated_check,
            "empty_cell_count": empty_cell_count,
            "non_finite_count": non_finite_count,
            "ragged_row_count": ragged_row_count,
            "errors": errors,
        }
    )
    return base


def submit_competition_file(
    settings: Settings,
    competition: str,
    local_csv_path: str,
    message: str = "Submitted via kgsh",
    *,
    cv_score: str = "",
    allow_last_submission: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """Submit a local CSV prediction file to a Kaggle Competition (protected by Submission Gatekeeper)."""
    slug = clean_competition_slug(competition)
    if not slug:
        raise ValueError("Competition slug cannot be empty.")
    raw_path = Path(local_csv_path).expanduser()
    csv_path = raw_path.resolve()
    if not csv_path.is_file():
        raise FileNotFoundError(f"Submission file not found: {csv_path}")
    if is_secret_file(raw_path) or is_secret_file(csv_path):
        raise PermissionError(
            f"Submission Gatekeeper refused secret/credential file '{csv_path.name}' to prevent secret exfiltration."
        )

    validation: dict[str, Any] | None = None
    if validate:
        validation = validate_submission_csv(csv_path)
        if not validation["valid"]:
            summary = "; ".join(validation["errors"][:5])
            raise ValueError(f"Submission Gatekeeper blocked invalid CSV '{csv_path.name}': {summary}")

    api = get_kaggle_api(settings)
    allowance = check_daily_submission_allowance(api, slug)
    if allowance.get("available"):
        rem = allowance.get("remaining_today")
        if rem is not None and int(rem) <= 0:
            raise RuntimeError(
                f"Submission Gatekeeper blocked submission to '{slug}': "
                "0 daily submissions remaining today."
            )
        if rem is not None and int(rem) == 1 and not allow_last_submission:
            raise RuntimeError(
                f"Submission Gatekeeper blocked submission to '{slug}': "
                "only 1 daily submission remaining. Pass allow_last_submission=True "
                "to explicitly consume your final daily submission."
            )

    clean_msg = " ".join(str(message or "Submitted via kgsh").split()) or "Submitted via kgsh"
    clean_cv = " ".join(str(cv_score or "").split())
    if clean_cv and clean_cv not in clean_msg:
        clean_msg = f"{clean_msg} | CV={clean_cv}"

    with protect_stdout():
        res = api.competition_submit(str(csv_path), clean_msg, slug, quiet=True)
    out: dict[str, Any] = {
        "ok": True,
        "competition": slug,
        "file": str(csv_path),
        "message": clean_msg,
        "result": str(res or "Submitted"),
        "daily_allowance": allowance,
    }
    if validation is not None:
        out["validation"] = {
            "valid": validation["valid"],
            "columns": validation["columns"],
            "row_count": validation["row_count"],
            "size_bytes": validation["size_bytes"],
        }
    return out
