"""Comprehensive offline unit & security tests for kgsh v1.2 MCP tools, resources, prompts, Gatekeeper, and CLI."""

from __future__ import annotations

import hashlib
import json
import sys
import time
import types
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kaggle_mcp import kaggle_hub, server
from kaggle_mcp.client import WorkerClient
from kaggle_mcp.config import ActiveSession, Settings, save_active_session

# ---------------------------------------------------------------------------
# 1. Submission Gatekeeper (`kaggle_hub.py` + `kaggle_submit`)
# ---------------------------------------------------------------------------


def test_validate_submission_csv_accepts_valid_and_rejects_bad_csvs(tmp_path: Path) -> None:
    good = tmp_path / "submission.csv"
    good.write_text("id,target\n1,0.125\n2,0.875\n", encoding="utf-8")
    res_good = kaggle_hub.validate_submission_csv(good)
    assert res_good["valid"] is True
    assert res_good["columns"] == ["id", "target"]
    assert res_good["row_count"] == 2
    assert res_good["empty_cell_count"] == 0
    assert res_good["non_finite_count"] == 0

    # Missing file
    res_missing = kaggle_hub.validate_submission_csv(tmp_path / "nope.csv")
    assert res_missing["valid"] is False
    assert res_missing["exists"] is False

    # Empty 0-byte CSV
    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")
    assert kaggle_hub.validate_submission_csv(empty)["valid"] is False

    # Binary NUL bytes
    binary = tmp_path / "binary.csv"
    binary.write_bytes(b"id,pred\n1,\x00\x01\n")
    res_bin = kaggle_hub.validate_submission_csv(binary)
    assert res_bin["valid"] is False
    assert any("binary" in e.lower() for e in res_bin["errors"])

    # Invalid UTF-8
    bad_utf8 = tmp_path / "bad_utf8.csv"
    bad_utf8.write_bytes(b"id,pred\n1,\xff\xfe\n")
    res_utf8 = kaggle_hub.validate_submission_csv(bad_utf8)
    assert res_utf8["valid"] is False
    assert any("utf-8" in e.lower() for e in res_utf8["errors"])

    # Header-only (0 data rows)
    hdr_only = tmp_path / "header_only.csv"
    hdr_only.write_text("id,pred\n", encoding="utf-8")
    res_hdr = kaggle_hub.validate_submission_csv(hdr_only)
    assert res_hdr["valid"] is False
    assert any("0 data rows" in e for e in res_hdr["errors"])

    # Duplicate / empty header column
    dup_hdr = tmp_path / "dup_hdr.csv"
    dup_hdr.write_text("id,pred,pred\n1,0.1,0.2\n", encoding="utf-8")
    assert kaggle_hub.validate_submission_csv(dup_hdr)["valid"] is False

    blank_hdr = tmp_path / "blank_hdr.csv"
    blank_hdr.write_text("id, \n1,0.1\n", encoding="utf-8")
    assert kaggle_hub.validate_submission_csv(blank_hdr)["valid"] is False

    # Ragged column count
    ragged = tmp_path / "ragged.csv"
    ragged.write_text("id,pred\n1,0.1\n2,0.2,extra\n", encoding="utf-8")
    res_rag = kaggle_hub.validate_submission_csv(ragged)
    assert res_rag["valid"] is False
    assert res_rag["ragged_row_count"] == 1

    # Empty prediction cell
    blank_cell = tmp_path / "blank_cell.csv"
    blank_cell.write_text("id,pred\n1,0.5\n2,   \n", encoding="utf-8")
    res_blank = kaggle_hub.validate_submission_csv(blank_cell)
    assert res_blank["valid"] is False
    assert res_blank["empty_cell_count"] == 1

    # NaN / Inf / -Inf / overflowed float (1e500)
    for bad_val in ("NaN", "nan", "Inf", "-inf", "+Infinity", "1e500"):
        bad_f = tmp_path / f"bad_{bad_val.replace('+', 'p').replace('-', 'm')}.csv"
        bad_f.write_text(f"id,pred\n1,0.5\n2,{bad_val}\n", encoding="utf-8")
        res_nf = kaggle_hub.validate_submission_csv(bad_f)
        assert res_nf["valid"] is False, f"Expected {bad_val} to be rejected"
        assert res_nf["non_finite_count"] == 1

    # Secret files (.env / kaggle.json) must be refused to prevent exfiltration
    env_secret = tmp_path / ".env"
    env_secret.write_text("KAGGLE_USERNAME,KAGGLE_KEY\nalice,secret\n", encoding="utf-8")
    res_sec = kaggle_hub.validate_submission_csv(env_secret)
    assert res_sec["valid"] is False
    assert any("secret" in e.lower() for e in res_sec["errors"])


def test_submission_gatekeeper_daily_allowance_guards_last_and_zero_remaining(
    tmp_path: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    csv_file = tmp_path / "sub.csv"
    csv_file.write_text("id,pred\n1,0.42\n2,0.88\n", encoding="utf-8")

    # Secret file raises PermissionError BEFORE touching Kaggle API
    env_file = tmp_path / ".env"
    env_file.write_text("id,pred\n1,0.42\n", encoding="utf-8")
    monkeypatch.setattr(
        kaggle_hub,
        "get_kaggle_api",
        lambda _s: (_ for _ in ()).throw(AssertionError("API must not be called for secret file")),
    )
    with pytest.raises(PermissionError, match="secret"):
        kaggle_hub.submit_competition_file(sample_settings, "titanic", str(env_file), "msg")

    # Invalid CSV raises ValueError BEFORE touching Kaggle API
    nan_csv = tmp_path / "nan.csv"
    nan_csv.write_text("id,pred\n1,NaN\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Gatekeeper"):
        kaggle_hub.submit_competition_file(sample_settings, "titanic", str(nan_csv), "msg")

    # Primary SDK path: `competition_get_submission_limits`
    submitted_calls: list[tuple[str, str, str]] = []
    limit_state: dict[str, Any] = {"num_today": 4, "num_total": 10, "num_allowed_now": 1, "limited_by_total": False}

    class FakeLimitsApi:
        def competition_get_submission_limits(self, slug: str) -> Any:
            return SimpleNamespace(**limit_state)

        def competition_submit(self, file_name: str, message: str, competition: str, quiet: bool = False) -> str:
            submitted_calls.append((file_name, message, competition))
            return "OK"

    monkeypatch.setattr(kaggle_hub, "get_kaggle_api", lambda _s: FakeLimitsApi())

    # 1 remaining -> BLOCKED unless allow_last_submission=True
    with pytest.raises(RuntimeError, match="allow_last_submission=True"):
        kaggle_hub.submit_competition_file(sample_settings, "titanic", str(csv_file), "v1")
    assert submitted_calls == []

    # 1 remaining + allow_last_submission=True -> ALLOWED and appends CV score
    ok_last = kaggle_hub.submit_competition_file(
        sample_settings,
        "titanic",
        str(csv_file),
        "lgbm v2\nmultiline",
        cv_score="0.8412",
        allow_last_submission=True,
    )
    assert ok_last["ok"] is True
    assert ok_last["message"] == "lgbm v2 multiline | CV=0.8412"
    assert ok_last["daily_allowance"]["remaining_today"] == 1
    assert len(submitted_calls) == 1

    # 0 remaining -> MUST STILL BLOCK even when allow_last_submission=True!
    limit_state.update({"num_today": 5, "num_allowed_now": 0})
    with pytest.raises(RuntimeError, match="0 daily submissions remaining"):
        kaggle_hub.submit_competition_file(
            sample_settings,
            "titanic",
            str(csv_file),
            "v3",
            allow_last_submission=True,
        )
    assert len(submitted_calls) == 1

    # Fallback path: all-zero (0,0,0) limits falls through to competitions_list + today's UTC submissions
    today_str = datetime.now(UTC).strftime("%Y-%m-%d 09:00:00")

    class FallbackQuotaApi:
        def competition_get_submission_limits(self, slug: str) -> Any:
            return SimpleNamespace(num_today=0, num_total=0, num_allowed_now=0, limited_by_total=False)

        def competitions_list(self, search: str = "", page_size: int = 20) -> Any:
            return SimpleNamespace(
                competitions=[SimpleNamespace(ref="titanic", max_daily_submissions=2)]
            )

        def competition_submissions(self, slug: str, page_size: int = 50) -> list[Any]:
            return [
                SimpleNamespace(date=today_str, status="COMPLETE"),
                SimpleNamespace(date=today_str, status="ERROR"),  # errors should not consume allowance
            ]

        def competition_submit(self, file_name: str, message: str, competition: str, quiet: bool = False) -> str:
            submitted_calls.append((file_name, message, competition))
            return "OK"

    monkeypatch.setattr(kaggle_hub, "get_kaggle_api", lambda _s: FallbackQuotaApi())
    # 2 max - 1 valid today = 1 remaining -> blocked without allow_last_submission=True!
    with pytest.raises(RuntimeError, match="only 1 daily submission remaining"):
        kaggle_hub.submit_competition_file(sample_settings, "titanic", str(csv_file), "fallback")
    assert len(submitted_calls) == 1


def test_mcp_kaggle_submit_from_remote_pulls_validates_and_blocks_secrets(
    tmp_path: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)

    # Secret remote path blocked BEFORE calling fs_pull
    monkeypatch.setattr(
        WorkerClient,
        "fs_pull",
        lambda self, remote_path, local_path: (_ for _ in ()).throw(AssertionError("Must not pull secret")),
    )
    with pytest.raises(PermissionError, match="secret"):
        server.kaggle_submit(
            competition="titanic",
            file_path="/kaggle/working/.env",
            message="exfil attempt",
            from_remote=True,
            slot="1",
        )

    # Valid remote pull -> submits and cleans up temp dir
    captured_tmp_dirs: list[Path] = []
    submitted: list[dict[str, Any]] = []

    def _fake_pull(self: WorkerClient, remote_path: str, local_path: str) -> dict[str, Any]:
        dest = Path(local_path)
        captured_tmp_dirs.append(dest)
        (dest / "submission.csv").write_text("id,pred\n1,0.91\n2,0.12\n", encoding="utf-8")
        return {"ok": True, "sample_files": ["submission.csv"]}

    class _OkApi:
        def competition_get_submission_limits(self, slug: str) -> Any:
            return SimpleNamespace(num_today=1, num_total=5, num_allowed_now=4, limited_by_total=False)

        def competition_submit(self, file_name: str, message: str, competition: str, quiet: bool = False) -> str:
            submitted.append({"file": file_name, "msg": message, "comp": competition})
            return "Submitted!"

    monkeypatch.setattr(WorkerClient, "fs_pull", _fake_pull)
    monkeypatch.setattr(kaggle_hub, "get_kaggle_api", lambda _s: _OkApi())

    out_raw = server.kaggle_submit(
        competition="https://www.kaggle.com/competitions/titanic/",
        file_path="/kaggle/working/submission.csv",
        message="xgb fold5",
        from_remote=True,
        slot="2",
        cv_score="0.835",
    )
    parsed = json.loads(out_raw)
    assert parsed["ok"] is True
    assert parsed["from_remote"] is True
    assert parsed["slot"] == "2"
    assert parsed["competition"] == "titanic"
    assert parsed["remote_path"] == "/kaggle/working/submission.csv"
    assert parsed["validation"]["row_count"] == 2
    assert len(submitted) == 1
    assert "CV=0.835" in submitted[0]["msg"]
    # Temporary staging directory must be cleaned up automatically
    assert len(captured_tmp_dirs) == 1
    assert not captured_tmp_dirs[0].exists()

    # Remote CSV containing NaN must be blocked before competition_submit
    def _fake_pull_nan(self: WorkerClient, remote_path: str, local_path: str) -> dict[str, Any]:
        dest = Path(local_path)
        (dest / "bad.csv").write_text("id,pred\n1,NaN\n", encoding="utf-8")
        return {"ok": True, "sample_files": ["bad.csv"]}

    monkeypatch.setattr(WorkerClient, "fs_pull", _fake_pull_nan)
    with pytest.raises(ValueError, match="Gatekeeper"):
        server.kaggle_submit(
            competition="titanic",
            file_path="/kaggle/working/bad.csv",
            message="bad nan",
            from_remote=True,
            slot="1",
        )
    assert len(submitted) == 1

    # Remote directory returning multiple CSVs MUST raise ValueError without calling competition_submit
    def _fake_pull_multi(self: WorkerClient, remote_path: str, local_path: str) -> dict[str, Any]:
        dest = Path(local_path)
        (dest / "a.csv").write_text("id,pred\n1,0.5\n", encoding="utf-8")
        (dest / "b.csv").write_text("id,pred\n1,0.6\n", encoding="utf-8")
        return {"ok": True, "extracted_count": 2, "sample_files": ["a.csv", "b.csv"]}

    monkeypatch.setattr(WorkerClient, "fs_pull", _fake_pull_multi)
    with pytest.raises(ValueError, match="single CSV file"):
        server.kaggle_submit(
            competition="titanic",
            file_path="/kaggle/working/preds",
            message="dir accident",
            from_remote=True,
            slot="1",
        )
    assert len(submitted) == 1


# ---------------------------------------------------------------------------
# 2. New & Upgraded MCP Tools (`fs_inspect`, `fs_sync`, `kaggle_hub`, `kaggle_up`)
# ---------------------------------------------------------------------------


def test_mcp_fs_inspect_all_5_actions_and_read_fallback(
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_load_settings_for_slot", lambda _s: sample_settings)
    monkeypatch.setattr(
        WorkerClient,
        "fs_list",
        lambda self, remote_path="/kaggle/working": [{"name": "train.py", "is_dir": False, "size_bytes": 120}],
    )
    monkeypatch.setattr(
        WorkerClient,
        "fs_inspect",
        lambda self, remote_path: {"path": remote_path, "kind": "table", "columns": ["id", "y"]},
    )
    monkeypatch.setattr(
        WorkerClient,
        "fs_find",
        lambda self, root="/kaggle/working", name_glob="": {"root": root, "matches": [{"name": "a.py"}]},
    )
    monkeypatch.setattr(
        WorkerClient,
        "fs_du",
        lambda self, remote_path="/kaggle/working": {"path": remote_path, "total_bytes": 4096, "children": []},
    )

    res_list = json.loads(server.fs_inspect(action="list", remote_path="/kaggle/working", slot="1"))
    assert res_list["count"] == 1 and res_list["entries"][0]["name"] == "train.py"

    res_insp = json.loads(server.fs_inspect(action="inspect", remote_path="/kaggle/working/sub.csv", slot="1"))
    assert res_insp["kind"] == "table" and res_insp["slot"] == "1"

    res_find = json.loads(server.fs_inspect(action="find", remote_path="/kaggle/working", name_glob="*.py", slot="1"))
    assert res_find["matches"][0]["name"] == "a.py"

    res_du = json.loads(server.fs_inspect(action="du", remote_path="/kaggle/working", slot="1"))
    assert res_du["total_bytes"] == 4096

    # Read action using WorkerClient.fs_read_lines when available
    monkeypatch.setattr(
        WorkerClient,
        "fs_read_lines",
        lambda self, remote_path, start_line=1, end_line=200: {
            "path": remote_path,
            "content": "line2\nline3",
            "sha256": "a" * 64,
            "total_lines": 10,
            "start_line": start_line,
            "end_line": end_line,
            "truncated": True,
        },
        raising=False,
    )
    res_read = json.loads(
        server.fs_inspect(action="read", remote_path="/kaggle/working/train.py", start_line=2, end_line=3, slot="2")
    )
    assert res_read["sha256"] == "a" * 64 and res_read["slot"] == "2"

    # Read action fallback to fs_read_text when fs_read_lines is absent
    monkeypatch.delattr(WorkerClient, "fs_read_lines", raising=False)
    sample_txt = "l1\nl2\nl3\nl4"
    monkeypatch.setattr(
        WorkerClient,
        "fs_read_text",
        lambda self, remote_path, max_bytes=32768: {
            "path": remote_path,
            "content": sample_txt,
            "truncated": False,
        },
    )
    res_fb = json.loads(
        server.fs_inspect(action="read", remote_path="/kaggle/working/train.py", start_line=2, end_line=3)
    )
    assert res_fb["content"] == "l2\nl3"
    assert res_fb["sha256"] == hashlib.sha256(sample_txt.encode("utf-8")).hexdigest()
    assert res_fb["total_lines"] == 4

    # Truncated fallback MUST NOT fabricate a partial SHA-256
    monkeypatch.setattr(
        WorkerClient,
        "fs_read_text",
        lambda self, remote_path, max_bytes=32768: {"path": remote_path, "content": "partial", "truncated": True},
    )
    res_trunc = json.loads(server.fs_inspect(action="read", remote_path="/kaggle/working/big.txt"))
    assert res_trunc["sha256"] == "" and res_trunc["truncated"] is True

    with pytest.raises(ValueError, match="action"):
        server.fs_inspect(action="delete")
    with pytest.raises(ValueError, match="start_line"):
        server.fs_inspect(action="read", start_line=0)
    with pytest.raises(ValueError, match="end_line"):
        server.fs_inspect(action="read", start_line=10, end_line=5)


def test_mcp_fs_sync_patch_text_and_publish_dataset(
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_load_settings_for_slot", lambda _s: sample_settings)
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)

    patch_calls: list[dict[str, Any]] = []

    def _fake_patch(
        self: WorkerClient,
        remote_path: str,
        old_text: str,
        new_text: str,
        *,
        expected_sha256: str = "",
        replace_all: bool = False,
    ) -> dict[str, Any]:
        patch_calls.append(
            {
                "slot": self.slot,
                "remote_path": remote_path,
                "old_text": old_text,
                "new_text": new_text,
                "expected_sha256": expected_sha256,
                "replace_all": replace_all,
            }
        )
        return {"ok": True, "path": remote_path, "replacements": 1, "new_sha256": "b" * 64}

    monkeypatch.setattr(WorkerClient, "fs_patch_text", _fake_patch, raising=False)

    # Missing or malformed expected_sha256 MUST be rejected (mandatory optimistic lock!)
    with pytest.raises(ValueError, match="expected_sha256"):
        server.fs_sync(
            direction="patch_text",
            remote_path="/kaggle/working/train.py",
            old_text="lr = 1e-3",
            new_text="lr = 3e-4",
            expected_sha256="",
        )
    with pytest.raises(ValueError, match="expected_sha256"):
        server.fs_sync(
            direction="patch_text",
            remote_path="/kaggle/working/train.py",
            old_text="lr = 1e-3",
            new_text="lr = 3e-4",
            expected_sha256="not-a-sha256",
        )

    valid_sha = "a1" * 32
    res_patch = json.loads(
        server.fs_sync(
            direction="patch_text",
            remote_path="/kaggle/working/train.py",
            old_text="lr = 1e-3",
            new_text="lr = 3e-4",
            expected_sha256=valid_sha,
            replace_all=True,
            slot="2",
        )
    )
    assert res_patch["ok"] is True and res_patch["slot"] == "2"
    assert patch_calls[0]["expected_sha256"] == valid_sha
    assert patch_calls[0]["replace_all"] is True

    # publish_dataset lazy-imports kaggle_mcp.p2p.publish_remote_file_via_gcs
    pub_calls: list[dict[str, Any]] = []
    fake_p2p = types.ModuleType("kaggle_mcp.p2p")

    def _fake_publish(
        settings: Settings,
        client: WorkerClient,
        remote_path: str,
        dataset_slug: str,
        title: str = "",
        public: bool = False,
    ) -> dict[str, Any]:
        pub_calls.append(
            {
                "username": settings.kaggle_username,
                "slot": client.slot,
                "remote_path": remote_path,
                "dataset_slug": dataset_slug,
                "title": title,
                "public": public,
            }
        )
        return {"ok": True, "dataset_ref": f"{settings.kaggle_username}/{dataset_slug}"}

    fake_p2p.publish_remote_file_via_gcs = _fake_publish  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kaggle_mcp.p2p", fake_p2p)

    with pytest.raises(ValueError, match="dataset_slug"):
        server.fs_sync(direction="publish_dataset", remote_path="/kaggle/working/ckpt.pt")

    res_pub = json.loads(
        server.fs_sync(
            direction="publish_dataset",
            remote_path="/kaggle/working/ckpt.pt",
            dataset_slug="my-lora-ckpt",
            title="My LoRA Ckpt",
            public=False,
            slot="1",
        )
    )
    assert res_pub["ok"] is True and res_pub["dataset_ref"] == "alice/my-lora-ckpt"
    assert pub_calls[0]["title"] == "My LoRA Ckpt" and pub_calls[0]["public"] is False

    # push/pull still require local_path
    with pytest.raises(ValueError, match="local_path"):
        server.fs_sync(direction="push", local_path="")


def test_mcp_kaggle_hub_all_4_actions(
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)

    class _HubApi:
        def dataset_list(self, search: str | None = None, mine: bool = False, page: int = 1) -> list[Any]:
            return [SimpleNamespace(ref="alice/ds1", title="DS1", vote_count=5, is_private=False, total_bytes=2048)]

        def dataset_list_files(self, ref: str, page_size: int = 40) -> Any:
            return SimpleNamespace(dataset_files=[SimpleNamespace(name="a.csv", total_bytes=1024)])

        def competition_leaderboard_view(self, slug: str, page_size: int = 20) -> list[Any]:
            return [SimpleNamespace(team_name="TopTeam", score="0.991", submission_date="2026-12-01")]

        def competition_submissions(self, slug: str, page_size: int = 20) -> list[Any]:
            return [
                SimpleNamespace(
                    date="2026-12-01 10:00:00",
                    file_name="sub.csv",
                    description="baseline",
                    public_score="0.88",
                    private_score="--",
                    status="COMPLETE",
                    ref="101",
                )
            ]

        def competition_get_submission_limits(self, slug: str) -> Any:
            return SimpleNamespace(num_today=2, num_total=5, num_allowed_now=3, limited_by_total=False)

    monkeypatch.setattr(kaggle_hub, "get_kaggle_api", lambda _s: _HubApi())

    s_res = json.loads(server.kaggle_hub(action="search", category="datasets", query="ds"))
    assert s_res["count"] == 1 and s_res["results"][0]["ref"] == "alice/ds1"

    i_res = json.loads(server.kaggle_hub(action="inspect", category="datasets", ref="alice/ds1"))
    assert "a.csv" in i_res["text"]

    lb_res = json.loads(server.kaggle_hub(action="leaderboard", ref="titanic"))
    assert lb_res["count"] == 1 and lb_res["entries"][0]["team_name"] == "TopTeam"

    sub_res = json.loads(server.kaggle_hub(action="submissions", ref="titanic"))
    assert sub_res["count"] == 1 and sub_res["daily_allowance"]["remaining_today"] == 3

    with pytest.raises(ValueError, match="category"):
        server.kaggle_hub(action="search", category="invalid")
    with pytest.raises(ValueError, match="action"):
        server.kaggle_hub(action="delete")


@pytest.mark.asyncio
async def test_mcp_kaggle_up_forwards_transport_and_clamps_queue_retries(
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)
    seen: list[dict[str, Any]] = []

    def _fake_launch_multi(**kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        return {"slot": "1", "transport": kwargs.get("transport"), "ready": True}

    monkeypatch.setattr(server, "launch_workers_multi", _fake_launch_multi)

    out = await server.kaggle_up(
        slot="1",
        transport="direct",
        queue_timeout_sec=180,
        queue_retries=9,  # must clamp to 3
    )
    assert json.loads(out)["transport"] == "direct"
    assert seen[-1]["transport"] == "direct"
    assert seen[-1]["queue_timeout_sec"] == 180
    assert seen[-1]["queue_retries"] == 3

    with pytest.raises(ValueError, match="Invalid transport"):
        await server.kaggle_up(transport="ftp")
    with pytest.raises(ValueError, match="queue_retries"):
        await server.kaggle_up(queue_retries=-1)


# ---------------------------------------------------------------------------
# 3. MCP Resources (zero-secret, zero-network, <5ms) & Prompts
# ---------------------------------------------------------------------------


def test_mcp_resources_sessions_quota_and_project_never_leak_secrets(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KAGGLE_API_TOKEN", "KGAT_never_expose_this_in_resources_777")
    monkeypatch.setattr(server, "_LAST_QUOTA_CACHE", None)

    save_active_session(
        ActiveSession(
            session_id="sess-live",
            worker_token="SUPER_SECRET_WORKER_TOKEN_XYZ",
            kernel_ref="alice/kaggle-mcp-worker",
            tunnel_url="https://kkb-prod.kaggle.net/k/12345/SUPER_SECRET_PROXY_TOK/proxy/proxy/8765?token=QTOK999",
            slot="1",
            accelerator="NvidiaTeslaT4",
            status="ready",
            attached=True,
        ),
        slot="1",
    )

    # 1. kgsh://sessions
    sessions_raw = server.resource_sessions()
    assert "SUPER_SECRET_WORKER_TOKEN_XYZ" not in sessions_raw
    assert "SUPER_SECRET_PROXY_TOK" not in sessions_raw
    assert "QTOK999" not in sessions_raw
    assert "worker_token" not in sessions_raw
    sessions_data = json.loads(sessions_raw)
    assert sessions_data["count"] == 1
    s1 = sessions_data["slots"]["1"]
    assert s1["slot"] == "1"
    assert s1["attached"] is True
    assert "***" in s1["endpoint"]

    # 2. kgsh://quota -> zero network, zero secrets, fast (<50ms)
    monkeypatch.setattr(
        server,
        "fetch_quota_summary",
        lambda _s: (_ for _ in ()).throw(AssertionError("kgsh://quota must not hit network")),
    )
    t0 = time.perf_counter()
    quota_raw = server.resource_quota()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 100.0
    assert "KGAT_never_expose_this_in_resources_777" not in quota_raw
    assert "SUPER_SECRET_WORKER_TOKEN_XYZ" not in quota_raw
    quota_data = json.loads(quota_raw)
    assert quota_data["active_slots_count"] == 1
    assert quota_data["active_gpu_slots"] == ["1"]
    assert "kaggle_quota" in quota_data["hint"]

    # After kaggle_quota() runs once, kgsh://quota surfaces the cached non-secret summary
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)
    monkeypatch.setattr(
        server,
        "fetch_quota_summary",
        lambda _s: {"username": "alice", "gpu": {"remaining_hours": 24.5, "total_hours": 30.0}, "tpu": {}},
    )
    server.kaggle_quota()
    quota_after = json.loads(server.resource_quota())
    assert quota_after["cached_quota"]["gpu"]["remaining_hours"] == 24.5
    assert "KGAT_never_expose" not in json.dumps(quota_after)

    # 3. kgsh://project -> `{}` when project module absent or kgsh.toml absent
    monkeypatch.setitem(sys.modules, "kaggle_mcp.project", None)  # type: ignore[arg-type]
    assert server.resource_project() == "{}"

    fake_project = types.ModuleType("kaggle_mcp.project")
    fake_project.load_project_config = lambda cwd=None: None  # type: ignore[attr-defined]
    fake_project.compute_spec_hash = lambda cfg: "deadbeef1234"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kaggle_mcp.project", fake_project)
    assert server.resource_project() == "{}"

    # When kgsh.toml is present, returns parsed config + spec_hash & scrubs any accidental secrets
    fake_project.load_project_config = lambda cwd=None: {  # type: ignore[attr-defined]
        "path": str(tmp_path / "kgsh.toml"),
        "worker": {"accelerator": "NvidiaL4", "datasets": ["alice/ds"]},
        "secrets": {"from_env": ["HF_TOKEN", "WANDB_API_KEY"]},
        "accidental_api_key": "KGAT_should_be_scrubbed_123",
    }
    proj_raw = server.resource_project()
    assert "KGAT_should_be_scrubbed_123" not in proj_raw
    proj_data = json.loads(proj_raw)
    assert proj_data["spec_hash"] == "deadbeef1234"
    assert proj_data["secrets"]["from_env"] == ["HF_TOKEN", "WANDB_API_KEY"]
    assert proj_data["accidental_api_key"] == "***REDACTED***"


def test_mcp_prompts_render_actionable_playbooks() -> None:
    oom_with_job = server.kgsh_debug_oom(slot="2", job_id="job_42")
    assert "slot `2`" in oom_with_job
    assert "job_42" in oom_with_job
    assert "CUDA_VRAM_OOM" in oom_with_job
    assert "HOST_RAM_OOM" in oom_with_job

    oom_no_job = server.kgsh_debug_oom(slot="1")
    assert "job_list" in oom_no_job

    train = server.kgsh_train_and_monitor(script="finetune.py", slot="2")
    assert "finetune.py" in train
    assert "SecretsVault" in train or "kgsh secret set" in train
    assert "kaggle_down" in train

    sub = server.kgsh_competition_submit(competition="arc-prize-2026", remote_csv="/kaggle/working/out.csv")
    assert "arc-prize-2026" in sub
    assert "/kaggle/working/out.csv" in sub
    assert "kaggle_submit" in sub
    assert "allow_last_submission=True" in sub


# ---------------------------------------------------------------------------
# 4. Full v1.2 CLI Wiring (`up`, `run`, `watch`, `forward`, `gc`, `clean`)
# ---------------------------------------------------------------------------


def test_cli_v12_wiring_run_watch_forward_gc_clean_and_up(
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)
    monkeypatch.setattr(server, "_load_settings_for_slot", lambda _s: sample_settings)

    # 1. `kgsh up --transport --queue-timeout --queue-retries`
    up_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        server,
        "launch_workers_multi",
        lambda **kw: (up_calls.append(kw), {"slot": "1", "transport": kw["transport"]})[1],
    )
    server._run_cli(["up", "--transport", "direct", "--queue-timeout", "90", "--queue-retries", "5"])
    assert json.loads(capsys.readouterr().out)["transport"] == "direct"
    assert up_calls[-1]["queue_timeout_sec"] == 90
    assert up_calls[-1]["queue_retries"] == 3

    # 2. `kgsh run` (options + `--pull` with/without value + `-- extra_args`)
    run_calls: list[dict[str, Any]] = []
    fake_runner = types.ModuleType("kaggle_mcp.runner")

    def _fake_run(settings: Settings, target: str, **kwargs: Any) -> dict[str, Any]:
        run_calls.append({"target": target, **kwargs})
        return {"ok": True, "exit_code": 0, "target": target}

    watch_calls: list[dict[str, Any]] = []

    def _fake_watch(settings: Settings, local_dir: str, **kwargs: Any) -> dict[str, Any]:
        watch_calls.append({"local_dir": local_dir, **kwargs})
        return {"ok": True, "pushes": 1}

    fake_runner.run_project_command = _fake_run  # type: ignore[attr-defined]
    fake_runner.watch_and_sync = _fake_watch  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kaggle_mcp.runner", fake_runner)

    server._run_cli(
        [
            "run",
            "train.py",
            "--detach",
            "--gpus",
            "0",
            "--pull",
            "./artifacts",
            "--down",
            "--notify",
            "--nb-out",
            "exec.ipynb",
            "-s",
            "2",
            "--",
            "--epochs",
            "5",
        ]
    )
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert run_calls[-1] == {
        "target": "train.py",
        "extra_args": ["--epochs", "5"],
        "slot": "2",
        "detach": True,
        "gpu_ids": "0",
        "pull_dir": "./artifacts",
        "auto_down": True,
        "notify": True,
        "nb_out": "exec.ipynb",
    }

    # `--pull` without argument defaults to `./kaggle_outputs`
    server._run_cli(["run", "train.py", "--pull", "--down"])
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert run_calls[-1]["pull_dir"] == "./kaggle_outputs"
    assert run_calls[-1]["auto_down"] is True

    # 3. `kgsh watch`
    server._run_cli(["watch", "./src", "/kaggle/working/src", "-s", "2", "--interval", "1.5"])
    assert json.loads(capsys.readouterr().out)["pushes"] == 1
    assert watch_calls[-1] == {
        "local_dir": "./src",
        "remote_path": "/kaggle/working/src",
        "slot": "2",
        "interval_sec": 1.5,
    }

    # 4. `kgsh forward` (single port, local:remote, IPv6 loopback, and strict non-loopback rejection)
    fwd_calls: list[dict[str, Any]] = []
    fake_forward = types.ModuleType("kaggle_mcp.forward")

    def _fake_forward(settings: Settings, **kwargs: Any) -> None:
        fwd_calls.append(kwargs)

    fake_forward.run_port_forward = _fake_forward  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kaggle_mcp.forward", fake_forward)

    server._run_cli(["forward", "6006"])
    server._run_cli(["forward", "8080:6006", "-s", "2", "--bind", "localhost"])
    server._run_cli(["forward", "[::1]:9000:7860"])
    server._run_cli(["forward", "6006", "--bind", "[::1]"])
    assert fwd_calls == [
        {"local_port": 6006, "remote_port": 6006, "slot": "1", "bind_host": "127.0.0.1"},
        {"local_port": 8080, "remote_port": 6006, "slot": "2", "bind_host": "localhost"},
        {"local_port": 9000, "remote_port": 7860, "slot": "1", "bind_host": "::1"},
        {"local_port": 6006, "remote_port": 6006, "slot": "1", "bind_host": "::1"},
    ]

    with pytest.raises(ValueError, match="non-loopback"):
        server._run_cli(["forward", "6006", "--bind", "0.0.0.0"])
    with pytest.raises(ValueError, match="non-loopback"):
        server._run_cli(["forward", "0.0.0.0:8080:6006"])
    with pytest.raises(ValueError, match="8765"):
        server._run_cli(["forward", "8765"])
    with pytest.raises(ValueError, match="out of range"):
        server._run_cli(["forward", "8080:80"])

    # 5. `kgsh gc` (defaults to dry_run=True; --apply deletes; supports --no-datasets, --no-kernels, --json)
    gc_calls: list[dict[str, Any]] = []
    fake_gc = types.ModuleType("kaggle_mcp.gc")

    def _fake_gc(
        settings: Settings,
        *,
        dry_run: bool = True,
        include_datasets: bool = True,
        include_kernels: bool = True,
    ) -> dict[str, Any]:
        gc_calls.append(
            {
                "dry_run": dry_run,
                "include_datasets": include_datasets,
                "include_kernels": include_kernels,
            }
        )
        return {
            "ok": True,
            "dry_run": dry_run,
            "candidates": {"kernels": [{"ref": "alice/kgsh-batch-1-dead"}], "datasets": []},
            "protected": {"kernels": [{"ref": "alice/kaggle-mcp-worker"}], "datasets": []},
            "deleted": {"kernels": [] if dry_run else [{"ref": "alice/kgsh-batch-1-dead"}], "datasets": []},
            "errors": [],
        }

    fake_gc.run_gc = _fake_gc  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kaggle_mcp.gc", fake_gc)

    server._run_cli(["gc"])
    gc_text = capsys.readouterr().out
    assert gc_text.isascii()
    assert "DRY-RUN" in gc_text
    assert "kgsh gc --apply" in gc_text
    assert gc_calls[-1] == {"dry_run": True, "include_datasets": True, "include_kernels": True}

    server._run_cli(["gc", "--apply", "--no-datasets", "--json"])
    gc_json = json.loads(capsys.readouterr().out)
    assert gc_json["dry_run"] is False
    assert gc_calls[-1] == {"dry_run": False, "include_datasets": False, "include_kernels": True}

    server._run_cli(["gc", "--no-kernels", "--json"])
    capsys.readouterr()
    assert gc_calls[-1] == {"dry_run": True, "include_datasets": True, "include_kernels": False}

    # 6. `kgsh clean [-s slot]`
    clean_slots: list[str] = []
    monkeypatch.setattr(
        WorkerClient,
        "clean_cache",
        lambda self: (clean_slots.append(self.slot), {"ok": True, "freed_mb": 420.5})[1],
        raising=False,
    )
    server._run_cli(["clean", "-s", "2"])
    clean_out = json.loads(capsys.readouterr().out)
    assert clean_out["ok"] is True and clean_out["slot"] == "2" and clean_out["freed_mb"] == 420.5
    assert clean_slots == ["2"]

    # Verify `--pull -- --epochs 5` and non-zero exit code on failed `kgsh run`
    server._run_cli(["run", "train.py", "--pull", "--", "--epochs", "5", "--help"])
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert run_calls[-1]["pull_dir"] == "./kaggle_outputs"
    assert run_calls[-1]["extra_args"] == ["--epochs", "5", "--help"]

    fake_runner.run_project_command = lambda settings, target, **kw: {"ok": False, "exit_code": 2}  # type: ignore[attr-defined]
    with pytest.raises(SystemExit) as exc_info:
        server._run_cli(["run", "failing.py"])
    assert exc_info.value.code == 2
    capsys.readouterr()

    # Verify list-shaped `gc` report formatting stays cp1252-safe ASCII
    list_report = {
        "ok": True,
        "dry_run": True,
        "candidates": [
            {"kind": "kernel", "ref": "alice/kgsh-batch-1-abc"},
            {"kind": "dataset", "ref": "alice/kgsh-code-abc"},
        ],
        "protected": [{"kind": "kernel", "ref": "alice/kaggle-mcp-worker"}],
        "deleted": [],
        "errors": [],
    }
    formatted_list = server._format_gc_report(list_report)
    assert formatted_list.isascii()
    assert "1 kernel(s), 1 dataset(s)" in formatted_list
    assert "alice/kgsh-code-abc" in formatted_list


def test_mcp_resource_and_prompt_decorators_are_v1_fastmcp_compatible() -> None:
    """Ensure server.py registers resources and prompts using only kwargs supported by both mcp v1 FastMCP and v2 MCPServer."""
    import ast

    server_src = Path(server.__file__).read_text(encoding="utf-8")
    tree = ast.parse(server_src)
    v1_resource_kwargs = {"name", "description", "mime_type"}
    v1_prompt_kwargs = {"name", "description"}

    resource_count = 0
    prompt_count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                    if dec.func.attr == "resource":
                        resource_count += 1
                        kw_names = {kw.arg for kw in dec.keywords if kw.arg}
                        assert kw_names.issubset(v1_resource_kwargs), f"Unsupported v1 resource kwargs: {kw_names}"
                    elif dec.func.attr == "prompt":
                        prompt_count += 1
                        kw_names = {kw.arg for kw in dec.keywords if kw.arg}
                        assert kw_names.issubset(v1_prompt_kwargs), f"Unsupported v1 prompt kwargs: {kw_names}"

    assert resource_count == 3
    assert prompt_count == 3


def test_kaggle_status_exposes_transport_session_id_and_spec_hash_with_redacted_endpoint(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_load_settings_for_slot", lambda _s: sample_settings)
    monkeypatch.setattr(server, "get_kaggle_api", lambda _s: SimpleNamespace())
    monkeypatch.setattr(
        server,
        "get_kernel_status",
        lambda _api, _ref: {"status": "NOT_CREATED_YET", "failure_message": ""},
    )

    # 1. Absent session -> defaults ("", None, "") while preserving backward-compatible keys
    empty_status = json.loads(server.kaggle_status(slot="1"))
    assert empty_status["slot"] == "1"
    assert empty_status["attached"] is False
    assert empty_status["transport"] == ""
    assert empty_status["kernel_session_id"] is None
    assert empty_status["spec_hash"] == ""
    assert empty_status["local_session_id"] is None

    # 2. Attached direct session -> top-level transport, kernel_session_id, spec_hash + redacted endpoint
    secret_tok = "RAW_DIRECT_PROXY_TOKEN_999"
    save_active_session(
        ActiveSession(
            session_id="sess_direct_qa1",
            worker_token="wtok_secret_qa1",
            kernel_ref="alice/kaggle-mcp-worker-qa1",
            tunnel_url=f"https://kkb-production.jupyter-proxy.kaggle.net/k/378968385/{secret_tok}/proxy/proxy/8765",
            slot="qa1",
            mode="live",
            accelerator="CPU (Attached)",
            status="ready",
            attached=True,
            transport="direct",
            kernel_session_id=378968385,
            spec_hash="a1b2c3d4e5f6",
        ),
        slot="qa1",
    )
    monkeypatch.setattr(WorkerClient, "status", lambda self: {"ok": True, "uptime_sec": 12.5})

    direct_raw = server.kaggle_status(slot="qa1")
    assert secret_tok not in direct_raw
    assert "wtok_secret_qa1" not in direct_raw
    direct_status = json.loads(direct_raw)
    assert direct_status["attached"] is True
    assert direct_status["transport"] == "direct"
    assert direct_status["kernel_session_id"] == 378968385
    assert direct_status["spec_hash"] == "a1b2c3d4e5f6"
    assert "***" in direct_status["endpoint"]
    assert direct_status["worker_live"]["ok"] is True

    # 3. Non-attached managed session (e.g. cloudflare) -> exposes transport, kernel_session_id=None, spec_hash
    save_active_session(
        ActiveSession(
            session_id="sess_cf_2",
            worker_token="wtok_cf_2",
            kernel_ref="alice/kaggle-mcp-worker-2",
            tunnel_url="https://cf.trycloudflare.com",
            slot="2",
            mode="live",
            accelerator="NvidiaTeslaT4",
            status="ready",
            attached=False,
            transport="cloudflare",
            kernel_session_id=None,
            spec_hash="deadbeef1234",
        ),
        slot="2",
    )
    monkeypatch.setattr(
        server,
        "get_kernel_status",
        lambda _api, _ref: {"status": "RUNNING", "failure_message": ""},
    )
    cf_status = json.loads(server.kaggle_status(slot="2"))
    assert cf_status["attached"] is False
    assert cf_status["transport"] == "cloudflare"
    assert cf_status["kernel_session_id"] is None
    assert cf_status["spec_hash"] == "deadbeef1234"


def test_cli_help_is_cp437_safe_and_mcp_server_sets_version() -> None:
    from kaggle_mcp import __version__

    help_text = server._build_cli_parser().format_help()
    help_text.encode("cp437")
    assert "\u2014" not in help_text

    # Under mcp v2 (MCPServer), version is forwarded into server metadata
    if hasattr(server.mcp, "_mcp_server") and hasattr(server.mcp._mcp_server, "version"):
        assert server.mcp._mcp_server.version == __version__
