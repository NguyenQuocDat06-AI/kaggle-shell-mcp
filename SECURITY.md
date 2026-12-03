# Security Policy

## Credential, Sandbox & Transport Architecture

`kaggle-shell-mcp` (`kgsh`) enforces layered security controls across local state files, onboarding configs, interactive notebook attachment, runtime secrets, chunked transfers, prebuilt binary distribution, and remote Kaggle containers:

1. **Per-Session Ephemeral Auth & Owner-Only State (`0700` / `0600`)**:
   - Every `kaggle_up` or `kaggle_attach` run generates a fresh 256-bit `worker_token` (`secrets.token_hex(32)`) and `session_id`, verified in constant time (`hmac.compare_digest`) on every authenticated RPC call.
   - Local state directories (`.kaggle_mcp`) are created with `0700` permissions on POSIX, all state/profile/activity files (`sessions.json`, `profiles.json`, `activity.jsonl`) are written atomically with `0600` permissions, and temporary `build_bundle_*` staging folders are deleted immediately after `kernels_push`.
   - `onboarding.py` (`kgsh init`, `kgsh setup`) creates `.env` and MCP config updates using POSIX `O_EXCL` + random-nonce temporary files with short-write loops and `0600` modes, writes an atomic `0600` `.bak` backup (`<filename>.bak`) before modifying existing client configs, and scrubs `KGAT_*` tokens and secret env values from all diagnostic reports.
2. **RAM-Only `SecretsVault`, Child-Process Scrubbing & Output Redaction**:
   - Runtime secrets injected via `kgsh secret set` (`/secrets/set`, `/secrets/list`, `/secrets/clear`) are held strictly in worker process memory—never persisted to `/kaggle/working`, `/tmp`, `sessions.json`, or bash history (`set +o history`, `MAX_CANON`-safe `<=2048 B` chunked PTY sync with `marker_seen` version gating).
   - Dangerous execution-hijack variable names (`LD_PRELOAD`, `LD_LIBRARY_PATH`, `LD_AUDIT`, `PYTHONPATH`, `PYTHONSTARTUP`, `PYTHONHOME`, `PYTHONBREAKPOINT`, `BASH_ENV`, `ENV`, `PROMPT_COMMAND`, `IFS`, `PATH`, etc.) are rejected with HTTP `403`.
   - Inside the remote worker, `PtySession` and `JobManager` scrub `KAGGLE_API_TOKEN`, `KAGGLE_KEY`, and `TS_AUTHKEY` from child process environments (`_scrubbed_child_env`), and `SecretsVault.redact()` performs longest-first redaction of active vault values across PTY output, job logs, and worker events.
3. **SSRF IP-Pinned Interactive Notebook Attach (`attach.py`)**:
   - `kgsh attach` / `kaggle_attach` requires HTTPS and rejects loopback, RFC 1918 private, link-local, CGNAT (`100.64.0.0/10`), multicast, reserved, unspecified, metadata hostnames (`localhost`, `metadata.google.internal`, etc.), and IPv6 transition encodings (IPv4-mapped, 6to4, Teredo, NAT64) before pinning the validated IP address on both HTTPS (`httpcore`/`httpx`) and RFC 6455 TLS WebSocket connections (preserving TLS SNI and certificate hostname verification).
   - Locally, `attach.py` (`redact_proxy_url`), `client.py`, and `tui/src/worker.rs` scrub Kaggle Jupyter proxy path tokens (`/k/<id>/<token>`), query tokens, and `Authorization` headers across status outputs, diagnostics, and error messages.
4. **Default Credential Filtering on File Sync**:
   - Both `fs_sync(direction="push")` (`sync.py`) and TUI Push (`worker.rs`) automatically block `.env`, `.env.*` (preserving `.env.example` / `.env.sample` / `.env.template`), `kaggle.json`, `access_token`, `.netrc`, `id_rsa`, `id_ed25519`, and `.pem`/`.key`/`.p12`/`.pfx` files by default, preventing accidental upload of API keys into `/kaggle/working` snapshots.
   - `.env` and `.kaggle_mcp/` are also excluded by `.gitignore`.
5. **Hardened Filesystem Sandbox, Chunked Transfer Integrity & Streaming Tar Limits**:
   - Remote `/fs/*` endpoints enforce `_assert_writable_path`, restricting mutations strictly to `/kaggle/working` and `/tmp` while protecting `/kaggle/input` and `/tmp/kaggle_mcp_runtime`.
   - Chunked transfers (`/fs/upload_chunk`, `/fs/download_range`) validate `X-Upload-Id` / `X-Upload-Filename-B64` / percent-decoded `X-Filename` (rejecting path separators and traversal), verify mandatory 64-hex per-chunk `SHA-256` digests, lock `X-Total-Size` across download chunks (aborting and cleaning `.part` files on mid-transfer mutation), and clean up partial files on cancellation.
   - Local and remote `.tar.gz` / `.zip` extractors enforce `Path.is_relative_to` (blocking `../` and sibling-prefix traversal), reject intermediate symlink escapes, skip archive symlinks/hardlinks, and enforce streaming extraction caps (`2 GiB` legacy single-shot; `20 GiB` disk-backed streaming cap for chunked transfers).
6. **Fail-Closed Prebuilt TUI Verification**:
   - When `kgsh ui` downloads prebuilt `kgsh-tui` binaries from GitHub Releases over `rustls`/HTTPS, `tui_bin.py` enforces **Fail-Closed** verification against `SHA256SUMS.txt`—refusing installation if the checksum manifest is missing, non-200, or mismatched.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities. Report security issues privately via GitHub Security Advisories on this repository or email `nquocdat06.work@gmail.com` with reproduction steps.
