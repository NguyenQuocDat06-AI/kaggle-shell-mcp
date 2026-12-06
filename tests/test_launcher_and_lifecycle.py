"""Tests for worker bootstrap rendering, source validation, provisioning resume, and 3-tier shutdown."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from kaggle_mcp import launcher
from kaggle_mcp.client import WorkerClient
from kaggle_mcp.config import (
    DEFAULT_IDLE_TIMEOUT_MIN,
    ActiveSession,
    Settings,
    load_active_session,
    save_active_session,
)
from kaggle_mcp.launcher import (
    build_bootstrap_bundle,
    launch_workers_multi,
    validate_push_response,
)


def test_bootstrap_bundle_renders_slot_accelerator_models_and_competition(
    isolated_state_dir: Path,
) -> None:
    settings = Settings(kaggle_username="tester", kaggle_secret="KGAT_dummy")
    bundle = build_bootstrap_bundle(
        settings=settings,
        session_id="sess123",
        worker_token="tok456",
        gpu=True,
        idle_timeout_min=DEFAULT_IDLE_TIMEOUT_MIN,
        mount_datasets=["tester/my-data"],
        chain_previous_output=True,
        slot="2",
        accelerator="rtx6000",
        competition="arc-prize-2026",
        mount_models=["google/gemma-2/transformers/9b/2"],
    )

    worker_src = (bundle / "bootstrap_worker.py").read_text(encoding="utf-8")
    assert "__BOOTSTRAP_CONFIG_B64__" not in worker_src
    compile(worker_src, "bootstrap_worker.py", "exec")
    m = re.search(r'BOOTSTRAP_CONFIG_B64 = "([^"]+)"', worker_src)
    assert m is not None
    decoded_cfg = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
    assert decoded_cfg["idle_timeout_sec"] == 0
    assert decoded_cfg["slot"] == "2"
    assert decoded_cfg["state_dataset_ref"] == "tester/kaggle-mcp-state-2"

    meta = json.loads((bundle / "kernel-metadata.json").read_text(encoding="utf-8"))
    assert meta["id"] == "tester/kaggle-mcp-worker-2"
    assert meta["enable_gpu"] is True
    assert meta["enable_tpu"] is False
    assert meta["machine_shape"] == "NvidiaRtxPro6000"
    assert meta["is_private"] is True
    assert meta["dataset_sources"] == ["tester/my-data"]
    assert meta["competition_sources"] == ["arc-prize-2026"]
    assert meta["model_sources"] == ["google/gemma-2/transformers/9b/2"]
    assert meta["kernel_sources"] == ["tester/kaggle-mcp-worker-2"]


def test_validate_push_response_catches_invalid_sources() -> None:
    ok_resp = SimpleNamespace(
        error=None,
        version_number=7,
        invalid_competition_sources=[],
        invalid_dataset_sources=[],
        invalid_model_sources=[],
        invalid_kernel_sources=[],
    )
    assert validate_push_response(ok_resp) == 7

    bad_resp = SimpleNamespace(
        error=None,
        version_number=None,
        invalid_competition_sources=["unaccepted-comp"],
        invalid_dataset_sources=[],
        invalid_model_sources=["bad/model/1"],
        invalid_kernel_sources=[],
    )
    with pytest.raises(RuntimeError, match="unaccepted-comp"):
        validate_push_response(bad_resp)


def test_launch_workers_multi_runs_two_gpu_slots_in_parallel(
    sample_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def _fake_launch(settings: Settings, *, slot: str = "1", **kwargs: object) -> dict:
        calls.append(slot)
        return {
            "slot": slot,
            "kernel_status": "RUNNING",
            "endpoint": f"https://s{slot}.trycloudflare.com",
        }

    monkeypatch.setattr(launcher, "launch_worker", _fake_launch)
    res = launch_workers_multi(sample_settings, slots=["1", "2"], accelerator="t4")

    assert res["multi_slot"] is True
    assert set(res["workers"].keys()) == {"1", "2"}
    assert res["errors"] == {}


def test_launch_worker_persists_provisioning_token_and_resumes_without_repush(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    push_count = [0]

    class FakeApi:
        def kernels_push(self, folder: str, **_kwargs: object):
            push_count[0] += 1
            assert (Path(folder) / "bootstrap_worker.py").is_file()
            return SimpleNamespace(
                error=None,
                version_number=3,
                invalid_competition_sources=[],
                invalid_dataset_sources=[],
                invalid_model_sources=[],
                invalid_kernel_sources=[],
            )

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(launcher, "ensure_state_dataset", lambda _a, _s, slot="1": "alice/kaggle-mcp-state")
    monkeypatch.setattr(
        launcher,
        "get_kernel_status",
        lambda _a, _k: {"status": "QUEUED", "failure_message": ""},
    )
    monkeypatch.setattr(launcher, "fetch_remote_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda _sec: None)

    clock = [0.0]

    def _advancing_monotonic() -> float:
        clock[0] += 40.0
        return clock[0]

    monkeypatch.setattr(launcher.time, "monotonic", _advancing_monotonic)

    r1 = launcher.launch_worker(sample_settings, slot="1", accelerator="cpu", wait_ready_sec=1)
    assert r1["ready"] is False
    assert push_count[0] == 1
    assert list(isolated_state_dir.glob("build_bundle_*")) == []

    saved = load_active_session("1")
    assert saved is not None and saved.status == "provisioning"
    first_token = saved.worker_token
    first_sid = saved.session_id

    monkeypatch.setattr(
        launcher,
        "fetch_remote_state",
        lambda *_a, **_kw: {
            "session_id": first_sid,
            "status": "running",
            "tunnel_url": "https://resumed.trycloudflare.com",
        },
    )
    monkeypatch.setattr(
        launcher,
        "probe_worker_ping",
        lambda url, sid: {"ok": True, "uptime_sec": 4.2} if sid == first_sid else None,
    )
    clock2 = [200.0]

    def _advancing_monotonic_2() -> float:
        clock2[0] += 5.0
        return clock2[0]

    monkeypatch.setattr(launcher.time, "monotonic", _advancing_monotonic_2)

    r2 = launcher.launch_worker(sample_settings, slot="1", accelerator="cpu", wait_ready_sec=30)
    assert r2["reused_existing"] is True
    assert r2["endpoint"] == "https://resumed.trycloudflare.com"
    assert push_count[0] == 1
    ready_sess = load_active_session("1")
    assert ready_sess is not None
    assert ready_sess.status == "ready"
    assert ready_sess.worker_token == first_token


def test_shutdown_slot_guards_running_gpu_and_supports_run_scoped_cancel(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bref = sample_settings.batch_run_ref("batch-1", "a1b2c3")
    sess_live = ActiveSession(
        session_id="s_live",
        worker_token="tok_live",
        kernel_ref="alice/kaggle-mcp-worker",
        tunnel_url="https://dead.trycloudflare.com",
        slot="1",
        mode="live",
        status="ready",
    )
    save_active_session(sess_live, slot="1")

    deleted_refs: list[str] = []
    pulled_calls: list[str] = []

    class FakeApi:
        def kernels_delete(self, kref: str, no_confirm: bool = True) -> None:
            deleted_refs.append(kref)

        def kernels_output(self, kref: str, path: str, force: bool = True, quiet: bool = True):
            pulled_calls.append(kref)
            out_file = Path(path) / "submission.csv"
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text("id,y\n1,2\n", encoding="utf-8")
            return [str(out_file)], None

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(
        launcher,
        "get_kernel_status",
        lambda _api, _kref: {"status": "RUNNING", "failure_message": ""},
    )

    def _fail_shutdown(self: WorkerClient) -> dict:
        raise RuntimeError("Tunnel HTTP 530")

    monkeypatch.setattr(WorkerClient, "shutdown", _fail_shutdown)

    res_blocked = launcher.shutdown_slot(sample_settings, slot="1", pull_outputs=True, force=False)
    assert res_blocked["stopped"] is False
    assert res_blocked["session_kept"] is True
    assert deleted_refs == []
    kept = load_active_session("1")
    assert kept is not None and kept.status == "unreachable"

    res_forced = launcher.shutdown_slot(sample_settings, slot="1", pull_outputs=True, force=True)
    assert res_forced["stopped"] is True
    assert res_forced["hard_cancelled"] is True
    assert deleted_refs == ["alice/kaggle-mcp-worker"]
    assert load_active_session("1") is None

    sess_batch = ActiveSession(
        session_id="s_batch",
        kernel_ref=bref,
        slot="batch-1",
        mode="batch",
        status="ready",
    )
    save_active_session(sess_batch, slot="batch-1")
    monkeypatch.setattr(
        launcher,
        "get_kernel_status",
        lambda _api, _kref: {"status": "COMPLETE", "failure_message": ""},
    )
    res_batch = launcher.shutdown_slot(
        sample_settings,
        slot="batch-1",
        pull_outputs=True,
        local_output_dir=str(isolated_state_dir / "pulled"),
        single_slot_dest=True,
    )
    assert res_batch["stopped"] is True
    assert pulled_calls == [bref]
    assert load_active_session("batch-1") is None


def test_direct_transport_launch_redaction_and_cancel_session_shutdown(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kaggle_mcp import attach

    secret_token = "SUPER_SECRET_PROXY_TOKEN_XYZ"
    jupyter_url = f"https://kkb-production.jupyter-proxy.kaggle.net/k/55555/{secret_token}/proxy"
    cancelled_ids: list[int] = []
    deleted_kernels: list[str] = []
    poll_count = [0]

    class FakeKernelsClient:
        def create_kernel_session(self, req: object) -> SimpleNamespace:
            assert getattr(req, "slug", "") == "alice/kaggle-mcp-worker"
            assert getattr(req, "machine_shape", "") == "NvidiaTeslaT4"
            return SimpleNamespace(
                name="operations/op-123",
                done=False,
                metadata={"kernelSessionId": 424242},
                response=None,
                error=None,
            )

        def cancel_kernel_session(self, req: object) -> SimpleNamespace:
            cancelled_ids.append(int(getattr(req, "kernel_session_id", 0)))
            return SimpleNamespace()

    class FakeOpsClient:
        def get_operation(self, name: str = "") -> SimpleNamespace:
            assert name == "operations/op-123"
            poll_count[0] += 1
            return SimpleNamespace(
                name=name,
                done=True,
                metadata={"kernelSessionId": 424242},
                response={"jupyterUrl": jupyter_url},
                error=None,
            )

    class FakeKaggleClient:
        def __init__(self) -> None:
            self.kernels = SimpleNamespace(kernels_api_client=FakeKernelsClient())
            self.common = SimpleNamespace(operations_client=FakeOpsClient())

        def __enter__(self) -> FakeKaggleClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class FakeApi:
        def build_kaggle_client(self) -> FakeKaggleClient:
            return FakeKaggleClient()

        def kernels_delete(self, ref: str, no_confirm: bool = True) -> None:
            deleted_kernels.append(ref)

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(launcher.time, "sleep", lambda _sec: None)

    def _fake_attach(link: str, slot: str = "1", force: bool = False, caller: str = "cli") -> dict:
        assert link == jupyter_url
        assert force is True
        sess = ActiveSession(
            session_id="direct_sid_1",
            worker_token="direct_tok_1",
            kernel_ref="attached://kkb-production.jupyter-proxy.kaggle.net",
            tunnel_url=f"{jupyter_url}/proxy/8765",
            slot=slot,
            mode="live",
            accelerator="Tesla T4 x2",
            status="ready",
            attached=True,
        )
        save_active_session(sess, slot=slot)
        return {
            "slot": slot,
            "attached": True,
            "session_id": "direct_sid_1",
            "endpoint": attach.redact_proxy_url(sess.tunnel_url),
            "accelerator": "Tesla T4 x2",
            "gpus": [{"name": "Tesla T4"}],
            "uptime_sec": 1.2,
        }

    monkeypatch.setattr(attach, "attach_session", _fake_attach)

    progress_msgs: list[str] = []
    res = launcher.launch_worker(
        sample_settings,
        slot="1",
        accelerator="t4",
        transport="direct",
        mount_datasets=["alice/some-data"],
        spec_hash="abc123def456",
        progress_cb=lambda _p, _t, m: progress_msgs.append(m),
    )

    assert poll_count[0] == 1
    assert res["transport"] == "direct"
    assert res["kernel_session_id"] == 424242
    assert res["spec_hash"] == "abc123def456"
    assert res["warnings"]  # Warned about mount_datasets on direct interactive API
    assert secret_token not in json.dumps(res)
    assert all(secret_token not in m for m in progress_msgs)

    saved = load_active_session("1")
    assert saved is not None
    assert saved.kernel_session_id == 424242
    assert saved.transport == "direct"
    assert saved.spec_hash == "abc123def456"
    assert saved.attached is True

    # Shutdown cancels kernel_session_id EVEN when worker RPC fails (offline/queued), NEVER deletes kernel!
    monkeypatch.setattr(
        WorkerClient,
        "shutdown",
        lambda _self: (_ for _ in ()).throw(RuntimeError(f"Offline {jupyter_url}")),
    )
    down = launcher.shutdown_slot(sample_settings, slot="1")
    assert down["stopped"] is True
    assert down["session_cancelled"] is True
    assert cancelled_ids == [424242]
    assert deleted_kernels == []
    assert secret_token not in json.dumps(down)
    assert load_active_session("1") is None

    # Failure during attach cancels created kernel_session_id & redacts error!
    cancelled_ids.clear()

    def _failing_attach(link: str, **_kw: object) -> dict:
        raise RuntimeError(f"Attach exploded for {link}")

    monkeypatch.setattr(attach, "attach_session", _failing_attach)
    with pytest.raises(RuntimeError) as exc_info:
        launcher.launch_worker(sample_settings, slot="1", accelerator="t4", transport="direct")
    assert secret_token not in str(exc_info.value)
    assert cancelled_ids == [424242]


def test_direct_shutdown_keeps_session_when_rpc_succeeds_but_cancel_api_fails(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_active_session(
        ActiveSession(
            session_id="direct_leak_guard",
            worker_token="tok_guard",
            kernel_ref="alice/kaggle-mcp-worker",
            tunnel_url="https://kkb-production.jupyter-proxy.kaggle.net/k/9/SECRET_TOK/proxy/8765",
            slot="1",
            mode="live",
            accelerator="NvidiaTeslaT4",
            status="ready",
            attached=True,
            kernel_session_id=777888,
            transport="direct",
        ),
        slot="1",
    )

    class FailingCancelKernelsClient:
        def cancel_kernel_session(self, req: object) -> None:
            raise RuntimeError("HTTP 503 Service Unavailable")

    class FakeKaggleClient:
        def __init__(self) -> None:
            self.kernels = SimpleNamespace(kernels_api_client=FailingCancelKernelsClient())

        def __enter__(self) -> FakeKaggleClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class FakeApi:
        def build_kaggle_client(self) -> FakeKaggleClient:
            return FakeKaggleClient()

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    # Worker daemon /shutdown succeeds, but interactive Kaggle GPU VM cancel API fails!
    monkeypatch.setattr(WorkerClient, "shutdown", lambda _self: {"ok": True, "shutting_down": True})

    res_kept = launcher.shutdown_slot(sample_settings, slot="1", force=False)
    assert res_kept["shutdown_sent"] is True
    assert res_kept["stopped"] is False
    assert res_kept["session_kept"] is True
    assert "503" in res_kept["cancel_error"]
    kept = load_active_session("1")
    assert kept is not None
    assert kept.kernel_session_id == 777888
    assert kept.status == "unreachable"

    # Explicit force=True clears local session even if cancel API still fails
    res_forced = launcher.shutdown_slot(sample_settings, slot="1", force=True)
    assert res_forced["stopped"] is True
    assert res_forced["forced_clear"] is True
    assert load_active_session("1") is None


def test_tailscale_transport_requires_authkey_and_uses_ts_url(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="TS_AUTHKEY"):
        launcher.launch_worker(sample_settings, slot="1", transport="tailscale")

    ts_settings = Settings(
        kaggle_username="alice",
        kaggle_secret="KGAT_secret",
        ts_authkey="tskey-auth-dummy",
    )
    bundle = build_bootstrap_bundle(
        ts_settings,
        session_id="ts_sid",
        worker_token="ts_tok",
        slot="1",
        transport="tailscale",
    )
    src = (bundle / "bootstrap_worker.py").read_text(encoding="utf-8")
    m = re.search(r'BOOTSTRAP_CONFIG_B64 = "([^"]+)"', src)
    assert m is not None
    cfg = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
    assert cfg["transport"] == "tailscale"
    assert cfg["ts_authkey"] == "tskey-auth-dummy"

    # Full tailscale launch connects strictly via ts_url (ignores cloudflare tunnel_url)
    pushed_sid = [""]
    probed_urls: list[str] = []

    class FakeApi:
        def kernels_push(self, folder: str, **_kwargs: object) -> SimpleNamespace:
            src_txt = (Path(folder) / "bootstrap_worker.py").read_text(encoding="utf-8")
            mm = re.search(r'BOOTSTRAP_CONFIG_B64 = "([^"]+)"', src_txt)
            assert mm is not None
            decoded = json.loads(base64.b64decode(mm.group(1)).decode("utf-8"))
            assert decoded["transport"] == "tailscale"
            pushed_sid[0] = decoded["session_id"]
            return SimpleNamespace(
                error=None,
                version_number=5,
                invalid_competition_sources=[],
                invalid_dataset_sources=[],
                invalid_model_sources=[],
                invalid_kernel_sources=[],
            )

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(launcher, "ensure_state_dataset", lambda _a, _s, slot="1": "alice/kaggle-mcp-state")
    monkeypatch.setattr(
        launcher,
        "get_kernel_status",
        lambda _a, _k: {"status": "RUNNING", "failure_message": ""},
    )
    monkeypatch.setattr(
        launcher,
        "fetch_remote_state",
        lambda *_a, **_kw: {
            "session_id": pushed_sid[0],
            "tunnel_url": "https://should-be-ignored.trycloudflare.com",
            "ts_url": "http://100.64.0.42:8765",
        },
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda _sec: None)

    def _probe(url: str, sid: str) -> dict[str, object] | None:
        probed_urls.append(url)
        return {"ok": True, "uptime_sec": 3.1} if sid == pushed_sid[0] else None

    monkeypatch.setattr(launcher, "probe_worker_ping", _probe)

    res = launcher.launch_worker(ts_settings, slot="1", accelerator="cpu", transport="tailscale", wait_ready_sec=30)
    assert res["transport"] == "tailscale"
    assert res["endpoint"] == "http://100.64.0.42:8765"
    assert probed_urls == ["http://100.64.0.42:8765"]
    saved = load_active_session("1")
    assert saved is not None and saved.transport == "tailscale" and saved.ts_url == "http://100.64.0.42:8765"


def test_zero_secret_handshake_and_iroh_transport_via_host_sse(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kaggle_mcp import batch, p2p

    # 1. Bundle with zero_secret=True MUST omit kaggle_secret & state_dataset_ref
    bundle = build_bootstrap_bundle(
        sample_settings,
        session_id="zs_sid",
        worker_token="zs_tok_" + "a" * 32,
        slot="1",
        transport="iroh",
        zero_secret=True,
    )
    worker_src = (bundle / "bootstrap_worker.py").read_text(encoding="utf-8")
    assert sample_settings.kaggle_secret not in worker_src
    m = re.search(r'BOOTSTRAP_CONFIG_B64 = "([^"]+)"', worker_src)
    assert m is not None
    decoded_cfg = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
    assert decoded_cfg["transport"] == "iroh"
    assert decoded_cfg["zero_secret"] is True
    assert "kaggle_secret" not in decoded_cfg
    assert "state_dataset_ref" not in decoded_cfg

    # 2. Full zero_secret + iroh launch via Host SSE [kgsh-hs1]
    pushed_cfg: dict[str, object] = {}
    ensure_ds_called = [False]
    stopped_handles: list[str] = []

    class FakeApi:
        def kernels_push(self, folder: str, **_kwargs: object) -> SimpleNamespace:
            src = (Path(folder) / "bootstrap_worker.py").read_text(encoding="utf-8")
            mm = re.search(r'BOOTSTRAP_CONFIG_B64 = "([^"]+)"', src)
            assert mm is not None
            pushed_cfg.update(json.loads(base64.b64decode(mm.group(1)).decode("utf-8")))
            assert "kaggle_secret" not in pushed_cfg
            return SimpleNamespace(
                error=None,
                version_number=11,
                invalid_competition_sources=[],
                invalid_dataset_sources=[],
                invalid_model_sources=[],
                invalid_kernel_sources=[],
            )

        def kernels_logs_stream(self, ver_ref: str) -> list[str]:
            assert ver_ref == "alice/kaggle-mcp-worker/11"
            sealed = p2p.seal_handshake_payload(
                str(pushed_cfg["worker_token"]),
                {
                    "session_id": pushed_cfg["session_id"],
                    "transport": "iroh",
                    "iroh_ticket": "node1234567890abcdefIROHTICKET",
                    "ts": 1700000000.0,
                },
            )
            return [f"[worker] booting\n{sealed}\n"]

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(
        launcher,
        "ensure_state_dataset",
        lambda *_a, **_kw: ensure_ds_called.__setitem__(0, True),
    )
    monkeypatch.setattr(
        launcher,
        "get_kernel_status",
        lambda _a, _k: {"status": "RUNNING", "failure_message": ""},
    )
    monkeypatch.setattr(
        batch,
        "collect_stream_window",
        lambda gen, wait_sec=4.0: ("".join(gen), True),
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda _sec: None)

    class FakeHandle:
        def __init__(self, ticket: str) -> None:
            self.ticket = ticket
            self.base_url = "http://127.0.0.1:45678"

        def stop(self) -> None:
            stopped_handles.append(self.ticket)

    monkeypatch.setattr(
        p2p,
        "start_local_iroh_forward",
        lambda ticket, local_port=0: FakeHandle(ticket),
    )
    monkeypatch.setattr(
        launcher,
        "probe_worker_ping",
        lambda url, sid: {"ok": True, "uptime_sec": 2.0}
        if url == "http://127.0.0.1:45678" and sid == pushed_cfg["session_id"]
        else None,
    )

    res = launcher.launch_worker(
        sample_settings,
        slot="1",
        accelerator="cpu",
        transport="iroh",
        zero_secret=True,
        wait_ready_sec=30,
    )
    assert ensure_ds_called[0] is False
    assert res["transport"] == "iroh"
    assert res["zero_secret"] is True
    assert res["endpoint"] == "http://127.0.0.1:45678"

    saved = load_active_session("1")
    assert saved is not None
    assert saved.transport == "iroh"
    assert saved.state_dataset_ref == ""

    # Shutdown cleanly stops registered iroh forwarder
    monkeypatch.setattr(WorkerClient, "shutdown", lambda _self: {"ok": True})
    down = launcher.shutdown_slot(sample_settings, slot="1")
    assert down["stopped"] is True
    assert stopped_handles == ["node1234567890abcdefIROHTICKET"]


def test_smart_queue_watchdog_retries_and_enforces_hard_cap_of_3(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    push_count = [0]
    deleted_refs: list[str] = []
    progress_msgs: list[str] = []

    class FakeApi:
        def kernels_push(self, folder: str, **_kwargs: object) -> SimpleNamespace:
            push_count[0] += 1
            return SimpleNamespace(
                error=None,
                version_number=push_count[0],
                invalid_competition_sources=[],
                invalid_dataset_sources=[],
                invalid_model_sources=[],
                invalid_kernel_sources=[],
            )

        def kernels_delete(self, ref: str, no_confirm: bool = True) -> None:
            deleted_refs.append(ref)

    clock = [0.0]

    def _sim_sleep(sec: float) -> None:
        clock[0] += float(sec)

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(launcher, "ensure_state_dataset", lambda _a, _s, slot="1": "alice/kaggle-mcp-state")
    monkeypatch.setattr(launcher, "fetch_remote_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(launcher.time, "sleep", _sim_sleep)
    monkeypatch.setattr(launcher.time, "monotonic", lambda: clock[0])

    # Always QUEUED -> passing queue_retries=99 MUST hard-cap at 3 retries (4 total pushes)
    monkeypatch.setattr(
        launcher,
        "get_kernel_status",
        lambda _a, _k: {"status": "QUEUED", "failure_message": ""},
    )

    res = launcher.launch_worker(
        sample_settings,
        slot="1",
        accelerator="t4",
        wait_ready_sec=30,
        queue_timeout_sec=12,
        queue_retries=99,
        progress_cb=lambda _p, _t, m: progress_msgs.append(m),
    )
    assert res["ready"] is False
    assert res["queue_retries_used"] == 3
    assert len(deleted_refs) == 3
    assert push_count[0] == 4
    assert any("retry 1/3" in m for m in progress_msgs)
    assert any("retry 3/3" in m for m in progress_msgs)


def test_smart_queue_watchdog_recovers_on_retry_and_rotates_session(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pushed_sids: list[str] = []
    deleted_refs: list[str] = []

    class FakeApi:
        def kernels_push(self, folder: str, **_kwargs: object) -> SimpleNamespace:
            src_txt = (Path(folder) / "bootstrap_worker.py").read_text(encoding="utf-8")
            mm = re.search(r'BOOTSTRAP_CONFIG_B64 = "([^"]+)"', src_txt)
            assert mm is not None
            pushed_sids.append(json.loads(base64.b64decode(mm.group(1)).decode("utf-8"))["session_id"])
            return SimpleNamespace(
                error=None,
                version_number=len(pushed_sids),
                invalid_competition_sources=[],
                invalid_dataset_sources=[],
                invalid_model_sources=[],
                invalid_kernel_sources=[],
            )

        def kernels_delete(self, ref: str, no_confirm: bool = True) -> None:
            deleted_refs.append(ref)

    clock = [0.0]
    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(launcher, "ensure_state_dataset", lambda _a, _s, slot="1": "alice/kaggle-mcp-state")
    monkeypatch.setattr(launcher.time, "sleep", lambda sec: clock.__setitem__(0, clock[0] + float(sec)))
    monkeypatch.setattr(launcher.time, "monotonic", lambda: clock[0])

    # Stuck QUEUED on push #1; RUNNING & live on push #2!
    monkeypatch.setattr(
        launcher,
        "get_kernel_status",
        lambda _a, _k: {"status": "QUEUED" if len(pushed_sids) == 1 else "RUNNING", "failure_message": ""},
    )
    monkeypatch.setattr(
        launcher,
        "fetch_remote_state",
        lambda *_a, **_kw: (
            {"session_id": pushed_sids[-1], "tunnel_url": "https://retried.trycloudflare.com"}
            if len(pushed_sids) >= 2
            else None
        ),
    )
    monkeypatch.setattr(
        launcher,
        "probe_worker_ping",
        lambda url, sid: {"ok": True, "uptime_sec": 1.5}
        if url == "https://retried.trycloudflare.com" and sid == pushed_sids[-1]
        else None,
    )

    res = launcher.launch_worker(
        sample_settings,
        slot="1",
        accelerator="t4",
        wait_ready_sec=30,
        queue_timeout_sec=12,
        queue_retries=2,
    )
    assert res["endpoint"] == "https://retried.trycloudflare.com"
    assert res["queue_retries_used"] == 1
    assert deleted_refs == ["alice/kaggle-mcp-worker"]
    assert len(pushed_sids) == 2
    assert pushed_sids[0] != pushed_sids[1]


def test_smart_queue_watchdog_aborts_delete_if_kernel_flips_to_running_on_recheck(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted_refs: list[str] = []
    status_calls = [0]

    class FakeApi:
        def kernels_push(self, folder: str, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                error=None,
                version_number=1,
                invalid_competition_sources=[],
                invalid_dataset_sources=[],
                invalid_model_sources=[],
                invalid_kernel_sources=[],
            )

        def kernels_delete(self, ref: str, no_confirm: bool = True) -> None:
            deleted_refs.append(ref)

    def _flipping_status(_api: object, _ref: str) -> dict[str, str]:
        status_calls[0] += 1
        # Call 1 (t=6): QUEUED (sets queued_since=6)
        # Call 2 (t=12): QUEUED (elapsed=6 < 10)
        # Call 3 (t=18): QUEUED (elapsed=12 >= 10 -> triggers pre-delete recheck!)
        # Call 4 (recheck): RUNNING -> MUST abort delete!
        if status_calls[0] <= 3:
            return {"status": "QUEUED", "failure_message": ""}
        return {"status": "RUNNING", "failure_message": ""}

    clock = [0.0]
    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(launcher, "ensure_state_dataset", lambda _a, _s, slot="1": "alice/kaggle-mcp-state")
    monkeypatch.setattr(launcher, "get_kernel_status", _flipping_status)
    monkeypatch.setattr(launcher, "fetch_remote_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda sec: clock.__setitem__(0, clock[0] + float(sec)))
    monkeypatch.setattr(launcher.time, "monotonic", lambda: clock[0])

    res = launcher.launch_worker(
        sample_settings,
        slot="1",
        accelerator="t4",
        wait_ready_sec=30,
        queue_timeout_sec=10,
        queue_retries=2,
    )
    assert status_calls[0] >= 4
    assert deleted_refs == []
    assert res["queue_retries_used"] == 0


def test_launch_workers_multi_signature_exposes_v12_params(
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import inspect

    sig = inspect.signature(launch_workers_multi)
    for param in ("transport", "queue_timeout_sec", "queue_retries", "spec_hash", "zero_secret"):
        assert param in sig.parameters

    seen_kwargs: list[dict[str, object]] = []

    def _fake_launch(settings: Settings, *, slot: str = "1", **kwargs: object) -> dict:
        seen_kwargs.append({"slot": slot, **kwargs})
        return {"slot": slot, "ok": True}

    monkeypatch.setattr(launcher, "launch_worker", _fake_launch)
    launch_workers_multi(
        sample_settings,
        slots=["1"],
        transport="direct",
        queue_timeout_sec=90,
        queue_retries=2,
        spec_hash="123456abcdef",
        zero_secret=True,
    )
    assert seen_kwargs == [
        {
            "slot": "1",
            "transport": "direct",
            "queue_timeout_sec": 90,
            "queue_retries": 2,
            "spec_hash": "123456abcdef",
            "zero_secret": True,
        }
    ]


def _make_direct_attach_stub(jupyter_url: str):
    from kaggle_mcp import attach

    def _fake_attach(link: str, slot: str = "1", force: bool = False, caller: str = "cli") -> dict:
        assert link == jupyter_url
        assert force is True
        sess = ActiveSession(
            session_id=f"direct_sid_{slot}",
            worker_token="direct_tok_secret",
            kernel_ref="attached://kkb-production.jupyter-proxy.kaggle.net",
            tunnel_url=f"{jupyter_url}/proxy/8765",
            slot=slot,
            mode="live",
            accelerator="CPU (Attached)",
            status="ready",
            attached=True,
        )
        save_active_session(sess, slot=slot)
        return {
            "slot": slot,
            "attached": True,
            "session_id": sess.session_id,
            "endpoint": attach.redact_proxy_url(sess.tunnel_url),
            "accelerator": "CPU (Attached)",
            "gpus": [],
            "uptime_sec": 1.0,
        }

    return _fake_attach


def test_direct_transport_auto_seeds_missing_slug_via_quick_save(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kagglesdk.kernels.types.kernels_enums import KernelExecutionType

    from kaggle_mcp import attach

    jupyter_url = "https://kkb-production.jupyter-proxy.kaggle.net/k/77777/TOK_SEED_1/proxy"
    save_reqs: list[object] = []
    create_reqs: list[object] = []

    class FakeKernelsClient:
        def save_kernel(self, req: object) -> SimpleNamespace:
            save_reqs.append(req)
            return SimpleNamespace(error="", version_number=1)

        def create_kernel_session(self, req: object) -> SimpleNamespace:
            create_reqs.append(req)
            assert len(save_reqs) == 1  # Seeded proactively BEFORE CreateKernelSession
            return SimpleNamespace(
                name="operations/op-seed-1",
                done=True,
                metadata={"kernelSessionId": 515151},
                response={"jupyterUrl": jupyter_url},
                error=None,
            )

    class FakeKaggleClient:
        def __init__(self) -> None:
            self.kernels = SimpleNamespace(kernels_api_client=FakeKernelsClient())
            self.common = SimpleNamespace(operations_client=SimpleNamespace())

        def __enter__(self) -> FakeKaggleClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class FakeApi:
        def kernels_status(self, ref: str) -> SimpleNamespace:
            raise RuntimeError(f"404 Client Error: NOT_FOUND for {ref}")

        def build_kaggle_client(self) -> FakeKaggleClient:
            return FakeKaggleClient()

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(attach, "attach_session", _make_direct_attach_stub(jupyter_url))

    res = launcher.launch_worker(
        sample_settings,
        gpu=False,
        accelerator="cpu",
        slot="qa1",
        transport="direct",
    )

    assert res["slot"] == "qa1"
    assert res["transport"] == "direct"
    assert res["kernel_ref"] == "alice/kaggle-mcp-worker-qa1"
    assert res["kernel_session_id"] == 515151
    assert len(create_reqs) == 1
    assert len(save_reqs) == 1

    sreq = save_reqs[0]
    assert getattr(sreq, "slug", "") == "alice/kaggle-mcp-worker-qa1"
    assert getattr(sreq, "new_title", "") == "kaggle-mcp-worker-qa1"
    assert getattr(sreq, "kernel_type", "") == "notebook"
    assert getattr(sreq, "language", "") == "python"
    assert getattr(sreq, "is_private", False) is True
    assert getattr(sreq, "enable_gpu", True) is False
    assert getattr(sreq, "enable_tpu", True) is False
    assert getattr(sreq, "enable_internet", False) is True
    assert getattr(sreq, "machine_shape", "") == ""
    assert getattr(sreq, "kernel_execution_type", None) == KernelExecutionType.QUICK_SAVE
    assert json.loads(getattr(sreq, "text", "{}")) == {
        "cells": [],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def test_direct_transport_skips_quick_save_when_slug_exists(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kaggle_mcp import attach

    jupyter_url = "https://kkb-production.jupyter-proxy.kaggle.net/k/88888/TOK_EXIST_1/proxy"
    save_calls = [0]
    create_calls = [0]

    class FakeKernelsClient:
        def save_kernel(self, _req: object) -> SimpleNamespace:
            save_calls[0] += 1
            raise AssertionError("save_kernel must NOT be called when kernel slug already exists")

        def create_kernel_session(self, _req: object) -> SimpleNamespace:
            create_calls[0] += 1
            return SimpleNamespace(
                name="operations/op-existing",
                done=True,
                metadata={"kernelSessionId": 616161},
                response={"jupyterUrl": jupyter_url},
                error=None,
            )

    class FakeKaggleClient:
        def __init__(self) -> None:
            self.kernels = SimpleNamespace(kernels_api_client=FakeKernelsClient())
            self.common = SimpleNamespace(operations_client=SimpleNamespace())

        def __enter__(self) -> FakeKaggleClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class FakeApi:
        def kernels_status(self, _ref: str) -> SimpleNamespace:
            return SimpleNamespace(status="COMPLETE", failure_message="")

        def build_kaggle_client(self) -> FakeKaggleClient:
            return FakeKaggleClient()

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: FakeApi())
    monkeypatch.setattr(attach, "attach_session", _make_direct_attach_stub(jupyter_url))

    res = launcher.launch_worker(
        sample_settings,
        gpu=False,
        accelerator="cpu",
        slot="1",
        transport="direct",
    )
    assert res["kernel_session_id"] == 616161
    assert save_calls[0] == 0
    assert create_calls[0] == 1


def test_direct_transport_403_fallback_seeds_once_retries_once_and_redacts_errors(
    isolated_state_dir: Path,
    sample_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kagglesdk.kernels.types.kernels_enums import KernelExecutionType

    from kaggle_mcp import attach

    class FakeHttp403Error(Exception):
        def __init__(self, message: str, body: str) -> None:
            super().__init__(message)
            self.response = SimpleNamespace(status_code=403, reason="Forbidden", text=body)

    rpc_403_body = json.dumps(
        {
            "error": {
                "code": 403,
                "message": "Permission 'kernelSessions.create' was denied",
                "status": "PERMISSION_DENIED",
            }
        }
    )
    leaky_err_str = (
        "403 Client Error: Forbidden for url: "
        "https://api.kaggle.com/v1/kernels.KernelsApiService/CreateKernelSession?token=KGAT_secret_leak_999"
    )
    jupyter_url = "https://kkb-production.jupyter-proxy.kaggle.net/k/99999/TOK_RETRY_1/proxy"

    # Case 1: First CreateKernelSession fails with 403 -> seeds once -> retries once -> succeeds
    save_reqs: list[object] = []
    create_calls = [0]

    class RecoveringKernelsClient:
        def save_kernel(self, req: object) -> SimpleNamespace:
            save_reqs.append(req)
            return SimpleNamespace(error="", version_number=1)

        def create_kernel_session(self, _req: object) -> SimpleNamespace:
            create_calls[0] += 1
            if create_calls[0] == 1:
                raise FakeHttp403Error(leaky_err_str, rpc_403_body)
            return SimpleNamespace(
                name="operations/op-recovered",
                done=True,
                metadata={"kernelSessionId": 717171},
                response={"jupyterUrl": jupyter_url},
                error=None,
            )

    class _ClientCtx:
        def __init__(self, kernels_client: object) -> None:
            self.kernels = SimpleNamespace(kernels_api_client=kernels_client)
            self.common = SimpleNamespace(operations_client=SimpleNamespace())

        def __enter__(self) -> _ClientCtx:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class RecoveringApi:
        def kernels_status(self, _ref: str) -> SimpleNamespace:
            # Simulate unknown/transient status so proactive check doesn't trigger
            raise RuntimeError("503 Service Unavailable")

        def build_kaggle_client(self) -> _ClientCtx:
            return _ClientCtx(RecoveringKernelsClient())

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: RecoveringApi())
    monkeypatch.setattr(attach, "attach_session", _make_direct_attach_stub(jupyter_url))

    res = launcher.launch_worker(
        sample_settings,
        gpu=False,
        accelerator="cpu",
        slot="qa2",
        transport="direct",
    )
    assert res["kernel_session_id"] == 717171
    assert create_calls[0] == 2
    assert len(save_reqs) == 1
    assert getattr(save_reqs[0], "kernel_execution_type", None) == KernelExecutionType.QUICK_SAVE
    assert getattr(save_reqs[0], "enable_gpu", True) is False
    assert getattr(save_reqs[0], "is_private", False) is True

    # Case 2: Persistent 403 seeds ONCE, retries ONCE, never loops, includes API detail, redacts URL/tokens
    save_reqs_2: list[object] = []
    create_calls_2 = [0]

    class Always403KernelsClient:
        def save_kernel(self, req: object) -> SimpleNamespace:
            save_reqs_2.append(req)
            return SimpleNamespace(error="", version_number=1)

        def create_kernel_session(self, _req: object) -> SimpleNamespace:
            create_calls_2[0] += 1
            raise FakeHttp403Error(leaky_err_str, rpc_403_body)

    class Always403Api:
        def kernels_status(self, _ref: str) -> SimpleNamespace:
            raise RuntimeError("503 Service Unavailable")

        def build_kaggle_client(self) -> _ClientCtx:
            return _ClientCtx(Always403KernelsClient())

    monkeypatch.setattr(launcher, "get_kaggle_api", lambda _s: Always403Api())
    with pytest.raises(RuntimeError) as exc_info:
        launcher.launch_worker(
            sample_settings,
            gpu=False,
            accelerator="cpu",
            slot="qa3",
            transport="direct",
        )
    err_msg = str(exc_info.value)
    assert len(save_reqs_2) == 1
    assert create_calls_2[0] == 2
    assert "HTTP 403" in err_msg
    assert "PERMISSION_DENIED" in err_msg
    assert "Permission 'kernelSessions.create' was denied" in err_msg
    assert "https://" not in err_msg
    assert "api.kaggle.com" not in err_msg
    assert "KGAT_secret_leak_999" not in err_msg
