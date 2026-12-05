//! Incremental training-metric parser & overflow-safe sparkline scaler for F3 Live Logs.

use regex::Regex;
use std::collections::{BTreeMap, VecDeque};
use std::sync::OnceLock;

pub const MAX_METRIC_POINTS: usize = 60;

pub const METRIC_PRIORITY: &[&str] = &["loss", "train_loss", "val_loss", "val_acc", "acc", "lr"];

static METRIC_RE: OnceLock<Regex> = OnceLock::new();

#[derive(Debug, Clone)]
pub struct SparklineData {
    pub key: &'static str,
    pub bars: Vec<u64>,
    pub min: f64,
    pub max: f64,
}

#[derive(Debug, Clone, Default)]
pub struct JobMetricsState {
    pub series: BTreeMap<&'static str, VecDeque<f64>>,
    pub latest_values: BTreeMap<&'static str, f64>,
    pub total_samples: usize,
}

fn canonical_metric_key(raw: &str) -> Option<&'static str> {
    if raw.eq_ignore_ascii_case("loss") {
        Some("loss")
    } else if raw.eq_ignore_ascii_case("train_loss") {
        Some("train_loss")
    } else if raw.eq_ignore_ascii_case("val_loss") {
        Some("val_loss")
    } else if raw.eq_ignore_ascii_case("acc") {
        Some("acc")
    } else if raw.eq_ignore_ascii_case("val_acc") {
        Some("val_acc")
    } else if raw.eq_ignore_ascii_case("lr") {
        Some("lr")
    } else {
        None
    }
}

fn metric_regex() -> &'static Regex {
    METRIC_RE.get_or_init(|| {
        Regex::new(
            r#"(?i)(?:^|[\s|,;\[\(\{"'])(train_loss|val_loss|loss|val_acc|acc|lr)["']?\s*[:=]\s*([^\s,;\]\)\}%"']+)"#,
        )
        .expect("valid metric regex")
    })
}

/// Format a metric float cleanly (including scientific notation, NaN, and ±Inf).
pub fn format_metric_value(v: f64) -> String {
    if v.is_nan() {
        return "NaN".into();
    }
    if v.is_infinite() {
        return if v.is_sign_positive() { "Inf".into() } else { "-Inf".into() };
    }
    if v == 0.0 {
        return "0".into();
    }
    let a = v.abs();
    if !(1e-3..1e5).contains(&a) {
        format!("{:.2e}", v)
    } else {
        format!("{:.4}", v)
    }
}

impl JobMetricsState {
    pub fn clear(&mut self) {
        self.series.clear();
        self.latest_values.clear();
        self.total_samples = 0;
    }

    pub fn has_any(&self) -> bool {
        !self.series.is_empty() || !self.latest_values.is_empty()
    }

    /// Incrementally parse training metrics from a single log line.
    /// Non-finite values (`NaN`, `±inf`, overflow like `1e309`) are surfaced in `latest_values`
    /// but NEVER inserted into the numeric sparkline deque.
    pub fn ingest_line(&mut self, line: &str) {
        let re = metric_regex();
        for caps in re.captures_iter(line) {
            let Some(key) = caps.get(1).and_then(|m| canonical_metric_key(m.as_str())) else {
                continue;
            };
            let Some(raw_m) = caps.get(2) else {
                continue;
            };
            let cleaned = raw_m.as_str().trim().trim_end_matches('.');
            if cleaned.is_empty() {
                continue;
            }
            let Ok(val) = cleaned.parse::<f64>() else {
                continue;
            };
            self.latest_values.insert(key, val);
            if val.is_finite() {
                let q = self
                    .series
                    .entry(key)
                    .or_insert_with(|| VecDeque::with_capacity(MAX_METRIC_POINTS));
                if q.len() >= MAX_METRIC_POINTS {
                    q.pop_front();
                }
                q.push_back(val);
                self.total_samples = self.total_samples.saturating_add(1);
            }
        }
    }

    pub fn primary_series(&self) -> Option<(&'static str, &VecDeque<f64>)> {
        for &k in METRIC_PRIORITY {
            if let Some(q) = self.series.get(k) {
                if !q.is_empty() {
                    return Some((k, q));
                }
            }
        }
        None
    }

    /// Scale the primary metric series into overflow-safe `u64` sparkline bars in `1..=100`.
    pub fn sparkline_data(&self) -> Option<SparklineData> {
        let (key, q) = self.primary_series()?;
        let mut min = f64::INFINITY;
        let mut max = f64::NEG_INFINITY;
        let mut latest = f64::NAN;
        for &v in q {
            if v.is_finite() {
                if v < min {
                    min = v;
                }
                if v > max {
                    max = v;
                }
                latest = v;
            }
        }
        if !min.is_finite() || !max.is_finite() || !latest.is_finite() {
            return None;
        }
        let span = max - min;
        let bars: Vec<u64> = q
            .iter()
            .filter(|v| v.is_finite())
            .map(|&v| {
                let norm = if span.is_finite() && span > 0.0 {
                    (v - min) / span
                } else if !span.is_finite() {
                    // Overflow-safe scaling for extreme finite spans (e.g. [-1e308, 1e308])
                    let half_min = min * 0.5;
                    let half_max = max * 0.5;
                    let half_span = half_max - half_min;
                    if half_span.is_finite() && half_span > 0.0 {
                        (v * 0.5 - half_min) / half_span
                    } else {
                        0.5
                    }
                } else {
                    0.5
                };
                let clamped = if norm.is_finite() {
                    norm.clamp(0.0, 1.0)
                } else {
                    0.5
                };
                ((clamped * 99.0).round() as u64).clamp(0, 99) + 1
            })
            .collect();
        if bars.is_empty() {
            return None;
        }
        Some(SparklineData {
            key,
            bars,
            min,
            max,
        })
    }

    /// Return ordered `(key, latest_value)` pairs for the metric summary bar.
    pub fn summary_pairs(&self) -> Vec<(&'static str, f64)> {
        let mut out = Vec::new();
        for &k in METRIC_PRIORITY {
            if let Some(&v) = self.latest_values.get(k) {
                out.push((k, v));
            }
        }
        out
    }
}
