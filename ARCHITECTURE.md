# Architecture of `kaggle-shell-mcp` (`kgsh`)

This document describes the container constraints of Kaggle Kernels, the dual-mode execution architecture of `kaggle-shell-mcp`, and the internal mechanisms that enable multi-slot live terminals and air-gapped competition execution over the Model Context Protocol (MCP).

---

## 1. Platform Constraints & Design Drivers

Kaggle's official `kernels_push` API executes non-interactive batch runs inside ephemeral, unprivileged Linux containers. Turning these containers into reliable, interactive GPU compute nodes for AI Agents requires designing around six hard platform constraints:

| Platform Constraint | Runtime Reality | Architectural Design in `kgsh` |
| :--- | :--- | :--- |
| **Inbound Firewall & Missing TUN** | All inbound ports are blocked; `/dev/net/tun` (`CAP_NET_ADMIN`) is unavailable | Multi-transport outbound connectivity: `direct` (Kaggle interactive Jupyter Proxy, ~12s), `cloudflare` (default 12h Quick Tunnel), `tailscale` (userspace netstack), or `iroh` (`dumbpipe` P2P + `[kgsh-hs1]` SSE discovery) |
| **Hard Execution Ceilings** | **12 hours** for GPU/CPU commits; **9 hours** for TPU commits. Hard-killed runs lose `/kaggle/working` snapshots | In-container watchdog sends `SIGTERM` at `11h35m` (`8h35m` on TPU) and calls `sys.exit(0)` at `11h40m` (`8h40m` on TPU); cgroup RAM brake warns at `>= 88%` (`critical >= 95%`) before host OOM SIGKILL |
| **Persistent vs. Ephemeral Disk** | `/kaggle/working` persists up to **~19.5 GB** on clean `exit(0)`; `/tmp` has larger scratch space but wipes on exit | Auto-redirects `PIP_CACHE_DIR` / `HF_HOME` / `TORCH_HOME` into `/tmp/kgsh_cache/{pip,hf,torch}` (`kgsh clean`); reserves `/kaggle/working` for logs, checkpoints & outputs with `>= 85%` TUI disk warning |
| **CUDA Environment Inheritance** | `PATH`, `LD_LIBRARY_PATH`, and Conda paths are initialized on the kernel Python process, not system-wide `sshd` | Run a zero-dependency Python stdlib RPC + PTY daemon directly inside the kernel Python process (no `apt` / `openssh-server`) |
| **Concurrent GPU Session Limit** | Up to **2 concurrent GPU commit sessions** per Kaggle account, but a single kernel slug cannot track two live runs cleanly | Zero-contention **Slot Isolation** (`slot="1"`, `"2"`, ...) with dedicated kernel slugs, dedicated state datasets, and OS file locking |
| **Air-Gapped Competition GPUs** | High-tier competition shapes (`NvidiaL4x4`, `NvidiaRtxPro6000`) often enforce `enable_internet: false` | **Dual-Mode Engine**: falls back to offline wheelhouse + atomic code bundling and streams live logs via Kaggle's **Host SSE** endpoint |

---

## 2. System Architecture

`kaggle-shell-mcp` combines **Mode 1 (Interactive Live Worker)** for rapid R&D/debugging and **Mode 2 (Offline Competition Runner)** for air-gapped hardware inside a single MCP server and CLI.

```mermaid
flowchart TB
    subgraph Client["Local Host"]
        Agent["MCP Client (Claude / Cursor / Antigravity) or CLI (kgsh)"]
        Server["server.py — 17 MCP Tools, 3 Resources, 3 Prompts & CLI Router\n(project.py + runner.py + forward.py + gc.py + p2p.py + onboarding.py)"]
        Bridge["bridge.py --daemon (Warm NDJSON-RPC Sidecar)\n<-> kgsh-tui v1.2 (Quick-Attach, Sparkline, Co-Pilot Shell)"]
        Store[".kaggle_mcp/sessions.json\n(RLock + OS File Lock: msvcrt / fcntl)"]
    end

    subgraph Mode1["Mode 1: Interactive Live / Attached Worker (Internet ON — Up to 2 Parallel GPU VMs)"]
        Boot["bootstrap_worker.py (stdlib ThreadingHTTPServer)\n/fs/manifest, /fs/patch_text, /fs/gcs_put, /forward/proxy, /fs/clean_cache"]
        Sup["Multi-Transport Supervisor\nDirect Proxy / Cloudflared / Tailscale / Iroh (dumbpipe) + [kgsh-hs1]"]
        StateDS["Private Handshake Dataset\n<user>/kaggle-mcp-state[-<slot>]"]
        PTY["PtyManager (/bin/bash)\nSplit-Quote Sentinel Framing + Vault Sync"]
        Vault["SecretsVault (RAM-Only)\nLongest-First Redaction"]
        Jobs["JobManager (setsid)\nCUDA_VISIBLE_DEVICES Pinning"]
        Dog["Lifecycle Watchdog\n11h40m Safe Drain + Optional Idle Guard"]
    end

    subgraph Mode2["Mode 2: Offline Competition Runner (Internet OFF — L4x4 / RTX Pro 6000 / TPU)"]
        Wheels["Private Wheelhouse Dataset\n<user>/kgsh-wheels-* (manylinux_x86_64)"]
        Offline["offline_runner.py\nInline <=512KB Tar or .kgsh Dataset"]
        HostSSE["Kaggle Host Orchestrator\n/api/v1/kernels/logs/stream (SSE)"]
    end

    Agent <-->|"MCP stdio"| Server
    Server <--> Store
    Bridge <--> Store
    Server -->|"kernels_push / attach WS"| Boot
    Boot --> Sup & PTY & Vault & Jobs & Dog
    Sup -.->|"Publish tunnel_url"| StateDS
    StateDS -.->|"Auto-healing lookup"| Server
    Server <-->|"HTTPS + 256-bit Bearer HMAC\n(/fs/upload_chunk, /fs/download_range, /secrets/*)"| Sup

    Server -->|"pip download"| Wheels
    Server -->|"kernels_push (enable_internet=false)"| Offline
    Wheels --> Offline
    Offline -->|"stdout/stderr"| HostSSE
    HostSSE -->|"Bounded Window Collector"| Server
```

---

## 3. Core Mechanisms

### 3.1. Zero-Contention Multi-Slot Isolation (`config.py`, `launcher.py`)
Running two GPU sessions simultaneously on one Kaggle account fails if both sessions share a single kernel slug or state dataset. `kaggle-shell-mcp` isolates every resource by a normalized `slot` identifier (`"1"`, `"2"`, `"comp-1"`, etc.):

- **Backward-Compatible & Run-Scoped Naming**:
  - `slot="1"` (default) maps to `<user>/kaggle-mcp-worker` and `<user>/kaggle-mcp-state`.
  - Any additional `slot="<id>"` maps to `<user>/kaggle-mcp-worker-<id>` and `<user>/kaggle-mcp-state-<id>`.
  - Offline batch runs allocate an isolated **Run-Scoped Slug** (`<user>/kgsh-batch-<slot>-<run6>`) so cancelling a queued/faulty run via `kernels_delete` never touches outputs from earlier runs.
- **Provisioning Persistence & 3-Tier Verified Shutdown**: `launch_worker` persists `ActiveSession(status="provisioning")` immediately after `kernels_push` (cleaning up temporary `build_bundle_*` files in `finally:`) and resumes waiting if re-invoked while the kernel is `QUEUED`/`RUNNING`. `shutdown_slot` verifies stop status across three tiers (in-band `/shutdown` -> out-of-band status check -> optional ephemeral `kernels_delete`) and refuses to wipe `sessions.json` if a GPU VM remains active.
- **Cross-Process Atomic State Store**: Access to `.kaggle_mcp/sessions.json` (`0700` dir / `0600` files on POSIX) is serialized by both an in-process `threading.RLock` and an OS-level byte-range/advisory lock (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) plus atomic temp-file rename (`os.replace`).

### 3.2. Multi-Transport Connectivity, `[kgsh-hs1]` Handshake & Smart Queue Retry (`launcher.py`, `p2p.py`, `worker_template.py`)
1. **Selectable Transports (`--transport` / `KGSH_TRANSPORT`)**:
   - `direct`: Provisions a fast (~12s) Kaggle Interactive Kernel Session via `kagglesdk` and bootstraps `worker_template.py` over its IP-pinned Jupyter Proxy HTTPS/WebSocket endpoint. Ideal for rapid interactive development; `kgsh down` cancels the interactive session cleanly via `cancel_kernel_session` without deleting the kernel (and cancels on startup errors to prevent quota leaks). Note: interactive sessions follow Kaggle's interactive pool lifecycle; use `cloudflare`, `tailscale`, `iroh`, or `batch-run` for 12h unattended background jobs.
   - `cloudflare` (default when `transport="auto"` and `KGSH_TRANSPORT` is unset): 12h unattended background commit kernel running `cloudflared` (auto-falling back from QUIC to `--protocol http2` after 2 quick failures).
   - `tailscale`: 12h unattended background commit kernel running userspace `tailscaled --tun=userspace-networking` (`TS_AUTHKEY`, zero Cloudflare).
   - `iroh`: 12h unattended background commit kernel running `dumbpipe listen-tcp --host 127.0.0.1:8765`, publishing its ticket via sealed `[kgsh-hs1]` frames over Host SSE logs, and connecting locally through a loopback `dumbpipe connect-tcp` handle managed by `p2p.py`.
2. **Sealed `[kgsh-hs1]` Handshake**: `worker_template.py` and `p2p.py` share a zero-dependency **SHAKE256-CTR + HMAC-SHA256 Encrypt-then-MAC** envelope (`0x01 || 16B random nonce || ciphertext || 32B tag`, domain-separated keys from `worker_token + nonce`, constant-time tag verification before decryption, replay nonce set + freshness window) so endpoint URLs and P2P tickets can traverse Kaggle Host SSE logs confidentially without requiring a private handshake dataset in zero-secret mode.
3. **Smart Queue Auto-Retry & Safe GC (`gc.py`)**: Optional `--queue-timeout` + `--queue-retries` (hard-capped at `<= 3`) automatically cancels and re-pushes commit kernels stalled in `QUEUED` with jittered backoff. `kgsh gc` (safe `dry-run` by default; `--apply` to delete) cleans only stale `kgsh`-managed ephemeral kernels and temporary datasets while fail-closed protecting active sessions and user-authored assets.
4. **Idempotent RPCs**: Mutating `POST` requests carry an `X-Idempotency-Key` header backed by an in-worker `IdempotencyRegistry` and never blindly re-POST on read timeouts—preventing duplicate training processes on transient network stalls.

### 3.3. Stateful PTY Isolation & Echo-Immune Sentinel Framing (`worker_template.py`)
Agent tool calls and human TUI commands execute in isolated persistent `/bin/bash` PTY sessions (`"default"` for MCP/CLI, `"tui"` for `kgsh ui`), preventing `cwd` collisions or cross-session `SIGINT` interrupts:
- `PtySession` allocates a Linux pseudo-terminal (`pty.openpty()`) configured to `40×160` (`TIOCSWINSZ`) with `stty -echo`, `TERM=dumb`, bounded head/tail output buffers, and child-environment secret scrubbing (`_scrubbed_child_env`).
- Every command appends a split-quote `printf` sentinel:
  ```bash
  __mcp_ec=$?; printf '\n__MCP_END_%s__:%d:%s\n' '<half1>''<half2>' "$__mcp_ec" "$PWD"
  ```
  Because the input contains single quotes splitting the UUID in half while `printf` emits the concatenated UUID, terminal echo (even if re-enabled by a child binary) can never prematurely trigger sentinel detection.
- `PtyManager.interrupt(session)` scopes `SIGINT` (`\x03`) strictly to the named session, and `/monitor` exposes `pty_sessions_live` per session.

### 3.4. Detached GPU Jobs & Context-Window Protection (`worker_template.py`)
Long training runs should never be tied to an HTTP request lifetime:
- `JobManager.spawn` starts commands in a new process group (`start_new_session=True`), optionally pinning `CUDA_VISIBLE_DEVICES=<gpu_ids>` per job, and redirects output to `/kaggle/working/mcp_logs/<job_id>.log`.
- Combining `slot="1,2"` (`2 VMs × 2 Tesla T4 GPUs`) with `gpu_ids="0"` / `"1"` lets an Agent run **4 isolated 15 GB GPU jobs simultaneously**; `job_kill` signals the entire process group (`os.killpg`) so child `torchrun` workers release VRAM cleanly.
- `clean_tqdm` collapses intermediate carriage-return (`\r`) frames and strips ANSI cursor-movement sequences before returning logs over MCP, preventing `tqdm` progress bars from flooding LLM context windows.

### 3.5. Offline Competition Engine & Bounded Host SSE (`batch.py`)
When targeting restricted competition accelerators (`NvidiaL4x4`, `NvidiaRtxPro6000`) where `enable_internet: false` blocks outbound tunnels:
1. **Linux Wheelhouse (`kaggle_wheelhouse`)**: Downloads `manylinux2014_x86_64` / `manylinux_2_28_x86_64` binary `.whl` files matching the target CPython ABI (`cp312` / `cp313`) from any host OS (including Windows) and uploads them as a reusable private Kaggle Dataset.
2. **Atomic Code Delivery (`kaggle_batch_run`)**:
   - Source bundles `<= 512 KB` compressed are embedded directly inside `offline_runner.py` as base64—eliminating dataset creation latency and indexing races completely.
   - Larger bundles (`> 512 KB`) are uploaded to a private Dataset with a `.kgsh` extension (preventing Kaggle's GCS ingestion pipeline from auto-extracting `.tar.gz` archives) and verified via `dataset_list_files` before pushing the kernel.
   - At runtime, `offline_runner.py` extracts code into `/tmp/kgsh_batch_work`, records a baseline snapshot, and automatically harvests any newly created or modified outputs (`submission.csv`, `checkpoints/`) into `/kaggle/working` (`os.sync()`) inside a `finally:` block before exiting.
3. **Bounded Host SSE Log Reader (`collect_stream_window`, `merge_sse_log_snapshot`)**:
   - Kaggle's host-level `GET /api/v1/kernels/logs/stream/{owner}/{slug}` streams container stdout over Server-Sent Events (`text/event-stream`) even when container networking is disabled, but blocks until kernel completion.
   - `collect_stream_window` runs the SSE generator on a daemon thread feeding a `queue.Queue` with a bounded window (`wait_sec`) and early idle break (`idle_break_sec`), closes the underlying HTTP socket cleanly, and stitches cumulative/overlapping chunks via `merge_sse_log_snapshot` without $O(N^2)$ duplication.

### 3.6. Interactive Notebook Attach Mode (`attach.py`, `worker_template.py`, `launcher.py`)
Users already running an interactive Kaggle Notebook in the browser can attach a slot directly via `kgsh attach <jupyter_proxy_url>` or the `kaggle_attach` MCP tool without launching a second commit session:
1. **SSRF Validation & IP Pinning**: `attach.py` enforces HTTPS, rejects loopback/private/link-local/CGNAT (`100.64.0.0/10`)/metadata/multicast/IPv6-transition addresses (IPv4-mapped, 6to4, Teredo, NAT64), and pins the validated IP across both `httpcore`/`httpx` HTTPS calls and its zero-dependency stdlib RFC 6455 TLS WebSocket client (preserving TLS SNI and certificate validation).
2. **Ephemeral Kernel Bootstrap**: Opens a temporary Jupyter kernel (`POST /api/kernels`), executes a compact bootstrap snippet over `/channels` to start `worker_template.py` (`ATTACHED=True`, skipping `cloudflared` and the 12h watchdog) on `127.0.0.1:8765`, verifies `/ping` through `/proxy/8765`, and immediately deletes the temporary Jupyter kernel so the user's notebook kernel remains untouched.
3. **Safe Detach**: `ActiveSession(attached=True)` routes `kaggle_down` / `kgsh down` and TUI `x` to an in-band `/shutdown` + local session cleanup—never pushing over or deleting the interactive notebook, and functioning cleanly even without local Kaggle API credentials.

### 3.7. Delta Sync, Atomic Patching, Presigned GCS, Dual-Loopback Forward & Telemetry Brake (`sync.py`, `p2p.py`, `forward.py`, `worker_template.py`)
- **Delta Manifest Sync & `.kgshignore` (`project.py`, `runner.py`, `sync.py`)**: `POST /fs/manifest` walks `/kaggle/working` (bounded by entry count, time, and 16 MiB per-file hash ceiling) so `kgsh run` and `kgsh watch` upload only missing/modified non-secret files via `WorkerClient.fs_push_tar_bytes`, honoring `.kgshignore` while unconditionally excluding secret files and symlinks (even with `!*.env`).
- **Atomic Optimistic-Lock Patching (`POST /fs/read_lines`, `POST /fs/patch_text`)**: `fs_inspect(action="read")` returns a 1-indexed line slice plus full-file `sha256`; `fs_sync(direction="patch_text")` requires that 64-hex `expected_sha256` (returning HTTP `409` on concurrent drift), acquires a per-path lock, enforces a 10 MiB cap and symlink rejection, and commits via `fsync` + atomic `os.replace`.
- **Brokered Presigned GCS Split-Protocol (`p2p.py`, `POST /fs/gcs_put`)**: `fs_sync(direction="publish_dataset")` negotiates `start_blob_upload` locally, validates the presigned `https://storage.googleapis.com` / `https://*.googleapis.com` URL, instructs the worker to stream the file straight to GCS via `_PinnedHTTPSConnection` (`O_NOFOLLOW` + `fstat`, no redirects), and finalizes the Kaggle Dataset locally with the opaque blob token—keeping Kaggle API secrets off the worker.
- **Strict Dual-Loopback Port Forwarding (`forward.py`, `POST /forward/proxy`)**: `kgsh forward` listens strictly on local loopback (`127.0.0.1`, `localhost`, or `::1`) and proxies HTTP requests over the authenticated worker channel to `127.0.0.1:1024..65535` (unconditionally blocking internal RPC port `8765`), stripping hop-by-hop headers and enforcing `BoundedSemaphore(16)` (HTTP `429`) and body size caps (`16 MiB` worker / `32 MiB` local).
- **Cgroup RAM Brake, OOM Diagnostics & Cache Hygiene (`worker_template.py`)**: Redirects pip/HuggingFace/PyTorch caches to `/tmp/kgsh_cache/{pip,hf,torch}` (`POST /fs/clean_cache` / `kgsh clean`), monitors cgroup v2/v1 RAM (`cgroup_ram_pct` with `memory.max == "max"` `/proc/meminfo` fallback) and working disk usage (`disk_working_pct`), classifies failures (`HOST_RAM_OOM`, `CUDA_VRAM_OOM`, `WORKING_DISK_FULL`), emits `RAM_BRAKE_WARNING` at `>= 88%` (`critical >= 95%`), and optionally dispatches alerts to a RAM-vault `KGSH_WEBHOOK_URL` (strict public-HTTPS DNS-pinned, 300s cooldown).
- **Chunked Transfer Protocol & RAM-Only `SecretsVault`**: Both Python (`WorkerClient`) and Rust (`tui/src/worker.rs`) stream multi-GB files and `.tar.gz` bundles in `16 MiB` SHA-256 verified chunks over `/fs/upload_chunk` and `/fs/download_range` (`20 GiB` streaming tar cap, instant `Esc` cancellation in TUI). `SecretsVault` holds runtime tokens in RAM only, blocks dangerous env overrides (`HTTP 403`), and applies longest-first redaction across PTY output, job logs, and worker events.

### 3.8. MCP 2026 Surface, Submission Gatekeeper, Onboarding & Rust TUI v1.2 (`server.py`, `kaggle_hub.py`, `onboarding.py`, `bridge.py`, `tui/`)
- **17 Annotated Tools, 3 Resources & 3 Prompts (`server.py`)**: Exposes 17 tools with 4-boolean MCP 2026 `ToolAnnotations`, 3 zero-network secret-free Resources (`kgsh://sessions`, `kgsh://quota`, `kgsh://project` with real `kgsh.toml` + `spec_hash`), and 3 reusable Prompts (`kgsh_debug_oom`, `kgsh_train_and_monitor`, `kgsh_competition_submit`).
- **CSV Submission Gatekeeper (`kaggle_hub.py`)**: Validates local or single-file remote submission CSVs (UTF-8, non-empty, header uniqueness, uniform column count, zero blank/`NaN`/`Inf` cells, secret-file refusal) and blocks consuming the final daily submission unless `allow_last_submission=True`.
- **Onboarding & Agent Guide Generation (`onboarding.py`)**: `kgsh init`, 8-layer zero-GPU `kgsh doctor`, and `kgsh setup <client> [--with-skill]` (atomic `0600` `.bak` backups plus idempotent `CLAUDE.md` / `.cursor/rules/kgsh.mdc` / `.windsurfrules` / `AGENTS.md` / `.gemini/kgsh_guide.md` generation).
- **Warm NDJSON-RPC Sidecar & Rust TUI v1.2 (`bridge.py --daemon`, `tui/`)**: Persistent `bridge.py --daemon` serves Quick-Attach (`Tab 3`), Transport + Queue Retry Boot (`Tab 2`), Quota, and Hub calls in `<100 ms`, while `kgsh-tui` renders live Loss Sparklines (`app/metrics.rs`), Co-Pilot Split Shell (`Alt+1/2/3`), and `Disk >= 85%` / `RAM >= 88%` warnings.

### 3.9. Stdout Purity & Security Boundaries
- **MCP `stdio` Integrity**: Third-party SDKs (`kaggle>=2.2.0` / `kagglesdk`) occasionally print warnings or URLs to `sys.stdout`, which would corrupt MCP JSON-RPC frames. Every SDK import and API call in `launcher.py`, `batch.py`, and `onboarding.py` executes inside `contextlib.redirect_stdout(sys.stderr)`.
- **Constant-Time Auth, Sandbox & Archive Safety**: All worker endpoints (except minimal `/ping` session-ID probes) verify `Authorization: Bearer <worker_token>` via `hmac.compare_digest`. File endpoints enforce `_assert_writable_path` (protecting `/kaggle/input` and `/tmp/kaggle_mcp_runtime`), archive packers exclude `.env*`/`kaggle.json`/private keys by default, extractors enforce `Path.is_relative_to`, symlink-parent checks, and streaming Tar Bomb caps (`2 GiB` legacy / `20 GiB` chunked), and `tui_bin.py` enforces **Fail-Closed** `SHA256SUMS.txt` verification.

---

## 4. Module Map

```text
kaggle-shell-mcp/
├── pyproject.toml                     # Package metadata & CLI entrypoints (kgsh, kaggle-shell-mcp, kaggle-mcp)
├── ARCHITECTURE.md                    # System architecture & protocol internals
├── SECURITY.md                        # Security controls, redaction & vulnerability reporting
├── README.md                          # English quickstart & reference
├── docs/README.vi.md                  # Vietnamese quickstart & reference
├── src/kaggle_mcp/
│   ├── __init__.py                    # Version & package metadata
│   ├── accelerators.py                # Hardware alias resolver (T4, L4x4, RTX Pro 6000, H100, TPU, CPU) & caps
│   ├── activity.py                    # Local ~/.kaggle_mcp/activity.jsonl lifecycle stream for TUI visibility
│   ├── attach.py                      # IP-pinned SSRF-safe Jupyter Proxy attach client (stdlib RFC 6455 TLS WS)
│   ├── batch.py                       # Offline wheelhouse builder, batch runner & bounded Host SSE log reader
│   ├── bridge.py                      # One-shot & warm NDJSON-RPC (--daemon) bridge for Rust TUI -> Kaggle SDK
│   ├── client.py                      # Slotted HTTPS RPC client (/monitor, chunked/delta /fs/*, /forward/proxy, /fs/gcs_put)
│   ├── config.py                      # .env / kaggle.json loader, KGSH_TRANSPORT & file-locked multi-slot sessions.json
│   ├── forward.py                     # Strict dual-loopback HTTP port forwarder (127.0.0.1 / localhost / ::1 only)
│   ├── gc.py                          # Safe dry-run-by-default garbage collector for managed kernels & temp datasets
│   ├── kaggle_hub.py                  # Kaggle Hub search/leaderboard/submissions & CSV Submission Gatekeeper
│   ├── launcher.py                    # Multi-transport launcher (direct/cloudflare/tailscale/iroh), Smart Queue Retry & shutdown
│   ├── onboarding.py                  # kgsh init wizard, 8-layer zero-GPU kgsh doctor & kgsh setup [--with-skill]
│   ├── p2p.py                         # Sealed [kgsh-hs1] handshake crypto, brokered presigned GCS upload & iroh/dumbpipe helper
│   ├── profiles.py                    # Atomic boot profile store (~/.kaggle_mcp/profiles.json)
│   ├── project.py                     # Declarative kgsh.toml validator, canonical spec_hash & .kgshignore parser
│   ├── quota.py                       # Weekly GPU/TPU quota reader via native kagglesdk timedelta objects
│   ├── repl.py                        # Interactive SSH-style bash REPL (kgsh shell) & tail -f log follower
│   ├── runner.py                      # kgsh run (scripts, .ipynb executor, delta sync, --pull/--down/--notify) & kgsh watch
│   ├── server.py                      # 17 MCP tools (MCP 2026 annotations), 3 Resources, 3 Prompts & kgsh CLI router
│   ├── sync.py                        # Filtered tar packer/unpacker & delta manifest helpers (unbypassable secret exclusion)
│   ├── tui_bin.py                     # Prebuilt kgsh-tui locator & GitHub Release SHA-256 auto-downloader
│   └── remote/
│       └── worker_template.py         # Stdlib remote daemon (PTY, Jobs, Vault, /fs/patch_text, /fs/manifest, /fs/gcs_put, /forward/proxy, RAM brake, [kgsh-hs1])
├── tui/                               # Native Rust 60-FPS Dual-Panel TUI Cockpit (kgsh-tui v1.2.0)
│   ├── Cargo.toml
│   └── src/
│       ├── main.rs                    # Event loop, adaptive polling, mouse capture & terminal restore guard
│       ├── app/                       # State, Editor v2, Loss Sparkline (metrics.rs), Co-Pilot shell & tests
│       ├── ui/                        # Graphite dual-panel UI, Quick-Attach/Transport modals, Disk/RAM warnings
│       ├── worker.rs                  # Async reqwest HTTP client (chunked SHA-256 /fs/*, 20 GiB tar, telemetry)
│       ├── bridge.rs                  # Warm NDJSON-RPC daemon client with stderr drain & one-shot fallback
│       ├── state.rs                   # Shared sessions.json / profiles.json / activity bus readers
│       └── file_icons.rs              # Graphite palette constants, single-width badges & line highlighting
└── tests/                             # Offline pytest suite (unit + cross-module E2E integration)
    ├── conftest.py                    # Shared state_dir fixtures & AST runtime template loaders
    ├── test_onboarding.py             # kgsh init, 8-layer doctor, kgsh setup JSON/TOML & --with-skill guides
    ├── test_attach.py                 # SSRF IP-pinning, RFC 6455 TLS WS bootstrap, proxy redaction & safe detach
    ├── test_transfer_and_vault.py     # Chunked upload/download SHA-256, 20 GiB tar, RAM SecretsVault & PTY sync
    ├── test_transports_and_gc.py      # direct/tailscale/iroh transports, [kgsh-hs1], brokered GCS, queue retry & gc
    ├── test_worker_v12.py             # /tmp cache, /fs/patch_text, /fs/manifest, /fs/gcs_put, /forward/proxy & RAM brake
    ├── test_cli_workflows.py          # kgsh.toml, spec_hash, .kgshignore, kgsh run (.ipynb), kgsh watch & kgsh forward
    ├── test_mcp_v12.py                # 17 MCP tools, 3 Resources, 3 Prompts, Submission Gatekeeper & CLI wiring
    ├── test_bridge_daemon.py          # Warm NDJSON-RPC bridge daemon, transport/queue retry & quick-attach
    ├── test_config_and_profiles.py    # Auth, slots, locking, profiles, accelerators & quota
    ├── test_launcher_and_lifecycle.py # Bootstrap bundle, provisioning resume, direct cancel & 3-tier shutdown
    ├── test_client_and_sync.py        # Idempotency, 404 fallbacks, secret-safe tar & Fail-Closed TUI bin
    ├── test_batch_engine.py           # Offline runner auto-harvest, Host SSE & log overlap stitching
    ├── test_remote_worker.py          # Worker sandbox, smart inspect, env scrubbing & PTY isolation
    ├── test_hub_bridge_and_mcp.py     # Kaggle Hub, activity spans, live MCP stdio annotations, resources & prompts
    ├── test_v11_integration.py        # Cross-module v1.1.0 E2E smoke tests
    └── test_v12_integration.py        # Cross-module v1.2.0 E2E integration tests across all 5 subsystems
```
