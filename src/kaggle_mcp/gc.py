"""Safe Garbage Collector for managed ephemeral Kaggle kernels and temporary kgsh datasets."""

from __future__ import annotations

from typing import Any

from .config import Settings, load_all_sessions
from .launcher import (
    TERMINAL_KERNEL_STATUSES,
    get_kaggle_api,
    get_kernel_status,
    protect_stdout,
    strip_kernel_version,
)

_MAX_LIST_PAGES = 10
_ACTIVE_SESSION_STATUSES = {"", "ready", "provisioning", "unreachable"}


def is_managed_temp_dataset(settings: Settings, dataset_ref: str) -> bool:
    """Return True iff `dataset_ref` is a kgsh-managed temporary dataset owned by this account.

    Strictly matches ONLY:
    - `kgsh-code` / `kgsh-code-*`
    - `kgsh-wheels` / `kgsh-wheels-*`
    - `<settings.state_dataset_slug>` / `<settings.state_dataset_slug>-*`
    - `kaggle-mcp-state` / `kaggle-mcp-state-*`

    User-authored datasets and datasets owned by other accounts ALWAYS return False.
    """
    base = str(dataset_ref or "").strip()
    if not base or "/" not in base:
        return False
    parts = [p for p in base.split("/") if p]
    if len(parts) != 2:
        return False
    owner, slug = parts[0], parts[1]
    if owner.lower() != settings.kaggle_username.lower():
        return False

    slug_low = slug.lower()
    managed_prefixes = {
        "kgsh-code",
        "kgsh-wheels",
        "kaggle-mcp-state",
        settings.state_dataset_slug.strip().lower(),
    }
    for prefix in managed_prefixes:
        if not prefix:
            continue
        if slug_low == prefix or slug_low.startswith(f"{prefix}-"):
            return True
    return False


def _paginate_kernels(api: Any) -> list[Any]:
    seen_refs: set[str] = set()
    items: list[Any] = []
    for page in range(1, _MAX_LIST_PAGES + 1):
        with protect_stdout():
            batch = api.kernels_list(mine=True, page=page, page_size=100) or []
        if not batch:
            break
        added = 0
        for item in batch:
            if item is None:
                continue
            ref = strip_kernel_version(str(getattr(item, "ref", "") or "")).lower()
            if not ref or ref in seen_refs:
                continue
            seen_refs.add(ref)
            items.append(item)
            added += 1
        if added == 0 or len(batch) < 100:
            break
    return items


def _paginate_datasets(api: Any) -> list[Any]:
    seen_refs: set[str] = set()
    items: list[Any] = []
    for page in range(1, _MAX_LIST_PAGES + 1):
        with protect_stdout():
            batch = api.dataset_list(mine=True, page=page) or []
        if not batch:
            break
        added = 0
        for item in batch:
            if item is None:
                continue
            ref = str(getattr(item, "ref", "") or "").strip().lower()
            if not ref or ref in seen_refs:
                continue
            seen_refs.add(ref)
            items.append(item)
            added += 1
        if added == 0:
            break
    return items


def _collect_protected_refs(api: Any, settings: Settings) -> tuple[set[str], set[str], list[str]]:
    """Determine kernel & dataset refs referenced by active sessions in `sessions.json`."""
    protected_kernels: set[str] = set()
    protected_datasets: set[str] = set()
    protected_slots: list[str] = []

    sessions = load_all_sessions()
    for slot, sess in sessions.items():
        base_kref = strip_kernel_version(sess.kernel_ref or "")
        is_active_local = (sess.status or "").strip().lower() in _ACTIVE_SESSION_STATUSES

        # Determine if session is definitely active (fail-safe: protect unless confirmed stopped/terminal)
        protect_session = is_active_local
        if not protect_session and base_kref and settings.is_ephemeral_managed_kernel(base_kref):
            kstatus = get_kernel_status(api, base_kref).get("status", "UNKNOWN")
            if kstatus not in TERMINAL_KERNEL_STATUSES and kstatus != "NOT_CREATED_YET":
                protect_session = True
        elif protect_session and sess.mode == "batch" and base_kref:
            # Batch sessions keep status="ready" until cleaned; unprotect ONLY if confirmed terminal
            kstatus = get_kernel_status(api, base_kref).get("status", "UNKNOWN")
            if kstatus in TERMINAL_KERNEL_STATUSES or kstatus == "NOT_CREATED_YET":
                protect_session = False

        if not protect_session:
            continue

        protected_slots.append(slot)
        if base_kref:
            protected_kernels.add(base_kref.lower())
        if sess.state_dataset_ref:
            protected_datasets.add(sess.state_dataset_ref.strip().lower())
        # Also protect the slot's canonical state dataset & code dataset while session is active
        protected_datasets.add(settings.state_dataset_ref_for_slot(slot).lower())
        protected_datasets.add(f"{settings.kaggle_username}/kgsh-code-{slot}".lower())

    return protected_kernels, protected_datasets, sorted(protected_slots)


def list_managed_resources(settings: Settings) -> dict[str, Any]:
    """Discover kgsh-managed ephemeral kernels & temporary datasets and classify protection state."""
    api = get_kaggle_api(settings)
    protected_kernels, protected_datasets, protected_slots = _collect_protected_refs(api, settings)

    kernels_out: list[dict[str, Any]] = []
    for krn in _paginate_kernels(api):
        raw_ref = str(getattr(krn, "ref", "") or "").strip()
        ref = strip_kernel_version(raw_ref)
        if not settings.is_ephemeral_managed_kernel(ref):
            continue

        ref_low = ref.lower()
        kinfo = get_kernel_status(api, ref)
        kstatus = str(kinfo.get("status") or "UNKNOWN").upper()

        protected = False
        reason = "stale_managed_kernel"
        if ref_low in protected_kernels:
            protected = True
            reason = "active_local_session"
        elif kstatus not in TERMINAL_KERNEL_STATUSES and kstatus != "NOT_CREATED_YET":
            # Fail-closed on RUNNING, QUEUED, NEW, UNKNOWN, or any unrecognized active state
            protected = True
            reason = f"remote_kernel_{kstatus.lower()}"

        kernels_out.append(
            {
                "ref": ref,
                "title": str(getattr(krn, "title", "") or ref),
                "status": kstatus,
                "protected": protected,
                "reason": reason,
            }
        )

    datasets_out: list[dict[str, Any]] = []
    for ds in _paginate_datasets(api):
        ref = str(getattr(ds, "ref", "") or "").strip()
        if not is_managed_temp_dataset(settings, ref):
            continue

        ref_low = ref.lower()
        protected = ref_low in protected_datasets
        reason = "active_local_session" if protected else "stale_managed_dataset"
        datasets_out.append(
            {
                "ref": ref,
                "title": str(getattr(ds, "title", "") or ref),
                "total_bytes": int(getattr(ds, "total_bytes", 0) or 0),
                "protected": protected,
                "reason": reason,
            }
        )

    return {
        "kernels": kernels_out,
        "datasets": datasets_out,
        "protected_sessions": protected_slots,
    }


def run_gc(
    settings: Settings,
    *,
    dry_run: bool = True,
    include_datasets: bool = True,
    include_kernels: bool = True,
) -> dict[str, Any]:
    """Identify (and when `dry_run=False`, safely delete) stale kgsh-managed kernels & temp datasets.

    Defaults to `dry_run=True` for safety. NEVER deletes user-authored kernels/datasets or
    resources referenced by active RUNNING/QUEUED sessions.
    """
    discovered = list_managed_resources(settings)
    candidate_kernels: list[dict[str, Any]] = []
    protected_kernels: list[dict[str, Any]] = []
    candidate_datasets: list[dict[str, Any]] = []
    protected_datasets: list[dict[str, Any]] = []

    if include_kernels:
        for item in discovered["kernels"]:
            if item["protected"]:
                protected_kernels.append(item)
            else:
                candidate_kernels.append(item)

    if include_datasets:
        for item in discovered["datasets"]:
            if item["protected"]:
                protected_datasets.append(item)
            else:
                candidate_datasets.append(item)

    deleted_kernels: list[str] = []
    deleted_datasets: list[str] = []
    errors: list[dict[str, str]] = []

    if not dry_run and (candidate_kernels or candidate_datasets):
        api = get_kaggle_api(settings)

        for item in candidate_kernels:
            ref = item["ref"]
            # Defense-in-depth re-check right before delete
            if not settings.is_ephemeral_managed_kernel(ref):
                errors.append({"kind": "kernel", "ref": ref, "error": "Refused non-managed kernel"})
                continue
            try:
                with protect_stdout():
                    api.kernels_delete(ref, no_confirm=True)
                deleted_kernels.append(ref)
            except Exception as exc:
                errors.append({"kind": "kernel", "ref": ref, "error": str(exc)})

        for item in candidate_datasets:
            ref = item["ref"]
            # Defense-in-depth re-check right before delete
            if not is_managed_temp_dataset(settings, ref):
                errors.append({"kind": "dataset", "ref": ref, "error": "Refused non-managed dataset"})
                continue
            owner, slug = ref.split("/", 1)
            try:
                with protect_stdout():
                    api.dataset_delete(owner, slug, no_confirm=True)
                deleted_datasets.append(ref)
            except Exception as exc:
                errors.append({"kind": "dataset", "ref": ref, "error": str(exc)})

    return {
        "ok": len(errors) == 0,
        "dry_run": bool(dry_run),
        "candidates": {
            "kernels": candidate_kernels,
            "datasets": candidate_datasets,
        },
        "protected": {
            "kernels": protected_kernels,
            "datasets": protected_datasets,
        },
        "deleted": {
            "kernels": deleted_kernels,
            "datasets": deleted_datasets,
        },
        "errors": errors,
        "summary": {
            "candidate_kernels": len(candidate_kernels),
            "candidate_datasets": len(candidate_datasets),
            "deleted_kernels": len(deleted_kernels),
            "deleted_datasets": len(deleted_datasets),
            "protected_count": len(protected_kernels) + len(protected_datasets),
            "error_count": len(errors),
        },
    }
