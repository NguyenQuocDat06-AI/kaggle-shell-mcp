"""Offline unit and security tests for `kaggle_mcp.onboarding` (init, doctor, setup)."""

from __future__ import annotations

import getpass
import importlib.metadata
import json
import os
import stat
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kaggle_mcp import config, onboarding, tui_bin
from kaggle_mcp.config import ActiveSession, Settings, save_active_session


def _clear_kaggle_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate test environment from developer machine Kaggle credentials."""
    for var in (
        "KAGGLE_USERNAME",
        "KAGGLE_KEY",
        "KAGGLE_API_TOKEN",
        "TS_AUTHKEY",
        "KAGGLE_CONFIG_DIR",
        "KGSH_TUI_BIN",
    ):
        monkeypatch.delenv(var, raising=False)
    empty_kdir = tmp_path / "empty_kaggle_dir"
    empty_kdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("KAGGLE_CONFIG_DIR", str(empty_kdir))
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path / "fake_project_root")
    monkeypatch.chdir(tmp_path)


def _sample_quota(
    *,
    username: str = "alice",
    gpu_rem: float = 28.5,
    gpu_tot: float = 30.0,
    tpu_rem: float = 20.0,
    tpu_tot: float = 20.0,
    over_quota: bool = False,
) -> dict[str, Any]:
    return {
        "username": username,
        "gpu": {
            "used_hours": round(max(0.0, gpu_tot - gpu_rem), 2),
            "reserved_hours": 0.0,
            "total_hours": gpu_tot,
            "remaining_hours": gpu_rem,
            "used_pct": round(((gpu_tot - gpu_rem) / gpu_tot) * 100.0, 1) if gpu_tot > 0 else 0.0,
            "over_quota": over_quota,
        },
        "tpu": {
            "used_hours": round(max(0.0, tpu_tot - tpu_rem), 2),
            "reserved_hours": 0.0,
            "total_hours": tpu_tot,
            "remaining_hours": tpu_rem,
            "used_pct": 0.0,
            "over_quota": False,
        },
        "quota_refresh_time": "2026-12-10T00:00:00Z",
    }


# ---------------------------------------------------------------------------
# 1. `run_init_wizard` tests
# ---------------------------------------------------------------------------


def test_init_wizard_kgat_preserves_env_and_removes_stale_legacy_key(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    env_file = isolated_state_dir / ".env"
    env_file.write_text(
        "# User comments must stay intact\n"
        "OPENAI_API_KEY=sk-keep-me\n"
        "export KAGGLE_KEY=deadbeef0123456789\n"
        "KAGGLE_USERNAME=olduser\n"
        "TS_AUTHKEY=tskey-auth-keep\n",
        encoding="utf-8",
    )

    write_calls: list[Path] = []
    real_write = config.write_secure_atomic

    def _spy_write(dest: Path, text: str) -> None:
        write_calls.append(dest)
        real_write(dest, text)

    monkeypatch.setattr(config, "write_secure_atomic", _spy_write)
    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: SimpleNamespace())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota(username=s.kaggle_username))

    secret = "KGAT_super_secret_token_987654"
    res = onboarding.run_init_wizard(
        non_interactive=True,
        username="alice",
        key=secret,
        target_env=env_file,
    )

    assert res["ok"] is True
    assert res["validated"] is True
    assert res["written"] is True
    assert res["username"] == "alice"
    assert res["auth_type"] == "kgat"
    assert res["env_key"] == "KAGGLE_API_TOKEN"
    assert set(res["preserved_keys"]) == {"OPENAI_API_KEY", "TS_AUTHKEY"}
    assert write_calls == [env_file]

    content = env_file.read_text(encoding="utf-8")
    assert "# User comments must stay intact" in content
    assert "OPENAI_API_KEY=sk-keep-me" in content
    assert "TS_AUTHKEY=tskey-auth-keep" in content
    assert "KAGGLE_USERNAME=alice" in content
    assert f"KAGGLE_API_TOKEN={secret}" in content
    assert "KAGGLE_KEY=" not in content
    assert "deadbeef0123456789" not in content

    # Secret must NEVER leak to return dict, stdout, or stderr
    captured = capsys.readouterr()
    assert secret not in json.dumps(res)
    assert secret not in captured.out
    assert secret not in captured.err
    assert captured.out == ""


def test_init_wizard_legacy_key_removes_stale_kgat_token(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    env_file = isolated_state_dir / ".env"
    env_file.write_text(
        "export KAGGLE_API_TOKEN=KGAT_old_token_111\n"
        "CUSTOM_FLAG=true\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: SimpleNamespace())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota(username="bob"))

    legacy_key = "0123456789abcdef0123456789abcdef"
    res = onboarding.run_init_wizard(
        non_interactive=True,
        username="bob",
        key=legacy_key,
        target_env=env_file,
    )

    assert res["ok"] is True
    assert res["auth_type"] == "legacy"
    assert res["env_key"] == "KAGGLE_KEY"
    content = env_file.read_text(encoding="utf-8")
    assert "CUSTOM_FLAG=true" in content
    assert f"KAGGLE_KEY={legacy_key}" in content
    assert "KAGGLE_API_TOKEN=" not in content
    assert legacy_key not in json.dumps(res)


def test_init_wizard_autoresolves_username_from_kaggle_json(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    kdir = Path(os.environ["KAGGLE_CONFIG_DIR"])
    (kdir / "kaggle.json").write_text(
        json.dumps({"username": "json_user", "key": "abcdef1234567890"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: SimpleNamespace())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota(username=s.kaggle_username))

    res = onboarding.run_init_wizard(non_interactive=True)
    assert res["ok"] is True
    assert res["username"] == "json_user"
    assert res["auth_type"] == "legacy"
    assert Path(res["env_path"]) == isolated_state_dir / ".env"


def test_init_wizard_autoresolves_username_from_api_for_kgat(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    monkeypatch.setattr(onboarding, "_resolve_username_via_api", lambda secret: "carol_ml")
    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: SimpleNamespace())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota(username=s.kaggle_username))

    res = onboarding.run_init_wizard(
        non_interactive=True,
        key="KGAT_auto_user_token_555",
    )
    assert res["ok"] is True
    assert res["username"] == "carol_ml"
    assert "KGAT_auto_user_token_555" not in json.dumps(res)


def test_init_wizard_interactive_uses_getpass_and_never_echoes_secret(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    secret = "KGAT_interactive_secret_424242"
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": secret)
    monkeypatch.setattr(onboarding, "_resolve_username_via_api", lambda s: "dave")
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: SimpleNamespace())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota(username="dave"))

    res = onboarding.run_init_wizard(non_interactive=False)
    captured = capsys.readouterr()

    assert res["ok"] is True
    assert res["username"] == "dave"
    assert captured.out == ""
    assert secret not in captured.err
    assert secret not in json.dumps(res)


def test_init_wizard_validation_failure_handles_systemexit_and_preserves_existing_env(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    env_file = isolated_state_dir / ".env"
    original = "EXISTING_VAR=do_not_clobber\n"
    env_file.write_text(original, encoding="utf-8")
    monkeypatch.setenv("KAGGLE_USERNAME", "prior_user")

    # Case A: kaggle>=2.2.0 authenticate() calls exit(1) -> SystemExit
    def _exit_api(s: Settings):
        raise SystemExit(1)

    monkeypatch.setattr(onboarding, "get_kaggle_api", _exit_api)
    res_a = onboarding.run_init_wizard(
        non_interactive=True,
        username="baduser",
        key="KGAT_invalid_token_000",
        target_env=env_file,
    )
    assert res_a["ok"] is False
    assert res_a["validated"] is False
    assert res_a["written"] is False
    assert env_file.read_text(encoding="utf-8") == original
    assert os.environ.get("KAGGLE_USERNAME") == "prior_user"
    assert os.environ.get("KAGGLE_API_TOKEN") is None

    # Case B: API error text contains raw secret -> must be scrubbed
    leaked_secret = "KGAT_leaked_in_http_error_777"
    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: SimpleNamespace())

    def _fail_quota(s: Settings):
        raise RuntimeError(f"401 Unauthorized for bearer {leaked_secret}")

    monkeypatch.setattr(onboarding, "fetch_quota_summary", _fail_quota)
    res_b = onboarding.run_init_wizard(
        non_interactive=True,
        username="baduser",
        key=leaked_secret,
        target_env=env_file,
    )
    assert res_b["ok"] is False
    assert res_b["written"] is False
    assert leaked_secret not in res_b["error"]
    assert "***REDACTED***" in res_b["error"]
    assert env_file.read_text(encoding="utf-8") == original


def test_init_wizard_rejects_env_newline_injection_and_warns_on_cwd_shadowing(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    env_file = isolated_state_dir / ".env"

    res_bad = onboarding.run_init_wizard(
        non_interactive=True,
        username="alice\nEVIL=1",
        key="KGAT_valid_token",
        target_env=env_file,
    )
    assert res_bad["ok"] is False
    assert res_bad["written"] is False
    assert not env_file.exists()

    res_bad_key = onboarding.run_init_wizard(
        non_interactive=True,
        username="alice",
        key="KGAT_bad\nINJECT=1",
        target_env=env_file,
    )
    assert res_bad_key["ok"] is False
    assert not env_file.exists()

    # Create a shadowing cwd/.env and verify warning is emitted when writing STATE_DIR/.env
    cwd_env = tmp_path / ".env"
    cwd_env.write_text("KAGGLE_USERNAME=shadow\nKAGGLE_KEY=oldshadow\n", encoding="utf-8")
    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: SimpleNamespace())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota(username="alice"))

    res_ok = onboarding.run_init_wizard(
        non_interactive=True,
        username="alice",
        key="KGAT_good_token_123",
        target_env=env_file,
    )
    assert res_ok["ok"] is True
    assert any("takes precedence" in w for w in res_ok["warnings"])


# ---------------------------------------------------------------------------
# 2. `run_doctor` & `format_doctor_report` tests
# ---------------------------------------------------------------------------


def test_doctor_all_8_layers_healthy_and_stdout_clean(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    fake_bin = tmp_path / "kgsh-tui"
    fake_bin.write_bytes(b"bin")

    save_active_session(
        ActiveSession(
            session_id="sess1",
            kernel_ref="alice/kaggle-mcp-worker",
            slot="1",
        )
    )

    class FakeApi:
        def competition_list_files(self, slug: str, page_size: int = 1):
            print("NOISY KAGGLE SDK STDOUT SHOULD GO TO STDERR")
            assert slug == "titanic"
            return SimpleNamespace(files=[])

        def kernels_list(self, mine: bool = False):
            print("NOISY KERNELS LIST STDOUT")
            assert mine is True
            return [
                SimpleNamespace(
                    ref="alice/kaggle-mcp-worker",
                    title="worker",
                    enable_gpu=True,
                    status="RUNNING",
                )
            ]

    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: FakeApi())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota())
    monkeypatch.setattr(
        onboarding,
        "_probe_http_endpoint",
        lambda url, timeout=5.0: {"ok": True, "status_code": 200, "elapsed_ms": 18, "error": ""},
    )
    monkeypatch.setattr(tui_bin, "find_existing_tui_binary", lambda: fake_bin)

    report = onboarding.run_doctor(
        settings=sample_settings,
        check_network=True,
        competition="https://www.kaggle.com/competitions/titanic/",
    )

    assert report["ok"] is True
    assert report["summary"]["total"] == 8
    assert report["summary"]["pass"] == 8
    assert report["summary"]["fail"] == 0
    assert [c["id"] for c in report["checks"]] == [
        "runtime",
        "credentials",
        "kaggle_api",
        "competition",
        "cloudflare",
        "github_releases",
        "tui_binary",
        "orphan_kernels",
    ]
    assert report["orphans"] == []

    # Stdout must stay completely clean (JSON-safe for `kgsh doctor --json`)
    captured = capsys.readouterr()
    assert captured.out == ""

    formatted = onboarding.format_doctor_report(report)
    assert formatted.isascii()
    assert "HEALTHY" in formatted
    assert "[PASS]" in formatted
    assert sample_settings.kaggle_secret not in formatted
    assert sample_settings.kaggle_secret not in json.dumps(report)


def test_doctor_offline_mode_makes_zero_network_calls(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Network call attempted while check_network=False")

    monkeypatch.setattr(onboarding, "get_kaggle_api", _forbid)
    monkeypatch.setattr(onboarding, "fetch_quota_summary", _forbid)
    monkeypatch.setattr(onboarding, "_probe_http_endpoint", _forbid)
    monkeypatch.setattr(tui_bin, "find_existing_tui_binary", lambda: None)

    report = onboarding.run_doctor(settings=sample_settings, check_network=False, competition="titanic")
    by_id = {c["id"]: c for c in report["checks"]}

    assert report["ok"] is True
    assert by_id["runtime"]["status"] == "pass"
    assert by_id["credentials"]["status"] == "pass"
    assert by_id["tui_binary"]["status"] == "warn"
    for net_id in ("kaggle_api", "competition", "cloudflare", "github_releases", "orphan_kernels"):
        assert by_id[net_id]["status"] == "skip"


def test_doctor_missing_credentials_and_outdated_sdk_degrade_gracefully(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "1.6.17")
    monkeypatch.setattr(
        onboarding,
        "_probe_http_endpoint",
        lambda url, timeout=5.0: {"ok": True, "status_code": 200, "elapsed_ms": 12, "error": ""},
    )

    report = onboarding.run_doctor(settings=None, check_network=True, competition="arc-prize")
    by_id = {c["id"]: c for c in report["checks"]}

    assert report["ok"] is False
    assert by_id["runtime"]["status"] == "fail"
    assert "2.2.0" in by_id["runtime"]["detail"]
    assert by_id["credentials"]["status"] == "fail"
    assert "kgsh init" in by_id["credentials"]["hint"]
    assert by_id["kaggle_api"]["status"] == "skip"
    assert by_id["competition"]["status"] == "skip"
    assert by_id["orphan_kernels"]["status"] == "skip"

    text = onboarding.format_doctor_report(report)
    assert "ACTION REQUIRED" in text
    assert "[FAIL]" in text


def test_doctor_detects_orphan_running_gpu_kernels_via_status_and_probe(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    save_active_session(
        ActiveSession(
            session_id="tracked-1",
            kernel_ref="alice/kaggle-mcp-worker/3",
            slot="1",
        )
    )

    class FakeApi:
        def kernels_list(self, mine: bool = False):
            return [
                # Tracked in sessions.json (with version suffix stripped) -> NOT orphan
                SimpleNamespace(ref="alice/kaggle-mcp-worker", enable_gpu=True, status="RUNNING"),
                # Untracked managed GPU kernel without inline status -> must probe get_kernel_status!
                SimpleNamespace(
                    ref="alice/kaggle-mcp-worker-2",
                    title="Slot 2 Worker",
                    enable_gpu=True,
                    machine_shape="NvidiaTeslaT4",
                ),
                # Untracked queued L4 kernel with inline status -> ORPHAN!
                SimpleNamespace(
                    ref="alice/my-l4-experiment",
                    title="L4 Run",
                    enable_gpu=True,
                    machine_shape="NvidiaL4",
                    status="QUEUED",
                ),
                # Completed kernel -> NOT orphan
                SimpleNamespace(ref="alice/old-run", enable_gpu=True, status="COMPLETE"),
            ]

    probed_refs: list[str] = []

    def _fake_status(api: Any, ref: str) -> dict[str, str]:
        probed_refs.append(ref)
        if ref == "alice/kaggle-mcp-worker-2":
            return {"status": "RUNNING", "failure_message": ""}
        return {"status": "COMPLETE", "failure_message": ""}

    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: FakeApi())
    monkeypatch.setattr(onboarding, "get_kernel_status", _fake_status)
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota())
    monkeypatch.setattr(
        onboarding,
        "_probe_http_endpoint",
        lambda url, timeout=5.0: {"ok": True, "status_code": 200, "elapsed_ms": 10, "error": ""},
    )

    report = onboarding.run_doctor(settings=sample_settings, check_network=True)
    by_id = {c["id"]: c for c in report["checks"]}

    assert by_id["orphan_kernels"]["status"] == "warn"
    assert probed_refs == ["alice/kaggle-mcp-worker-2"]
    orphan_refs = {o["ref"] for o in report["orphans"]}
    assert orphan_refs == {"alice/kaggle-mcp-worker-2", "alice/my-l4-experiment"}
    assert "alice/kaggle-mcp-worker-2" in by_id["orphan_kernels"]["detail"]


def test_doctor_flags_phone_verification_competition_rules_and_cloudflare_fallback(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    settings_with_ts = Settings(
        kaggle_username="alice",
        kaggle_secret="KGAT_phone_test_secret",
        ts_authkey="tskey-auth-fallback",
    )

    class FakeApi:
        def competition_list_files(self, slug: str, page_size: int = 1):
            raise RuntimeError("403 Forbidden: You must accept this competition's rules")

        def kernels_list(self, mine: bool = False):
            return []

    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: FakeApi())
    monkeypatch.setattr(
        onboarding,
        "fetch_quota_summary",
        lambda s: _sample_quota(gpu_rem=0.0, gpu_tot=0.0),
    )
    monkeypatch.setattr(
        onboarding,
        "_probe_http_endpoint",
        lambda url, timeout=5.0: {"ok": False, "status_code": None, "elapsed_ms": 5000, "error": "DNS blocked"},
    )

    report = onboarding.run_doctor(settings=settings_with_ts, check_network=True, competition="my-comp")
    by_id = {c["id"]: c for c in report["checks"]}

    assert by_id["kaggle_api"]["status"] == "warn"
    assert "phone" in by_id["kaggle_api"]["hint"].lower()
    assert by_id["competition"]["status"] == "fail"
    assert "https://www.kaggle.com/competitions/my-comp/rules" in by_id["competition"]["hint"]
    # Because TS_AUTHKEY is configured, blocked Cloudflare downgrades from fail -> warn
    assert by_id["cloudflare"]["status"] == "warn"
    assert by_id["github_releases"]["status"] == "warn"


# ---------------------------------------------------------------------------
# 3. `run_setup_mcp` tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client", ["claude", "cursor", "windsurf", "codex", "antigravity"])
def test_default_mcp_config_path_supports_all_clients(client: str) -> None:
    p = onboarding.default_mcp_config_path(client)
    assert isinstance(p, Path)
    if client == "codex":
        assert p.suffix == ".toml"
    else:
        assert p.suffix == ".json"


def test_setup_mcp_rejects_unknown_client() -> None:
    with pytest.raises(ValueError, match="Unsupported MCP client"):
        onboarding.run_setup_mcp("unknown-ide")


def test_setup_mcp_json_merges_creates_bak_and_never_leaks_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "cursor" / "mcp.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    original_payload = {
        "theme": "dark",
        "mcpServers": {
            "github": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-github"],
                "env": {"GITHUB_TOKEN": "ghp_other_server_secret_999"},
            }
        },
    }
    original_text = json.dumps(original_payload, indent=2) + "\n"
    cfg_path.write_text(original_text, encoding="utf-8")

    secret = "KGAT_mcp_setup_secret_123456"
    res = onboarding.run_setup_mcp(
        "cursor",
        config_path=cfg_path,
        username="alice",
        key=secret,
    )

    assert res["ok"] is True
    assert res["written"] is True
    assert res["dry_run"] is False
    assert res["preserved_servers"] == ["github"]

    bak_path = Path(res["backup_path"])
    assert bak_path == cfg_path.with_name("mcp.json.bak")
    assert bak_path.read_text(encoding="utf-8") == original_text

    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert written["theme"] == "dark"
    assert written["mcpServers"]["github"] == original_payload["mcpServers"]["github"]
    assert written["mcpServers"]["kgsh"]["env"]["KAGGLE_USERNAME"] == "alice"
    assert written["mcpServers"]["kgsh"]["env"]["KAGGLE_API_TOKEN"] == secret
    assert "KAGGLE_KEY" not in written["mcpServers"]["kgsh"]["env"]

    # Neither Kaggle token nor other server's GITHUB_TOKEN may leak in result, preview, or stdout/stderr
    serialized_res = json.dumps(res)
    captured = capsys.readouterr()
    assert secret not in serialized_res
    assert "ghp_other_server_secret_999" not in serialized_res
    assert "***REDACTED***" in res["preview"]
    assert captured.out == ""
    assert captured.err == ""


def test_setup_mcp_dry_run_does_not_write_or_backup_and_redacts(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "new_dir" / "mcp_config.json"
    secret = "KGAT_dry_run_secret_555"

    res = onboarding.run_setup_mcp(
        "antigravity",
        dry_run=True,
        config_path=cfg_path,
        username="alice",
        key=secret,
    )

    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["written"] is False
    assert res["backup_path"] is None
    assert not cfg_path.exists()
    assert not cfg_path.parent.exists()
    assert secret not in json.dumps(res)
    assert secret not in res["preview"]
    assert "***REDACTED***" in res["preview"]


def test_setup_mcp_omitted_creds_does_not_copy_env_secrets_into_ide_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KAGGLE_USERNAME", "env_alice")
    monkeypatch.setenv("KAGGLE_API_TOKEN", "KGAT_should_not_be_copied")
    cfg_path = tmp_path / "claude_desktop_config.json"

    res = onboarding.run_setup_mcp("claude", config_path=cfg_path)
    assert res["ok"] is True
    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "env" not in written["mcpServers"]["kgsh"]
    assert "KGAT_should_not_be_copied" not in cfg_path.read_text(encoding="utf-8")


def test_setup_mcp_codex_toml_merges_preserves_other_tables_and_redacts_preview(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / ".codex" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    original_toml = (
        "# Codex config\n"
        'model = "gpt-5"\n'
        'openai_api_key = "sk-top-secret-codex-key"\n'
        "\n"
        "[mcp_servers.other]\n"
        'command = "node"\n'
        'args = ["server.js"]\n'
        "\n"
        "[mcp_servers.kgsh]\n"
        'command = "old-kgsh"\n'
        "args = []\n"
        "\n"
        "[mcp_servers.kgsh.env]\n"
        'KAGGLE_USERNAME = "old_user"\n'
        'KAGGLE_KEY = "old_legacy_hex"\n'
    )
    cfg_path.write_text(original_toml, encoding="utf-8")

    secret = "KGAT_codex_token_999888"
    res = onboarding.run_setup_mcp(
        "codex",
        config_path=cfg_path,
        username="alice",
        key=secret,
    )

    assert res["ok"] is True
    assert res["format"] == "toml"
    assert res["preserved_servers"] == ["other"]
    assert Path(res["backup_path"]).read_text(encoding="utf-8") == original_toml

    final_text = cfg_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(final_text)
    assert "# Codex config" in final_text
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["other"] == {"command": "node", "args": ["server.js"]}
    assert parsed["mcp_servers"]["kgsh"]["env"] == {
        "KAGGLE_USERNAME": "alice",
        "KAGGLE_API_TOKEN": secret,
    }
    assert "old_legacy_hex" not in final_text

    # Preview and result dict must redact both Kaggle token and top-level openai_api_key
    serialized = json.dumps(res)
    assert secret not in serialized
    assert "sk-top-secret-codex-key" not in serialized
    assert "***REDACTED***" in res["preview"]


def test_setup_mcp_fails_closed_on_corrupt_json_and_toml(tmp_path: Path) -> None:
    bad_json = tmp_path / "mcp.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid"):
        onboarding.run_setup_mcp("windsurf", config_path=bad_json)
    assert bad_json.read_text(encoding="utf-8") == "{not valid json"
    assert not bad_json.with_name("mcp.json.bak").exists()

    bad_toml = tmp_path / "config.toml"
    bad_toml.write_text("[mcp_servers.broken\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid"):
        onboarding.run_setup_mcp("codex", config_path=bad_toml)
    assert bad_toml.read_text(encoding="utf-8") == "[mcp_servers.broken\n"
    assert not bad_toml.with_name("config.toml.bak").exists()


def test_setup_mcp_enforces_0600_atomic_on_posix_without_chmoding_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "home_like" / "mcp_config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    if os.name != "nt":
        os.chmod(cfg_path.parent, 0o755)
        onboarding.run_setup_mcp("antigravity", config_path=cfg_path, username="alice", key="KGAT_perm_check")
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(cfg_path.parent.stat().st_mode) == 0o755
        # Second write creates 0600 .bak
        res2 = onboarding.run_setup_mcp("antigravity", config_path=cfg_path, username="alice", key="KGAT_perm_check2")
        assert stat.S_IMODE(Path(res2["backup_path"]).stat().st_mode) == 0o600
    else:
        # Simulate POSIX os.open/os.chmod path on Windows so CI verifies 0o600 atomic creation
        opened_modes: list[int] = []
        chmod_calls: list[tuple[Path, int]] = []
        real_open = os.open

        def _fake_open(path: str, flags: int, mode: int = 0o777) -> int:
            opened_modes.append(mode)
            return real_open(path, flags, mode)

        def _fake_chmod(path: Path | str, mode: int) -> None:
            chmod_calls.append((Path(path), mode))

        monkeypatch.setattr(onboarding, "_is_posix", lambda: True)
        monkeypatch.setattr(onboarding.os, "open", _fake_open)
        monkeypatch.setattr(onboarding.os, "chmod", _fake_chmod)

        onboarding.run_setup_mcp("antigravity", config_path=cfg_path, username="alice", key="KGAT_perm_win")
        assert opened_modes == [0o600]
        assert chmod_calls == [(cfg_path, 0o600)]
        assert all(p != cfg_path.parent for p, _ in chmod_calls)

        # Second write must also create .bak with 0o600 via os.open (not copy-then-chmod)
        opened_modes.clear()
        chmod_calls.clear()
        res2 = onboarding.run_setup_mcp("antigravity", config_path=cfg_path, username="alice", key="KGAT_perm_win2")
        bak = Path(res2["backup_path"])
        assert opened_modes == [0o600, 0o600]
        assert (bak, 0o600) in chmod_calls
        assert (cfg_path, 0o600) in chmod_calls


def test_init_wizard_interactive_cancellation_returns_clean_error(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    env_file = isolated_state_dir / ".env"

    def _cancel(prompt: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(getpass, "getpass", _cancel)
    res = onboarding.run_init_wizard(non_interactive=False, target_env=env_file)
    assert res["ok"] is False
    assert res["written"] is False
    assert "cancelled" in res["error"].lower()
    assert not env_file.exists()


def test_doctor_handles_systemexit_from_kaggle_auth_gracefully(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)

    def _boom(s: Settings):
        raise SystemExit(1)

    monkeypatch.setattr(onboarding, "get_kaggle_api", _boom)
    monkeypatch.setattr(
        onboarding,
        "_probe_http_endpoint",
        lambda url, timeout=5.0: {"ok": True, "status_code": 200, "elapsed_ms": 9, "error": ""},
    )

    report = onboarding.run_doctor(settings=sample_settings, check_network=True)
    by_id = {c["id"]: c for c in report["checks"]}
    assert report["ok"] is False
    assert by_id["credentials"]["status"] == "fail"
    assert by_id["kaggle_api"]["status"] == "skip"
    assert by_id["orphan_kernels"]["status"] == "skip"


def test_setup_mcp_refresh_preserves_existing_kgsh_env_and_rotates_legacy_to_kgat(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "mcp.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "kgsh": {
                        "command": "old-cmd",
                        "args": [],
                        "env": {
                            "KAGGLE_USERNAME": "alice",
                            "KAGGLE_KEY": "old_hex_key_1234",
                            "KAGGLE_MCP_HOME": "/custom/home",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # Refresh without username/key preserves existing kgsh env
    res1 = onboarding.run_setup_mcp("cursor", config_path=cfg_path)
    assert res1["ok"] is True
    data1 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data1["mcpServers"]["kgsh"]["env"]["KAGGLE_KEY"] == "old_hex_key_1234"
    assert data1["mcpServers"]["kgsh"]["env"]["KAGGLE_MCP_HOME"] == "/custom/home"

    # Rotating to KGAT_ replaces KAGGLE_KEY with KAGGLE_API_TOKEN while keeping KAGGLE_MCP_HOME
    res2 = onboarding.run_setup_mcp("cursor", config_path=cfg_path, key="KGAT_rotated_token_555")
    assert res2["ok"] is True
    data2 = json.loads(cfg_path.read_text(encoding="utf-8"))
    env2 = data2["mcpServers"]["kgsh"]["env"]
    assert env2["KAGGLE_API_TOKEN"] == "KGAT_rotated_token_555"
    assert "KAGGLE_KEY" not in env2
    assert env2["KAGGLE_MCP_HOME"] == "/custom/home"
    assert "KGAT_rotated_token_555" not in json.dumps(res2)


def test_init_wizard_new_kgat_token_prefers_api_username_over_stale_kaggle_json(
    tmp_path: Path,
    isolated_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)
    kdir = Path(os.environ["KAGGLE_CONFIG_DIR"])
    (kdir / "kaggle.json").write_text(
        json.dumps({"username": "old_stale_account", "key": "oldlegacyhex0123456"}),
        encoding="utf-8",
    )

    resolved_calls: list[str] = []

    def _fake_resolve(secret: str) -> str:
        resolved_calls.append(secret)
        return "fresh_kgat_account"

    monkeypatch.setattr(onboarding, "_resolve_username_via_api", _fake_resolve)
    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: SimpleNamespace())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", lambda s: _sample_quota(username=s.kaggle_username))

    new_secret = "KGAT_switched_account_token_42"
    res = onboarding.run_init_wizard(
        non_interactive=True,
        key=new_secret,
        target_env=isolated_state_dir / ".env",
    )
    assert res["ok"] is True
    assert res["username"] == "fresh_kgat_account"
    assert resolved_calls == [new_secret]

    # Interactive mode also offers newly resolved account rather than stale kaggle.json user
    prompts: list[str] = []
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": new_secret)

    def _fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return ""

    monkeypatch.setattr("builtins.input", _fake_input)
    res_interactive = onboarding.run_init_wizard(
        non_interactive=False,
        target_env=isolated_state_dir / ".env2",
    )
    assert res_interactive["ok"] is True
    assert res_interactive["username"] == "fresh_kgat_account"
    assert any("fresh_kgat_account" in p for p in prompts)


def test_write_file_atomic_posix_uses_o_excl_nonce_and_handles_short_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "secure.json"
    open_records: list[tuple[str, int, int]] = []
    write_chunks: list[int] = []

    real_open = os.open
    real_write = os.write

    def _fake_open(path: str, flags: int, mode: int = 0o777) -> int:
        open_records.append((path, flags, mode))
        return real_open(path, flags | getattr(os, "O_BINARY", 0), mode)

    def _short_write(fd: int, data: Any) -> int:
        raw = bytes(data)
        chunk = raw[:7]
        written = real_write(fd, chunk)
        write_chunks.append(written)
        return written

    monkeypatch.setattr(onboarding, "_is_posix", lambda: True)
    monkeypatch.setattr(onboarding.os, "open", _fake_open)
    monkeypatch.setattr(onboarding.os, "write", _short_write)
    monkeypatch.setattr(onboarding.os, "chmod", lambda p, m: None)

    payload = b'{"mcpServers": {"kgsh": {"command": "uvx", "args": ["--from", "kaggle-shell-mcp", "kgsh"]}}}\n'
    onboarding._write_file_atomic(dest, payload, mode=0o600)
    onboarding._write_file_atomic(dest, payload, mode=0o600)

    assert dest.read_bytes() == payload
    assert len(open_records) == 2
    # Distinct random-nonce temp filenames and strict O_EXCL | O_CREAT | O_WRONLY
    assert open_records[0][0] != open_records[1][0]
    for _path, flags, mode in open_records:
        assert flags & os.O_EXCL
        assert flags & os.O_CREAT
        assert flags & os.O_WRONLY
        assert mode == 0o600
    # Confirmed multi-iteration short-write loop occurred
    assert len(write_chunks) > 4


def test_doctor_catches_systemexit_in_quota_competition_and_orphans(
    tmp_path: Path,
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_kaggle_env(monkeypatch, tmp_path)

    class ExitingApi:
        def competition_list_files(self, slug: str, page_size: int = 1):
            raise SystemExit(1)

        def kernels_list(self, mine: bool = False):
            raise SystemExit(1)

    def _exiting_quota(s: Settings):
        raise SystemExit(1)

    monkeypatch.setattr(onboarding, "get_kaggle_api", lambda s: ExitingApi())
    monkeypatch.setattr(onboarding, "fetch_quota_summary", _exiting_quota)
    monkeypatch.setattr(
        onboarding,
        "_probe_http_endpoint",
        lambda url, timeout=5.0: {"ok": True, "status_code": 200, "elapsed_ms": 8, "error": ""},
    )

    report = onboarding.run_doctor(settings=sample_settings, check_network=True, competition="titanic")
    by_id = {c["id"]: c for c in report["checks"]}

    assert report["ok"] is False
    assert report["summary"]["total"] == 8
    assert by_id["kaggle_api"]["status"] == "fail"
    assert by_id["competition"]["status"] == "fail"
    assert by_id["orphan_kernels"]["status"] == "warn"


# ---------------------------------------------------------------------------
# 4. `kgsh setup --with-skill` AI Agent guide generation tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("client", "expected_rel"),
    [
        ("claude", Path("CLAUDE.md")),
        ("cursor", Path(".cursor") / "rules" / "kgsh.mdc"),
        ("windsurf", Path(".windsurfrules")),
        ("codex", Path("AGENTS.md")),
        ("antigravity", Path(".gemini") / "kgsh_guide.md"),
    ],
)
def test_setup_mcp_with_skill_creates_idempotent_guide_for_all_clients(
    tmp_path: Path,
    client: str,
    expected_rel: Path,
) -> None:
    cfg_path = tmp_path / "cfg" / ("config.toml" if client == "codex" else "mcp.json")
    proj_dir = tmp_path / "project"
    proj_dir.mkdir(parents=True, exist_ok=True)
    secret = "KGAT_skill_guide_must_never_leak_999"

    res1 = onboarding.run_setup_mcp(
        client,
        config_path=cfg_path,
        username="alice",
        key=secret,
        with_skill=True,
        project_dir=proj_dir,
    )
    assert res1["ok"] is True
    skill_info = res1["skill_file"]
    skill_path = proj_dir / expected_rel
    assert Path(skill_info["path"]) == skill_path.resolve()
    assert skill_info["action"] == "create"
    assert skill_info["written"] is True
    assert skill_path.is_file()

    content1 = skill_path.read_text(encoding="utf-8")
    assert "<!-- kgsh-agent-guide:start -->" in content1
    assert "<!-- kgsh-agent-guide:end -->" in content1
    assert "kaggle_quota" in content1
    assert "fs_inspect" in content1
    assert "patch_text" in content1
    assert "SecretsVault" in content1
    assert "kaggle_down" in content1
    if client == "cursor":
        assert content1.startswith("---\n")
        assert "alwaysApply: true" in content1

    # Secret must NEVER leak into skill file or result payload
    assert secret not in content1
    assert secret not in json.dumps(res1)

    # Re-running must be strictly idempotent (no duplicate sections)
    res2 = onboarding.run_setup_mcp(
        client,
        config_path=cfg_path,
        username="alice",
        key=secret,
        with_skill=True,
        project_dir=proj_dir,
    )
    assert res2["skill_file"]["action"] == "unchanged"
    assert res2["skill_file"]["written"] is False
    content2 = skill_path.read_text(encoding="utf-8")
    assert content2 == content1
    assert content2.count("<!-- kgsh-agent-guide:start -->") == 1


def test_setup_mcp_with_skill_appends_updates_preserves_user_text_and_honors_dry_run(
    tmp_path: Path,
) -> None:
    proj_dir = tmp_path / "repo"
    proj_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "claude.json"

    # Dry-run must NOT create skill file or parent directories
    res_dry = onboarding.run_setup_mcp(
        "cursor",
        dry_run=True,
        config_path=tmp_path / "cursor.json",
        key="KGAT_dry_skill_secret_123",
        with_skill=True,
        project_dir=proj_dir,
    )
    assert res_dry["ok"] is True
    assert res_dry["skill_file"]["dry_run"] is True
    assert res_dry["skill_file"]["written"] is False
    assert res_dry["skill_file"]["action"] == "create"
    assert not (proj_dir / ".cursor").exists()
    assert "KGAT_dry_skill_secret_123" not in json.dumps(res_dry)

    # Default with_skill=False must NOT create CLAUDE.md
    res_no_skill = onboarding.run_setup_mcp("claude", config_path=cfg_path, project_dir=proj_dir)
    assert "skill_file" not in res_no_skill
    assert not (proj_dir / "CLAUDE.md").exists()

    # Pre-existing CLAUDE.md without markers -> appends cleanly preserving user text
    claude_md = proj_dir / "CLAUDE.md"
    claude_md.write_text("# My Repo Rules\nAlways run pytest.\n", encoding="utf-8")
    res_append = onboarding.run_setup_mcp(
        "claude",
        config_path=cfg_path,
        with_skill=True,
        project_dir=proj_dir,
    )
    assert res_append["skill_file"]["action"] == "append"
    assert res_append["skill_file"]["written"] is True
    appended = claude_md.read_text(encoding="utf-8")
    assert appended.startswith("# My Repo Rules\nAlways run pytest.\n\n<!-- kgsh-agent-guide:start -->")

    # Simulate stale block with user content BOTH before and after markers -> updates only bounded section
    claude_md.write_text(
        "# Header Above\n\n"
        "<!-- kgsh-agent-guide:start -->\nOLD OUTDATED GUIDE\n<!-- kgsh-agent-guide:end -->\n"
        "\n# Footer Below\n",
        encoding="utf-8",
    )
    res_update = onboarding.run_setup_mcp(
        "claude",
        config_path=cfg_path,
        with_skill=True,
        project_dir=proj_dir,
    )
    assert res_update["skill_file"]["action"] == "update"
    assert res_update["skill_file"]["written"] is True
    updated = claude_md.read_text(encoding="utf-8")
    assert "# Header Above" in updated
    assert "# Footer Below" in updated
    assert "OLD OUTDATED GUIDE" not in updated
    assert "kaggle_quota" in updated
    assert updated.count("<!-- kgsh-agent-guide:start -->") == 1



