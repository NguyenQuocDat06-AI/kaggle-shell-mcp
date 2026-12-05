//! Async HTTP/1.1 + gzip client for the remote Kaggle worker + HTTP 404 PTY fallbacks & tar sync.

use anyhow::{bail, Context, Result};
use flate2::read::GzDecoder;
use flate2::write::GzEncoder;
use flate2::Compression;
use regex::Regex;
use reqwest::header::{AUTHORIZATION, CONTENT_TYPE};
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashSet};
use std::io::{Cursor, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tar::{Archive, Builder, EntryType};

use crate::state::{ActiveSession, ActivityEvent};

static HTML_TAG_RE: OnceLock<Regex> = OnceLock::new();
static PROXY_PATH_RE: OnceLock<Regex> = OnceLock::new();
static PROXY_TOKEN_QS_RE: OnceLock<Regex> = OnceLock::new();
static AUTH_HEADER_RE: OnceLock<Regex> = OnceLock::new();
static IDEM_SEQ: AtomicU64 = AtomicU64::new(1);
const MAX_TAR_EXTRACT_BYTES: u64 = 2 * 1024 * 1024 * 1024; // 2 GiB in-memory Tar Bomb cap
const MAX_STREAM_TAR_EXTRACT_BYTES: u64 = 20 * 1024 * 1024 * 1024; // 20 GiB disk-backed streaming cap
pub const DEFAULT_CHUNK_SIZE: usize = 16 * 1024 * 1024; // 16 MiB (Cloudflare safe)
const MAX_CHUNK_RETRIES: usize = 3;

pub type ProgressFn = Arc<dyn Fn(u64, u64) + Send + Sync>;

/// Lightweight cooperative cancellation token backed by `tokio::sync::watch`.
#[derive(Clone, Debug)]
pub struct CancelToken {
    tx: tokio::sync::watch::Sender<bool>,
    rx: tokio::sync::watch::Receiver<bool>,
}

impl Default for CancelToken {
    fn default() -> Self {
        Self::new()
    }
}

impl CancelToken {
    pub fn new() -> Self {
        let (tx, rx) = tokio::sync::watch::channel(false);
        Self { tx, rx }
    }

    pub fn cancel(&self) {
        let _ = self.tx.send(true);
    }

    pub fn is_cancelled(&self) -> bool {
        *self.rx.borrow()
    }

    pub async fn cancelled(&self) {
        let mut rx = self.rx.clone();
        if *rx.borrow_and_update() {
            return;
        }
        while rx.changed().await.is_ok() {
            if *rx.borrow_and_update() {
                return;
            }
        }
    }
}

/// Scrub Kaggle Jupyter proxy auth tokens (`/k/<id>/<token>`, `?token=...`, `Authorization:`) from URLs/errors.
pub fn redact_proxy_url(text: &str) -> String {
    let path_re =
        PROXY_PATH_RE.get_or_init(|| Regex::new(r#"/k/([^/?#\s"']+)/([^/?#\s"']+)"#).unwrap());
    let qs_re = PROXY_TOKEN_QS_RE.get_or_init(|| {
        Regex::new(r#"(?i)([?&](?:token|access_token|auth|key)=)([^&#\s"']+)"#).unwrap()
    });
    let auth_re = AUTH_HEADER_RE
        .get_or_init(|| Regex::new(r#"(?i)(Authorization\s*:\s*(?:Bearer|token)\s+)(\S+)"#).unwrap());
    let step1 = path_re.replace_all(text, "/k/$1/***");
    let step2 = qs_re.replace_all(&step1, "${1}***");
    auth_re.replace_all(&step2, "${1}***").into_owned()
}

pub fn summarize_http_error(slot: &str, status: u16, raw_body: &str) -> String {
    let body = raw_body.trim();
    let low = body.to_ascii_lowercase();
    let is_html = low.contains("<!doctype html") || low.contains("<html");
    if status == 530 || low.contains("cloudflare tunnel error") {
        return format!(
            "Worker [slot={}] tunnel closed (HTTP {} — VM stopped or tunnel offline).",
            slot, status
        );
    }
    if status == 524 {
        return format!(
            "Worker [slot={}] HTTP 524: Cloudflare 100s timeout exceeded (use detached Job for long runs).",
            slot
        );
    }
    if (status == 502 || status == 504) && is_html {
        return format!("Worker [slot={}] tunnel unreachable (HTTP {}).", slot, status);
    }
    if is_html {
        let re = HTML_TAG_RE.get_or_init(|| Regex::new(r"<[^>]+>").unwrap());
        let plain: String = re
            .replace_all(body, " ")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        let short: String = plain.chars().take(120).collect();
        let msg = if short.is_empty() {
            "HTML error response"
        } else {
            &short
        };
        return format!("Worker [slot={}] HTTP {}: {}", slot, status, msg);
    }
    let one_line: String = body
        .lines()
        .collect::<Vec<_>>()
        .join(" ")
        .trim()
        .chars()
        .take(200)
        .collect();
    redact_proxy_url(&format!("Worker [slot={}] HTTP {}: {}", slot, status, one_line))
}

#[derive(Debug)]
pub enum WorkerError {
    Http { status: u16, message: String },
    Transport(String),
    Cancelled,
    Other(String),
}

impl std::fmt::Display for WorkerError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            WorkerError::Http { message, .. } => write!(f, "{}", message),
            WorkerError::Transport(s) | WorkerError::Other(s) => write!(f, "{}", s),
            WorkerError::Cancelled => write!(f, "Transfer cancelled"),
        }
    }
}

impl std::error::Error for WorkerError {}

impl WorkerError {
    pub fn is_404(&self) -> bool {
        matches!(self, WorkerError::Http { status: 404, .. })
    }
    pub fn is_legacy_download_404(&self) -> bool {
        if let WorkerError::Http { status: 404, message } = self {
            let low = message.to_ascii_lowercase();
            return !low.contains("remote path not found")
                && !low.contains("unknown or expired download_id")
                && !low.contains("download_id");
        }
        false
    }
    pub fn is_cancelled(&self) -> bool {
        matches!(self, WorkerError::Cancelled)
    }
    pub fn is_retryable_chunk_err(&self) -> bool {
        match self {
            WorkerError::Transport(_) => true,
            WorkerError::Http { status, .. } => matches!(*status, 400 | 408 | 429 | 500 | 502 | 503 | 504 | 524),
            _ => false,
        }
    }
    pub fn is_tunnel_down(&self) -> bool {
        match self {
            WorkerError::Http { status, .. } => matches!(*status, 502 | 504 | 530),
            WorkerError::Transport(_) => true,
            _ => false,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct GpuInfo {
    pub index: usize,
    pub name: String,
    pub util_pct: f64,
    pub vram_used_mb: f64,
    pub vram_total_mb: f64,
    pub temp_c: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct GpuProcess {
    pub pid: i64,
    pub gpu_index: String,
    pub process_name: String,
    pub used_mb: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct RamInfo {
    pub used_gb: f64,
    pub total_gb: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct DiskInfo {
    pub used_gb: f64,
    pub free_gb: f64,
    pub total_gb: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default, PartialEq, Eq)]
#[serde(default)]
pub struct DiagnosticInfo {
    pub code: String,
    pub message: String,
    pub severity: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AlertLevel {
    Normal,
    Warn,
    Crit,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct WorkerStatus {
    pub session_id: String,
    pub uptime_sec: f64,
    pub idle_sec: f64,
    pub remaining_before_drain_sec: f64,
    pub tunnel_url: String,
    pub ts_url: String,
    pub cpu_pct: f64,
    pub gpus: Vec<GpuInfo>,
    pub gpu_processes: Vec<GpuProcess>,
    pub ram: RamInfo,
    pub disk_working: DiskInfo,
    pub disk_tmp: DiskInfo,
    #[serde(default)]
    pub cgroup_ram_pct: f64,
    #[serde(default)]
    pub disk_working_pct: f64,
    #[serde(default)]
    pub diagnostics: Option<DiagnosticInfo>,
}

impl WorkerStatus {
    /// Effective `/kaggle/working` disk usage %, preferring `disk_working_pct`
    /// and falling back to `used_gb / total_gb * 100` for older workers.
    pub fn effective_disk_working_pct(&self) -> f64 {
        if self.disk_working_pct.is_finite() && self.disk_working_pct > 0.0 {
            self.disk_working_pct.clamp(0.0, 100.0)
        } else if self.disk_working.total_gb.is_finite() && self.disk_working.total_gb > 0.0 {
            let pct = (self.disk_working.used_gb / self.disk_working.total_gb) * 100.0;
            if pct.is_finite() {
                pct.clamp(0.0, 100.0)
            } else {
                0.0
            }
        } else {
            0.0
        }
    }

    /// Effective cgroup RAM usage %, preferring `cgroup_ram_pct`
    /// and falling back to `ram.used_gb / ram.total_gb * 100` for older workers.
    pub fn effective_cgroup_ram_pct(&self) -> f64 {
        if self.cgroup_ram_pct.is_finite() && self.cgroup_ram_pct > 0.0 {
            self.cgroup_ram_pct.clamp(0.0, 100.0)
        } else if self.ram.total_gb.is_finite() && self.ram.total_gb > 0.0 {
            let pct = (self.ram.used_gb / self.ram.total_gb) * 100.0;
            if pct.is_finite() {
                pct.clamp(0.0, 100.0)
            } else {
                0.0
            }
        } else {
            0.0
        }
    }

    /// Proactive Disk warning: Warn >= 85%, Crit >= 95%.
    pub fn disk_alert_level(&self) -> AlertLevel {
        let pct = self.effective_disk_working_pct();
        if pct >= 95.0 {
            AlertLevel::Crit
        } else if pct >= 85.0 {
            AlertLevel::Warn
        } else {
            AlertLevel::Normal
        }
    }

    /// Proactive Cgroup RAM brake warning: Warn >= 88%, Crit >= 95%.
    pub fn ram_alert_level(&self) -> AlertLevel {
        let pct = self.effective_cgroup_ram_pct();
        if pct >= 95.0 {
            AlertLevel::Crit
        } else if pct >= 88.0 {
            AlertLevel::Warn
        } else {
            AlertLevel::Normal
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct JobInfo {
    pub job_id: String,
    pub name: String,
    pub gpu_ids: String,
    pub status: String,
    pub runtime_sec: f64,
    pub log_size_kb: f64,
    pub started_at: f64,
    pub pid: Option<i64>,
    #[serde(default)]
    pub diagnostics: Option<DiagnosticInfo>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct LogChunk {
    pub chunk: String,
    pub next_offset: u64,
    pub replace: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct PtyLive {
    pub running: bool,
    pub session: String,
    pub command: String,
    pub elapsed_sec: f64,
    pub output: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct MonitorPayload {
    pub status: WorkerStatus,
    pub jobs: Vec<JobInfo>,
    pub latest_seq: u64,
    pub events: Vec<ActivityEvent>,
    pub log_chunk: Option<LogChunk>,
    pub pty_live: Option<PtyLive>,
    pub pty_sessions_live: BTreeMap<String, PtyLive>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct TermExecResult {
    pub output: String,
    pub exit_code: i64,
    pub duration_sec: f64,
    pub cwd: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct FsEntry {
    pub name: String,
    pub path: String,
    pub is_dir: bool,
    pub size_bytes: u64,
    pub mtime: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct FsReadText {
    pub path: String,
    pub size_bytes: u64,
    pub truncated: bool,
    pub is_binary: bool,
    pub content: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct DuChild {
    pub name: String,
    pub path: String,
    pub is_dir: bool,
    pub size_bytes: u64,
    pub pct: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct DuResult {
    pub path: String,
    pub total_bytes: u64,
    pub partial: bool,
    pub children: Vec<DuChild>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct InspectArchiveEntry {
    pub name: String,
    pub size_bytes: u64,
    pub is_dir: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct InspectTensor {
    pub name: String,
    pub dtype: String,
    pub shape: Vec<i64>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct InspectResult {
    pub path: String,
    pub kind: String,
    pub format: String,
    pub size_bytes: u64,
    pub columns: Vec<String>,
    pub rows: Vec<Vec<String>>,
    pub row_count: u64,
    pub estimated: bool,
    pub total_entries: u64,
    pub truncated: bool,
    pub entries: Vec<InspectArchiveEntry>,
    pub total_tensors: u64,
    pub metadata: BTreeMap<String, Value>,
    pub tensors: Vec<InspectTensor>,
    pub note: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct FindMatch {
    pub path: String,
    pub name: String,
    pub is_dir: bool,
    pub size_bytes: u64,
    pub line: u64,
    pub snippet: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct FindResult {
    pub root: String,
    pub matches: Vec<FindMatch>,
    pub truncated: bool,
}

#[derive(Clone)]
pub struct WorkerHttpClient {
    http: Client,
}

impl Default for WorkerHttpClient {
    fn default() -> Self {
        Self::new()
    }
}

impl WorkerHttpClient {
    pub fn new() -> Self {
        let http = Client::builder()
            .pool_max_idle_per_host(6)
            .pool_idle_timeout(Duration::from_secs(90))
            .tcp_nodelay(true)
            .gzip(true)
            .connect_timeout(Duration::from_secs(6))
            .build()
            .expect("reqwest client init");
        Self { http }
    }

    #[allow(clippy::too_many_arguments)]
    async fn req_bytes_with_headers(
        &self,
        sess: &ActiveSession,
        method: reqwest::Method,
        path: &str,
        json_body: Option<&Value>,
        raw_body: Option<Vec<u8>>,
        extra_headers: &[(&str, &str)],
        timeout_sec: u64,
        cancel: Option<&CancelToken>,
    ) -> std::result::Result<(Vec<u8>, reqwest::header::HeaderMap), WorkerError> {
        if cancel.map(|c| c.is_cancelled()).unwrap_or(false) {
            return Err(WorkerError::Cancelled);
        }
        let base = sess.base_url();
        if base.is_empty() {
            return Err(WorkerError::Other(format!(
                "Slot '{}' has no tunnel endpoint.",
                sess.slot
            )));
        }
        let url = format!("{}{}", base, path);
        let skip_idem_key = matches!(
            path,
            "/monitor"
                | "/fs/list"
                | "/fs/read_text"
                | "/fs/du"
                | "/fs/inspect"
                | "/fs/find"
                | "/fs/download_range"
                | "/fs/upload_chunk"
        );
        let mut req = self
            .http
            .request(method.clone(), &url)
            .header(AUTHORIZATION, format!("Bearer {}", sess.worker_token))
            .header("X-Kgsh-Caller", "tui")
            .timeout(Duration::from_secs(timeout_sec));
        if method == reqwest::Method::POST && !skip_idem_key {
            let ns = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            let seq = IDEM_SEQ.fetch_add(1, Ordering::Relaxed);
            req = req.header(
                "X-Idempotency-Key",
                format!("tui-{}-{}-{}", std::process::id(), ns, seq),
            );
        }

        for (k, v) in extra_headers {
            req = req.header(*k, *v);
        }
        if let Some(jb) = json_body {
            req = req.json(jb);
        } else if let Some(bytes) = raw_body {
            req = req.body(bytes);
        }

        let safe_url = redact_proxy_url(&url);
        let send_fut = req.send();
        let resp = if let Some(tok) = cancel {
            tokio::select! {
                biased;
                _ = tok.cancelled() => return Err(WorkerError::Cancelled),
                r = send_fut => r.map_err(|e| WorkerError::Transport(redact_proxy_url(&format!("Connect {} failed: {}", safe_url, e))))?,
            }
        } else {
            send_fut
                .await
                .map_err(|e| WorkerError::Transport(redact_proxy_url(&format!("Connect {} failed: {}", safe_url, e))))?
        };

        let status = resp.status().as_u16();
        let headers = resp.headers().clone();
        let bytes_fut = resp.bytes();
        let body = if let Some(tok) = cancel {
            tokio::select! {
                biased;
                _ = tok.cancelled() => return Err(WorkerError::Cancelled),
                b = bytes_fut => b.map_err(|e| WorkerError::Transport(redact_proxy_url(&format!("Read body failed: {}", e))))?,
            }
        } else {
            bytes_fut
                .await
                .map_err(|e| WorkerError::Transport(redact_proxy_url(&format!("Read body failed: {}", e))))?
        };

        if status >= 400 {
            let txt = String::from_utf8_lossy(&body);
            return Err(WorkerError::Http {
                status,
                message: summarize_http_error(&sess.slot, status, &txt),
            });
        }
        Ok((body.to_vec(), headers))
    }

    #[allow(clippy::too_many_arguments)]
    async fn req_bytes(
        &self,
        sess: &ActiveSession,
        method: reqwest::Method,
        path: &str,
        json_body: Option<&Value>,
        raw_body: Option<Vec<u8>>,
        extra_headers: &[(&str, &str)],
        timeout_sec: u64,
    ) -> std::result::Result<Vec<u8>, WorkerError> {
        let (body, _) = self
            .req_bytes_with_headers(
                sess,
                method,
                path,
                json_body,
                raw_body,
                extra_headers,
                timeout_sec,
                None,
            )
            .await?;
        Ok(body)
    }

    async fn post_json<T: for<'de> Deserialize<'de>>(
        &self,
        sess: &ActiveSession,
        path: &str,
        body: Value,
        timeout_sec: u64,
    ) -> std::result::Result<T, WorkerError> {
        let raw = self
            .req_bytes(
                sess,
                reqwest::Method::POST,
                path,
                Some(&body),
                None,
                &[],
                timeout_sec,
            )
            .await?;
        serde_json::from_slice(&raw)
            .map_err(|e| WorkerError::Other(format!("JSON decode {}: {}", path, e)))
    }

    async fn get_json<T: for<'de> Deserialize<'de>>(
        &self,
        sess: &ActiveSession,
        path: &str,
        timeout_sec: u64,
    ) -> std::result::Result<T, WorkerError> {
        let raw = self
            .req_bytes(sess, reqwest::Method::GET, path, None, None, &[], timeout_sec)
            .await?;
        serde_json::from_slice(&raw)
            .map_err(|e| WorkerError::Other(format!("JSON decode {}: {}", path, e)))
    }

    pub async fn prewarm(&self, url: &str) {
        let clean = url.trim().trim_end_matches('/');
        if clean.is_empty() {
            return;
        }
        let _ = self
            .http
            .get(format!("{}/ping", clean))
            .timeout(Duration::from_secs(5))
            .send()
            .await;
    }

    pub async fn monitor(
        &self,
        sess: &ActiveSession,
        since_seq: u64,
        log_job_id: &str,
        log_offset: u64,
    ) -> std::result::Result<(MonitorPayload, f64), WorkerError> {
        let t0 = Instant::now();
        let res: std::result::Result<MonitorPayload, WorkerError> = self
            .post_json(
                sess,
                "/monitor",
                json!({
                    "since_seq": since_seq,
                    "log_job_id": log_job_id,
                    "log_offset": log_offset,
                }),
                12,
            )
            .await;
        match res {
            Ok(payload) => Ok((payload, t0.elapsed().as_secs_f64() * 1000.0)),
            Err(e) if e.is_404() => {
                let st: WorkerStatus = self.get_json(sess, "/status", 12).await?;
                #[derive(Deserialize)]
                struct JobsWrap {
                    #[serde(default)]
                    jobs: Vec<JobInfo>,
                }
                let jw: JobsWrap = self.get_json(sess, "/jobs/list", 12).await.unwrap_or(JobsWrap {
                    jobs: vec![],
                });
                Ok((
                    MonitorPayload {
                        status: st,
                        jobs: jw.jobs,
                        latest_seq: since_seq,
                        events: vec![],
                        log_chunk: None,
                        pty_live: None,
                        pty_sessions_live: BTreeMap::new(),
                    },
                    t0.elapsed().as_secs_f64() * 1000.0,
                ))
            }
            Err(e) => Err(e),
        }
    }

    pub async fn term_exec(
        &self,
        sess: &ActiveSession,
        command: &str,
        session: &str,
        timeout_sec: f64,
    ) -> std::result::Result<TermExecResult, WorkerError> {
        let http_timeout = (timeout_sec.ceil() as u64).saturating_add(15).max(30);
        self.post_json(
            sess,
            "/term/exec",
            json!({
                "command": command,
                "session": session,
                "timeout_sec": timeout_sec,
            }),
            http_timeout,
        )
        .await
    }

    pub async fn term_interrupt(
        &self,
        sess: &ActiveSession,
        session: &str,
    ) -> std::result::Result<Value, WorkerError> {
        self.post_json(sess, "/term/interrupt", json!({ "session": session }), 10)
            .await
    }

    pub async fn job_spawn(
        &self,
        sess: &ActiveSession,
        command: &str,
        gpu_ids: &str,
        cwd: &str,
        name: &str,
    ) -> std::result::Result<JobInfo, WorkerError> {
        self.post_json(
            sess,
            "/jobs/spawn",
            json!({
                "command": command,
                "gpu_ids": gpu_ids,
                "cwd": cwd,
                "name": name,
            }),
            30,
        )
        .await
    }

    pub async fn job_kill(
        &self,
        sess: &ActiveSession,
        job_id: &str,
        signal: &str,
    ) -> std::result::Result<Value, WorkerError> {
        self.post_json(
            sess,
            "/jobs/kill",
            json!({ "job_id": job_id, "signal": signal }),
            20,
        )
        .await
    }

    #[allow(dead_code)]
    pub async fn shutdown(&self, sess: &ActiveSession) -> std::result::Result<Value, WorkerError> {
        self.post_json(sess, "/shutdown", json!({ "graceful": true }), 20)
            .await
    }

    pub async fn fs_list(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
    ) -> std::result::Result<Vec<FsEntry>, WorkerError> {
        #[derive(Deserialize)]
        struct ListWrap {
            #[serde(default)]
            entries: Vec<FsEntry>,
        }
        match self
            .post_json::<ListWrap>(sess, "/fs/list", json!({ "path": remote_path }), 15)
            .await
        {
            Ok(w) => Ok(w.entries),
            Err(e) if e.is_404() => {
                let p_json = serde_json::to_string(remote_path).unwrap_or_else(|_| "\"/kaggle/working\"".into());
                let py = format!(
                    "python3 -c \"import json,pathlib; p=pathlib.Path({}); print(json.dumps([{{'name':c.name,'path':str(c),'is_dir':c.is_dir(),'size_bytes':0 if c.is_dir() else c.stat().st_size,'mtime':round(c.stat().st_mtime,2)}} for c in sorted(p.iterdir(), key=lambda x:(not x.is_dir(), x.name.lower()))[:200]] if p.is_dir() else []))\"",
                    p_json
                );
                let out = self.term_exec(sess, &py, "default", 15.0).await?.output;
                let line = out.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("[]");
                Ok(serde_json::from_str(line).unwrap_or_default())
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_read_text(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
        max_bytes: usize,
    ) -> std::result::Result<FsReadText, WorkerError> {
        match self
            .post_json::<FsReadText>(
                sess,
                "/fs/read_text",
                json!({ "path": remote_path, "max_bytes": max_bytes }),
                20,
            )
            .await
        {
            Ok(res) => Ok(res),
            Err(e) if e.is_404() => {
                let cmd = format!("head -c {} {}", max_bytes, sh_quote(remote_path));
                let res = self.term_exec(sess, &cmd, "default", 15.0).await?;
                Ok(FsReadText {
                    path: remote_path.to_string(),
                    size_bytes: res.output.len() as u64,
                    truncated: res.output.len() >= max_bytes,
                    is_binary: res.output.as_bytes().contains(&0),
                    content: res.output,
                })
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_write_text(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
        content: &str,
        allow_overwrite_large: bool,
    ) -> std::result::Result<Value, WorkerError> {
        match self
            .post_json(
                sess,
                "/fs/write_text",
                json!({
                    "path": remote_path,
                    "content": content,
                    "allow_overwrite_large": allow_overwrite_large,
                }),
                30,
            )
            .await
        {
            Ok(res) => Ok(res),
            Err(e) if e.is_404() => {
                let b64 = b64_encode(content.as_bytes());
                let p_json = serde_json::to_string(remote_path).unwrap_or_default();
                let py = format!(
                    "python3 -c \"import base64,pathlib; p=pathlib.Path({}).resolve(); assert (str(p).startswith('/kaggle/working/') or str(p).startswith('/tmp/')) and not str(p).startswith('/tmp/kaggle_mcp_runtime'), 'Unsafe path'; p.parent.mkdir(parents=True,exist_ok=True); d=base64.b64decode('{}'); p.write_bytes(d); print(len(d))\"",
                    p_json, b64
                );
                let res = self.term_exec(sess, &py, "tui", 30.0).await?;
                if res.exit_code != 0 {
                    return Err(WorkerError::Other(format!("Write failed: {}", res.output)));
                }
                Ok(json!({ "ok": true, "path": remote_path, "size_bytes": content.len() }))
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_mkdir(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
    ) -> std::result::Result<Value, WorkerError> {
        match self
            .post_json(sess, "/fs/mkdir", json!({ "path": remote_path }), 15)
            .await
        {
            Ok(v) => Ok(v),
            Err(e) if e.is_404() => {
                let p_json = serde_json::to_string(remote_path).unwrap_or_default();
                let py = format!(
                    "python3 -c \"import pathlib; p=pathlib.Path({}).resolve(); assert (str(p).startswith('/kaggle/working/') or str(p).startswith('/tmp/')) and not str(p).startswith('/tmp/kaggle_mcp_runtime'), 'Unsafe path'; p.mkdir(parents=True,exist_ok=True)\"",
                    p_json
                );
                let res = self.term_exec(sess, &py, "tui", 15.0).await?;
                if res.exit_code != 0 {
                    return Err(WorkerError::Other(res.output));
                }
                Ok(json!({ "ok": true, "path": remote_path }))
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_delete(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
    ) -> std::result::Result<Value, WorkerError> {
        match self
            .post_json(sess, "/fs/delete", json!({ "path": remote_path }), 20)
            .await
        {
            Ok(v) => Ok(v),
            Err(e) if e.is_404() => {
                let p_json = serde_json::to_string(remote_path).unwrap_or_default();
                let py = format!(
                    "python3 -c \"import pathlib,shutil; p=pathlib.Path({}).resolve(); assert str(p).startswith('/kaggle/working/') or str(p).startswith('/tmp/'), 'Unsafe path'; shutil.rmtree(p) if p.is_dir() else p.unlink()\"",
                    p_json
                );
                let res = self.term_exec(sess, &py, "default", 20.0).await?;
                if res.exit_code != 0 {
                    return Err(WorkerError::Other(res.output));
                }
                Ok(json!({ "ok": true, "path": remote_path }))
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_rename(
        &self,
        sess: &ActiveSession,
        src: &str,
        dst: &str,
    ) -> std::result::Result<Value, WorkerError> {
        match self
            .post_json(sess, "/fs/rename", json!({ "src": src, "dst": dst }), 30)
            .await
        {
            Ok(v) => Ok(v),
            Err(e) if e.is_404() => {
                let s_j = serde_json::to_string(src).unwrap_or_default();
                let d_j = serde_json::to_string(dst).unwrap_or_default();
                let py = format!(
                    "python3 -c \"import pathlib,shutil; s=pathlib.Path({}).resolve(); d=pathlib.Path({}).resolve(); assert (str(s).startswith('/kaggle/working/') or str(s).startswith('/tmp/')) and (str(d).startswith('/kaggle/working/') or str(d).startswith('/tmp/')); d.parent.mkdir(parents=True,exist_ok=True); shutil.move(str(s),str(d))\"",
                    s_j, d_j
                );
                let res = self.term_exec(sess, &py, "default", 30.0).await?;
                if res.exit_code != 0 {
                    return Err(WorkerError::Other(res.output));
                }
                Ok(json!({ "ok": true, "src": src, "dst": dst }))
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_copy(
        &self,
        sess: &ActiveSession,
        src: &str,
        dst: &str,
    ) -> std::result::Result<Value, WorkerError> {
        match self
            .post_json(sess, "/fs/copy", json!({ "src": src, "dst": dst }), 60)
            .await
        {
            Ok(v) => Ok(v),
            Err(e) if e.is_404() => {
                let s_j = serde_json::to_string(src).unwrap_or_default();
                let d_j = serde_json::to_string(dst).unwrap_or_default();
                let py = format!(
                    "python3 -c \"import pathlib,shutil; s=pathlib.Path({}).resolve(); d=pathlib.Path({}).resolve(); assert str(d).startswith('/kaggle/working/') or str(d).startswith('/tmp/'); shutil.copytree(s,d,dirs_exist_ok=True) if s.is_dir() else (d.parent.mkdir(parents=True,exist_ok=True), shutil.copy2(s,d))\"",
                    s_j, d_j
                );
                let res = self.term_exec(sess, &py, "default", 60.0).await?;
                if res.exit_code != 0 {
                    return Err(WorkerError::Other(res.output));
                }
                Ok(json!({ "ok": true, "src": src, "dst": dst }))
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_du(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
    ) -> std::result::Result<DuResult, WorkerError> {
        match self
            .post_json::<DuResult>(
                sess,
                "/fs/du",
                json!({ "path": remote_path, "max_sec": 3.0 }),
                20,
            )
            .await
        {
            Ok(r) => Ok(r),
            Err(e) if e.is_404() => {
                let res = self
                    .term_exec(
                        sess,
                        &format!("du -sb --max-depth=1 {} 2>/dev/null | sort -nr", sh_quote(remote_path)),
                        "default",
                        20.0,
                    )
                    .await?;
                let mut children = Vec::new();
                for line in res.output.lines() {
                    let mut parts = line.split_whitespace();
                    let (Some(sz_s), Some(p)) = (parts.next(), parts.next()) else {
                        continue;
                    };
                    let Ok(sz) = sz_s.parse::<u64>() else {
                        continue;
                    };
                    if p.trim_end_matches('/') == remote_path.trim_end_matches('/') {
                        continue;
                    }
                    let name = p.rsplit('/').next().unwrap_or(p).to_string();
                    children.push(DuChild {
                        name,
                        path: p.to_string(),
                        is_dir: true,
                        size_bytes: sz,
                        pct: 0.0,
                    });
                }
                let total: u64 = children.iter().map(|c| c.size_bytes).sum();
                let denom = total.max(1) as f64;
                for c in &mut children {
                    c.pct = ((c.size_bytes as f64 / denom) * 1000.0).round() / 10.0;
                }
                children.truncate(100);
                Ok(DuResult {
                    path: remote_path.to_string(),
                    total_bytes: total,
                    partial: false,
                    children,
                })
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_inspect(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
    ) -> std::result::Result<InspectResult, WorkerError> {
        self.post_json(sess, "/fs/inspect", json!({ "path": remote_path }), 25)
            .await
    }

    pub async fn fs_extract(
        &self,
        sess: &ActiveSession,
        src: &str,
        dest_dir: &str,
    ) -> std::result::Result<Value, WorkerError> {
        self.post_json(
            sess,
            "/fs/extract",
            json!({ "src": src, "dest_dir": dest_dir }),
            120,
        )
        .await
    }

    pub async fn fs_archive(
        &self,
        sess: &ActiveSession,
        paths: &[String],
        dest_path: &str,
    ) -> std::result::Result<Value, WorkerError> {
        self.post_json(
            sess,
            "/fs/archive",
            json!({ "paths": paths, "dest_path": dest_path }),
            120,
        )
        .await
    }

    pub async fn fs_find(
        &self,
        sess: &ActiveSession,
        root: &str,
        name_glob: &str,
        content_regex: &str,
    ) -> std::result::Result<FindResult, WorkerError> {
        match self
            .post_json::<FindResult>(
                sess,
                "/fs/find",
                json!({
                    "root": root,
                    "name_glob": name_glob,
                    "content_regex": content_regex,
                    "max_results": 150,
                }),
                25,
            )
            .await
        {
            Ok(r) => Ok(r),
            Err(e) if e.is_404() => {
                let cmd = if !content_regex.is_empty() {
                    format!(
                        "grep -rnI --max-count=1 -- {} {} | head -n 120",
                        sh_quote(content_regex),
                        sh_quote(root)
                    )
                } else {
                    let g = if name_glob.is_empty() { "*" } else { name_glob };
                    format!("find {} -iname {} | head -n 150", sh_quote(root), sh_quote(g))
                };
                let res = self.term_exec(sess, &cmd, "default", 25.0).await?;
                let mut matches = Vec::new();
                for ln in res.output.lines() {
                    let trimmed = ln.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    if !content_regex.is_empty() {
                        let parts: Vec<&str> = trimmed.splitn(3, ':').collect();
                        if parts.len() == 3 {
                            let lno = parts[1].parse::<u64>().unwrap_or(0);
                            matches.push(FindMatch {
                                path: parts[0].to_string(),
                                name: parts[0].rsplit('/').next().unwrap_or(parts[0]).to_string(),
                                is_dir: false,
                                size_bytes: 0,
                                line: lno,
                                snippet: parts[2].chars().take(120).collect(),
                            });
                            continue;
                        }
                    }
                    matches.push(FindMatch {
                        path: trimmed.to_string(),
                        name: trimmed.rsplit('/').next().unwrap_or(trimmed).to_string(),
                        is_dir: false,
                        size_bytes: 0,
                        line: 0,
                        snippet: String::new(),
                    });
                }
                Ok(FindResult {
                    root: root.to_string(),
                    matches,
                    truncated: false,
                })
            }
            Err(e) => Err(e),
        }
    }

    pub async fn fs_publish_dataset(
        &self,
        sess: &ActiveSession,
        source_dir: &str,
        slug: &str,
        title: &str,
        version_notes: &str,
        public: bool,
    ) -> std::result::Result<Value, WorkerError> {
        self.post_json(
            sess,
            "/fs/publish_dataset",
            json!({
                "source_dir": source_dir,
                "slug": slug,
                "title": title,
                "version_notes": version_notes,
                "public": public,
            }),
            180,
        )
        .await
    }

    pub async fn proc_kill(
        &self,
        sess: &ActiveSession,
        pid: i64,
        sig: &str,
    ) -> std::result::Result<Value, WorkerError> {
        if pid <= 1 {
            return Err(WorkerError::Other(format!("Refused signal to PID {}", pid)));
        }
        match self
            .post_json(sess, "/proc/kill", json!({ "pid": pid, "sig": sig }), 15)
            .await
        {
            Ok(v) => Ok(v),
            Err(e) if e.is_404() => {
                let flag = if sig.eq_ignore_ascii_case("SIGKILL") {
                    "-KILL"
                } else {
                    "-TERM"
                };
                self.term_exec(sess, &format!("kill {} {}", flag, pid), "default", 15.0)
                    .await?;
                Ok(json!({ "ok": true, "pid": pid, "sig": sig }))
            }
            Err(e) => Err(e),
        }
    }

    #[allow(dead_code)]
    pub async fn fs_push(
        &self,
        sess: &ActiveSession,
        local_path: &Path,
        remote_dir: &str,
    ) -> Result<(u64, f64)> {
        self.fs_push_with_progress(sess, local_path, remote_dir, DEFAULT_CHUNK_SIZE, None, None)
            .await
    }

    pub async fn fs_push_with_progress(
        &self,
        sess: &ActiveSession,
        local_path: &Path,
        remote_dir: &str,
        chunk_size: usize,
        progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> Result<(u64, f64)> {
        let chunk_sz = chunk_size.max(1024);
        if cancel.as_ref().map(|c| c.is_cancelled()).unwrap_or(false) {
            return Err(WorkerError::Cancelled.into());
        }
        let lp = local_path.to_path_buf();
        let abs = tokio::task::spawn_blocking(move || {
            let abs = std::fs::canonicalize(&lp)
                .with_context(|| format!("Local path not found: {:?}", lp))?;
            if abs.is_file() && is_secret_tar_file(&abs) {
                bail!(
                    "Refused to upload credential file {:?} by default to prevent secret leakage.",
                    abs.file_name().unwrap_or_default()
                );
            }
            Ok::<PathBuf, anyhow::Error>(abs)
        })
        .await??;

        let is_file = abs.is_file();
        if is_file {
            let file_size = std::fs::metadata(&abs)?.len();
            if file_size > chunk_sz as u64 {
                let fname = abs
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("upload.bin")
                    .to_string();
                match self
                    .upload_file_chunked(
                        sess,
                        &abs,
                        file_size,
                        remote_dir,
                        "file",
                        Some(&fname),
                        chunk_sz,
                        progress.as_ref(),
                        cancel.as_ref(),
                    )
                    .await
                {
                    Ok((entries, total_bytes)) => {
                        let kb = (total_bytes as f64 / 1024.0 * 10.0).round() / 10.0;
                        return Ok((entries.max(1), kb));
                    }
                    Err(ChunkUploadErr::FallbackLegacy) => {
                        // Worker doesn't support /fs/upload_chunk (HTTP 404 on chunk 0): fall back below.
                    }
                    Err(ChunkUploadErr::Other(e)) => return Err(e),
                }
            }
            // Small single file or legacy HTTP 404 fallback
            if cancel.as_ref().map(|c| c.is_cancelled()).unwrap_or(false) {
                return Err(WorkerError::Cancelled.into());
            }
            let abs_clone = abs.clone();
            let tar_bytes = tokio::task::spawn_blocking(move || pack_tar_gz(&abs_clone)).await??;
            return self
                .upload_legacy_tar(sess, tar_bytes, remote_dir, progress.as_ref(), cancel.as_ref())
                .await;
        }

        // Directory upload: stream tar.gz to a temp file on disk to avoid giant RAM buffers.
        let temp_tar = make_temp_file_path(&std::env::temp_dir(), "kgsh_push", "tar.gz");
        let _guard = TempFileGuard::new(temp_tar.clone());
        let abs_clone = abs.clone();
        let tar_out = temp_tar.clone();
        let tar_size = tokio::task::spawn_blocking(move || pack_tar_gz_to_file(&abs_clone, &tar_out))
            .await??;

        if tar_size > chunk_sz as u64 {
            match self
                .upload_file_chunked(
                    sess,
                    &temp_tar,
                    tar_size,
                    remote_dir,
                    "tar",
                    None,
                    chunk_sz,
                    progress.as_ref(),
                    cancel.as_ref(),
                )
                .await
            {
                Ok((entries, total_bytes)) => {
                    let kb = (total_bytes as f64 / 1024.0 * 10.0).round() / 10.0;
                    return Ok((entries, kb));
                }
                Err(ChunkUploadErr::FallbackLegacy) => {}
                Err(ChunkUploadErr::Other(e)) => return Err(e),
            }
        }

        if cancel.as_ref().map(|c| c.is_cancelled()).unwrap_or(false) {
            return Err(WorkerError::Cancelled.into());
        }
        let tar_read = temp_tar.clone();
        let tar_bytes = tokio::task::spawn_blocking(move || std::fs::read(&tar_read)).await??;
        self.upload_legacy_tar(sess, tar_bytes, remote_dir, progress.as_ref(), cancel.as_ref())
            .await
    }

    async fn upload_legacy_tar(
        &self,
        sess: &ActiveSession,
        tar_bytes: Vec<u8>,
        remote_dir: &str,
        progress: Option<&ProgressFn>,
        cancel: Option<&CancelToken>,
    ) -> Result<(u64, f64)> {
        let total = tar_bytes.len() as u64;
        if let Some(cb) = progress {
            cb(0, total);
        }
        let kb = (total as f64 / 1024.0 * 10.0).round() / 10.0;
        let (raw, _) = self
            .req_bytes_with_headers(
                sess,
                reqwest::Method::POST,
                "/fs/upload",
                None,
                Some(tar_bytes),
                &[
                    (CONTENT_TYPE.as_str(), "application/gzip"),
                    ("X-Remote-Path", remote_dir),
                ],
                300,
                cancel,
            )
            .await?;
        if let Some(cb) = progress {
            cb(total, total);
        }
        let v: Value = serde_json::from_slice(&raw).unwrap_or_default();
        let count = v
            .get("extracted_entries")
            .and_then(|x| x.as_u64())
            .unwrap_or(0);
        Ok((count, kb))
    }

    #[allow(clippy::too_many_arguments)]
    async fn upload_file_chunked(
        &self,
        sess: &ActiveSession,
        src_file: &Path,
        total_size: u64,
        remote_dir: &str,
        mode: &str,
        filename: Option<&str>,
        chunk_size: usize,
        progress: Option<&ProgressFn>,
        cancel: Option<&CancelToken>,
    ) -> std::result::Result<(u64, u64), ChunkUploadErr> {
        let upload_id = make_transfer_id("up");
        let total_chunks = total_size.div_ceil(chunk_size as u64).max(1);
        let total_chunks_str = total_chunks.to_string();
        let total_size_str = total_size.to_string();

        // Prepare ASCII-safe filename headers per protocol contract (#11 / #15)
        let (fname_ascii, fname_b64) = match filename {
            Some(name) if !name.is_empty() => {
                if name.bytes().all(|b| (0x20..=0x7e).contains(&b)) {
                    (Some(name.to_string()), None)
                } else {
                    (None, Some(b64_encode(name.as_bytes())))
                }
            }
            _ => (None, None),
        };

        if let Some(cb) = progress {
            cb(0, total_size);
        }

        let mut bytes_sent: u64 = 0;
        let mut final_entries: u64 = 0;

        for idx in 0..total_chunks {
            if cancel.map(|c| c.is_cancelled()).unwrap_or(false) {
                return Err(ChunkUploadErr::Other(WorkerError::Cancelled.into()));
            }
            let offset = idx * chunk_size as u64;
            let to_read = (total_size.saturating_sub(offset)).min(chunk_size as u64) as usize;
            let src_clone = src_file.to_path_buf();
            let chunk_bytes = tokio::task::spawn_blocking(move || -> Result<Vec<u8>> {
                use std::io::{Seek, SeekFrom};
                let mut f = std::fs::File::open(&src_clone)?;
                f.seek(SeekFrom::Start(offset))?;
                let mut buf = vec![0u8; to_read];
                let mut filled = 0usize;
                while filled < to_read {
                    let n = f.read(&mut buf[filled..])?;
                    if n == 0 {
                        break;
                    }
                    filled += n;
                }
                buf.truncate(filled);
                Ok(buf)
            })
            .await
            .map_err(|e| ChunkUploadErr::Other(e.into()))?
            .map_err(ChunkUploadErr::Other)?;

            let chunk_sha = sha256_hex(&chunk_bytes);
            let idx_str = idx.to_string();
            let mut hdrs: Vec<(&str, &str)> = vec![
                (CONTENT_TYPE.as_str(), "application/octet-stream"),
                ("X-Upload-Id", &upload_id),
                ("X-Chunk-Index", &idx_str),
                ("X-Total-Chunks", &total_chunks_str),
                ("X-Chunk-Sha256", &chunk_sha),
                ("X-Remote-Path", remote_dir),
                ("X-Upload-Mode", mode),
                ("X-Total-Size", &total_size_str),
            ];
            if let Some(ref f_asc) = fname_ascii {
                hdrs.push(("X-Upload-Filename", f_asc));
            }
            if let Some(ref f_b64) = fname_b64 {
                hdrs.push(("X-Upload-Filename-B64", f_b64));
            }

            let mut last_err: Option<WorkerError> = None;
            let mut resp_bytes: Option<Vec<u8>> = None;
            for attempt in 0..MAX_CHUNK_RETRIES {
                if cancel.map(|c| c.is_cancelled()).unwrap_or(false) {
                    return Err(ChunkUploadErr::Other(WorkerError::Cancelled.into()));
                }
                match self
                    .req_bytes_with_headers(
                        sess,
                        reqwest::Method::POST,
                        "/fs/upload_chunk",
                        None,
                        Some(chunk_bytes.clone()),
                        &hdrs,
                        95,
                        cancel,
                    )
                    .await
                {
                    Ok((body, _)) => {
                        resp_bytes = Some(body);
                        break;
                    }
                    Err(e) if e.is_cancelled() => {
                        return Err(ChunkUploadErr::Other(e.into()));
                    }
                    Err(e) if e.is_404() && idx == 0 => {
                        return Err(ChunkUploadErr::FallbackLegacy);
                    }
                    Err(e) if e.is_retryable_chunk_err() && attempt + 1 < MAX_CHUNK_RETRIES => {
                        last_err = Some(e);
                        let backoff = Duration::from_millis(250 * (attempt as u64 + 1));
                        if let Some(tok) = cancel {
                            tokio::select! {
                                biased;
                                _ = tok.cancelled() => return Err(ChunkUploadErr::Other(WorkerError::Cancelled.into())),
                                _ = tokio::time::sleep(backoff) => {}
                            }
                        } else {
                            tokio::time::sleep(backoff).await;
                        }
                    }
                    Err(e) => {
                        return Err(ChunkUploadErr::Other(e.into()));
                    }
                }
            }

            let Some(body) = resp_bytes else {
                let err = last_err.unwrap_or_else(|| WorkerError::Other("chunk upload failed".into()));
                return Err(ChunkUploadErr::Other(err.into()));
            };

            bytes_sent = bytes_sent.saturating_add(chunk_bytes.len() as u64);
            if let Some(cb) = progress {
                cb(bytes_sent, total_size);
            }

            if idx + 1 == total_chunks {
                let v: Value = serde_json::from_slice(&body).unwrap_or_default();
                final_entries = v
                    .get("extracted_entries")
                    .and_then(|x| x.as_u64())
                    .unwrap_or(if mode == "file" { 1 } else { 0 });
            }
        }

        Ok((final_entries, total_size))
    }

    pub async fn fs_pull(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
        local_dir: &Path,
    ) -> Result<(usize, f64, PathBuf)> {
        self.fs_pull_with_progress(sess, remote_path, local_dir, DEFAULT_CHUNK_SIZE, None, None)
            .await
    }

    pub async fn fs_pull_with_progress(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
        local_dir: &Path,
        chunk_size: usize,
        progress: Option<ProgressFn>,
        cancel: Option<CancelToken>,
    ) -> Result<(usize, f64, PathBuf)> {
        let chunk_sz = chunk_size.max(1024);
        if cancel.as_ref().map(|c| c.is_cancelled()).unwrap_or(false) {
            return Err(WorkerError::Cancelled.into());
        }
        std::fs::create_dir_all(local_dir)?;
        let canonical_dest = std::fs::canonicalize(local_dir)?;

        match self
            .download_range_chunked(
                sess,
                remote_path,
                &canonical_dest,
                local_dir,
                chunk_sz,
                progress.as_ref(),
                cancel.as_ref(),
            )
            .await
        {
            Ok(res) => Ok(res),
            Err(ChunkUploadErr::FallbackLegacy) => {
                if cancel.as_ref().map(|c| c.is_cancelled()).unwrap_or(false) {
                    return Err(WorkerError::Cancelled.into());
                }
                if let Some(ref cb) = progress {
                    cb(0, 0);
                }
                let (raw, _) = self
                    .req_bytes_with_headers(
                        sess,
                        reqwest::Method::POST,
                        "/fs/download",
                        Some(&json!({ "remote_path": remote_path })),
                        None,
                        &[],
                        300,
                        cancel.as_ref(),
                    )
                    .await?;
                let total = raw.len() as u64;
                if let Some(ref cb) = progress {
                    cb(total, total);
                }
                let kb = (total as f64 / 1024.0 * 10.0).round() / 10.0;
                let dest = local_dir.to_path_buf();
                let extracted =
                    tokio::task::spawn_blocking(move || unpack_tar_gz_safe(&raw, &dest)).await??;
                Ok((extracted.len(), kb, local_dir.to_path_buf()))
            }
            Err(ChunkUploadErr::Other(e)) => Err(e),
        }
    }

    async fn release_remote_download(&self, sess: &ActiveSession, download_id: &str) {
        if download_id.is_empty() {
            return;
        }
        let _ = self
            .req_bytes_with_headers(
                sess,
                reqwest::Method::POST,
                "/fs/download_range",
                Some(&json!({ "download_id": download_id, "release": true })),
                None,
                &[],
                10,
                None,
            )
            .await;
    }

    #[allow(clippy::too_many_arguments)]
    async fn download_range_chunked(
        &self,
        sess: &ActiveSession,
        remote_path: &str,
        canonical_dest: &Path,
        local_dir: &Path,
        chunk_size: usize,
        progress: Option<&ProgressFn>,
        cancel: Option<&CancelToken>,
    ) -> std::result::Result<(usize, f64, PathBuf), ChunkUploadErr> {
        let part_path = make_temp_file_path(canonical_dest, ".kgsh_dl", "part");
        let mut part_guard = TempFileGuard::new(part_path.clone());
        let mut out_file = std::fs::File::create(&part_path)
            .map_err(|e| ChunkUploadErr::Other(e.into()))?;

        let mut offset: u64 = 0;
        let mut expected_total: Option<u64> = None;
        let mut mode = String::new();
        let mut safe_filename = String::new();
        let mut download_id = String::new();

        let res: std::result::Result<(usize, f64, PathBuf), ChunkUploadErr> = async {
            loop {
                if cancel.map(|c| c.is_cancelled()).unwrap_or(false) {
                    return Err(ChunkUploadErr::Other(WorkerError::Cancelled.into()));
                }

                let mut chunk_result: Option<(Vec<u8>, reqwest::header::HeaderMap)> = None;
                let mut last_err: Option<WorkerError> = None;

                for attempt in 0..MAX_CHUNK_RETRIES {
                    if cancel.map(|c| c.is_cancelled()).unwrap_or(false) {
                        return Err(ChunkUploadErr::Other(WorkerError::Cancelled.into()));
                    }
                    let req_body = json!({
                        "remote_path": remote_path,
                        "offset": offset,
                        "length": chunk_size,
                        "download_id": download_id,
                        "release": false,
                    });
                    match self
                        .req_bytes_with_headers(
                            sess,
                            reqwest::Method::POST,
                            "/fs/download_range",
                            Some(&req_body),
                            None,
                            &[("Accept-Encoding", "identity")],
                            95,
                            cancel,
                        )
                        .await
                    {
                        Ok((bytes, headers)) => {
                            let expected_sha = headers
                                .get("x-chunk-sha256")
                                .and_then(|v| v.to_str().ok())
                                .map(|s| s.trim())
                                .filter(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()));
                            let Some(expected_sha) = expected_sha else {
                                last_err = Some(WorkerError::Other(format!(
                                    "Missing or invalid X-Chunk-Sha256 header at offset {}",
                                    offset
                                )));
                                if attempt + 1 < MAX_CHUNK_RETRIES {
                                    let backoff = Duration::from_millis(200 * (attempt as u64 + 1));
                                    if let Some(tok) = cancel {
                                        tokio::select! {
                                            biased;
                                            _ = tok.cancelled() => return Err(ChunkUploadErr::Other(WorkerError::Cancelled.into())),
                                            _ = tokio::time::sleep(backoff) => {}
                                        }
                                    } else {
                                        tokio::time::sleep(backoff).await;
                                    }
                                    continue;
                                }
                                return Err(ChunkUploadErr::Other(
                                    last_err.take().unwrap().into(),
                                ));
                            };
                            let actual_sha = sha256_hex(&bytes);
                            if !actual_sha.eq_ignore_ascii_case(expected_sha) {
                                last_err = Some(WorkerError::Other(format!(
                                    "Chunk checksum mismatch at offset {} (expected {}, got {})",
                                    offset, expected_sha, actual_sha
                                )));
                                if attempt + 1 < MAX_CHUNK_RETRIES {
                                    let backoff = Duration::from_millis(200 * (attempt as u64 + 1));
                                    if let Some(tok) = cancel {
                                        tokio::select! {
                                            biased;
                                            _ = tok.cancelled() => return Err(ChunkUploadErr::Other(WorkerError::Cancelled.into())),
                                            _ = tokio::time::sleep(backoff) => {}
                                        }
                                    } else {
                                        tokio::time::sleep(backoff).await;
                                    }
                                    continue;
                                }
                                return Err(ChunkUploadErr::Other(
                                    last_err.take().unwrap().into(),
                                ));
                            }
                            chunk_result = Some((bytes, headers));
                            break;
                        }
                        Err(e) if e.is_cancelled() => {
                            return Err(ChunkUploadErr::Other(e.into()));
                        }
                        Err(e) if e.is_legacy_download_404() && offset == 0 => {
                            return Err(ChunkUploadErr::FallbackLegacy);
                        }
                        Err(e) if e.is_retryable_chunk_err() && attempt + 1 < MAX_CHUNK_RETRIES => {
                            last_err = Some(e);
                            let backoff = Duration::from_millis(250 * (attempt as u64 + 1));
                            if let Some(tok) = cancel {
                                tokio::select! {
                                    biased;
                                    _ = tok.cancelled() => return Err(ChunkUploadErr::Other(WorkerError::Cancelled.into())),
                                    _ = tokio::time::sleep(backoff) => {}
                                }
                            } else {
                                tokio::time::sleep(backoff).await;
                            }
                        }
                        Err(e) => {
                            return Err(ChunkUploadErr::Other(e.into()));
                        }
                    }
                }

                let Some((bytes, headers)) = chunk_result else {
                    let err = last_err
                        .unwrap_or_else(|| WorkerError::Other("chunk download failed".into()));
                    return Err(ChunkUploadErr::Other(err.into()));
                };

                if let Some(ts) = headers
                    .get("x-total-size")
                    .and_then(|v| v.to_str().ok())
                    .and_then(|s| s.trim().parse::<u64>().ok())
                {
                    if let Some(prev) = expected_total {
                        if ts != prev {
                            return Err(ChunkUploadErr::Other(anyhow::anyhow!(
                                "Remote file size changed mid-download (expected {} bytes, got {} bytes)",
                                prev,
                                ts
                            )));
                        }
                    } else {
                        expected_total = Some(ts);
                    }
                }
                let total_size = expected_total.unwrap_or(0);
                if download_id.is_empty() {
                    if let Some(did) = headers
                        .get("x-download-id")
                        .and_then(|v| v.to_str().ok())
                        .map(|s| s.trim())
                        .filter(|s| !s.is_empty())
                    {
                        download_id = did.to_string();
                    }
                }
                if mode.is_empty() {
                    mode = headers
                        .get("x-mode")
                        .and_then(|v| v.to_str().ok())
                        .map(|s| s.trim().to_ascii_lowercase())
                        .filter(|s| !s.is_empty())
                        .unwrap_or_else(|| "tar".to_string());
                    if mode == "file" {
                        let raw_fname = headers
                            .get("x-filename")
                            .and_then(|v| v.to_str().ok())
                            .map(|s| s.trim())
                            .filter(|s| !s.is_empty())
                            .map(|s| s.to_string())
                            .unwrap_or_else(|| {
                                remote_path
                                    .trim_end_matches('/')
                                    .rsplit('/')
                                    .next()
                                    .unwrap_or("download.bin")
                                    .to_string()
                            });
                        safe_filename = decode_and_validate_filename(&raw_fname)
                            .map_err(ChunkUploadErr::Other)?;
                        ensure_no_symlink_components(canonical_dest, Path::new(&safe_filename))
                            .map_err(ChunkUploadErr::Other)?;
                    }
                }

                let is_eof = headers
                    .get("x-eof")
                    .and_then(|v| v.to_str().ok())
                    .map(|s| s.trim().eq_ignore_ascii_case("true"))
                    .unwrap_or(false);

                if !bytes.is_empty() {
                    out_file
                        .write_all(&bytes)
                        .map_err(|e| ChunkUploadErr::Other(e.into()))?;
                    offset = offset.saturating_add(bytes.len() as u64);
                }

                if let Some(cb) = progress {
                    cb(offset, total_size.max(offset));
                }

                if is_eof || (total_size > 0 && offset >= total_size) {
                    break;
                }
                if bytes.is_empty() {
                    return Err(ChunkUploadErr::Other(anyhow::anyhow!(
                        "Unexpected empty non-EOF chunk from /fs/download_range at offset {}",
                        offset
                    )));
                }
            }

            out_file
                .flush()
                .map_err(|e| ChunkUploadErr::Other(e.into()))?;
            let _ = out_file.sync_data();
            drop(out_file);

            if let Some(exp) = expected_total {
                if offset != exp {
                    return Err(ChunkUploadErr::Other(anyhow::anyhow!(
                        "Incomplete download: expected {} bytes, received {} bytes",
                        exp,
                        offset
                    )));
                }
            }

            let kb = (offset as f64 / 1024.0 * 10.0).round() / 10.0;
            if mode == "file" {
                let final_path =
                    ensure_no_symlink_components(canonical_dest, Path::new(&safe_filename))
                        .map_err(ChunkUploadErr::Other)?;
                if let Ok(meta) = std::fs::symlink_metadata(&final_path) {
                    if meta.file_type().is_symlink() || meta.is_dir() {
                        return Err(ChunkUploadErr::Other(anyhow::anyhow!(
                            "Refused to overwrite non-regular destination {:?}",
                            final_path
                        )));
                    }
                }
                if let Err(err) = std::fs::rename(&part_path, &final_path) {
                    // Windows `fs::rename` fails when destination file already exists.
                    if final_path.is_file() {
                        std::fs::remove_file(&final_path)
                            .map_err(|e| ChunkUploadErr::Other(e.into()))?;
                        std::fs::rename(&part_path, &final_path)
                            .map_err(|e| ChunkUploadErr::Other(e.into()))?;
                    } else {
                        return Err(ChunkUploadErr::Other(err.into()));
                    }
                }
                part_guard.keep();
                Ok((1, kb, local_dir.to_path_buf()))
            } else {
                let part_clone = part_path.clone();
                let dest_clone = local_dir.to_path_buf();
                let extracted = tokio::task::spawn_blocking(move || {
                    unpack_tar_gz_file_safe(&part_clone, &dest_clone)
                })
                .await
                .map_err(|e| ChunkUploadErr::Other(e.into()))?
                .map_err(ChunkUploadErr::Other)?;
                Ok((extracted.len(), kb, local_dir.to_path_buf()))
            }
        }
        .await;

        if !download_id.is_empty() {
            self.release_remote_download(sess, &download_id).await;
        }
        res
    }
}

enum ChunkUploadErr {
    FallbackLegacy,
    Other(anyhow::Error),
}

struct TempFileGuard {
    path: PathBuf,
    armed: bool,
}

impl TempFileGuard {
    fn new(path: PathBuf) -> Self {
        Self { path, armed: true }
    }
    fn keep(&mut self) {
        self.armed = false;
    }
}

impl Drop for TempFileGuard {
    fn drop(&mut self) {
        if self.armed {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

fn make_transfer_id(prefix: &str) -> String {
    let ns = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let seq = IDEM_SEQ.fetch_add(1, Ordering::Relaxed);
    format!("{}_{:x}_{:016x}_{:04x}", prefix, std::process::id(), ns as u64, seq & 0xffff)
}

fn make_temp_file_path(dir: &Path, prefix: &str, ext: &str) -> PathBuf {
    let id = make_transfer_id(prefix);
    dir.join(format!("{}.{}", id, ext))
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

/// Percent-decode `X-Filename` (UTF-8) and strictly verify it is a single safe basename.
pub fn decode_and_validate_filename(raw: &str) -> Result<String> {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            if i + 2 >= bytes.len() {
                bail!("Malformed percent-encoding in X-Filename: {:?}", raw);
            }
            let hi = hex_val(bytes[i + 1])
                .ok_or_else(|| anyhow::anyhow!("Invalid hex escape in X-Filename: {:?}", raw))?;
            let lo = hex_val(bytes[i + 2])
                .ok_or_else(|| anyhow::anyhow!("Invalid hex escape in X-Filename: {:?}", raw))?;
            out.push((hi << 4) | lo);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    let decoded = String::from_utf8(out)
        .map_err(|_| anyhow::anyhow!("Non-UTF-8 X-Filename header: {:?}", raw))?;
    if decoded.is_empty()
        || decoded == "."
        || decoded == ".."
        || decoded.chars().any(|c| matches!(c, '/' | '\\' | ':' | '\0') || c.is_control())
    {
        bail!("Rejected unsafe filename from worker: {:?}", decoded);
    }
    let comps: Vec<Component> = Path::new(&decoded).components().collect();
    if comps.len() != 1 || !matches!(comps[0], Component::Normal(_)) {
        bail!("Rejected non-basename filename from worker: {:?}", decoded);
    }
    Ok(decoded)
}

/// Pure-Rust FIPS 180-4 SHA-256 returning 64 lowercase hex chars.
pub fn sha256_hex(data: &[u8]) -> String {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];

    let process_block = |h: &mut [u32; 8], block: &[u8]| {
        let mut w = [0u32; 64];
        for (i, word) in w.iter_mut().enumerate().take(16) {
            let j = i * 4;
            *word = u32::from_be_bytes([block[j], block[j + 1], block[j + 2], block[j + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = *h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    };

    let (blocks, rem) = data.as_chunks::<64>();
    for blk in blocks {
        process_block(&mut h, blk);
    }
    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut tail = [0u8; 128];
    tail[..rem.len()].copy_from_slice(rem);
    tail[rem.len()] = 0x80;
    let total_tail = if rem.len() < 56 { 64 } else { 128 };
    tail[total_tail - 8..total_tail].copy_from_slice(&bit_len.to_be_bytes());
    process_block(&mut h, &tail[..64]);
    if total_tail == 128 {
        process_block(&mut h, &tail[64..128]);
    }

    let mut out = String::with_capacity(64);
    for word in h {
        use std::fmt::Write as _;
        let _ = write!(out, "{:08x}", word);
    }
    out
}

pub fn is_secret_tar_file(path: &Path) -> bool {
    let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
        return false;
    };
    let low = name.to_ascii_lowercase();
    if matches!(low.as_str(), ".env.example" | ".env.sample" | ".env.template") {
        return false;
    }
    if matches!(
        low.as_str(),
        ".env" | "kaggle.json" | "access_token" | ".netrc" | "id_rsa" | "id_ed25519"
    ) {
        return true;
    }
    if low.starts_with(".env.") {
        return true;
    }
    if [".pem", ".key", ".p12", ".pfx"]
        .iter()
        .any(|suf| low.ends_with(suf))
    {
        return true;
    }
    false
}

fn should_skip_tar(path: &Path) -> bool {
    let ignore_dirs: HashSet<&str> = [
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        ".kaggle_mcp",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "kaggle_pull",
        "kaggle_outputs",
        "kaggle_downloads",
        "wandb",
        "target",
    ]
    .into_iter()
    .collect();
    if let Some(name) = path.file_name().and_then(|n| n.to_str()) {
        if ignore_dirs.contains(name) {
            return true;
        }
        if name.ends_with(".pyc") || name.ends_with(".pyo") {
            return true;
        }
    }
    is_secret_tar_file(path)
}

fn write_tar_gz_into<W: std::io::Write>(local_path: &Path, writer: W) -> Result<()> {
    let abs = std::fs::canonicalize(local_path)
        .with_context(|| format!("Local path not found: {:?}", local_path))?;
    if abs.is_file() && is_secret_tar_file(&abs) {
        bail!(
            "Refused to upload credential file {:?} by default to prevent secret leakage.",
            abs.file_name().unwrap_or_default()
        );
    }
    let enc = GzEncoder::new(writer, Compression::fast());
    let mut tar = Builder::new(enc);
    let top_name = abs
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("upload");
    if abs.is_file() {
        tar.append_path_with_name(&abs, top_name)?;
    } else {
        fn walk_dir<W2: std::io::Write>(
            tar: &mut Builder<W2>,
            root: &Path,
            cur: &Path,
            base_arc: &str,
        ) -> Result<()> {
            for entry in std::fs::read_dir(cur)? {
                let entry = entry?;
                let ft = entry.file_type()?;
                if ft.is_symlink() {
                    continue;
                }
                let p = entry.path();
                if should_skip_tar(&p) {
                    continue;
                }
                let rel = p.strip_prefix(root)?;
                let arc = Path::new(base_arc)
                    .join(rel)
                    .to_string_lossy()
                    .replace('\\', "/");
                if ft.is_dir() {
                    tar.append_dir(&arc, &p)?;
                    walk_dir(tar, root, &p, base_arc)?;
                } else if ft.is_file() {
                    tar.append_path_with_name(&p, &arc)?;
                }
            }
            Ok(())
        }
        tar.append_dir(top_name, &abs)?;
        walk_dir(&mut tar, &abs, &abs, top_name)?;
    }
    let enc = tar.into_inner()?;
    enc.finish()?;
    Ok(())
}

pub fn pack_tar_gz(local_path: &Path) -> Result<Vec<u8>> {
    let mut buf = Vec::new();
    write_tar_gz_into(local_path, &mut buf)?;
    Ok(buf)
}

pub fn pack_tar_gz_to_file(local_path: &Path, out_path: &Path) -> Result<u64> {
    let file = std::fs::File::create(out_path)?;
    let mut bw = std::io::BufWriter::new(file);
    write_tar_gz_into(local_path, &mut bw)?;
    bw.flush()?;
    Ok(std::fs::metadata(out_path)?.len())
}

fn ensure_no_symlink_components(canonical_dest: &Path, rel: &Path) -> Result<PathBuf> {
    let mut cur = canonical_dest.to_path_buf();
    let comps: Vec<Component> = rel.components().collect();
    for (idx, comp) in comps.iter().enumerate() {
        match comp {
            Component::Normal(part) => {
                cur.push(part);
                if let Ok(meta) = std::fs::symlink_metadata(&cur) {
                    if meta.file_type().is_symlink() {
                        bail!("Blocked extraction through existing symlink: {:?}", cur);
                    }
                } else if idx + 1 < comps.len() {
                    // Parent dir doesn't exist yet; safe to create later
                }
            }
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                bail!("Blocked path traversal in tar archive: {:?}", rel);
            }
        }
    }
    Ok(cur)
}

pub fn unpack_tar_gz_safe(tar_bytes: &[u8], dest_dir: &Path) -> Result<Vec<String>> {
    unpack_tar_gz_safe_with_limit(tar_bytes, dest_dir, MAX_TAR_EXTRACT_BYTES)
}

pub fn unpack_tar_gz_file_safe(tar_path: &Path, dest_dir: &Path) -> Result<Vec<String>> {
    let file = std::fs::File::open(tar_path)?;
    unpack_tar_gz_reader_with_limit(
        std::io::BufReader::new(file),
        dest_dir,
        MAX_STREAM_TAR_EXTRACT_BYTES,
    )
}

pub fn unpack_tar_gz_safe_with_limit(
    tar_bytes: &[u8],
    dest_dir: &Path,
    max_bytes: u64,
) -> Result<Vec<String>> {
    unpack_tar_gz_reader_with_limit(Cursor::new(tar_bytes), dest_dir, max_bytes)
}

fn unpack_tar_gz_reader_with_limit<R: Read>(
    reader: R,
    dest_dir: &Path,
    max_bytes: u64,
) -> Result<Vec<String>> {
    std::fs::create_dir_all(dest_dir)?;
    let canonical_dest = std::fs::canonicalize(dest_dir)?;
    let dec = GzDecoder::new(reader);
    let mut archive = Archive::new(dec);
    let mut extracted = Vec::new();
    let mut total_written: u64 = 0;

    for entry in archive.entries()? {
        let mut entry = entry?;
        let etype = entry.header().entry_type();
        if etype == EntryType::Symlink || etype == EntryType::Link {
            continue;
        }
        let rel = entry.path()?.into_owned();
        if rel.is_absolute()
            || rel
                .components()
                .any(|c| matches!(c, Component::ParentDir | Component::RootDir | Component::Prefix(_)))
        {
            bail!("Blocked path traversal in tar archive: {:?}", rel);
        }
        let out_path = ensure_no_symlink_components(&canonical_dest, &rel)?;
        if etype == EntryType::Directory {
            std::fs::create_dir_all(&out_path)?;
        } else if etype == EntryType::Regular {
            let remaining = max_bytes.saturating_sub(total_written);
            if entry.size() > remaining {
                bail!(
                    "Archive exceeds maximum safe extraction limit ({} bytes)",
                    max_bytes
                );
            }
            if let Some(parent) = out_path.parent() {
                std::fs::create_dir_all(parent)?;
            }
            let mut out_file = std::fs::File::create(&out_path)?;
            let mut limited = (&mut entry).take(remaining.saturating_add(1));
            let written = std::io::copy(&mut limited, &mut out_file)?;
            total_written = total_written.saturating_add(written);
            if total_written > max_bytes {
                drop(out_file);
                let _ = std::fs::remove_file(&out_path);
                bail!(
                    "Archive exceeds maximum safe extraction limit ({} bytes)",
                    max_bytes
                );
            }
        }
        extracted.push(rel.to_string_lossy().replace('\\', "/"));
    }
    Ok(extracted)
}

fn sh_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

pub fn b64_encode(input: &[u8]) -> String {
    const TBL: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(TBL[((n >> 18) & 63) as usize] as char);
        out.push(TBL[((n >> 12) & 63) as usize] as char);
        out.push(if chunk.len() > 1 {
            TBL[((n >> 6) & 63) as usize] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            TBL[(n & 63) as usize] as char
        } else {
            '='
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_summarize_cloudflare_530_html() {
        let html = "<!doctype html><html><head><title>Cloudflare Tunnel error | demo.trycloudflare.com</title></head></html>";
        let msg = summarize_http_error("1", 530, html);
        assert!(msg.contains("slot=1"));
        assert!(msg.contains("HTTP 530"));
        assert!(!msg.contains("<!doctype"));
    }

    #[test]
    fn test_unpack_blocks_path_traversal_and_roundtrips() {
        let dir = std::env::temp_dir().join(format!("kgsh_tar_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        let src_file = dir.join("hello.txt");
        std::fs::write(&src_file, b"hello rust").unwrap();
        let tar_gz = pack_tar_gz(&src_file).unwrap();
        let out_dir = dir.join("out");
        let files = unpack_tar_gz_safe(&tar_gz, &out_dir).unwrap();
        assert_eq!(files, vec!["hello.txt"]);
        assert_eq!(std::fs::read_to_string(out_dir.join("hello.txt")).unwrap(), "hello rust");

        // Build malicious tar containing `../evil.txt`
        let mut evil_buf = Vec::new();
        {
            let enc = GzEncoder::new(&mut evil_buf, Compression::default());
            let mut tar = Builder::new(enc);
            let mut hdr = tar::Header::new_gnu();
            let data = b"pwn";
            hdr.set_size(data.len() as u64);
            hdr.set_mode(0o644);
            hdr.set_cksum();
            let _ = hdr.set_path("../evil.txt");
            // Bypass Builder::append_data path restriction using raw header write
            let _ = tar.append_link(&mut hdr, "../evil.txt", "target");
            tar.finish().unwrap();
        }
        // Raw gnu tar with `../evil.txt` regular file
        let mut bad_tar = Vec::new();
        {
            let enc = GzEncoder::new(&mut bad_tar, Compression::default());
            let mut tar = Builder::new(enc);
            let mut hdr = tar::Header::new_gnu();
            let path_bytes = b"../evil.txt";
            let raw = hdr.as_mut_bytes();
            raw[..path_bytes.len()].copy_from_slice(path_bytes);
            hdr.set_entry_type(EntryType::Regular);
            hdr.set_size(3);
            hdr.set_mode(0o644);
            hdr.set_cksum();
            tar.append(&hdr, &b"bad"[..]).unwrap();
            let enc = tar.into_inner().unwrap();
            enc.finish().unwrap();
        }
        assert!(unpack_tar_gz_safe(&bad_tar, &dir.join("out2")).is_err());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_pack_tar_gz_filters_secrets_and_unpack_enforces_size_limit() {
        let dir = std::env::temp_dir().join(format!("kgsh_sec_tar_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let proj = dir.join("proj");
        std::fs::create_dir_all(proj.join("kaggle_pull")).unwrap();
        std::fs::write(proj.join("train.py"), b"print(1)\n").unwrap();
        std::fs::write(proj.join(".env"), b"KAGGLE_API_TOKEN=secret\n").unwrap();
        std::fs::write(proj.join(".env.prod"), b"HF_TOKEN=secret\n").unwrap();
        std::fs::write(proj.join(".env.example"), b"KAGGLE_API_TOKEN=\n").unwrap();
        std::fs::write(proj.join("kaggle.json"), b"{}").unwrap();
        std::fs::write(proj.join("priv.pem"), b"KEY").unwrap();
        std::fs::write(proj.join("kaggle_pull").join("old.bin"), b"123456").unwrap();

        // Standalone secret file upload refused
        assert!(pack_tar_gz(&proj.join(".env")).is_err());

        let archive = pack_tar_gz(&proj).unwrap();
        let out = dir.join("extracted");
        unpack_tar_gz_safe(&archive, &out).unwrap();
        assert!(out.join("proj").join("train.py").is_file());
        assert!(out.join("proj").join(".env.example").is_file());
        assert!(!out.join("proj").join(".env").exists());
        assert!(!out.join("proj").join(".env.prod").exists());
        assert!(!out.join("proj").join("kaggle.json").exists());
        assert!(!out.join("proj").join("priv.pem").exists());
        assert!(!out.join("proj").join("kaggle_pull").exists());

        // Tar Bomb size ceiling enforced
        let big_src = dir.join("big.bin");
        std::fs::write(&big_src, vec![b'X'; 1024]).unwrap();
        let big_tar = pack_tar_gz(&big_src).unwrap();
        assert!(unpack_tar_gz_safe_with_limit(&big_tar, &dir.join("bomb"), 128).is_err());

        // HTTP 524 Cloudflare timeout summarized cleanly
        let msg524 = summarize_http_error("1", 524, "<html>524 A Timeout Occurred</html>");
        assert!(msg524.contains("HTTP 524"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_sha256_nist_vectors_and_redact_proxy_url() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );

        let leaked = "Connect https://kkb-production.jupyter-proxy.kaggle.net/k/1234567/super_secret_token/proxy/8765/monitor?token=abc123 failed";
        let scrubbed = redact_proxy_url(leaked);
        assert!(!scrubbed.contains("super_secret_token"));
        assert!(!scrubbed.contains("abc123"));
        assert!(scrubbed.contains("/k/1234567/***/proxy/8765/monitor?token=***"));

        // Preserves closing quotes in JSON error payloads
        let json_leaked = r#"{"url":"https://kkb.kaggle.net/k/abc12/my_tok/proxy?token=qs_tok"}"#;
        let json_scrubbed = redact_proxy_url(json_leaked);
        assert_eq!(
            json_scrubbed,
            r#"{"url":"https://kkb.kaggle.net/k/abc12/***/proxy?token=***"}"#
        );
    }

    #[test]
    fn test_decode_and_validate_filename_blocks_traversal() {
        assert_eq!(decode_and_validate_filename("model_v1.pt").unwrap(), "model_v1.pt");
        assert_eq!(
            decode_and_validate_filename("b%C3%A1o_c%C3%A1o.csv").unwrap(),
            "báo_cáo.csv"
        );
        for bad in [
            "",
            ".",
            "..",
            "../evil.txt",
            "..%2Fevil.txt",
            "sub/file.txt",
            "sub\\file.txt",
            "C:evil.txt",
            "a%00b.txt",
            "bad%ZZ.txt",
        ] {
            assert!(
                decode_and_validate_filename(bad).is_err(),
                "expected filename {:?} to be rejected",
                bad
            );
        }
    }

    #[tokio::test]
    async fn test_chunked_push_pull_non_ascii_404_fallback_and_cancel() {
        use std::sync::Mutex as StdMutex;
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpListener;

        #[derive(Default)]
        struct ServerState {
            legacy_404: bool,
            received_chunks: Vec<(usize, String, Vec<u8>)>,
            received_filename_b64: Option<String>,
            legacy_upload_bytes: Vec<u8>,
            released_download_ids: Vec<String>,
            download_delay_ms: u64,
            download_mode: String,
            download_payload: Vec<u8>,
            download_filename: String,
        }

        let state = Arc::new(StdMutex::new(ServerState::default()));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let st_srv = Arc::clone(&state);

        let server_task = tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    break;
                };
                let st = Arc::clone(&st_srv);
                tokio::spawn(async move {
                    let mut buf = Vec::new();
                    let mut tmp = [0u8; 4096];
                    let header_end;
                    loop {
                        let n = match sock.read(&mut tmp).await {
                            Ok(0) | Err(_) => return,
                            Ok(n) => n,
                        };
                        buf.extend_from_slice(&tmp[..n]);
                        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                            header_end = pos + 4;
                            break;
                        }
                    }
                    let hdr_str = String::from_utf8_lossy(&buf[..header_end]).to_string();
                    let mut lines = hdr_str.lines();
                    let req_line = lines.next().unwrap_or("");
                    let path = req_line.split_whitespace().nth(1).unwrap_or("/");
                    let mut hdrs = BTreeMap::new();
                    let mut content_len = 0usize;
                    for ln in lines {
                        if let Some((k, v)) = ln.split_once(':') {
                            let kl = k.trim().to_ascii_lowercase();
                            let vv = v.trim().to_string();
                            if kl == "content-length" {
                                content_len = vv.parse().unwrap_or(0);
                            }
                            hdrs.insert(kl, vv);
                        }
                    }
                    while buf.len() < header_end + content_len {
                        let n = match sock.read(&mut tmp).await {
                            Ok(0) | Err(_) => return,
                            Ok(n) => n,
                        };
                        buf.extend_from_slice(&tmp[..n]);
                    }
                    let body = buf[header_end..header_end + content_len].to_vec();

                    let (status_line, extra_hdrs, resp_body): (&str, Vec<(String, String)>, Vec<u8>) =
                        match path {
                            "/fs/upload_chunk" => {
                                let mut s = st.lock().unwrap();
                                if s.legacy_404 {
                                    ("HTTP/1.1 404 Not Found", vec![], b"{\"error\":\"not found\"}".to_vec())
                                } else {
                                    let idx: usize = hdrs.get("x-chunk-index").and_then(|v| v.parse().ok()).unwrap_or(0);
                                    let total: usize = hdrs.get("x-total-chunks").and_then(|v| v.parse().ok()).unwrap_or(1);
                                    let sha = hdrs.get("x-chunk-sha256").cloned().unwrap_or_default();
                                    assert_eq!(sha, sha256_hex(&body));
                                    if let Some(b64) = hdrs.get("x-upload-filename-b64") {
                                        s.received_filename_b64 = Some(b64.clone());
                                    }
                                    s.received_chunks.push((idx, sha, body));
                                    let completed = idx + 1 == total;
                                    let j = json!({
                                        "ok": true,
                                        "completed": completed,
                                        "extracted_entries": 1
                                    });
                                    (
                                        "HTTP/1.1 200 OK",
                                        vec![("Content-Type".into(), "application/json".into())],
                                        serde_json::to_vec(&j).unwrap(),
                                    )
                                }
                            }
                            "/fs/upload" => {
                                let mut s = st.lock().unwrap();
                                s.legacy_upload_bytes = body;
                                (
                                    "HTTP/1.1 200 OK",
                                    vec![("Content-Type".into(), "application/json".into())],
                                    b"{\"ok\":true,\"extracted_entries\":1}".to_vec(),
                                )
                            }
                            "/fs/download_range" => {
                                let req_j: Value = serde_json::from_slice(&body).unwrap_or_default();
                                if req_j.get("release").and_then(|v| v.as_bool()).unwrap_or(false) {
                                    let did = req_j.get("download_id").and_then(|v| v.as_str()).unwrap_or("").to_string();
                                    st.lock().unwrap().released_download_ids.push(did);
                                    (
                                        "HTTP/1.1 200 OK",
                                        vec![("Content-Type".into(), "application/json".into())],
                                        b"{\"ok\":true}".to_vec(),
                                    )
                                } else {
                                    let (legacy, delay, mode, payload, fname) = {
                                        let s = st.lock().unwrap();
                                        (
                                            s.legacy_404,
                                            s.download_delay_ms,
                                            s.download_mode.clone(),
                                            s.download_payload.clone(),
                                            s.download_filename.clone(),
                                        )
                                    };
                                    if delay > 0 {
                                        tokio::time::sleep(Duration::from_millis(delay)).await;
                                    }
                                    if legacy {
                                        ("HTTP/1.1 404 Not Found", vec![], b"{\"error\":\"not found\"}".to_vec())
                                    } else {
                                        let off = req_j.get("offset").and_then(|v| v.as_u64()).unwrap_or(0) as usize;
                                        let len = req_j.get("length").and_then(|v| v.as_u64()).unwrap_or(4096) as usize;
                                        let end = (off + len).min(payload.len());
                                        let slice = if off < payload.len() { payload[off..end].to_vec() } else { Vec::new() };
                                        let eof = end >= payload.len();
                                        let mut h = vec![
                                            ("Content-Type".into(), "application/octet-stream".into()),
                                            ("X-Total-Size".into(), payload.len().to_string()),
                                            ("X-Chunk-Sha256".into(), sha256_hex(&slice)),
                                            ("X-EOF".into(), if eof { "true".into() } else { "false".into() }),
                                            ("X-Mode".into(), mode.clone()),
                                        ];
                                        if mode == "file" {
                                            h.push(("X-Filename".into(), fname));
                                        } else {
                                            h.push(("X-Download-Id".into(), "dl_test_12345678".into()));
                                        }
                                        ("HTTP/1.1 200 OK", h, slice)
                                    }
                                }
                            }
                            "/fs/download" => {
                                let payload = st.lock().unwrap().download_payload.clone();
                                (
                                    "HTTP/1.1 200 OK",
                                    vec![("Content-Type".into(), "application/gzip".into())],
                                    payload,
                                )
                            }
                            _ => ("HTTP/1.1 404 Not Found", vec![], Vec::new()),
                        };

                    let mut resp_raw = format!(
                        "{}\r\nContent-Length: {}\r\nConnection: close\r\n",
                        status_line,
                        resp_body.len()
                    );
                    for (k, v) in extra_hdrs {
                        resp_raw.push_str(&format!("{}: {}\r\n", k, v));
                    }
                    resp_raw.push_str("\r\n");
                    let _ = sock.write_all(resp_raw.as_bytes()).await;
                    let _ = sock.write_all(&resp_body).await;
                });
            }
        });

        let sess = ActiveSession {
            session_id: "s1".into(),
            worker_token: "tok".into(),
            tunnel_url: format!("http://{}", addr),
            slot: "1".into(),
            mode: "live".into(),
            ..Default::default()
        };
        let client = WorkerHttpClient::new();
        let dir = std::env::temp_dir().join(format!("kgsh_chunk_io_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        // 1. Chunked single-file upload with Vietnamese non-ASCII filename + progress callback
        let vi_file = dir.join("dữ_liệu.bin");
        let payload: Vec<u8> = (0..10_000u32).map(|i| (i % 251) as u8).collect();
        std::fs::write(&vi_file, &payload).unwrap();
        let prog_events = Arc::new(StdMutex::new(Vec::<(u64, u64)>::new()));
        let pe = Arc::clone(&prog_events);
        let cb: ProgressFn = Arc::new(move |done, total| pe.lock().unwrap().push((done, total)));

        let (cnt, _kb) = client
            .fs_push_with_progress(&sess, &vi_file, "/kaggle/working", 4096, Some(cb), None)
            .await
            .unwrap();
        assert_eq!(cnt, 1);
        {
            let s = state.lock().unwrap();
            assert_eq!(s.received_chunks.len(), 3); // 4096 + 4096 + 1808
            assert_eq!(
                s.received_filename_b64.as_deref(),
                Some(b64_encode("dữ_liệu.bin".as_bytes()).as_str())
            );
            let reassembled: Vec<u8> = s.received_chunks.iter().flat_map(|(_, _, b)| b.clone()).collect();
            assert_eq!(reassembled, payload);
        }
        assert_eq!(prog_events.lock().unwrap().last(), Some(&(10_000, 10_000)));

        // 2. Secret file larger than chunk_size is STILL refused on chunked push
        let secret_env = dir.join(".env");
        std::fs::write(&secret_env, vec![b'A'; 5000]).unwrap();
        assert!(client
            .fs_push_with_progress(&sess, &secret_env, "/kaggle/working", 2048, None, None)
            .await
            .is_err());

        // 3. HTTP 404 on /fs/upload_chunk transparently falls back to legacy /fs/upload
        state.lock().unwrap().legacy_404 = true;
        let (cnt_fb, _) = client
            .fs_push_with_progress(&sess, &vi_file, "/kaggle/working", 4096, None, None)
            .await
            .unwrap();
        assert_eq!(cnt_fb, 1);
        assert!(!state.lock().unwrap().legacy_upload_bytes.is_empty());

        // 4. Chunked X-Mode: file download with percent-encoded Vietnamese X-Filename
        {
            let mut s = state.lock().unwrap();
            s.legacy_404 = false;
            s.download_mode = "file".into();
            s.download_payload = payload.clone();
            s.download_filename = "b%C3%A1o_c%C3%A1o.bin".into();
        }
        let dl_file_dir = dir.join("dl_file");
        let (pulled_cnt, _, _) = client
            .fs_pull_with_progress(&sess, "/kaggle/working/báo_cáo.bin", &dl_file_dir, 4096, None, None)
            .await
            .unwrap();
        assert_eq!(pulled_cnt, 1);
        assert_eq!(std::fs::read(dl_file_dir.join("báo_cáo.bin")).unwrap(), payload);
        // Zero leftover .part files
        assert!(!std::fs::read_dir(&dl_file_dir)
            .unwrap()
            .any(|e| e.unwrap().file_name().to_string_lossy().ends_with(".part")));

        // 5. Chunked X-Mode: tar download with X-Download-Id + best-effort release:true
        let tar_src = dir.join("hello_tar.txt");
        std::fs::write(&tar_src, b"chunked tar payload!").unwrap();
        let tar_gz = pack_tar_gz(&tar_src).unwrap();
        {
            let mut s = state.lock().unwrap();
            s.download_mode = "tar".into();
            s.download_payload = tar_gz.clone();
            s.released_download_ids.clear();
        }
        let dl_tar_dir = dir.join("dl_tar");
        let (tar_cnt, _, _) = client
            .fs_pull_with_progress(&sess, "/kaggle/working/folder", &dl_tar_dir, 1024, None, None)
            .await
            .unwrap();
        assert_eq!(tar_cnt, 1);
        assert_eq!(std::fs::read_to_string(dl_tar_dir.join("hello_tar.txt")).unwrap(), "chunked tar payload!");
        assert_eq!(state.lock().unwrap().released_download_ids, vec!["dl_test_12345678"]);

        // 6. HTTP 404 on /fs/download_range transparently falls back to legacy /fs/download
        state.lock().unwrap().legacy_404 = true;
        let dl_legacy_dir = dir.join("dl_legacy");
        let (leg_cnt, _, _) = client
            .fs_pull_with_progress(&sess, "/kaggle/working/folder", &dl_legacy_dir, 1024, None, None)
            .await
            .unwrap();
        assert_eq!(leg_cnt, 1);
        assert_eq!(std::fs::read_to_string(dl_legacy_dir.join("hello_tar.txt")).unwrap(), "chunked tar payload!");

        // 7. Mid-transfer cancellation aborts cleanly and cleans up .part file
        {
            let mut s = state.lock().unwrap();
            s.legacy_404 = false;
            s.download_mode = "file".into();
            s.download_payload = vec![b'Z'; 20_000];
            s.download_filename = "huge.bin".into();
            s.download_delay_ms = 250;
        }
        let dl_cancel_dir = dir.join("dl_cancel");
        let tok = CancelToken::new();
        let tok_c = tok.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(80)).await;
            tok_c.cancel();
        });
        let cancel_res = client
            .fs_pull_with_progress(&sess, "/kaggle/working/huge.bin", &dl_cancel_dir, 4096, None, Some(tok))
            .await;
        assert!(cancel_res.is_err());
        assert!(cancel_res
            .unwrap_err()
            .downcast_ref::<WorkerError>()
            .map(|w| w.is_cancelled())
            .unwrap_or(false));
        assert!(!dl_cancel_dir.join("huge.bin").exists());
        assert!(!std::fs::read_dir(&dl_cancel_dir)
            .unwrap()
            .any(|e| e.unwrap().file_name().to_string_lossy().ends_with(".part")));

        server_task.abort();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_chunked_pull_aborts_on_size_change_missing_sha256_and_genuine_404() {
        use std::sync::Mutex as StdMutex;
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpListener;

        #[derive(Default)]
        struct FaultState {
            scenario: String,
            legacy_download_hits: usize,
        }

        let state = Arc::new(StdMutex::new(FaultState::default()));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let st_srv = Arc::clone(&state);

        let server_task = tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    break;
                };
                let st = Arc::clone(&st_srv);
                tokio::spawn(async move {
                    let mut buf = Vec::new();
                    let mut tmp = [0u8; 4096];
                    let header_end;
                    loop {
                        let n = match sock.read(&mut tmp).await {
                            Ok(0) | Err(_) => return,
                            Ok(n) => n,
                        };
                        buf.extend_from_slice(&tmp[..n]);
                        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                            header_end = pos + 4;
                            break;
                        }
                    }
                    let hdr_str = String::from_utf8_lossy(&buf[..header_end]).to_string();
                    let mut lines = hdr_str.lines();
                    let path = lines.next().unwrap_or("").split_whitespace().nth(1).unwrap_or("/");
                    let mut content_len = 0usize;
                    for ln in lines {
                        if let Some((k, v)) = ln.split_once(':') {
                            if k.trim().eq_ignore_ascii_case("content-length") {
                                content_len = v.trim().parse().unwrap_or(0);
                            }
                        }
                    }
                    while buf.len() < header_end + content_len {
                        let n = match sock.read(&mut tmp).await {
                            Ok(0) | Err(_) => return,
                            Ok(n) => n,
                        };
                        buf.extend_from_slice(&tmp[..n]);
                    }
                    let body = buf[header_end..header_end + content_len].to_vec();
                    let req_j: Value = serde_json::from_slice(&body).unwrap_or_default();

                    let (status_line, extra_hdrs, resp_body): (&str, Vec<(String, String)>, Vec<u8>) =
                        if path == "/fs/download" {
                            st.lock().unwrap().legacy_download_hits += 1;
                            ("HTTP/1.1 200 OK", vec![], Vec::new())
                        } else {
                            let scen = st.lock().unwrap().scenario.clone();
                            let off = req_j.get("offset").and_then(|v| v.as_u64()).unwrap_or(0);
                            match scen.as_str() {
                                "size_change" => {
                                    let chunk = vec![b'A'; 4096];
                                    let reported_total = if off == 0 { "8192" } else { "9000" };
                                    let eof = if off == 0 { "false" } else { "true" };
                                    (
                                        "HTTP/1.1 200 OK",
                                        vec![
                                            ("Content-Type".into(), "application/octet-stream".into()),
                                            ("X-Total-Size".into(), reported_total.into()),
                                            ("X-Chunk-Sha256".into(), sha256_hex(&chunk)),
                                            ("X-EOF".into(), eof.into()),
                                            ("X-Mode".into(), "file".into()),
                                            ("X-Filename".into(), "mutated.bin".into()),
                                        ],
                                        chunk,
                                    )
                                }
                                "missing_sha" => {
                                    let chunk = b"hello".to_vec();
                                    (
                                        "HTTP/1.1 200 OK",
                                        vec![
                                            ("Content-Type".into(), "application/octet-stream".into()),
                                            ("X-Total-Size".into(), "5".into()),
                                            ("X-EOF".into(), "true".into()),
                                            ("X-Mode".into(), "file".into()),
                                            ("X-Filename".into(), "nosha.bin".into()),
                                        ],
                                        chunk,
                                    )
                                }
                                _ => (
                                    "HTTP/1.1 404 Not Found",
                                    vec![("Content-Type".into(), "application/json".into())],
                                    b"{\"error\":\"Remote path not found: /kaggle/working/missing.bin\"}"
                                        .to_vec(),
                                ),
                            }
                        };

                    let mut resp_raw = format!(
                        "{}\r\nContent-Length: {}\r\nConnection: close\r\n",
                        status_line,
                        resp_body.len()
                    );
                    for (k, v) in extra_hdrs {
                        resp_raw.push_str(&format!("{}: {}\r\n", k, v));
                    }
                    resp_raw.push_str("\r\n");
                    let _ = sock.write_all(resp_raw.as_bytes()).await;
                    let _ = sock.write_all(&resp_body).await;
                });
            }
        });

        let sess = ActiveSession {
            session_id: "s1".into(),
            worker_token: "tok".into(),
            tunnel_url: format!("http://{}", addr),
            slot: "1".into(),
            mode: "live".into(),
            ..Default::default()
        };
        let client = WorkerHttpClient::new();
        let dir = std::env::temp_dir().join(format!("kgsh_chunk_faults_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        // 1. Mid-download X-Total-Size mutation aborts and deletes .part
        state.lock().unwrap().scenario = "size_change".into();
        let d1 = dir.join("d1");
        let err1 = client
            .fs_pull_with_progress(&sess, "/kaggle/working/mutated.bin", &d1, 4096, None, None)
            .await
            .unwrap_err();
        assert!(err1.to_string().contains("size changed mid-download"));
        assert!(!d1.join("mutated.bin").exists());
        assert!(!std::fs::read_dir(&d1)
            .unwrap()
            .any(|e| e.unwrap().file_name().to_string_lossy().ends_with(".part")));

        // 2. Missing X-Chunk-Sha256 is rejected and deletes .part
        state.lock().unwrap().scenario = "missing_sha".into();
        let d2 = dir.join("d2");
        let err2 = client
            .fs_pull_with_progress(&sess, "/kaggle/working/nosha.bin", &d2, 4096, None, None)
            .await
            .unwrap_err();
        assert!(err2.to_string().contains("X-Chunk-Sha256"));
        assert!(!d2.join("nosha.bin").exists());
        assert!(!std::fs::read_dir(&d2)
            .unwrap()
            .any(|e| e.unwrap().file_name().to_string_lossy().ends_with(".part")));

        // 3. Genuine "Remote path not found" 404 returns error directly WITHOUT falling back to legacy /fs/download
        state.lock().unwrap().scenario = "missing_file_404".into();
        let d3 = dir.join("d3");
        let err3 = client
            .fs_pull_with_progress(&sess, "/kaggle/working/missing.bin", &d3, 4096, None, None)
            .await
            .unwrap_err();
        assert!(err3.to_string().contains("Remote path not found"));
        assert_eq!(state.lock().unwrap().legacy_download_hits, 0);

        server_task.abort();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_v12_redact_proxy_url_and_telemetry_thresholds_and_diagnostics() {
        let raw = "ERR https://kkb-production.jupyter-proxy.kaggle.net/k/55123/SECRET_PATH_TOK/proxy?token=Q1&access_token=Q2&auth=Q3&key=Q4 Authorization: Bearer B555";
        let scrubbed = redact_proxy_url(raw);
        for secret in ["SECRET_PATH_TOK", "Q1", "Q2", "Q3", "Q4", "B555"] {
            assert!(!scrubbed.contains(secret), "secret '{}' leaked in: {}", secret, scrubbed);
        }
        assert!(scrubbed.contains("/k/55123/***/proxy"));

        // Deserialize v1.2 WorkerStatus with cgroup_ram_pct, disk_working_pct & diagnostics
        let payload_json = r#"{
            "session_id": "s_v12",
            "ram": {"used_gb": 28.0, "total_gb": 31.4},
            "disk_working": {"used_gb": 16.8, "free_gb": 2.7, "total_gb": 19.5},
            "cgroup_ram_pct": 89.2,
            "disk_working_pct": 86.1,
            "diagnostics": {
                "code": "CUDA_VRAM_OOM",
                "message": "CUDA out of memory while allocating 4.00 GiB",
                "severity": "critical"
            }
        }"#;
        let st: WorkerStatus = serde_json::from_str(payload_json).unwrap();
        assert_eq!(st.ram_alert_level(), AlertLevel::Warn);
        assert_eq!(st.disk_alert_level(), AlertLevel::Warn);
        let diag = st.diagnostics.as_ref().unwrap();
        assert_eq!(diag.code, "CUDA_VRAM_OOM");
        assert_eq!(diag.severity, "critical");

        // Boundary threshold checks: 84.9% Normal, 85.0% Disk Warn, 87.9% RAM Normal, 88.0% RAM Warn, 95.0% Crit
        let mut s_bound = WorkerStatus {
            disk_working_pct: 84.9,
            cgroup_ram_pct: 87.9,
            ..Default::default()
        };
        assert_eq!(s_bound.disk_alert_level(), AlertLevel::Normal);
        assert_eq!(s_bound.ram_alert_level(), AlertLevel::Normal);

        s_bound.disk_working_pct = 85.0;
        s_bound.cgroup_ram_pct = 88.0;
        assert_eq!(s_bound.disk_alert_level(), AlertLevel::Warn);
        assert_eq!(s_bound.ram_alert_level(), AlertLevel::Warn);

        s_bound.disk_working_pct = 95.0;
        s_bound.cgroup_ram_pct = 95.0;
        assert_eq!(s_bound.disk_alert_level(), AlertLevel::Crit);
        assert_eq!(s_bound.ram_alert_level(), AlertLevel::Crit);

        // NaN / Infinity safely clamped & falls back to used_gb / total_gb without panicking
        let s_nan = WorkerStatus {
            disk_working_pct: f64::NAN,
            cgroup_ram_pct: f64::INFINITY,
            disk_working: DiskInfo { used_gb: 17.0, free_gb: 2.5, total_gb: 19.5 },
            ram: RamInfo { used_gb: 10.0, total_gb: 30.0 },
            ..Default::default()
        };
        assert!((s_nan.effective_disk_working_pct() - 87.18).abs() < 0.1);
        assert_eq!(s_nan.disk_alert_level(), AlertLevel::Warn);
        assert!((s_nan.effective_cgroup_ram_pct() - 33.33).abs() < 0.1);
        assert_eq!(s_nan.ram_alert_level(), AlertLevel::Normal);

        // Legacy JobInfo without diagnostics & v1.2 JobInfo with diagnostics both deserialize cleanly
        let legacy_job: JobInfo = serde_json::from_str(r#"{"job_id":"j1","status":"running"}"#).unwrap();
        assert!(legacy_job.diagnostics.is_none());
        let oom_job: JobInfo = serde_json::from_str(
            r#"{"job_id":"j2","status":"failed","diagnostics":{"code":"HOST_RAM_OOM","message":"Killed (137)","severity":"critical"}}"#,
        )
        .unwrap();
        assert_eq!(oom_job.diagnostics.unwrap().code, "HOST_RAM_OOM");
    }
}
