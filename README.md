# kaggle-shell-mcp (`kgsh`)

**Turn free 12h Kaggle GPUs into multi-slot live remote terminals, dual-panel file workbenches, and offline competition runners for AI Agents via MCP.**

[![PyPI](https://img.shields.io/pypi/v/kaggle-shell-mcp.svg)](https://pypi.org/project/kaggle-shell-mcp/)
[![CI](https://github.com/NguyenQuocDat06-AI/kaggle-shell-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/NguyenQuocDat06-AI/kaggle-shell-mcp/actions/workflows/ci.yml)
[![Release TUI](https://github.com/NguyenQuocDat06-AI/kaggle-shell-mcp/actions/workflows/release-tui.yml/badge.svg)](https://github.com/NguyenQuocDat06-AI/kaggle-shell-mcp/actions/workflows/release-tui.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB.svg)](https://www.python.org/)
[![Rust TUI](https://img.shields.io/badge/TUI-Rust%2060FPS-orange.svg)](./tui/)
[![MCP Compatible](https://img.shields.io/badge/MCP-stdio-00A67E.svg)](https://modelcontextprotocol.io/)

[**Tiếng Việt (Vietnamese Guide)**](./docs/README.vi.md) · [**Architecture**](./ARCHITECTURE.md) · [**Changelog**](./CHANGELOG.md) · [**Contributing**](./CONTRIBUTING.md)

---

## Live Screenshots (Native Rust 60-FPS TUI — `kgsh ui`)

### `F1` Cockpit — Real-Time Shell, Live Script Output, MCP Activity & Job Logs
Watch every `[mcp]` tool call from your AI Agent alongside your own `[tui]` commands, live GPU/VRAM/RAM/Disk telemetry, running foreground loop tailing, and live training logs side by side.

![F1 Cockpit — Live Shell, GPU Telemetry & Streaming Logs](./docs/assets/cockpit.svg)

### `F2` Dual-Panel File Manager & Code Preview Drawer
Browse local files (`Left`) and Kaggle `/kaggle/working`, `/kaggle/input`, `/tmp` (`Right`) with Yazi-style `←` / `→` navigation, `DU%` disk micro-bars, multi-select, cross-panel clipboard (`c`/`x`/`p`), `t` push/pull transfers, and `v` syntax preview drawer.

![F2 Dual-Panel File Manager & Preview Drawer](./docs/assets/dual_files.svg)

<details>
<summary><strong>More screenshots: Remote File Editor & Clean Selection · Multi-Slot Workers & Weekly Quota</strong></summary>

#### Remote File Editor (`Enter` / `→` 2x) — Clean `Shift` / `Ctrl+Shift` & Drag Selection
Drag with the mouse or hold `Shift` / `Ctrl+Shift` + arrow keys to select and copy **only clean code** — never capturing the `Path :` header or `1 │ ` line-number gutters.

![Remote File Editor with Clean Selection](./docs/assets/editor_selection.svg)

#### Workers, Cluster & Quota (`Ctrl+W` / `F5`)
Inspect weekly GPU (30h) & TPU (20h) quota, switch or stop parallel slots (`slot="1"`, `"2"`), and boot from saved profiles (`~/.kaggle_mcp/profiles.json`).

![Workers, Cluster & Weekly Quota Modal](./docs/assets/workers_quota.svg)

</details>

---

## Why `kaggle-shell-mcp`?

- **Zero-Cloudflare Transports & Smart Queue Auto-Retry (`--transport`, `--queue-timeout`, `--queue-retries`)**: Choose `--transport direct` (~12s interactive Kaggle Jupyter Proxy, zero Cloudflare), `cloudflare` (default 12h unattended background worker), `tailscale` (12h userspace netstack), `iroh` (12h `dumbpipe` P2P + sealed `[kgsh-hs1]` SSE handshake), or `batch-run` (12h air-gapped competition GPU). Optional Smart Queue Watchdog (`<= 3` retries) cancels and re-pushes commit kernels stalled in `QUEUED`.
- **Everyday Project Workflows (`kgsh.toml`, `kgsh run`, `watch`, `forward`, `gc`, `clean`)**: Declare hardware, mounts, setup commands, and RAM secret env names in `kgsh.toml` (with `spec_hash` drift warnings and `.kgshignore`), run `.py` scripts or `.ipynb` notebooks end-to-end with `kgsh run` (`--pull`, `--down`, `--notify`, `--nb-out`), live delta-sync edits with `kgsh watch`, forward TensorBoard/Gradio/vLLM over strict dual-loopback HTTP with `kgsh forward`, prune `/tmp/kgsh_cache` with `kgsh clean`, and safely clean stale managed resources with `kgsh gc [--apply]`.
- **Zero-to-One Onboarding, Agent Skills & 8-Layer Diagnostics (`kgsh init` / `doctor` / `setup --with-skill`)**: Validate credentials (`KGAT_...` tokens or legacy keys), run 8-layer zero-GPU checks (`kgsh doctor`), and auto-configure **Claude Desktop, Cursor, Windsurf, Codex, or Antigravity** (`kgsh setup <client> --with-skill`)—safely merging MCP configs (atomic `0600` `.bak` backups) and generating idempotent agent guides (`CLAUDE.md`, `.cursor/rules/kgsh.mdc`, `.windsurfrules`, `AGENTS.md`, `.gemini/kgsh_guide.md`).
- **MCP 2026 Native (17 Annotated Tools, 3 Resources, 3 Prompts & Submission Gatekeeper)**: Inspect remote files (`fs_inspect`), apply atomic SHA-256 optimistic-lock patches (`fs_sync(direction="patch_text")`), publish datasets straight from VM to GCS (`fs_sync(direction="publish_dataset")`, zero Kaggle creds on worker), browse Kaggle Hub/leaderboards (`kaggle_hub`), and submit competition CSVs safely via `kaggle_submit` (CSV validation + daily quota protection).
- **60-FPS Rust TUI v1.2 Cockpit (`kgsh ui`)**: Watch AI Agent `[mcp]` calls and your `[tui]` shell side by side with **Co-Pilot Split Shell (`Alt+1` Unified / `Alt+2` Human / `Alt+3` Agent Live)**, **Quick-Attach (`Ctrl+W` Tab 3)**, **Transport & Queue Retry Boot (`Tab 2`)**, live **Loss Sparkline**, **Disk `>= 85%` / cgroup RAM `>= 88%` OOM warnings**, **Editor v2** (Undo/Redo, Unicode Find, Vietnamese/CJK width), warm NDJSON-RPC sidecar (`bridge.py --daemon`), and Multi-GPU VRAM/`°C` telemetry.
- **Multi-GB Chunked Transfer, RAM-Only `SecretsVault` & Cache Hygiene**: Stream multi-GB checkpoints via `16 MiB` SHA-256 chunks (`/fs/upload_chunk`, `/fs/download_range`, `20 GiB` streaming tar cap), auto-redirect pip/HF/PyTorch caches to `/tmp/kgsh_cache`, and inject runtime API tokens (`WANDB_API_KEY`, `HF_TOKEN`, optional `KGSH_WEBHOOK_URL`) into worker RAM only—auto-redacted across logs and outputs.
- **Zero-Setup Prebuilt Binary (`x86_64` & `ARM64`) & SSH-Ready Clipboard**: `kgsh ui` auto-downloads the prebuilt `kgsh-tui` binary for Windows/Linux (`x86_64` & `aarch64` `musl`)/macOS with **Fail-Closed `SHA256SUMS.txt` verification** (no Rust toolchain needed), and preserves copy/paste over headless SSH via `OSC 52` + internal yank buffer.
- **Dual Concurrent GPU VMs (`4 × Tesla T4 = 60 GB VRAM`), Offline Competition Mode & 11h40m Watchdog**: Run up to **2 parallel GPU VMs** (`slot="1,2"`), pin per-job GPUs (`gpu_ids="0"/"1"`), target `L4x4`/`RTX Pro 6000`/`H100`/`TPU` with `kaggle_wheelhouse` + `kaggle_batch_run` + Host SSE `kaggle_batch_logs`, and preserve `/kaggle/working` snapshots via `11h35m` `SIGTERM` + `11h40m` clean exit (`8h40m` TPU).

---

## Transport Comparison (`--transport` / `KGSH_TRANSPORT`)

| Transport | Boot Speed | Max Runtime / Mode | Requires Cloudflare? | Best For |
| :--- | :--- | :--- | :--- | :--- |
| **`direct`** | **~12s** | Interactive Kernel Session pool (cancelled via `cancel_kernel_session` on `kgsh down`) | **No** (Kaggle Jupyter Proxy) | Rapid interactive debugging, REPL, `kgsh run` iteration |
| **`cloudflare`** *(default for `auto`)* | ~45–90s | **12h unattended** background commit (`8h40m` TPU) | Yes (QUIC -> HTTP/2 auto-fallback) | Default zero-setup long unattended training |
| **`tailscale`** | ~45–90s | **12h unattended** background commit (`8h40m` TPU) | **No** (`TS_AUTHKEY` userspace netstack) | Private tailnet long unattended training |
| **`iroh`** | ~45–90s | **12h unattended** background commit (`8h40m` TPU) | **No** (`dumbpipe` P2P + `[kgsh-hs1]` SSE) | Zero-Cloudflare P2P unattended runs without Tailscale |
| **`batch-run`** *(offline mode)* | ~45–90s | **12h unattended** air-gapped commit (`enable_internet=False`) | **No** (Host SSE logs) | Restricted competition GPUs (`L4x4`, `RTX Pro 6000`, `TPU`) |

> **Tip:** Use `--transport direct` for fast (~12s) interactive sessions, and use `cloudflare`, `tailscale`, `iroh`, or `batch-run` whenever you need full **12-hour unattended background execution**.

---

## Quickstart (30 Seconds)

### Option A: Zero-Install MCP Server for AI Agents (`uvx`)

Add directly to **Claude Desktop / Cursor / Windsurf / Antigravity** (`mcp_config.json`):

```json
{
  "mcpServers": {
    "kgsh": {
      "command": "uvx",
      "args": ["--from", "kaggle-shell-mcp", "kgsh"],
      "env": {
        "KAGGLE_USERNAME": "your_kaggle_username",
        "KAGGLE_KEY": "KGAT_your_api_token_here"
      }
    }
  }
}
```

Or add to **Claude Code CLI** in one line:
```bash
claude mcp add kgsh -e KAGGLE_USERNAME=your_user -e KAGGLE_KEY=KGAT_your_token -- uvx --from kaggle-shell-mcp kgsh
```

### Option B: Install `kgsh` CLI + Native TUI (`pip` / `uv`)

```bash
pip install kaggle-shell-mcp
# or isolated CLI install:
uv tool install kaggle-shell-mcp
```

Configure credentials in one command with `kgsh init` (or use `KAGGLE_USERNAME` + `KAGGLE_KEY` env vars, `.env` / `~/.kaggle_mcp/.env`, or `~/.kaggle/kaggle.json`), then verify and launch:

```bash
# 1. Guided credential setup, 8-layer zero-GPU diagnostics & MCP client auto-config + agent guide
kgsh init
kgsh doctor
kgsh setup cursor --with-skill  # supports: claude, cursor, windsurf, codex, antigravity (--dry-run to preview)

# 2. Launch Dual-Panel Rust TUI (auto-downloads prebuilt kgsh-tui binary on first run)
kgsh ui

# Or boot fast interactive GPU (~12s) and run scripts/notebooks directly from CLI
kgsh up -s 1 --transport direct
kgsh run train.py --pull ./outputs --notify
```

### Option C: Install from Source (Developers)

```bash
git clone https://github.com/NguyenQuocDat06-AI/kaggle-shell-mcp.git
cd kaggle-shell-mcp
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"   # Linux/macOS: ./.venv/bin/pip install -e ".[dev]"
cargo build --release --manifest-path tui/Cargo.toml
.\.venv\Scripts\kgsh ui
```

---

## MCP 2026 Surface: 17 Annotated Tools · 3 Resources · 3 Prompts

All **17 MCP tools** carry 4-boolean MCP 2026 `ToolAnnotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`), and `kaggle_up` streams live stage progress via `ctx.report_progress`.

| Tool | Purpose |
| :--- | :--- |
| `kaggle_quota` | Check remaining weekly Kaggle GPU (30h) & TPU (20h) quota hours and reset timestamp |
| `kaggle_up` | Boot 1 or 2 parallel workers (`slot="1"`, `"2"`, `"1,2"`, `accelerator`, `transport="auto\|direct\|cloudflare\|tailscale\|iroh"`, `queue_timeout_sec`, `queue_retries<=3`, `competition`, `mount_datasets`, `mount_models`, `idle_timeout_min`) with live MCP progress |
| `kaggle_attach` | Attach `slot` to an already-running Kaggle Interactive Notebook via its Jupyter Proxy HTTPS URL (IP-pinned SSRF guard; leaves notebook untouched on detach) |
| `kaggle_status` | Inspect live GPU/VRAM telemetry, cgroup RAM (`RAM_BRAKE_WARNING` at `>= 88%`), disk, OOM diagnostics, and kernel/attached states across `slot="all"` or a specific slot |
| `kaggle_down` | Verified 3-tier shutdown for `slot="1"`, `"2"`, or `"all"` (cancels `direct` sessions via `cancel_kernel_session`, safely detaches `[ATTACHED]` notebooks, waits for `COMPLETE` before pulling outputs; `force=True` cancels unreachable/queued ephemeral runners) |
| `term_exec` | Run bash commands in a persistent stateful PTY on `slot` (`cwd`, exports, virtualenvs, and RAM vault secrets persist across calls) |
| `job_spawn` | Launch detached background jobs on `slot` with optional `gpu_ids` (`CUDA_VISIBLE_DEVICES="0"` or `"1"`) and RAM vault env injection |
| `job_list` | List active and finished background jobs on `slot` with PID, GPU assignment, runtime, OOM failure diagnostics, and log size |
| `job_logs` | Read tail lines of a background job log on `slot` (with regex `grep`, automatic `tqdm` `\r` cleanup, and secret redaction) |
| `job_kill` | Send `SIGTERM` or `SIGKILL` to a background job's process group on `slot` and release VRAM |
| `fs_sync` | Chunked SHA-256 `push` / `pull`, atomic SHA-256 optimistic-lock `patch_text` (`expected_sha256` HTTP `409` guard), or brokered presigned GCS `publish_dataset` (zero Kaggle creds on worker) |
| `fs_inspect` | Read-only remote filesystem inspection (`list`, `read` line slices + full-file `sha256`, structured `inspect` for `.csv`/`.parquet`/`.safetensors`/`.pt`/`.zip`, `find`, `du`) |
| `kaggle_hub` | Read-only Kaggle Hub browser (`search` datasets/models/competitions/kernels, `inspect`, competition `leaderboard`, and `submissions` with daily remaining allowance) |
| `kaggle_submit` | Competition CSV submission protected by the **Submission Gatekeeper** (local/remote single-file CSV validation blocking missing/empty/binary/ragged/blank/`NaN`/`Inf`/secret files + daily quota guard requiring `allow_last_submission=True` on the final daily slot) |
| `kaggle_wheelhouse` | Download Linux `manylinux_x86_64` binary `.whl` packages and publish a private Dataset for offline runs |
| `kaggle_batch_run` | Submit an isolated run-scoped offline competition batch job (`NvidiaL4x4`, `NvidiaRtxPro6000`, `TpuV5E8`, `enable_internet=False`) with automatic `/tmp -> /kaggle/working` artifact harvesting |
| `kaggle_batch_logs` | Stream live or completed logs via Kaggle's Host SSE endpoint—even when container internet is disabled |

### MCP Resources & Prompts

- **3 Zero-Network Secret-Free Resources**:
  - `kgsh://sessions` — Active local slot states (`worker_token` and `/k/<id>/<tok>` proxy paths strictly redacted).
  - `kgsh://quota` — Zero-network active GPU slot summary and cached quota snapshot.
  - `kgsh://project` — Parsed `kgsh.toml` project config and deterministic 12-hex `spec_hash` (`{}` if absent).
- **3 Reusable Agent Prompts**:
  - `kgsh_debug_oom(slot, job_id)` — Playbook to diagnose `CUDA_VRAM_OOM`, `HOST_RAM_OOM`, `WORKING_DISK_FULL`, and `RAM_BRAKE_WARNING`.
  - `kgsh_train_and_monitor(script, slot)` — End-to-end quota-safe training, delta sync, monitoring, and shutdown workflow.
  - `kgsh_competition_submit(competition, remote_csv)` — Safe CSV inspection, leaderboard check, and Gatekeeper-backed submission workflow.

---

## TUI Keyboard & Mouse Cheatsheet (`kgsh ui`)

| Context | Keys / Mouse | Action |
| :--- | :--- | :--- |
| **Global** | `F1` / `F2` / `F3` / `F4` | Switch Presets: `Cockpit` · `Dual Files` · `Jobs & GPU` · `Kaggle Hub` |
| | `Tab` / `Alt+←` `Alt+→` | Switch active panel `LEFT <-> RIGHT` |
| | `Ctrl+W` / `F5` / `Ctrl+K` / `?` | Workers & Quota modal (`Tab 2` Boot/Transport/Queue Retry, `Tab 3` Quick-Attach) / Command Palette / Help |
| | `z` / `m` / `a` / `T` / `Esc` | Zoom active panel 100% / Swap panel content / Context actions / Telemetry (`Disk>=85%`, `RAM>=88%`) / Cancel transfer |
| | `F8` | Toggle TUI MouseCapture vs. native terminal selection anytime |
| **Selection & Copy** | `Shift` / `Ctrl+Shift` + `↑↓←→` | Select clean text in `FileEditor`, `Shell`, `Logs`, `PreviewDrawer`, `Inspect` & inputs |
| | Mouse Drag | Drag inside any content area to auto-copy (auto-strips borders, headers & line gutters) |
| | `Ctrl+A` / `Ctrl+C` / `Ctrl+X` / `y` | Select all / Copy selection (or interrupt live command) / Cut / Copy |
| **FileEditor v2** | `Ctrl+Z` / `Ctrl+Y` (`Ctrl+Shift+Z`) | Undo / Redo (100-snapshot history; Unicode-width aware cursor for Vietnamese & CJK) |
| | `Ctrl+F` · `Enter` / `F3` · `Shift+F3` | Open incremental Find bar · Next match · Previous match (`Esc` closes Find bar first) |
| **Co-Pilot Shell (`F1`)** | `Alt+1` / `Alt+2` / `Alt+3` | Switch Shell view: `Unified` / `Human` / `Agent Live (MCP)` (Jobs pane renders live Loss Sparkline) |
| | `i` / `Enter` · `:run <cmd>` · `Alt+Enter` | Enter `INPUT` mode · Stream long `for`/training loops live |
| **Dual Files (`F2`)** | `←` / `→` (`h` / `l`) · `Enter` · `v` | Parent dir (restores cursor) / Enter dir or Preview (2× opens Editor) / Drawer |
| | `Space` / `Shift+A` / `t` / `c` `x` `p` | Mark / Mark all / Chunked transfer opposite panel (live `MB / total %` HUD) / Cross-panel Clipboard |
| | `n` / `N` / `R` / `d` / `/` / `u` / `Shift+X` | New file / New dir / Rename / Delete (2×) / Find / `DU%` / Run script with Live Logs |

---

## CLI Workflows (`kgsh`)

### 1. Onboarding, Diagnostics & MCP Client Setup + Agent Guide

```bash
kgsh init                                             # Interactive credential & token validation wizard
kgsh doctor --comp arc-prize-2026                     # 8-layer zero-GPU diagnostic (add --no-net or --json)
kgsh setup claude --with-skill --dry-run              # Preview MCP config merge + agent guide (CLAUDE.md / kgsh.mdc / AGENTS.md)
```

### 2. Declarative Project Runs (`kgsh.toml`), Live Delta Watch & Port Forwarding

```bash
# Run scripts or .ipynb notebooks with delta sync, RAM secrets, artifact pull & auto-shutdown
kgsh run train.py --pull ./outputs --down --notify -- --epochs 5
kgsh run notebook.ipynb --nb-out executed.ipynb -s 1

# Watch local directory and delta-sync changed non-secret files (honors .kgshignore; blocks .env*)
kgsh watch . /kaggle/working/my_project -s 1 --interval 0.8

# Strict dual-loopback HTTP forwarding for TensorBoard / Gradio / vLLM (127.0.0.1 / localhost / ::1 only)
kgsh forward 6006 -s 1                                # http://127.0.0.1:6006 -> worker 127.0.0.1:6006
kgsh forward 8080:7860 -s 1 --bind localhost

# Cache hygiene & safe garbage collection
kgsh clean -s 1                                       # Clear /tmp/kgsh_cache/{pip,hf,torch} & stale finished logs
kgsh gc                                               # Safe dry-run preview of stale managed kernels & temp datasets
kgsh gc --apply                                       # Delete only stale kgsh-managed resources (protects active/user assets)
```

### 3. Multi-Transport GPU Boot, Smart Queue Retry & RAM Secrets

```bash
kgsh up -s 1 --transport direct                       # ~12s fast interactive Kaggle GPU session (zero Cloudflare)
kgsh up -s 1,2 --transport cloudflare --queue-timeout 180 --queue-retries 3
kgsh up -s 1 --transport iroh                         # 12h unattended P2P worker (zero Cloudflare)
kgsh secret set --from-env WANDB_API_KEY -s 1         # Inject runtime secret into worker RAM only (never disk)
kgsh secret list -s 1                                 # List secret key names (never prints values)
kgsh push ./my_project /kaggle/working -s 1           # Chunked SHA-256 verified transfer

kgsh spawn -s 1 --gpus 0 "python my_project/train.py --lr 1e-4" --name exp1
kgsh spawn -s 1 --gpus 1 "python my_project/train.py --lr 3e-4" --name exp2

kgsh logs <job_id> -s 1 -f                            # Live tail -f log follower (auto-redacts vault secrets)
kgsh secret clear -s 1                                # Wipe RAM vault secrets
kgsh down -s all                                      # Clean shutdown when done
```

### 4. Attach to an Existing Kaggle Interactive Notebook (`[ATTACHED]`)

```bash
kgsh attach "https://<proxy-host>/k/<id>/<token>/proxy" -s 1
kgsh ui -s 1                                          # Open Rust TUI cockpit (or use Ctrl+W Tab 3 Quick-Attach)
kgsh down -s 1                                        # Cleanly detaches without deleting the interactive notebook
```

### 5. Offline Competition Batch Runner (`L4x4` / `RTX Pro 6000`)

```bash
kgsh wheels peft accelerate bitsandbytes --slug lora-deps --py 312
kgsh batch-run "torchrun --nproc_per_node=4 solve.py" \
  --path ./comp_solution -a l4x4 --comp arc-prize-2026 \
  --wheels your_username/kgsh-wheels-lora-deps \
  --model qwen-lm/qwen2.5/transformers/7b-instruct/1
kgsh batch-logs -s batch-1 --tail 80
```

---

## Architecture & Responsible Use

See [**ARCHITECTURE.md**](./ARCHITECTURE.md) for system internals (multi-slot file locking, echo-immune PTY sentinel framing, Host SSE log streaming, and prebuilt TUI binary distribution).

`kaggle-shell-mcp` is built for legitimate ML experimentation, model training, and competition workflows on your own Kaggle account. Respect [Kaggle's Terms of Service](https://www.kaggle.com/terms) and shut down active slots (`kgsh down -s all`) when finished.

Released under the [MIT License](./LICENSE).
