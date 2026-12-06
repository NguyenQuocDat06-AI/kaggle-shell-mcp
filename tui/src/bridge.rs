//! Async warm NDJSON-RPC sidecar bridge to `python -m kaggle_mcp.bridge --daemon`
//! with transparent fallback to one-shot `python -m kaggle_mcp.bridge <action>`.

use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, ChildStdout, Command};
use tokio::sync::Mutex;

use crate::state::{find_repo_root, resolve_state_dir};

const STDERR_TAIL_MAX_LINES: usize = 32;
const STDERR_TAIL_MAX_LINE_BYTES: usize = 256;
const DAEMON_LOCK_WAIT_MS: u64 = 500;

struct WarmDaemon {
    child: Child,
    stdin: Option<ChildStdin>,
    stdout: BufReader<ChildStdout>,
    stderr_tail: Arc<std::sync::Mutex<VecDeque<String>>>,
    stderr_task: tokio::task::JoinHandle<()>,
    state_dir: PathBuf,
    served_any: bool,
}

impl std::fmt::Debug for WarmDaemon {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("WarmDaemon")
            .field("pid", &self.child.id())
            .field("state_dir", &self.state_dir)
            .field("served_any", &self.served_any)
            .finish()
    }
}

impl Drop for WarmDaemon {
    fn drop(&mut self) {
        self.stdin.take();
        self.stderr_task.abort();
        let _ = self.child.start_kill();
    }
}

impl WarmDaemon {
    fn stderr_summary(&self) -> String {
        let Ok(buf) = self.stderr_tail.lock() else {
            return String::new();
        };
        buf.iter().cloned().collect::<Vec<_>>().join(" | ")
    }

    fn is_exited(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(Some(_)) | Err(_))
    }

    async fn shutdown_clean(mut self) {
        // Drop stdin first so Python daemon exits cleanly on stdin EOF.
        self.stdin.take();
        let _ = tokio::time::timeout(Duration::from_millis(300), self.child.wait()).await;
        self.stderr_task.abort();
        let _ = self.child.start_kill();
    }
}

#[derive(Debug, Clone)]
pub struct PythonBridge {
    pub python_exe: String,
    pub workdir: Option<PathBuf>,
    pub state_dir: PathBuf,
    bridge_prefix_args: Vec<String>,
    daemon: Arc<Mutex<Option<WarmDaemon>>>,
    next_id: Arc<AtomicU64>,
    daemon_unsupported: Arc<AtomicBool>,
}

#[derive(Debug, Deserialize)]
struct BridgeResponse {
    #[serde(default)]
    id: Option<u64>,
    ok: bool,
    #[serde(default)]
    data: Value,
    #[serde(default)]
    error: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct QuotaBucket {
    pub used_hours: f64,
    pub reserved_hours: f64,
    pub total_hours: f64,
    pub remaining_hours: f64,
    pub used_pct: f64,
    pub over_quota: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct QuotaSummary {
    pub username: String,
    pub gpu: QuotaBucket,
    pub tpu: QuotaBucket,
    pub quota_refresh_time: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct HubItem {
    pub category: String,
    #[serde(rename = "ref")]
    pub item_ref: String,
    pub title: String,
    pub info: String,
    pub metric: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct HubDetail {
    pub category: String,
    #[serde(rename = "ref")]
    pub item_ref: String,
    pub text: String,
    pub stage_kind: Option<String>,
    pub stage_value: String,
    pub can_download: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct RefreshEndpointRes {
    pub stopped: bool,
    pub updated: bool,
    pub message: String,
    pub tunnel_url: String,
    pub ts_url: String,
    pub base_url: String,
}

fn action_timeout(action: &str) -> Duration {
    match action {
        "boot" => Duration::from_secs(360),
        "hub_download" => Duration::from_secs(300),
        "attach" | "down" | "submit_csv" => Duration::from_secs(120),
        _ => Duration::from_secs(90),
    }
}

fn is_idempotent_action(action: &str) -> bool {
    matches!(
        action,
        "__ping__"
            | "quota"
            | "hub_search"
            | "hub_inspect"
            | "hub_kernel_logs"
            | "refresh_endpoint"
            | "batch_logs"
    )
}

enum DaemonCallOutcome {
    Ok(Value),
    AppError(String),
    FallbackOneShot(String),
    RetryDaemon(String),
    Fatal(String),
}

impl PythonBridge {
    pub fn discover(override_python: Option<String>) -> Self {
        let repo = find_repo_root();
        let default_py = if cfg!(windows) { "python" } else { "python3" };
        let python_exe = if let Some(p) = override_python.filter(|s| !s.trim().is_empty()) {
            p
        } else if let Some(ref root) = repo {
            let win = root.join(".venv").join("Scripts").join("python.exe");
            let posix = root.join(".venv").join("bin").join("python");
            if win.is_file() {
                win.to_string_lossy().to_string()
            } else if posix.is_file() {
                posix.to_string_lossy().to_string()
            } else {
                default_py.to_string()
            }
        } else {
            default_py.to_string()
        };
        Self {
            python_exe,
            workdir: repo,
            state_dir: resolve_state_dir(None),
            bridge_prefix_args: vec!["-m".into(), "kaggle_mcp.bridge".into()],
            daemon: Arc::new(Mutex::new(None)),
            next_id: Arc::new(AtomicU64::new(1)),
            daemon_unsupported: Arc::new(AtomicBool::new(false)),
        }
    }

    #[cfg(test)]
    pub(crate) fn with_custom_args(
        python_exe: String,
        workdir: Option<PathBuf>,
        state_dir: PathBuf,
        bridge_prefix_args: Vec<String>,
    ) -> Self {
        Self {
            python_exe,
            workdir,
            state_dir,
            bridge_prefix_args,
            daemon: Arc::new(Mutex::new(None)),
            next_id: Arc::new(AtomicU64::new(1)),
            daemon_unsupported: Arc::new(AtomicBool::new(false)),
        }
    }

    fn base_command(&self) -> Command {
        let mut cmd = Command::new(&self.python_exe);
        for arg in &self.bridge_prefix_args {
            cmd.arg(arg);
        }
        cmd.env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .env("KAGGLE_MCP_HOME", &self.state_dir);
        if let Some(ref wd) = self.workdir {
            let src_dir = Path::new(wd).join("src");
            if src_dir.is_dir() {
                cmd.current_dir(wd);
                let mut paths = vec![src_dir];
                if let Some(existing) = std::env::var_os("PYTHONPATH") {
                    paths.extend(std::env::split_paths(&existing));
                }
                if let Ok(joined) = std::env::join_paths(paths) {
                    cmd.env("PYTHONPATH", joined);
                }
            }
        }
        cmd.stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        cmd
    }

    fn spawn_daemon(&self) -> Result<WarmDaemon> {
        let mut cmd = self.base_command();
        cmd.arg("--daemon");
        let mut child = cmd
            .spawn()
            .with_context(|| format!("Failed to spawn '{}' --daemon", self.python_exe))?;

        let stdin = child
            .stdin
            .take()
            .context("Bridge daemon missing piped stdin")?;
        let stdout = child
            .stdout
            .take()
            .context("Bridge daemon missing piped stdout")?;
        let stderr = child
            .stderr
            .take()
            .context("Bridge daemon missing piped stderr")?;

        // Continuously drain stderr into a bounded ring buffer so a 4KB Windows pipe never deadlocks.
        let stderr_tail = Arc::new(std::sync::Mutex::new(VecDeque::with_capacity(
            STDERR_TAIL_MAX_LINES,
        )));
        let tail_clone = Arc::clone(&stderr_tail);
        let stderr_task = tokio::spawn(async move {
            let mut err_reader = stderr;
            let mut buf = [0u8; 1024];
            let mut carry = String::new();
            while let Ok(n) = err_reader.read(&mut buf).await {
                if n == 0 {
                    break;
                }
                carry.push_str(&String::from_utf8_lossy(&buf[..n]));
                while let Some(pos) = carry.find('\n') {
                    let line = carry[..pos].trim().to_string();
                    carry.drain(..=pos);
                    if !line.is_empty() {
                        let clipped: String =
                            line.chars().take(STDERR_TAIL_MAX_LINE_BYTES).collect();
                        if let Ok(mut q) = tail_clone.lock() {
                            if q.len() >= STDERR_TAIL_MAX_LINES {
                                q.pop_front();
                            }
                            q.push_back(clipped);
                        }
                    }
                }
                if carry.len() > STDERR_TAIL_MAX_LINE_BYTES * 2 {
                    let clipped: String = carry
                        .trim()
                        .chars()
                        .take(STDERR_TAIL_MAX_LINE_BYTES)
                        .collect();
                    carry.clear();
                    if !clipped.is_empty() {
                        if let Ok(mut q) = tail_clone.lock() {
                            if q.len() >= STDERR_TAIL_MAX_LINES {
                                q.pop_front();
                            }
                            q.push_back(clipped);
                        }
                    }
                }
            }
            let rem = carry.trim();
            if !rem.is_empty() {
                let clipped: String = rem.chars().take(STDERR_TAIL_MAX_LINE_BYTES).collect();
                if let Ok(mut q) = tail_clone.lock() {
                    if q.len() >= STDERR_TAIL_MAX_LINES {
                        q.pop_front();
                    }
                    q.push_back(clipped);
                }
            }
        });

        Ok(WarmDaemon {
            child,
            stdin: Some(stdin),
            stdout: BufReader::new(stdout),
            stderr_tail,
            stderr_task,
            state_dir: self.state_dir.clone(),
            served_any: false,
        })
    }

    pub async fn shutdown(&self) {
        if let Ok(mut guard) =
            tokio::time::timeout(Duration::from_millis(250), self.daemon.lock()).await
        {
            if let Some(d) = guard.take() {
                d.shutdown_clean().await;
            }
        }
    }

    async fn exchange_with_daemon(
        daemon: &mut WarmDaemon,
        req_id: u64,
        action: &str,
        payload: &Value,
        timeout: Duration,
    ) -> DaemonCallOutcome {
        let req_obj = json!({
            "id": req_id,
            "action": action,
            "payload": payload,
        });
        let mut raw = match serde_json::to_vec(&req_obj) {
            Ok(v) => v,
            Err(e) => return DaemonCallOutcome::Fatal(format!("Encode request failed: {}", e)),
        };
        raw.push(b'\n');

        let was_warm = daemon.served_any;
        let write_res = tokio::time::timeout(timeout, async {
            let Some(ref mut stdin) = daemon.stdin else {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::BrokenPipe,
                    "daemon stdin closed",
                ));
            };
            stdin.write_all(&raw).await?;
            stdin.flush().await
        })
        .await;

        match write_res {
            Ok(Ok(())) => {}
            Ok(Err(e)) => {
                if !was_warm {
                    return DaemonCallOutcome::FallbackOneShot(format!("daemon write failed: {}", e));
                }
                return DaemonCallOutcome::RetryDaemon(format!("daemon broken pipe: {}", e));
            }
            Err(_) => {
                return DaemonCallOutcome::Fatal(format!(
                    "Bridge '{}' timed out writing to daemon",
                    action
                ));
            }
        }

        let mut line = String::new();
        let read_res = tokio::time::timeout(timeout, daemon.stdout.read_line(&mut line)).await;
        match read_res {
            Ok(Ok(0)) => {
                let err_tail = daemon.stderr_summary();
                if !was_warm {
                    return DaemonCallOutcome::FallbackOneShot(format!(
                        "daemon exited on startup ({})",
                        err_tail
                    ));
                }
                if is_idempotent_action(action) {
                    return DaemonCallOutcome::RetryDaemon(format!(
                        "daemon EOF ({})",
                        err_tail
                    ));
                }
                DaemonCallOutcome::Fatal(format!(
                    "Bridge '{}' lost daemon mid-request (stderr: {})",
                    action, err_tail
                ))
            }
            Ok(Ok(_)) => {
                let trimmed = line.trim();
                let resp: BridgeResponse = match serde_json::from_str(trimmed) {
                    Ok(r) => r,
                    Err(e) => {
                        if !was_warm {
                            return DaemonCallOutcome::FallbackOneShot(format!(
                                "invalid daemon JSON: {} ({})",
                                e, trimmed
                            ));
                        }
                        return DaemonCallOutcome::Fatal(format!(
                            "Invalid NDJSON from bridge daemon '{}': {}",
                            action, trimmed
                        ));
                    }
                };
                // Older bridge builds without --daemon treat `--daemon` as an unknown action.
                if !was_warm
                    && resp.id.is_none()
                    && !resp.ok
                    && resp.error.contains("--daemon")
                {
                    return DaemonCallOutcome::FallbackOneShot(resp.error);
                }
                if resp.id != Some(req_id) {
                    if !was_warm {
                        return DaemonCallOutcome::FallbackOneShot(format!(
                            "daemon protocol mismatch (got id {:?}, expected {})",
                            resp.id, req_id
                        ));
                    }
                    return DaemonCallOutcome::Fatal(format!(
                        "Bridge daemon response id mismatch: got {:?}, expected {}",
                        resp.id, req_id
                    ));
                }
                daemon.served_any = true;
                if resp.ok {
                    DaemonCallOutcome::Ok(resp.data)
                } else {
                    DaemonCallOutcome::AppError(if resp.error.is_empty() {
                        format!("Bridge '{}' failed", action)
                    } else {
                        resp.error
                    })
                }
            }
            Ok(Err(e)) => {
                if !was_warm {
                    DaemonCallOutcome::FallbackOneShot(format!("daemon read failed: {}", e))
                } else if is_idempotent_action(action) {
                    DaemonCallOutcome::RetryDaemon(format!("daemon read failed: {}", e))
                } else {
                    DaemonCallOutcome::Fatal(format!("Bridge '{}' read error: {}", action, e))
                }
            }
            Err(_) => DaemonCallOutcome::Fatal(format!(
                "Bridge '{}' timed out after {}s",
                action,
                timeout.as_secs()
            )),
        }
    }

    pub async fn call(&self, action: &str, payload: Value) -> Result<Value> {
        if self.daemon_unsupported.load(Ordering::Relaxed) {
            return self.call_oneshot(action, payload).await;
        }

        // If the warm daemon is busy with a slow call (e.g. `boot`), don't stall fast UI RPCs.
        let mut guard = match tokio::time::timeout(
            Duration::from_millis(DAEMON_LOCK_WAIT_MS),
            self.daemon.lock(),
        )
        .await
        {
            Ok(g) => g,
            Err(_) => return self.call_oneshot(action, payload).await,
        };

        let timeout = action_timeout(action);
        for attempt in 0..2 {
            // Re-validate warm child before sending so dead/stale children are restarted cleanly.
            let need_spawn = match guard.as_mut() {
                Some(d) => d.state_dir != self.state_dir || d.is_exited(),
                None => true,
            };
            if need_spawn {
                *guard = None;
                match self.spawn_daemon() {
                    Ok(d) => *guard = Some(d),
                    Err(_) => {
                        drop(guard);
                        return self.call_oneshot(action, payload).await;
                    }
                }
            }

            let req_id = self.next_id.fetch_add(1, Ordering::Relaxed);
            let outcome = {
                let d = guard.as_mut().expect("daemon spawned");
                Self::exchange_with_daemon(d, req_id, action, &payload, timeout).await
            };

            match outcome {
                DaemonCallOutcome::Ok(data) => return Ok(data),
                DaemonCallOutcome::AppError(msg) => bail!("{}", msg),
                DaemonCallOutcome::RetryDaemon(reason) => {
                    *guard = None;
                    if attempt == 0 {
                        continue;
                    }
                    drop(guard);
                    return self
                        .call_oneshot(action, payload)
                        .await
                        .with_context(|| format!("after daemon restart failed: {}", reason));
                }
                DaemonCallOutcome::FallbackOneShot(reason) => {
                    *guard = None;
                    if reason.contains("--daemon") {
                        self.daemon_unsupported.store(true, Ordering::Relaxed);
                    }
                    drop(guard);
                    return self.call_oneshot(action, payload).await;
                }
                DaemonCallOutcome::Fatal(msg) => {
                    *guard = None;
                    bail!("{}", msg);
                }
            }
        }

        drop(guard);
        self.call_oneshot(action, payload).await
    }

    pub async fn call_oneshot(&self, action: &str, payload: Value) -> Result<Value> {
        let mut cmd = self.base_command();
        cmd.arg(action);

        let mut child = cmd.spawn().with_context(|| {
            format!("Failed to spawn '{}' for bridge '{}'", self.python_exe, action)
        })?;

        if let Some(mut stdin) = child.stdin.take() {
            let bytes = serde_json::to_vec(&payload)?;
            let _ = stdin.write_all(&bytes).await;
            let _ = stdin.shutdown().await;
        }

        let timeout = action_timeout(action);
        let output = tokio::time::timeout(timeout, child.wait_with_output())
            .await
            .map_err(|_| anyhow::anyhow!("Bridge '{}' timed out after {}s", action, timeout.as_secs()))??;
        let stdout_str = String::from_utf8_lossy(&output.stdout);
        let stderr_str = String::from_utf8_lossy(&output.stderr);

        let last_line = stdout_str
            .lines()
            .rev()
            .find(|l| !l.trim().is_empty())
            .unwrap_or("");

        if last_line.is_empty() {
            bail!(
                "Bridge '{}' returned no JSON (exit={:?}): {}",
                action,
                output.status.code(),
                stderr_str.trim()
            );
        }

        let resp: BridgeResponse = serde_json::from_str(last_line)
            .with_context(|| format!("Invalid JSON from bridge '{}': {}", action, last_line))?;

        if !resp.ok {
            bail!(
                "{}",
                if resp.error.is_empty() {
                    format!("Bridge '{}' failed", action)
                } else {
                    resp.error
                }
            );
        }
        Ok(resp.data)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn test_python_and_repo() -> (String, PathBuf) {
        let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .expect("tui parent is repo root")
            .to_path_buf();
        let win = repo.join(".venv").join("Scripts").join("python.exe");
        let posix = repo.join(".venv").join("bin").join("python");
        let py = if win.is_file() {
            win.to_string_lossy().to_string()
        } else if posix.is_file() {
            posix.to_string_lossy().to_string()
        } else if cfg!(windows) {
            "python".to_string()
        } else {
            "python3".to_string()
        };
        (py, repo)
    }

    #[tokio::test]
    async fn test_warm_daemon_reuses_pid_and_shuts_down_cleanly() {
        let (py, _) = test_python_and_repo();
        let state_dir = std::env::temp_dir().join(format!("kgsh_br_warm_{}", std::process::id()));
        let _ = fs::remove_dir_all(&state_dir);
        fs::create_dir_all(&state_dir).unwrap();

        let script = state_dir.join("warm_daemon_stub.py");
        fs::write(
            &script,
            r#"import json, os, sys
if len(sys.argv) > 1 and sys.argv[1] == "--daemon":
    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        req = json.loads(raw.decode("utf-8"))
        rid = req.get("id")
        act = req.get("action")
        if act == "__ping__":
            resp = {"id": rid, "ok": True, "data": {"pong": True, "pid": os.getpid()}}
        else:
            resp = {"id": rid, "ok": False, "error": f"Unknown bridge action: {act!r}"}
        line = (json.dumps(resp, ensure_ascii=True) + "\n").encode("ascii")
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
    os._exit(0)
"#,
        )
        .unwrap();

        let bridge = PythonBridge::with_custom_args(
            py,
            None,
            state_dir.clone(),
            vec![script.to_string_lossy().to_string()],
        );
        let clone = bridge.clone();

        let r1 = bridge.call("__ping__", json!({})).await.unwrap();
        let r2 = clone.call("__ping__", json!({})).await.unwrap();
        assert_eq!(r1["pong"], json!(true));
        assert_eq!(r2["pong"], json!(true));
        // Both calls (across cloned bridges!) reused the same warm Python process!
        assert_eq!(r1["pid"], r2["pid"]);

        // Application error keeps the warm daemon alive without restarting
        let err = bridge.call("nonexistent_action_xyz", json!({})).await;
        assert!(err.is_err());
        let r3 = bridge.call("__ping__", json!({})).await.unwrap();
        assert_eq!(r1["pid"], r3["pid"]);

        bridge.shutdown().await;
        let _ = fs::remove_dir_all(&state_dir);
    }

    #[tokio::test]
    async fn test_warm_daemon_auto_restarts_once_after_exit() {
        let (py, _) = test_python_and_repo();
        let dir = std::env::temp_dir().join(format!("kgsh_br_restart_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let script = dir.join("flaky_daemon.py");
        fs::write(
            &script,
            r#"import json, os, sys
if len(sys.argv) > 1 and sys.argv[1] == "--daemon":
    line = sys.stdin.buffer.readline()
    if line:
        req = json.loads(line.decode("utf-8"))
        # Write 16KB of stderr noise to prove Rust drains stderr without deadlocking
        sys.stderr.write("X" * 16384 + "\n")
        sys.stderr.flush()
        out = json.dumps({"id": req.get("id"), "ok": True, "data": {"pid": os.getpid()}}) + "\n"
        sys.stdout.buffer.write(out.encode("ascii"))
        sys.stdout.buffer.flush()
    os._exit(0)
"#,
        )
        .unwrap();

        let bridge = PythonBridge::with_custom_args(
            py,
            None,
            dir.clone(),
            vec![script.to_string_lossy().to_string()],
        );
        let r1 = bridge.call("quota", json!({})).await.unwrap();
        // Give child a moment to exit after serving 1 request, then verify auto-restart
        tokio::time::sleep(Duration::from_millis(80)).await;
        let r2 = bridge.call("quota", json!({})).await.unwrap();
        assert_ne!(r1["pid"], r2["pid"]);

        bridge.shutdown().await;
        let _ = fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_daemon_startup_failure_falls_back_to_oneshot() {
        let (py, _) = test_python_and_repo();
        let dir = std::env::temp_dir().join(format!("kgsh_br_fb_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let script = dir.join("legacy_bridge.py");
        fs::write(
            &script,
            r#"import json, sys
act = sys.argv[1] if len(sys.argv) > 1 else ""
if act == "--daemon":
    print(json.dumps({"ok": False, "error": "ValueError: Unknown bridge action: '--daemon'"}))
    sys.exit(1)
raw = sys.stdin.read().strip()
payload = json.loads(raw) if raw else {}
print(json.dumps({"ok": True, "data": {"mode": "oneshot", "action": act, "echo": payload}}))
"#,
        )
        .unwrap();

        let bridge = PythonBridge::with_custom_args(
            py,
            None,
            dir.clone(),
            vec![script.to_string_lossy().to_string()],
        );
        let r1 = bridge.call("quota", json!({"slot": "1"})).await.unwrap();
        assert_eq!(r1["mode"], json!("oneshot"));
        assert_eq!(r1["action"], json!("quota"));
        assert!(bridge.daemon_unsupported.load(Ordering::Relaxed));

        // Second call goes straight to one-shot cleanly
        let r2 = bridge.call("hub_search", json!({"q": "llm"})).await.unwrap();
        assert_eq!(r2["mode"], json!("oneshot"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_concurrent_slow_daemon_call_does_not_block_fast_call() {
        let (py, _) = test_python_and_repo();
        let dir = std::env::temp_dir().join(format!("kgsh_br_conc_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let script = dir.join("slow_and_fast.py");
        fs::write(
            &script,
            r#"import json, sys, time
act = sys.argv[1] if len(sys.argv) > 1 else ""
if act == "--daemon":
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            break
        req = json.loads(line.decode("utf-8"))
        if req.get("action") == "slow":
            time.sleep(1.4)
        out = json.dumps({"id": req.get("id"), "ok": True, "data": {"via": "daemon", "action": req.get("action")}}) + "\n"
        sys.stdout.buffer.write(out.encode("ascii"))
        sys.stdout.buffer.flush()
    sys.exit(0)
raw = sys.stdin.read().strip()
print(json.dumps({"ok": True, "data": {"via": "oneshot", "action": act}}))
"#,
        )
        .unwrap();

        let bridge = PythonBridge::with_custom_args(
            py,
            None,
            dir.clone(),
            vec![script.to_string_lossy().to_string()],
        );
        // Warm up daemon first
        let w = bridge.call("fast", json!({})).await.unwrap();
        assert_eq!(w["via"], json!("daemon"));

        let b_slow = bridge.clone();
        let slow_task = tokio::spawn(async move { b_slow.call("slow", json!({})).await });
        tokio::time::sleep(Duration::from_millis(80)).await;

        let t0 = std::time::Instant::now();
        let fast_res = bridge.call("fast", json!({})).await.unwrap();
        let elapsed = t0.elapsed();
        assert_eq!(fast_res["via"], json!("oneshot"));
        assert!(elapsed < Duration::from_millis(1200), "fast call stalled for {:?}", elapsed);

        let slow_res = slow_task.await.unwrap().unwrap();
        assert_eq!(slow_res["via"], json!("daemon"));

        bridge.shutdown().await;
        let _ = fs::remove_dir_all(&dir);
    }
}
