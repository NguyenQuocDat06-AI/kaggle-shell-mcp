"""Tests for Kaggle Hub helpers, local activity spans, Rust JSON bridge, and stdio MCP protocol."""

from __future__ import annotations

import io
import json
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

from kaggle_mcp import bridge, kaggle_hub, launcher, server
from kaggle_mcp.activity import (
    mcp_call_span,
    mcp_flow_mtime_ns,
    read_local_activities,
    read_mcp_flow_events,
    record_local_activity,
)
from kaggle_mcp.client import WorkerClient
from kaggle_mcp.config import Settings

EXPECTED_TOOL_ANNOTATIONS: dict[str, dict[str, bool]] = {
    "kaggle_quota": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_up": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_attach": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_status": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_down": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "term_exec": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "job_spawn": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "job_list": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "job_logs": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "job_kill": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "fs_sync": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "fs_inspect": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_hub": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "kaggle_submit": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "kaggle_wheelhouse": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "kaggle_batch_run": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "kaggle_batch_logs": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
}

EXPECTED_MCP_TOOLS = set(EXPECTED_TOOL_ANNOTATIONS.keys())


def test_kaggle_hub_search_inspect_logs_delete_and_submit(
    tmp_path: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        kaggle_hub.clean_competition_slug("https://www.kaggle.com/competitions/arc-prize-2026/")
        == "arc-prize-2026"
    )
    assert kaggle_hub.clean_competition_slug("https://www.kaggle.com/c/titanic") == "titanic"

    calls: list[tuple[str, tuple]] = []

    class FakeApi:
        def dataset_list(self, search=None, mine=False, page=1):
            return [
                SimpleNamespace(
                    ref="alice/llm-eval-pack",
                    title="LLM Eval Pack",
                    vote_count=42,
                    is_private=mine,
                    total_bytes=15 * 1024 * 1024,
                )
            ]

        def dataset_list_files(self, ref, page_size=40):
            return SimpleNamespace(
                dataset_files=[
                    SimpleNamespace(name="train.parquet", total_bytes=10 * 1024 * 1024),
                    SimpleNamespace(name="valid.parquet", total_bytes=5 * 1024 * 1024),
                ]
            )

        def competitions_list(self, search=None, page_size=25):
            return SimpleNamespace(
                competitions=[
                    SimpleNamespace(
                        ref="https://www.kaggle.com/competitions/titanic",
                        title="Titanic - Machine Learning from Disaster",
                        reward="Knowledge",
                        deadline="2030-01-01 00:00:00",
                        user_has_entered=True,
                    )
                ]
            )

        def competition_submissions(self, slug, page_size=8):
            return [
                SimpleNamespace(
                    date="2026-11-25 14:20:00",
                    file_name="sub_xgb.csv",
                    public_score="0.81240",
                    private_score="--",
                    status="COMPLETE",
                )
            ]

        def competition_leaderboard_view(self, slug, page_size=15):
            return [
                SimpleNamespace(
                    team_name="GrandmasterTeam",
                    score="0.84910",
                    submission_date="2026-11-20",
                )
            ]

        def kernels_logs(self, ref):
            calls.append(("logs", (ref,)))
            return json.dumps([{"data": "Epoch 1\n"}, {"data": "loss=0.12\n"}])

        def kernels_delete(self, ref, no_confirm=False):
            calls.append(("delete", (ref, no_confirm)))

        def competition_submit(self, file_name, message, competition, quiet=False):
            calls.append(("submit", (file_name, message, competition, quiet)))
            return "Successfully submitted"

    monkeypatch.setattr(kaggle_hub, "get_kaggle_api", lambda _s: FakeApi())

    ds_rows = kaggle_hub.search_kaggle_hub(sample_settings, category="datasets", query="llm")
    assert ds_rows[0]["ref"] == "alice/llm-eval-pack" and "15.0 MB" in ds_rows[0]["metric"]
    ds_detail = kaggle_hub.inspect_kaggle_hub_item(sample_settings, "datasets", "alice/llm-eval-pack")
    assert ds_detail["stage_kind"] == "dataset" and "train.parquet" in ds_detail["text"]

    comp_rows = kaggle_hub.search_kaggle_hub(sample_settings, category="competitions", query="titanic")
    assert comp_rows[0]["ref"] == "titanic" and "Joined" in comp_rows[0]["info"]
    comp_detail = kaggle_hub.inspect_kaggle_hub_item(sample_settings, "competitions", "titanic")
    assert "0.81240" in comp_detail["text"] and "GrandmasterTeam" in comp_detail["text"]

    logs = kaggle_hub.fetch_kernel_logs(sample_settings, "alice/my-kernel")
    assert "Epoch 1" in logs and "loss=0.12" in logs
    assert kaggle_hub.delete_kaggle_kernel(sample_settings, "alice/my-kernel") == {
        "ok": True,
        "ref": "alice/my-kernel",
    }

    sub_csv = tmp_path / "submission.csv"
    sub_csv.write_text("id,pred\n1,0.9\n", encoding="utf-8")
    sub_res = kaggle_hub.submit_competition_file(
        sample_settings,
        "https://www.kaggle.com/competitions/titanic/",
        str(sub_csv),
        "xgb v1",
    )
    assert sub_res["ok"] is True and sub_res["competition"] == "titanic"
    assert ("submit", (str(sub_csv.resolve()), "xgb v1", "titanic", True)) in calls

    with pytest.raises(FileNotFoundError):
        kaggle_hub.submit_competition_file(sample_settings, "titanic", str(tmp_path / "missing.csv"), "x")


def test_local_activity_log_and_mcp_call_spans(isolated_state_dir: Path) -> None:
    t0 = time.time() - 1.0
    record_local_activity("1", "mcp", "boot_start", "Booting slot 1")
    record_local_activity("2", "mcp", "boot_start", "Booting slot 2")

    s1_events = read_local_activities(slot="1", since_ts=t0)
    assert len(s1_events) == 1 and s1_events[0]["summary"] == "Booting slot 1"

    with mcp_call_span("term_exec", slot="1", summary="nvidia-smi"):
        pass
    with pytest.raises(RuntimeError, match="boom"):
        with mcp_call_span("job_spawn", slot="2", summary="train.py"):
            raise RuntimeError("boom")

    assert mcp_flow_mtime_ns() > 0
    events = read_mcp_flow_events(since_ts=t0)
    assert [e["phase"] for e in events] == ["start", "done", "start", "error"]
    assert events[1]["tool"] == "term_exec"
    assert events[3]["tool"] == "job_spawn" and "boom" in events[3]["error"]


def test_bridge_stdout_protection_errors_and_cp1252_encoding(
    sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "load_settings", lambda: sample_settings)

    def _noisy_quota(_s: Settings) -> dict:
        print("NOISY THIRD PARTY STDOUT SHOULD NOT LEAK")
        return {"username": "alice", "gpu": {"remaining_hours": 28.5}}

    monkeypatch.setattr(bridge, "fetch_quota_summary", _noisy_quota)
    monkeypatch.setattr(
        bridge,
        "search_kaggle_hub",
        lambda _s, category, query: [
            {"category": category, "ref": "alice/ds", "title": "Eval", "info": "▲ 42 · ── •", "metric": "1.0 MB"}
        ],
    )

    out_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_buf)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert bridge.main(["quota"]) == 0
    parsed = json.loads(out_buf.getvalue().strip())
    assert parsed["ok"] is True and parsed["data"]["username"] == "alice"

    err_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", err_buf)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert bridge.main(["no_such_action"]) == 1
    parsed_err = json.loads(err_buf.getvalue().strip())
    assert parsed_err["ok"] is False and "Unknown bridge action" in parsed_err["error"]

    raw = io.BytesIO()
    cp1252_out = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", cp1252_out)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"category": "datasets", "query": ""})))
    assert bridge.main(["hub_search"]) == 0
    cp1252_out.flush()
    parsed_cp = json.loads(raw.getvalue().decode("cp1252").strip())
    assert parsed_cp["ok"] is True and parsed_cp["data"][0]["info"] == "▲ 42 · ── •"


@pytest.mark.asyncio
async def test_mcp_stdio_registers_all_tools_with_valid_annotations_and_clean_schema() -> None:
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    stdio_env = {**get_default_environment(), "PYTHONPATH": src_dir}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "kaggle_mcp.server"],
        env=stdio_env,
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.list_tools()
            names = {t.name for t in result.tools}
            assert len(EXPECTED_MCP_TOOLS) == 17
            assert names == EXPECTED_MCP_TOOLS
            for tool in result.tools:
                assert tool.description and len(tool.description) > 15
                schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None) or {}
                assert "ctx" not in (schema.get("properties") or {})
                assert tool.annotations is not None
                dumped = tool.annotations.model_dump(by_alias=True)
                expected = EXPECTED_TOOL_ANNOTATIONS[tool.name]
                for hint_key, expected_bool in expected.items():
                    assert dumped[hint_key] is expected_bool, f"{tool.name}.{hint_key} mismatch: {dumped}"

            # Verify all 3 MCP Resources are registered and readable over live stdio
            res_list = await session.list_resources()
            res_uris = {str(r.uri) for r in res_list.resources}
            assert res_uris == {"kgsh://sessions", "kgsh://quota", "kgsh://project"}
            for uri in ("kgsh://sessions", "kgsh://quota", "kgsh://project"):
                read_res = await session.read_resource(uri)
                assert read_res.contents
                text_body = getattr(read_res.contents[0], "text", "")
                parsed_body = json.loads(text_body)
                assert isinstance(parsed_body, dict)
                assert "worker_token" not in text_body

            # Verify all 3 MCP Prompts are registered and render cleanly over live stdio
            prompts_list = await session.list_prompts()
            prompt_names = {p.name for p in prompts_list.prompts}
            assert prompt_names == {
                "kgsh_debug_oom",
                "kgsh_train_and_monitor",
                "kgsh_competition_submit",
            }
            p_oom = await session.get_prompt("kgsh_debug_oom", {"slot": "1", "job_id": "job_9"})
            assert p_oom.messages and "CUDA_VRAM_OOM" in p_oom.messages[0].content.text
            p_train = await session.get_prompt("kgsh_train_and_monitor", {"script": "finetune.py", "slot": "2"})
            assert p_train.messages and "finetune.py" in p_train.messages[0].content.text
            p_sub = await session.get_prompt("kgsh_competition_submit", {"competition": "titanic"})
            assert p_sub.messages and "kaggle_submit" in p_sub.messages[0].content.text


@pytest.mark.asyncio
async def test_kaggle_up_emits_mcp_progress_v1_and_v2_and_cli_runs_sync(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)
    monkeypatch.setattr(launcher, "ensure_state_dataset", lambda _a, _s, slot="1": "alice/kaggle-mcp-state")
    monkeypatch.setattr(launcher, "time", SimpleNamespace(sleep=lambda _s: None, time=time.time, monotonic=iter([0.0, 1.0, 7.0, 14.0, 20.0]).__next__))

    class _FakeApi:
        def kernels_push(self, _folder: str, **_kw: Any) -> Any:
            return SimpleNamespace(
                error=None,
                version_number=4,
                invalid_competition_sources=[],
                invalid_dataset_sources=[],
                invalid_model_sources=[],
                invalid_kernel_sources=[],
            )

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: _FakeApi())
    monkeypatch.setattr(
        launcher,
        "get_kernel_status",
        lambda _a, _k: {"status": "RUNNING", "failure_message": ""},
    )

    state_calls = [0]

    def _fake_rstate(_a: Any, _s: Settings, slot: str = "1") -> dict[str, Any] | None:
        state_calls[0] += 1
        sess = server.load_active_session(slot)
        if state_calls[0] < 2 or sess is None:
            return None
        return {"session_id": sess.session_id, "tunnel_url": "https://prog.trycloudflare.com", "gpus": []}

    monkeypatch.setattr(launcher, "fetch_remote_state", _fake_rstate)
    monkeypatch.setattr(
        launcher,
        "probe_worker_ping",
        lambda _u, sid: {"ok": True, "session_id": sid, "uptime_sec": 1.0},
    )

    v2_events: list[tuple[float, float | None, str | None]] = []

    class _FakeCtxV2:
        async def report_progress(
            self,
            progress: float,
            total: float | None = None,
            message: str | None = None,
        ) -> None:
            v2_events.append((progress, total, message))

    out_json = await server.kaggle_up(gpu=False, accelerator="cpu", slot="1", wait_ready_sec=30, ctx=_FakeCtxV2())
    parsed = json.loads(out_json)
    assert parsed["endpoint"] == "https://prog.trycloudflare.com"
    assert len(v2_events) >= 4
    assert v2_events[0][0] == 5.0
    assert v2_events[-1][0] == 100.0
    assert any("RUNNING" in (m or "") for _, _, m in v2_events)

    # Also test older mcp v1 Context without `message` parameter (reusing live worker -> 100%)
    v1_events: list[tuple[float, float | None]] = []

    class _FakeCtxV1:
        async def report_progress(self, progress: float, total: float | None = None) -> None:
            v1_events.append((progress, total))

    out_reuse = await server.kaggle_up(gpu=False, accelerator="cpu", slot="1", ctx=_FakeCtxV1())
    assert json.loads(out_reuse)["reused_existing"] is True
    assert v1_events == [(100.0, 100.0)]

    # Verify CLI `kgsh up` runs synchronously and prints valid JSON (never <coroutine object>)
    server._run_cli(["up", "--no-gpu", "-s", "1"])
    cli_out = capsys.readouterr().out.strip()
    assert json.loads(cli_out)["reused_existing"] is True


def test_cli_wiring_for_attach_onboarding_and_secrets(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. `kgsh attach`
    attach_calls: list[dict[str, Any]] = []

    def _fake_attach(link: str, slot: str = "1", force: bool = False, caller: str = "cli") -> dict[str, Any]:
        attach_calls.append({"link": link, "slot": slot, "force": force, "caller": caller})
        return {"slot": slot, "attached": True, "endpoint": "https://host/k/1/***/proxy/proxy/8765"}

    monkeypatch.setattr(server, "attach_session", _fake_attach)
    server._run_cli(["attach", "https://host.kaggle.net/k/1/tok/proxy", "-s", "2", "--force"])
    assert attach_calls == [
        {"link": "https://host.kaggle.net/k/1/tok/proxy", "slot": "2", "force": True, "caller": "cli"}
    ]
    assert json.loads(capsys.readouterr().out)["attached"] is True

    # 2. Lazy-imported `onboarding` CLI hooks (`init`, `doctor`, `setup`)
    onboarding_calls: list[tuple[str, dict[str, Any]]] = []
    fake_onboarding = types.ModuleType("kaggle_mcp.onboarding")

    def _fake_init(
        non_interactive: bool = False,
        username: str = "",
        key: str = "",
        target_env: Path | None = None,
    ) -> dict[str, Any]:
        onboarding_calls.append(
            ("init", {"non_interactive": non_interactive, "username": username, "key": key, "target_env": target_env})
        )
        return {"ok": True, "username": username}

    def _fake_doctor(
        settings: Settings | None = None,
        *,
        check_network: bool = True,
        competition: str = "",
    ) -> dict[str, Any]:
        onboarding_calls.append(
            ("doctor", {"settings": settings, "check_network": check_network, "competition": competition})
        )
        return {"ok": True, "checks": []}

    def _fake_format_doctor(report: dict[str, Any]) -> str:
        onboarding_calls.append(("format", report))
        return "DOCTOR OK"

    def _fake_setup(
        client: str,
        *,
        dry_run: bool = False,
        config_path: Path | None = None,
        username: str = "",
        key: str = "",
        with_skill: bool = False,
    ) -> dict[str, Any]:
        onboarding_calls.append(
            ("setup", {"client": client, "dry_run": dry_run, "config_path": config_path, "with_skill": with_skill})
        )
        return {"ok": True, "client": client, "dry_run": dry_run, "with_skill": with_skill}

    fake_onboarding.run_init_wizard = _fake_init  # type: ignore[attr-defined]
    fake_onboarding.run_doctor = _fake_doctor  # type: ignore[attr-defined]
    fake_onboarding.format_doctor_report = _fake_format_doctor  # type: ignore[attr-defined]
    fake_onboarding.run_setup_mcp = _fake_setup  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kaggle_mcp.onboarding", fake_onboarding)

    server._run_cli(["init", "--username", "alice", "--key", "KGAT_secret123", "--non-interactive"])
    init_out = capsys.readouterr().out
    assert "KGAT_secret123" not in init_out
    assert json.loads(init_out)["ok"] is True

    # `doctor` MUST pass settings=None even when credentials exist so onboarding runs full perm/shadowing checks!
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)
    server._run_cli(["doctor", "--comp", "titanic", "--no-net"])
    assert capsys.readouterr().out.strip() == "DOCTOR OK"
    server._run_cli(["doctor", "--comp", "titanic", "--no-net", "--json"])
    assert json.loads(capsys.readouterr().out)["ok"] is True

    server._run_cli(["setup", "cursor", "--dry-run", "--config", "/tmp/custom_mcp.json", "--with-skill"])
    assert json.loads(capsys.readouterr().out)["client"] == "cursor"
    assert onboarding_calls[0][1]["non_interactive"] is True
    assert onboarding_calls[1][1]["settings"] is None
    assert onboarding_calls[1][1]["check_network"] is False
    assert onboarding_calls[1][1]["competition"] == "titanic"
    assert onboarding_calls[-1][1]["config_path"] == Path("/tmp/custom_mcp.json")
    assert onboarding_calls[-1][1]["with_skill"] is True

    # 3. `kgsh secret <set|list|clear>`
    monkeypatch.setattr(server, "load_settings", lambda: sample_settings)
    secret_calls: list[tuple[str, str, Any]] = []

    def _fake_secrets_set(self: WorkerClient, secrets_map: dict[str, str]) -> dict[str, Any]:
        secret_calls.append(("set", self.slot, dict(secrets_map)))
        return {"ok": True, "keys": sorted(secrets_map.keys())}

    def _fake_secrets_list(self: WorkerClient) -> dict[str, Any]:
        secret_calls.append(("list", self.slot, None))
        return {"ok": True, "keys": ["HF_TOKEN", "WANDB_API_KEY"]}

    def _fake_secrets_clear(self: WorkerClient, names: list[str] | None = None) -> dict[str, Any]:
        secret_calls.append(("clear", self.slot, names))
        return {"ok": True, "cleared": names or "all"}

    monkeypatch.setattr(WorkerClient, "secrets_set", _fake_secrets_set, raising=False)
    monkeypatch.setattr(WorkerClient, "secrets_list", _fake_secrets_list, raising=False)
    monkeypatch.setattr(WorkerClient, "secrets_clear", _fake_secrets_clear, raising=False)

    monkeypatch.setenv("HF_TOKEN", "hf_super_secret_env_val")
    monkeypatch.setattr(sys, "stdin", io.StringIO("wandb_stdin_secret_val\n"))
    server._run_cli(["secret", "set", "--from-env", "HF_TOKEN", "WANDB_API_KEY", "-s", "2"])
    sec_set_out = capsys.readouterr().out
    assert "hf_super_secret_env_val" not in sec_set_out
    assert "wandb_stdin_secret_val" not in sec_set_out
    assert json.loads(sec_set_out)["keys"] == ["HF_TOKEN", "WANDB_API_KEY"]

    server._run_cli(["secret", "-s", "2", "list"])
    assert json.loads(capsys.readouterr().out)["keys"] == ["HF_TOKEN", "WANDB_API_KEY"]

    server._run_cli(["secret", "clear", "HF_TOKEN", "-s", "2"])
    assert json.loads(capsys.readouterr().out)["cleared"] == ["HF_TOKEN"]

    server._run_cli(["secret", "clear"])
    assert json.loads(capsys.readouterr().out)["cleared"] == "all"

    assert secret_calls == [
        ("set", "2", {"HF_TOKEN": "hf_super_secret_env_val", "WANDB_API_KEY": "wandb_stdin_secret_val"}),
        ("list", "2", None),
        ("clear", "2", ["HF_TOKEN"]),
        ("clear", "1", None),
    ]

    # Verify secret values are scrubbed longest-first even if WorkerClient.secrets_set raises an exception
    def _failing_secrets_set(self: WorkerClient, secrets_map: dict[str, str]) -> dict[str, Any]:
        raise RuntimeError(f"Failed pushing {secrets_map['LONG_KEY']} and {secrets_map['SHORT_KEY']}")

    monkeypatch.setattr(WorkerClient, "secrets_set", _failing_secrets_set, raising=False)
    with pytest.raises(RuntimeError) as sec_err:
        server._run_cli(
            ["secret", "set", "SHORT_KEY=abc123", "LONG_KEY=prefix_abc123_suffix"]
        )
    err_txt = str(sec_err.value)
    assert "abc123" not in err_txt
    assert "prefix_" not in err_txt
    assert "_suffix" not in err_txt
    assert "***REDACTED***" in err_txt

    # Verify MCP kaggle_attach never writes raw proxy token into mcp_flow.jsonl
    t_before = time.time() - 1.0
    out_att = server.kaggle_attach(
        link="https://host.kaggle.net/k/1/verysecretproxytoken/proxy",
        slot="2",
    )
    assert json.loads(out_att)["attached"] is True
    flow = read_mcp_flow_events(since_ts=t_before)
    assert "verysecretproxytoken" not in json.dumps(flow)
