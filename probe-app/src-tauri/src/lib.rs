//! AgentLens Probe 托盘应用后端。
//!
//! 职责：设备登录绑定（enroll）、30s 心跳守护、策略快照同步、Claude Code Hook 开关、
//! 托管 `watch` 采集子进程，以及托盘常驻与面板窗口显隐。
//!
//! 安全约定：
//! - 管理员密码只用于一次 `POST /api/probe/enroll`，请求发出后立即释放，绝不落盘、绝不写日志；
//! - 本地只持久化设备专属 `scope="probe"` Token（`~/.agentlens-probe/config.json`，POSIX 权限 0600），
//!   与 Python `ProbeConfig` 共用同一文件格式；
//! - 所有携带凭证的 HTTP 请求均禁用重定向，避免 Token / 密码被转发到其他主机。

use serde::{Deserialize, Serialize};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Output, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex, MutexGuard, OnceLock};
use std::thread;
use std::time::{Duration, Instant};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, RunEvent, WindowEvent};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt};
use tauri_plugin_notification::NotificationExt;
use uuid::Uuid;

#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const APP_VERSION: &str = env!("CARGO_PKG_VERSION");
const ENV_PROBE_HOME: &str = "AGENTLENS_PROBE_HOME";
/// 仅用于开发/联调：改写 Claude Code settings.json 路径，避免改动真实的 ~/.claude/settings.json
const ENV_CLAUDE_SETTINGS: &str = "AGENTLENS_PROBE_CLAUDE_SETTINGS";
const DEFAULT_SERVER_URL: &str = "http://127.0.0.1:8765";
const DEFAULT_FAIL_MODE: &str = "local-cache";
const DEFAULT_TIMEOUT_S: f64 = 5.0;
const HEARTBEAT_INTERVAL_SECS: u64 = 30;
const HEARTBEAT_TICK_MS: u64 = 500;
const WATCH_INTERVAL_SECS: &str = "15";
/// agentlens.probe watch 在服务端对上报返回 401/403 时的退出码（WATCH_EXIT_AUTH_ERROR）
const WATCH_EXIT_AUTH_ERROR: i32 = 3;
const WATCH_MAX_RESTARTS: u32 = 5;
const WATCH_RESTART_BACKOFF_SECS: &[u64] = &[5, 15, 30, 60, 120];
const WATCH_HEALTHY_SECS: u64 = 300;
const PROBE_CMD_TIMEOUT_S: u64 = 20;
const PROBE_HOOK_MARKER: &str = "agentlens-probe-hook";

/// watch 子进程的引导脚本：仍然执行 `agentlens.probe watch`，只是额外在守护线程里读取
/// 托管方（本应用）独占写入端的 stdin 管道；托管方一旦退出，管道读到 EOF 即自行结束，
/// 确保崩溃、强杀等任何退出路径下都不会遗留孤儿采集进程。
const WATCH_GUARD_SCRIPT: &str = r#"
import os, sys, threading
def _agentlens_parent_gone():
    stdin = getattr(sys, "stdin", None)
    if stdin is None or stdin.isatty():
        return
    try:
        while stdin.buffer.read(65536):
            pass
    except Exception:
        pass
    os._exit(0)
threading.Thread(target=_agentlens_parent_gone, daemon=True).start()
from agentlens.probe.cli import main
raise SystemExit(main())
"#;

const TRAY_ID: &str = "agentlens-probe-tray";
const MENU_OPEN: &str = "open";
const MENU_SYNC: &str = "sync";
const MENU_QUIT: &str = "quit";

const EVENT_STATUS_CHANGED: &str = "probe-status-changed";

const SUPPORTED_SOURCES: &[&str] = &["claude-code", "codex", "gemini-cli", "cursor"];
const VALID_FAIL_MODES: &[&str] = &["local-cache", "fail-open", "fail-closed"];

const STATE_UNAUTHENTICATED: &str = "unauthenticated";
const STATE_CONNECTING: &str = "connecting";
const STATE_ONLINE: &str = "online";
const STATE_OFFLINE: &str = "offline";
const STATE_QUARANTINED: &str = "quarantined";
const STATE_INVALID: &str = "invalid";

fn default_fail_mode() -> String {
    DEFAULT_FAIL_MODE.to_string()
}

fn default_sources() -> Vec<String> {
    SUPPORTED_SOURCES.iter().map(|s| (*s).to_string()).collect()
}

fn default_timeout_s() -> f64 {
    DEFAULT_TIMEOUT_S
}

fn default_server_url() -> String {
    DEFAULT_SERVER_URL.to_string()
}

/// 与 Python `agentlens/probe/config.py` 的 `ProbeConfig` 字段保持一致（未知字段忽略）。
#[derive(Debug, Clone, Serialize, Deserialize)]
struct ProbeConfigFile {
    #[serde(default = "default_server_url")]
    server_url: String,
    #[serde(default)]
    token: String,
    #[serde(default = "default_fail_mode")]
    fail_mode: String,
    #[serde(default = "default_sources")]
    sources: Vec<String>,
    #[serde(default = "default_timeout_s")]
    timeout_s: f64,
    #[serde(default)]
    device_id: String,
    #[serde(default)]
    actor_id: String,
    #[serde(default)]
    label: String,
}

impl Default for ProbeConfigFile {
    fn default() -> Self {
        Self {
            server_url: default_server_url(),
            token: String::new(),
            fail_mode: default_fail_mode(),
            sources: default_sources(),
            timeout_s: default_timeout_s(),
            device_id: String::new(),
            actor_id: String::new(),
            label: String::new(),
        }
    }
}

/// 应用私有偏好（与探针 config.json 分开存放）：记录采集开关是否应随应用启动自动恢复。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct AppSettings {
    #[serde(default)]
    watch_enabled: bool,
}

#[derive(Debug, Clone, Serialize)]
struct ProbeStatusPayload {
    authenticated: bool,
    connection_state: String,
    server_url: String,
    device_id: String,
    hostname: String,
    os_platform: String,
    app_version: String,
    actor_id: String,
    label: String,
    fail_mode: String,
    sources: Vec<String>,
    detected_agents: Vec<String>,
    hook_installed: bool,
    hook_settings_path: String,
    watch_running: bool,
    watch_enabled: bool,
    watch_note: Option<String>,
    watch_error: Option<String>,
    autostart_enabled: bool,
    snapshot_present: bool,
    snapshot_policy_count: usize,
    snapshot_synced_at: Option<String>,
    policies_updated_at: Option<String>,
    last_heartbeat_at: Option<String>,
    last_sync_at: Option<String>,
    last_sync_summary: Option<String>,
    last_error: Option<String>,
    config_error: Option<String>,
    bundled_runtime: bool,
}

#[derive(Debug, Clone, Serialize)]
struct TestServerResult {
    ok: bool,
    status_code: Option<u16>,
    latency_ms: u64,
    message: String,
}

#[derive(Debug, Clone)]
struct ProbeRunner {
    program: PathBuf,
    prefix_args: Vec<String>,
    app_dir: Option<PathBuf>,
    bundled: bool,
}

#[derive(Debug, Clone, Default)]
struct RuntimeState {
    connection_state: String,
    last_heartbeat_at: Option<String>,
    last_sync_at: Option<String>,
    last_sync_summary: Option<String>,
    last_error: Option<String>,
    watch_note: Option<String>,
    watch_error: Option<String>,
    last_notified_state: Option<String>,
    policies_updated_at: Option<String>,
    /// 已经为其拉取过快照的服务端策略时间戳，防止「策略时间恒新于快照时间」时每轮心跳都重复拉取
    last_refreshed_policies_at: Option<String>,
}

struct WatchProcess {
    child: Child,
    sources: Vec<String>,
    /// 启动该子进程时的 watch 代数；与当前代数不一致说明已被用户重新开关或已退出登录
    generation: u64,
}

#[derive(Default)]
struct WatchState {
    proc: Mutex<Option<WatchProcess>>,
    generation: AtomicU64,
    restart_attempts: AtomicU32,
    /// watch 子进程最后一条结果里的 auth_error.status_code（401 / 403）
    auth_status: Mutex<Option<u16>>,
    started_at: Mutex<Option<Instant>>,
}

struct AppState {
    runtime: Mutex<RuntimeState>,
    watch: WatchState,
    stop_heartbeat: Arc<AtomicBool>,
}

impl Default for AppState {
    fn default() -> Self {
        Self {
            runtime: Mutex::new(RuntimeState {
                connection_state: STATE_UNAUTHENTICATED.to_string(),
                ..RuntimeState::default()
            }),
            watch: WatchState::default(),
            stop_heartbeat: Arc::new(AtomicBool::new(false)),
        }
    }
}

/// 所有 config.json 的「读取-修改-写回」都串行化在这把锁后面，
/// 避免心跳线程与界面操作并发保存时互相覆盖（例如退出登录后又被旧配置写回 Token）。
static CONFIG_LOCK: Mutex<()> = Mutex::new(());
static HOSTNAME: OnceLock<String> = OnceLock::new();
static OS_PLATFORM: OnceLock<String> = OnceLock::new();

/// 取锁；若持锁线程曾 panic 导致锁中毒，则直接恢复内部状态继续使用（常驻进程不应因一次 panic 失去状态）
fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

// ---------------------------------------------------------------------------
// 路径与本地文件
// ---------------------------------------------------------------------------

fn user_home_dir() -> PathBuf {
    #[cfg(target_os = "windows")]
    {
        if let Ok(profile) = env::var("USERPROFILE") {
            if !profile.trim().is_empty() {
                return PathBuf::from(profile);
            }
        }
        if let (Ok(drive), Ok(path)) = (env::var("HOMEDRIVE"), env::var("HOMEPATH")) {
            let combined = format!("{drive}{path}");
            if !combined.trim().is_empty() {
                return PathBuf::from(combined);
            }
        }
    }
    if let Ok(home) = env::var("HOME") {
        if !home.trim().is_empty() {
            return PathBuf::from(home);
        }
    }
    PathBuf::from(".")
}

fn probe_home_override() -> Option<PathBuf> {
    let raw = env::var(ENV_PROBE_HOME).ok()?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(PathBuf::from(trimmed))
    }
}

fn probe_home_dir() -> PathBuf {
    probe_home_override().unwrap_or_else(|| user_home_dir().join(".agentlens-probe"))
}

fn config_file_path() -> PathBuf {
    probe_home_dir().join("config.json")
}

fn snapshot_file_path() -> PathBuf {
    probe_home_dir().join("snapshot.json")
}

fn state_file_path() -> PathBuf {
    probe_home_dir().join("state.json")
}

fn claude_settings_override() -> Option<PathBuf> {
    let raw = env::var(ENV_CLAUDE_SETTINGS).ok()?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(PathBuf::from(trimmed))
    }
}

fn claude_settings_path() -> PathBuf {
    claude_settings_override()
        .unwrap_or_else(|| user_home_dir().join(".claude").join("settings.json"))
}

fn settings_file_path(app: &AppHandle) -> Result<PathBuf, String> {
    let dir = app
        .path()
        .app_config_dir()
        .map_err(|e| format!("无法获取应用配置目录：{e}"))?;
    Ok(dir.join("settings.json"))
}

fn load_app_settings(app: &AppHandle) -> AppSettings {
    settings_file_path(app)
        .ok()
        .and_then(|path| fs::read_to_string(path).ok())
        .and_then(|raw| serde_json::from_str(&raw).ok())
        .unwrap_or_default()
}

fn save_app_settings(app: &AppHandle, settings: &AppSettings) -> Result<(), String> {
    let path = settings_file_path(app)?;
    atomic_write_json(&path, settings)
}

fn set_watch_preference(app: &AppHandle, enabled: bool) {
    let mut settings = load_app_settings(app);
    // 值未变化时不写盘（隔离/失效期间心跳每 30s 都会调用一次）
    if settings.watch_enabled == enabled {
        return;
    }
    settings.watch_enabled = enabled;
    let _ = save_app_settings(app, &settings);
}

fn create_private_dir(path: &Path) -> std::io::Result<()> {
    let mut builder = fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    builder.mode(0o700);
    builder.create(path)?;
    #[cfg(unix)]
    {
        // 目录若已由 CLI 等以默认权限创建，也收敛为仅属主可访问（尽力而为，失败不影响写入）
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o700));
    }
    Ok(())
}

/// 原子写文件：临时文件从创建那一刻起就是 0600，Token 不会在「先写后 chmod」的窗口期外泄。
fn atomic_write_bytes(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| format!("无效的目标路径：{}", path.display()))?;
    create_private_dir(parent).map_err(|e| format!("创建目录失败（{}）：{e}", parent.display()))?;

    let file_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("file.json");
    let tmp_path = parent.join(format!(".{file_name}.{}.tmp", Uuid::new_v4()));

    let write_result = (|| -> Result<(), String> {
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        options.mode(0o600);
        let mut file = options
            .open(&tmp_path)
            .map_err(|e| format!("创建临时文件失败（{}）：{e}", tmp_path.display()))?;
        file.write_all(bytes)
            .map_err(|e| format!("写入临时文件失败：{e}"))?;
        file.sync_all().map_err(|e| format!("刷新临时文件失败：{e}"))?;
        drop(file);

        fs::rename(&tmp_path, path)
            .map_err(|e| format!("原子替换文件失败（{}）：{e}", path.display()))
    })();

    if write_result.is_err() {
        let _ = fs::remove_file(&tmp_path);
    }
    write_result
}

fn atomic_write_json<T: Serialize>(path: &Path, value: &T) -> Result<(), String> {
    let mut rendered =
        serde_json::to_vec_pretty(value).map_err(|e| format!("序列化 JSON 失败：{e}"))?;
    rendered.push(b'\n');
    atomic_write_bytes(path, &rendered)
}

/// 去掉地址里误带的 user:pass@ 凭据段，避免密码出现在界面与错误信息中。
fn strip_url_userinfo(url: &str) -> String {
    let Some(scheme_end) = url.find("://") else {
        return url.to_string();
    };
    let authority_start = scheme_end + 3;
    let authority_len = url[authority_start..]
        .find(|c: char| c == '/' || c == '?' || c == '#')
        .unwrap_or(url.len() - authority_start);
    let authority_end = authority_start + authority_len;
    match url[authority_start..authority_end].rfind('@') {
        Some(at) => format!(
            "{}{}",
            &url[..authority_start],
            &url[authority_start + at + 1..]
        ),
        None => url.to_string(),
    }
}

fn normalize_server_url(raw: &str) -> String {
    let trimmed = strip_url_userinfo(raw.trim().trim_end_matches('/'));
    if trimmed.is_empty() {
        DEFAULT_SERVER_URL.to_string()
    } else {
        trimmed
    }
}

/// 校验用户输入的服务端地址：必须是 http/https 绝对地址，且不含凭据、查询串或空白。
fn validate_server_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("请输入服务端地址".to_string());
    }
    let lowered = trimmed.to_ascii_lowercase();
    let (scheme, rest_len) = if let Some(rest) = lowered.strip_prefix("https://") {
        ("https", rest.len())
    } else if let Some(rest) = lowered.strip_prefix("http://") {
        ("http", rest.len())
    } else {
        return Err("服务端地址需以 http:// 或 https:// 开头".to_string());
    };
    // to_ascii_lowercase 不改变字节长度，可按长度回切到保留大小写的原文
    let rest = trimmed[trimmed.len() - rest_len..].trim_end_matches('/');
    if rest.is_empty() {
        return Err("服务端地址缺少主机名".to_string());
    }
    if rest.contains('@') {
        return Err("服务端地址不能包含用户名或密码（user:pass@host）".to_string());
    }
    if rest.contains('?') || rest.contains('#') {
        return Err("服务端地址不能包含查询参数或锚点".to_string());
    }
    if rest.chars().any(char::is_whitespace) {
        return Err("服务端地址不能包含空白字符".to_string());
    }
    Ok(format!("{scheme}://{rest}"))
}

fn sanitize_sources_input(sources: &[String]) -> Vec<String> {
    let mut out = Vec::new();
    for s in sources {
        let trimmed = s.trim();
        if !trimmed.is_empty()
            && SUPPORTED_SOURCES.contains(&trimmed)
            && !out.iter().any(|existing| existing == trimmed)
        {
            out.push(trimmed.to_string());
        }
    }
    out
}

fn sanitize_sources(sources: &[String]) -> Vec<String> {
    let cleaned = sanitize_sources_input(sources);
    if cleaned.is_empty() {
        default_sources()
    } else {
        cleaned
    }
}

fn normalize_config(cfg: &mut ProbeConfigFile) {
    cfg.server_url = normalize_server_url(&cfg.server_url);
    cfg.token = cfg.token.trim().to_string();
    let fm = cfg.fail_mode.trim().to_lowercase();
    cfg.fail_mode = if VALID_FAIL_MODES.contains(&fm.as_str()) {
        fm
    } else {
        DEFAULT_FAIL_MODE.to_string()
    };
    cfg.sources = sanitize_sources(&cfg.sources);
    if !cfg.timeout_s.is_finite() || cfg.timeout_s <= 0.0 {
        cfg.timeout_s = DEFAULT_TIMEOUT_S;
    }
    cfg.device_id = cfg.device_id.trim().to_string();
    cfg.actor_id = cfg.actor_id.trim().to_string();
    cfg.label = cfg.label.trim().to_string();
}

/// 读取探针配置。文件不存在或为空视为默认配置；文件存在但无法解析时返回错误而不是退回默认值，
/// 这样后续任何写回都不会把用户已有的 Token 抹掉。
fn load_config() -> Result<ProbeConfigFile, String> {
    let path = config_file_path();
    let raw = match fs::read_to_string(&path) {
        Ok(raw) => raw,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Ok(ProbeConfigFile::default())
        }
        Err(e) => return Err(format!("读取探针配置失败（{}）：{e}", path.display())),
    };
    if raw.trim().is_empty() {
        return Ok(ProbeConfigFile::default());
    }
    let mut cfg: ProbeConfigFile = serde_json::from_str(&raw)
        .map_err(|e| format!("探针配置文件格式无效（{}）：{e}", path.display()))?;
    normalize_config(&mut cfg);
    Ok(cfg)
}

fn save_config(cfg: &ProbeConfigFile) -> Result<(), String> {
    atomic_write_json(&config_file_path(), cfg)
}

/// 在全局配置锁内完成一次「读取-修改-写回」。
fn update_config<T>(apply: impl FnOnce(&mut ProbeConfigFile) -> T) -> Result<T, String> {
    let _guard = lock(&CONFIG_LOCK);
    let mut cfg = load_config()?;
    let value = apply(&mut cfg);
    save_config(&cfg)?;
    Ok(value)
}

fn ensure_device_id(cfg: &mut ProbeConfigFile) {
    if cfg.device_id.is_empty() {
        cfg.device_id = Uuid::new_v4().to_string();
    }
}

fn load_snapshot_meta() -> (bool, usize, Option<String>) {
    let path = snapshot_file_path();
    let Ok(raw) = fs::read_to_string(&path) else {
        return (false, 0, None);
    };
    let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return (false, 0, None);
    };
    let count = val
        .get("policies")
        .and_then(|v| v.as_array())
        .map(|arr| arr.len())
        .unwrap_or(0);
    let synced_at = val
        .get("generated_at")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    (true, count, synced_at)
}

fn load_state_last_sync_at() -> Option<String> {
    let raw = fs::read_to_string(state_file_path()).ok()?;
    let val = serde_json::from_str::<serde_json::Value>(&raw).ok()?;
    val.get("last_sync_at")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

/// 按字符（而非字节）截断，避免切在多字节字符中间导致 panic。
fn truncate_chars(s: &str, max_chars: usize) -> String {
    let end = s
        .char_indices()
        .nth(max_chars)
        .map(|(i, _)| i)
        .unwrap_or(s.len());
    s[..end].to_string()
}

fn normalize_iso_for_cmp(ts: &str) -> String {
    let mut s = ts.trim().replace("+00:00", "Z");
    if let Some(dot) = s.find('.') {
        let rest = &s[dot + 1..];
        let suffix_pos = rest
            .find(|c: char| !c.is_ascii_digit())
            .unwrap_or(rest.len());
        s = format!("{}{}", &s[..dot], &rest[suffix_pos..]);
    }
    s
}

/// 公历日期 → 自 1970-01-01 起的天数（Howard Hinnant 的 days_from_civil；整除向零截断，与 C/C++ 语义一致）。
fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = if m > 2 { m - 3 } else { m + 9 };
    let doy = (153 * mp as i64 + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

/// 解析 ISO-8601 时间戳为 (UTC 秒, 纳秒)；无时区信息时按 UTC 处理。解析失败返回 None。
fn parse_iso_ts(ts: &str) -> Option<(i64, u32)> {
    let s = ts.trim();
    let bytes = s.as_bytes();
    if bytes.len() < 19 || bytes[4] != b'-' || bytes[7] != b'-' {
        return None;
    }
    let num = |range: std::ops::Range<usize>| -> Option<i64> {
        std::str::from_utf8(&bytes[range]).ok()?.parse::<i64>().ok()
    };
    let year = num(0..4)?;
    let month = num(5..7)?;
    let day = num(8..10)?;
    let sep = bytes[10];
    if sep != b'T' && sep != b't' && sep != b' ' {
        return None;
    }
    if bytes[13] != b':' || bytes[16] != b':' {
        return None;
    }
    let hour = num(11..13)?;
    let minute = num(14..16)?;
    let second = num(17..19)?;

    let mut nanos: u32 = 0;
    let mut idx = 19;
    if idx < bytes.len() && (bytes[idx] == b'.' || bytes[idx] == b',') {
        let start = idx + 1;
        let mut end = start;
        while end < bytes.len() && bytes[end].is_ascii_digit() {
            end += 1;
        }
        if end == start {
            return None;
        }
        let taken = (end - start).min(9);
        let mut value: u64 = s[start..start + taken].parse().ok()?;
        for _ in taken..9 {
            value *= 10;
        }
        nanos = value as u32;
        idx = end;
    }

    let mut offset_secs: i64 = 0;
    if idx < bytes.len() {
        match bytes[idx] {
            b'Z' | b'z' => {
                if idx + 1 != bytes.len() {
                    return None;
                }
            }
            b'+' | b'-' => {
                let sign: i64 = if bytes[idx] == b'-' { -1 } else { 1 };
                let rest_len = bytes.len() - idx - 1;
                let (oh, om) = if rest_len == 5 && bytes[idx + 3] == b':' {
                    (num(idx + 1..idx + 3)?, num(idx + 4..idx + 6)?)
                } else if rest_len == 4 {
                    (num(idx + 1..idx + 3)?, num(idx + 3..idx + 5)?)
                } else {
                    return None;
                };
                offset_secs = sign * (oh * 3600 + om * 60);
            }
            _ => return None,
        }
    }

    if !(1..=12).contains(&month)
        || !(1..=31).contains(&day)
        || !(0..=23).contains(&hour)
        || !(0..=59).contains(&minute)
        || !(0..=60).contains(&second)
    {
        return None;
    }
    let days = days_from_civil(year, month as u32, day as u32);
    Some((
        days * 86400 + hour * 3600 + minute * 60 + second - offset_secs,
        nanos,
    ))
}

/// 服务端 policies_updated_at 是否晚于本地快照 generated_at（按真实时间比较，格式不一致时退回字符串比较）。
fn is_remote_timestamp_newer(remote: &str, local: Option<&str>) -> bool {
    let r = remote.trim();
    if r.is_empty() {
        return false;
    }
    let Some(l) = local.map(str::trim).filter(|l| !l.is_empty()) else {
        return true;
    };
    match (parse_iso_ts(r), parse_iso_ts(l)) {
        (Some(a), Some(b)) => a > b,
        _ => normalize_iso_for_cmp(r) > normalize_iso_for_cmp(l),
    }
}

// ---------------------------------------------------------------------------
// 本机环境探测
// ---------------------------------------------------------------------------

#[cfg(target_os = "windows")]
fn hide_console_window(cmd: &mut Command) {
    cmd.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(target_os = "windows"))]
fn hide_console_window(_cmd: &mut Command) {}

fn detect_hostname_uncached() -> String {
    for key in ["HOSTNAME", "COMPUTERNAME"] {
        if let Ok(val) = env::var(key) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return trimmed.to_string();
            }
        }
    }
    let mut cmd = Command::new("hostname");
    hide_console_window(&mut cmd);
    if let Ok(out) = cmd.output() {
        if out.status.success() {
            let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
            if !s.is_empty() {
                return s;
            }
        }
    }
    "unknown-host".to_string()
}

fn detect_hostname() -> String {
    HOSTNAME.get_or_init(detect_hostname_uncached).clone()
}

fn detect_os_platform() -> String {
    OS_PLATFORM
        .get_or_init(|| {
            let os = match env::consts::OS {
                "macos" => "macOS",
                "windows" => "Windows",
                other => other,
            };
            let arch = match env::consts::ARCH {
                "aarch64" => "arm64",
                "x86_64" => "x64",
                other => other,
            };
            format!("{os} {arch}")
        })
        .clone()
}

/// 检测本机已安装或存在历史会话目录的 Agent（与 agentlens.probe.cli.detect_local_agents 的目录口径对齐）。
fn detect_local_agents() -> Vec<String> {
    let home = user_home_dir();
    let mut detected = Vec::new();

    if home.join(".claude").is_dir() {
        detected.push("claude-code".to_string());
    }
    if home.join(".codex").is_dir() {
        detected.push("codex".to_string());
    }
    if home.join(".gemini").is_dir() {
        detected.push("gemini-cli".to_string());
    }
    let cursor_dir = home.join(".cursor");
    #[cfg(target_os = "macos")]
    let cursor_alt = home
        .join("Library")
        .join("Application Support")
        .join("Cursor");
    #[cfg(not(target_os = "macos"))]
    let cursor_alt = cursor_dir.clone();
    if cursor_dir.is_dir() || cursor_alt.is_dir() {
        detected.push("cursor".to_string());
    }
    if home.join(".workbuddy").is_dir() {
        detected.push("workbuddy".to_string());
    }
    if home.join(".opencode").is_dir()
        || home.join(".local").join("share").join("opencode").is_dir()
    {
        detected.push("opencode".to_string());
    }
    if home.join(".dsh").is_dir() {
        detected.push("dsh".to_string());
    }

    detected
}

fn is_hook_installed() -> bool {
    let path = claude_settings_path();
    let Ok(raw) = fs::read_to_string(&path) else {
        return false;
    };
    let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return false;
    };
    let Some(hooks) = val.get("hooks").and_then(|v| v.as_object()) else {
        return false;
    };
    for event_name in ["UserPromptSubmit", "PreToolUse", "PostToolUse"] {
        if let Some(entries) = hooks.get(event_name).and_then(|v| v.as_array()) {
            for item in entries {
                if let Ok(text) = serde_json::to_string(item) {
                    if text.contains(PROBE_HOOK_MARKER) {
                        return true;
                    }
                }
            }
        }
    }
    false
}

// ---------------------------------------------------------------------------
// 探针运行时解析与子命令
// ---------------------------------------------------------------------------

fn find_in_path(binary: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let candidate = dir.join(binary);
        if candidate.is_file() {
            return Some(candidate);
        }
        #[cfg(target_os = "windows")]
        for ext in ["exe", "cmd", "bat"] {
            let with_ext = dir.join(format!("{binary}.{ext}"));
            if with_ext.is_file() {
                return Some(with_ext);
            }
        }
    }
    None
}

fn find_python_in_root(root: &Path) -> Option<PathBuf> {
    let candidates: Vec<PathBuf> = if cfg!(windows) {
        vec![
            root.join("python-runtime").join("python.exe"),
            root.join("python").join("python.exe"),
        ]
    } else {
        vec![
            root.join("python-runtime").join("bin").join("python3"),
            root.join("python-runtime").join("bin").join("python"),
            root.join("python").join("bin").join("python3"),
            root.join("python").join("bin").join("python"),
        ]
    };
    candidates.into_iter().find(|p| p.is_file())
}

/// 依次在 <资源目录>/resources、<资源目录>、开发期 resources/ 下查找内置运行时
/// （scripts/prepare_probe_runtime.py 的布局：python-runtime/ + app/），
/// 找不到时回退到 PATH 中的 agentlens-probe 或系统 python3。
fn resolve_probe_runner(app: &AppHandle) -> ProbeRunner {
    let mut roots: Vec<PathBuf> = Vec::new();
    if let Ok(res_dir) = app.path().resource_dir() {
        roots.push(res_dir.join("resources"));
        roots.push(res_dir);
    }
    roots.push(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("resources"));

    for root in &roots {
        let app_dir = root.join("app");
        if !app_dir.is_dir() {
            continue;
        }
        if let Some(py_exe) = find_python_in_root(root) {
            return ProbeRunner {
                program: py_exe,
                prefix_args: vec!["-m".to_string(), "agentlens.probe".to_string()],
                app_dir: Some(app_dir),
                bundled: true,
            };
        }
    }

    if let Some(cli) = find_in_path("agentlens-probe") {
        return ProbeRunner {
            program: cli,
            prefix_args: Vec::new(),
            app_dir: None,
            bundled: false,
        };
    }

    // 开发回退：系统 python3（若内置 app/ 存在则一并注入 PYTHONPATH）
    let fallback_py = if cfg!(windows) { "python" } else { "python3" };
    let app_dir = roots
        .iter()
        .map(|root| root.join("app"))
        .find(|dir| dir.is_dir());
    ProbeRunner {
        program: find_in_path(fallback_py).unwrap_or_else(|| PathBuf::from(fallback_py)),
        prefix_args: vec!["-m".to_string(), "agentlens.probe".to_string()],
        app_dir,
        bundled: false,
    }
}

fn apply_runner_env(cmd: &mut Command, runner: &ProbeRunner) {
    cmd.env("PYTHONUTF8", "1");
    cmd.env("PYTHONNOUSERSITE", "1");
    // watch 经管道逐轮输出结果，关闭输出缓冲才能让「最近同步」状态实时刷新
    cmd.env("PYTHONUNBUFFERED", "1");
    if let Some(ref app_dir) = runner.app_dir {
        cmd.env("PYTHONPATH", app_dir);
    }
    let cwd = probe_home_dir();
    if cwd.is_dir() {
        cmd.current_dir(cwd);
    }
    hide_console_window(cmd);
}

#[cfg(unix)]
fn shell_quote_unix(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

/// 写入 Claude Code settings.json 的探针启动命令（Python 侧原样使用，因此这里必须自行完成 shell 转义）。
fn build_hook_probe_command(runner: &ProbeRunner) -> String {
    let prog = runner.program.to_string_lossy();
    #[cfg(target_os = "windows")]
    {
        let mut parts = vec![format!("\"{}\"", prog.replace('"', ""))];
        parts.extend(runner.prefix_args.iter().cloned());
        parts.join(" ")
    }
    #[cfg(unix)]
    {
        let mut parts = Vec::new();
        if let Some(ref app_dir) = runner.app_dir {
            parts.push(format!(
                "PYTHONPATH={}",
                shell_quote_unix(&app_dir.to_string_lossy())
            ));
        }
        parts.push(shell_quote_unix(&prog));
        for arg in &runner.prefix_args {
            parts.push(shell_quote_unix(arg));
        }
        parts.join(" ")
    }
}

/// 组装 `hook install|uninstall --client claude-code` 子命令。
fn build_hook_command(runner: &ProbeRunner, install: bool) -> Command {
    let mut cmd = Command::new(&runner.program);
    for arg in &runner.prefix_args {
        cmd.arg(arg);
    }
    // 测试/联调通过 AGENTLENS_PROBE_HOME 隔离数据目录时，把 --home 透传给 CLI，
    // 使其写入 settings.json 的 Hook 命令同样指向隔离目录（--home 是子命令之前的全局选项）
    if let Some(home) = probe_home_override() {
        cmd.arg("--home").arg(home);
    }
    if install {
        let probe_cmd = build_hook_probe_command(runner);
        cmd.arg("hook")
            .arg("install")
            .arg("--client")
            .arg("claude-code")
            .arg("--probe-command")
            .arg(probe_cmd.as_str());
    } else {
        cmd.arg("hook")
            .arg("uninstall")
            .arg("--client")
            .arg("claude-code");
    }
    if let Some(path) = claude_settings_override() {
        cmd.arg("--settings-path").arg(path);
    }
    cmd
}

/// 组装 `watch --interval 15 --source ...` 子命令（stdin 接管道，供子进程感知托管方退出）。
fn build_watch_command(runner: &ProbeRunner, sources: &[String]) -> Command {
    let uses_python_module = runner.prefix_args.first().map(|a| a == "-m").unwrap_or(false);
    let mut cmd = Command::new(&runner.program);
    if uses_python_module {
        cmd.arg("-c").arg(WATCH_GUARD_SCRIPT);
    } else {
        for arg in &runner.prefix_args {
            cmd.arg(arg);
        }
    }
    cmd.arg("watch").arg("--interval").arg(WATCH_INTERVAL_SECS);
    for src in sources {
        cmd.arg("--source").arg(src);
    }
    cmd
}

fn spawn_stream_reader<R: Read + Send + 'static>(stream: R) -> mpsc::Receiver<Vec<u8>> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut buf = Vec::new();
        let mut reader = BufReader::new(stream);
        let _ = reader.read_to_end(&mut buf);
        let _ = tx.send(buf);
    });
    rx
}

/// 运行探针子命令并等待退出，超时后强制终止；stdout / stderr 由独立线程排空，避免管道写满导致互相等待。
fn run_with_timeout(mut cmd: Command, timeout: Duration) -> Result<Output, String> {
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动探针进程失败：{e}"))?;
    let stdout_rx = child.stdout.take().map(spawn_stream_reader);
    let stderr_rx = child.stderr.take().map(spawn_stream_reader);
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err("探针子命令执行超时，已强制终止".to_string());
                }
                thread::sleep(Duration::from_millis(40));
            }
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("等待探针子命令退出失败：{e}"));
            }
        }
    };
    let drain_deadline = deadline + Duration::from_secs(3);
    let stdout = stdout_rx
        .and_then(|rx| {
            rx.recv_timeout(drain_deadline.saturating_duration_since(Instant::now()))
                .ok()
        })
        .unwrap_or_default();
    let stderr = stderr_rx
        .and_then(|rx| {
            rx.recv_timeout(drain_deadline.saturating_duration_since(Instant::now()))
                .ok()
        })
        .unwrap_or_default();
    Ok(Output { status, stdout, stderr })
}

fn command_failure_detail(output: &Output) -> String {
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    let detail = if stderr.is_empty() {
        String::from_utf8_lossy(&output.stdout).trim().to_string()
    } else {
        stderr
    };
    if detail.is_empty() {
        let code = output
            .status
            .code()
            .map(|c| c.to_string())
            .unwrap_or_else(|| "unknown".to_string());
        format!("进程退出码 {code}")
    } else {
        truncate_chars(&detail, 400)
    }
}

/// 安装/卸载 Claude Code Hook，并以 settings.json 的实际内容复核结果。
fn set_hook_installed(runner: &ProbeRunner, install: bool) -> Result<(), String> {
    let action = if install { "安装" } else { "卸载" };
    let mut cmd = build_hook_command(runner, install);
    apply_runner_env(&mut cmd, runner);
    let output = run_with_timeout(cmd, Duration::from_secs(PROBE_CMD_TIMEOUT_S))?;
    if !output.status.success() {
        return Err(format!(
            "{action} Claude Code Hook 失败：{}",
            command_failure_detail(&output)
        ));
    }
    if is_hook_installed() != install {
        return Err(format!(
            "{action} Claude Code Hook 后校验未通过，请检查 {} 是否可写或被其他程序占用",
            claude_settings_path().display()
        ));
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// HTTP
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum HttpErrorKind {
    Network,
    Redirect,
    Auth,
    Other,
}

#[derive(Debug, Clone)]
struct HttpError {
    kind: HttpErrorKind,
    status_code: Option<u16>,
    server_status: Option<String>,
    message: String,
}

impl HttpError {
    fn new(kind: HttpErrorKind, message: String) -> Self {
        Self {
            kind,
            status_code: None,
            server_status: None,
            message,
        }
    }

    /// 403 且服务端未明确标记 revoked → 隔离；
    /// 已吊销 Token 在 /api/policies/snapshot 上同样返回 403（status=revoked），应按「凭证失效」处理。
    fn is_quarantined_rejection(&self) -> bool {
        self.status_code == Some(403) && self.server_status.as_deref() != Some("revoked")
    }
}

/// 从 http(s) URL 中提取 host（去掉 scheme、端口、路径与 IPv6 方括号）。
fn extract_url_host(url: &str) -> &str {
    let without_scheme = match url.find("://") {
        Some(idx) => &url[idx + 3..],
        None => url,
    };
    let authority = without_scheme
        .split(|c| c == '/' || c == '?' || c == '#')
        .next()
        .unwrap_or("");
    if let Some(rest) = authority.strip_prefix('[') {
        return rest.split(']').next().unwrap_or("");
    }
    authority.split(':').next().unwrap_or("")
}

/// 局域网/本机目标不走系统代理：避免 Clash 等代理接管 127.0.0.1 / 192.168.x 等直连请求。
fn is_direct_lan_host(host: &str) -> bool {
    let lowered = host.trim().trim_end_matches('.').to_ascii_lowercase();
    if lowered.is_empty() {
        return false;
    }
    if lowered == "localhost" || lowered.ends_with(".localhost") || lowered.ends_with(".local") {
        return true;
    }
    match lowered.parse::<std::net::IpAddr>() {
        Ok(std::net::IpAddr::V4(v4)) => v4.is_loopback() || v4.is_private() || v4.is_link_local(),
        Ok(std::net::IpAddr::V6(v6)) => {
            if let Some(mapped) = v6.to_ipv4_mapped() {
                return mapped.is_loopback() || mapped.is_private() || mapped.is_link_local();
            }
            v6.is_loopback() || (v6.segments()[0] & 0xfe00) == 0xfc00
        }
        Err(_) => false,
    }
}

fn build_http_client(server_url: &str, timeout_secs: f64) -> Result<reqwest::blocking::Client, String> {
    let clamped = if timeout_secs.is_finite() && timeout_secs > 0.0 {
        timeout_secs.clamp(2.0, 30.0)
    } else {
        DEFAULT_TIMEOUT_S
    };
    let mut builder = reqwest::blocking::Client::builder()
        // 禁用重定向：携带密码 / Token 的请求绝不能被转发到其他主机
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs_f64(clamped))
        .user_agent(concat!("agentlens-probe-app/", env!("CARGO_PKG_VERSION")));
    if is_direct_lan_host(extract_url_host(server_url)) {
        builder = builder.no_proxy();
    }
    builder
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败：{e}"))
}

const CONNECT_HINT: &str = "请确认审计台正在运行且已开启「局域网探针接入」、服务端地址与端口正确、系统防火墙已放行该端口";

fn extract_error_message(resp_text: &str, status_code: u16) -> String {
    if let Ok(val) = serde_json::from_str::<serde_json::Value>(resp_text) {
        for key in ["error", "message", "detail"] {
            if let Some(msg) = val.get(key).and_then(|v| v.as_str()) {
                let trimmed = msg.trim();
                if !trimmed.is_empty() {
                    return truncate_chars(trimmed, 300);
                }
            }
        }
    }
    let trimmed = resp_text.trim();
    if trimmed.is_empty() {
        format!("服务端返回错误（HTTP {status_code}）")
    } else {
        format!("HTTP {status_code}: {}", truncate_chars(trimmed, 120))
    }
}

/// 发送请求并解析 JSON 响应；3xx、401/403 与其他失败分别归类，供调用方映射到不同运行态。
fn send_json_request(request: reqwest::blocking::RequestBuilder) -> Result<serde_json::Value, HttpError> {
    let response = request
        .send()
        .map_err(|e| HttpError::new(HttpErrorKind::Network, format!("无法连接服务端：{e}。{CONNECT_HINT}")))?;
    let status = response.status();
    let code = status.as_u16();
    let body = response.text().unwrap_or_default();

    if status.is_redirection() {
        return Err(HttpError::new(
            HttpErrorKind::Redirect,
            "服务端地址有误（发生重定向），请填写最终地址".to_string(),
        ));
    }
    if !status.is_success() {
        let message = extract_error_message(&body, code);
        let server_status = serde_json::from_str::<serde_json::Value>(&body)
            .ok()
            .and_then(|v| v.get("status").and_then(|s| s.as_str()).map(String::from));
        let kind = if code == 401 || code == 403 {
            HttpErrorKind::Auth
        } else {
            HttpErrorKind::Other
        };
        return Err(HttpError {
            kind,
            status_code: Some(code),
            server_status,
            message,
        });
    }
    serde_json::from_str(&body).map_err(|e| {
        HttpError::new(
            HttpErrorKind::Other,
            format!("服务端响应不是有效 JSON：{e}"),
        )
    })
}

// ---------------------------------------------------------------------------
// 运行态与通知
// ---------------------------------------------------------------------------

fn update_runtime<F: FnOnce(&mut RuntimeState)>(app: &AppHandle, apply: F) {
    if let Some(state) = app.try_state::<AppState>() {
        apply(&mut lock(&state.runtime));
    }
}

fn build_status_payload(app: &AppHandle) -> ProbeStatusPayload {
    let (cfg, config_error) = match load_config() {
        Ok(cfg) => (cfg, None),
        Err(error) => (ProbeConfigFile::default(), Some(error)),
    };
    let authenticated = config_error.is_none() && !cfg.token.is_empty();
    let (snapshot_present, snapshot_policy_count, snapshot_synced_at) = load_snapshot_meta();

    let mut runtime = RuntimeState::default();
    let mut watch_running = false;
    if let Some(state) = app.try_state::<AppState>() {
        runtime = lock(&state.runtime).clone();
        watch_running = is_watch_running(&state);
    }

    let connection_state = if !authenticated {
        STATE_UNAUTHENTICATED.to_string()
    } else if runtime.connection_state.is_empty() || runtime.connection_state == STATE_UNAUTHENTICATED {
        STATE_CONNECTING.to_string()
    } else {
        runtime.connection_state.clone()
    };

    ProbeStatusPayload {
        authenticated,
        connection_state,
        server_url: cfg.server_url,
        device_id: cfg.device_id,
        hostname: detect_hostname(),
        os_platform: detect_os_platform(),
        app_version: APP_VERSION.to_string(),
        actor_id: cfg.actor_id,
        label: cfg.label,
        fail_mode: cfg.fail_mode,
        sources: cfg.sources,
        detected_agents: detect_local_agents(),
        hook_installed: is_hook_installed(),
        hook_settings_path: claude_settings_path().to_string_lossy().to_string(),
        watch_running,
        watch_enabled: load_app_settings(app).watch_enabled,
        watch_note: runtime.watch_note,
        watch_error: runtime.watch_error,
        autostart_enabled: app.autolaunch().is_enabled().unwrap_or(false),
        snapshot_present,
        snapshot_policy_count,
        snapshot_synced_at,
        policies_updated_at: runtime.policies_updated_at,
        last_heartbeat_at: runtime.last_heartbeat_at,
        last_sync_at: runtime.last_sync_at.clone().or_else(load_state_last_sync_at),
        last_sync_summary: runtime.last_sync_summary,
        last_error: runtime.last_error,
        config_error,
        bundled_runtime: resolve_probe_runner(app).bundled,
    }
}

fn emit_status(app: &AppHandle) {
    let _ = app.emit(EVENT_STATUS_CHANGED, build_status_payload(app));
}

/// 同一异常状态只弹一次系统通知；恢复在线后 last_notified_state 被清空，再次异常会重新提醒。
fn send_notification_once(app: &AppHandle, target_state: &str, title: &str, body: &str) {
    let should_notify = if let Some(state) = app.try_state::<AppState>() {
        let mut runtime = lock(&state.runtime);
        if runtime.last_notified_state.as_deref() == Some(target_state) {
            false
        } else {
            runtime.last_notified_state = Some(target_state.to_string());
            true
        }
    } else {
        false
    };
    if should_notify {
        let _ = app
            .notification()
            .builder()
            .title(title)
            .body(body)
            .show();
    }
}

/// 心跳 / 快照 / watch 上报遇到 401、403 时的统一处理：
/// 立即停止后台采集（不自动重启）、清除采集自启偏好、切换状态并只通知一次。
fn handle_auth_revoked_or_quarantined(app: &AppHandle, quarantined: bool, detail: String) {
    if let Some(state) = app.try_state::<AppState>() {
        stop_watch(&state);
    }
    set_watch_preference(app, false);

    let (new_state, title, body) = if quarantined {
        (
            STATE_QUARANTINED,
            "AgentLens Probe · 设备已隔离",
            "此设备已被管理员隔离，后台日志采集已自动停止。请联系管理员解封。",
        )
    } else {
        (
            STATE_INVALID,
            "AgentLens Probe · 凭证已失效",
            "设备凭证无效或已被吊销，后台日志采集已自动停止，请重新登录绑定。",
        )
    };
    update_runtime(app, |rt| {
        rt.connection_state = new_state.to_string();
        rt.last_error = Some(detail);
        rt.watch_note = None;
    });
    send_notification_once(app, new_state, title, body);
    emit_status(app);
}

/// 把一次失败的请求映射到运行态；返回可直接展示给用户的错误文案。
fn apply_http_failure(app: &AppHandle, error: HttpError) -> String {
    let message = error.message.clone();
    match error.kind {
        HttpErrorKind::Auth => handle_auth_revoked_or_quarantined(
            app,
            error.is_quarantined_rejection(),
            message.clone(),
        ),
        HttpErrorKind::Network | HttpErrorKind::Redirect | HttpErrorKind::Other => {
            update_runtime(app, |rt| {
                rt.connection_state = STATE_OFFLINE.to_string();
                rt.last_error = Some(message.clone());
            });
            emit_status(app);
        }
    }
    message
}

// ---------------------------------------------------------------------------
// 后台采集子进程
// ---------------------------------------------------------------------------

fn is_watch_running(state: &AppState) -> bool {
    lock(&state.watch.proc).is_some()
}

/// 停止并回收采集子进程；返回此前是否存在托管中的子进程。
fn stop_watch(state: &AppState) -> bool {
    state.watch.generation.fetch_add(1, Ordering::SeqCst);
    let taken = lock(&state.watch.proc).take();
    let Some(mut proc) = taken else {
        return false;
    };
    let _ = proc.child.kill();
    let _ = proc.child.wait();
    true
}

fn start_watch(app: &AppHandle, sources: Vec<String>) -> Result<(), String> {
    let state = app
        .try_state::<AppState>()
        .ok_or_else(|| "应用状态未初始化".to_string())?;
    let cfg = load_config()?;
    if cfg.token.is_empty() {
        return Err("尚未绑定设备，无法启动后台日志采集".to_string());
    }

    stop_watch(&state);
    let runner = resolve_probe_runner(app);
    let mut cmd = build_watch_command(&runner, &sources);
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    apply_runner_env(&mut cmd, &runner);
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动后台日志采集失败：{e}"))?;

    let generation = state.watch.generation.load(Ordering::SeqCst);
    if let Some(stdout) = child.stdout.take() {
        spawn_watch_stdout_reader(app.clone(), stdout);
    }
    if let Some(stderr) = child.stderr.take() {
        spawn_watch_stderr_reader(app.clone(), stderr);
    }
    // stdin 写入端由 Child 持有、直到 stop_watch 才释放：这是子进程判断「托管方是否还活着」的依据
    *lock(&state.watch.auth_status) = None;
    *lock(&state.watch.started_at) = Some(Instant::now());
    *lock(&state.watch.proc) = Some(WatchProcess {
        child,
        sources: sources.clone(),
        generation,
    });
    update_runtime(app, |rt| rt.watch_note = None);
    drop(state);

    spawn_watch_monitor(app.clone(), generation, sources);
    Ok(())
}

fn spawn_watch_stdout_reader(app: AppHandle, stream: impl Read + Send + 'static) {
    thread::spawn(move || {
        let reader = BufReader::new(stream);
        let mut buffer = String::new();
        for line in reader.lines().map_while(Result::ok) {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            // watch 每轮以缩进多行 JSON 输出结果，逐行拼接直到成为完整对象
            buffer.push_str(trimmed);
            let Ok(report) = serde_json::from_str::<serde_json::Value>(&buffer) else {
                if buffer.len() > 262_144 {
                    buffer.clear();
                }
                continue;
            };
            buffer.clear();
            handle_watch_report(&app, &report);
        }
    });
}

fn spawn_watch_stderr_reader(app: AppHandle, stream: impl Read + Send + 'static) {
    thread::spawn(move || {
        let reader = BufReader::new(stream);
        for line in reader.lines().map_while(Result::ok) {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            // 只保留最后一行（异常堆栈的结尾通常最有信息量），由随后的心跳/监控线程统一推送状态
            update_runtime(&app, |rt| rt.watch_error = Some(trimmed.to_string()));
        }
    });
}

fn handle_watch_report(app: &AppHandle, report: &serde_json::Value) {
    let pushed = report.get("pushed").and_then(|v| v.as_u64()).unwrap_or(0);
    let scanned = report.get("scanned").and_then(|v| v.as_u64()).unwrap_or(0);
    let skipped = report.get("skipped").and_then(|v| v.as_u64()).unwrap_or(0);
    let last_sync = report
        .get("last_sync_at")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    let auth_error = report.get("auth_error").filter(|v| v.is_object());
    let auth_code = auth_error
        .and_then(|v| v.get("status_code"))
        .and_then(|v| v.as_u64())
        .and_then(|c| u16::try_from(c).ok());

    let summary = match auth_error {
        Some(_) => format!(
            "上报被服务端拒绝（HTTP {}），后台采集已停止",
            auth_code.unwrap_or(0)
        ),
        None => {
            let errors = report
                .get("errors")
                .and_then(|v| v.as_array())
                .map(|items| items.len())
                .unwrap_or(0);
            if errors > 0 {
                format!("同步异常：{errors} 项失败（已同步 {pushed} 条，扫描 {scanned}）")
            } else {
                format!("已同步 {pushed} 条（扫描 {scanned}，跳过 {skipped}）")
            }
        }
    };

    if auth_error.is_some() {
        if let Some(state) = app.try_state::<AppState>() {
            *lock(&state.watch.auth_status) = auth_code;
        }
    }
    update_runtime(app, |rt| {
        if last_sync.is_some() {
            rt.last_sync_at = last_sync;
        }
        rt.last_sync_summary = Some(summary);
    });
    emit_status(app);
}

enum WatchExit {
    Code(ExitStatus),
    Unknown,
}

/// 监控线程：回收退出状态（不留僵尸进程），并按退出码决定「鉴权终止」还是「退避重启」。
fn spawn_watch_monitor(app: AppHandle, generation: u64, sources: Vec<String>) {
    thread::spawn(move || {
        let Some(state) = app.try_state::<AppState>() else {
            return;
        };
        loop {
            thread::sleep(Duration::from_millis(750));
            if state.stop_heartbeat.load(Ordering::SeqCst) {
                return;
            }

            let mut exited: Option<WatchExit> = None;
            {
                let mut guard = lock(&state.watch.proc);
                match guard.as_mut() {
                    Some(proc) if proc.generation == generation => match proc.child.try_wait() {
                        Ok(Some(status)) => exited = Some(WatchExit::Code(status)),
                        Ok(None) => {}
                        Err(_) => exited = Some(WatchExit::Unknown),
                    },
                    // 已被用户重新开关或已退出登录：本子进程不再由该监控线程负责
                    _ => return,
                }
                if exited.is_some() {
                    // try_wait 已取回退出状态；这里只移除句柄，不会留下僵尸进程
                    *guard = None;
                }
            }
            let Some(exit) = exited else {
                continue;
            };
            handle_watch_exit(&app, &state, generation, exit, sources);
            return;
        }
    });
}

fn wait_for_watch_auth_status(state: &AppState, timeout: Duration) -> Option<u16> {
    let deadline = Instant::now() + timeout;
    loop {
        if let Some(code) = *lock(&state.watch.auth_status) {
            return Some(code);
        }
        if Instant::now() >= deadline {
            return None;
        }
        thread::sleep(Duration::from_millis(50));
    }
}

fn describe_watch_exit(exit: &WatchExit) -> String {
    match exit {
        WatchExit::Code(status) => match status.code() {
            Some(code) => format!("退出码 {code}"),
            None => "被信号终止".to_string(),
        },
        WatchExit::Unknown => "进程状态丢失".to_string(),
    }
}

fn handle_watch_exit(
    app: &AppHandle,
    state: &AppState,
    generation: u64,
    exit: WatchExit,
    sources: Vec<String>,
) {
    let ran_long = lock(&state.watch.started_at)
        .is_some_and(|started| started.elapsed() >= Duration::from_secs(WATCH_HEALTHY_SECS));
    *lock(&state.watch.started_at) = None;
    // 稳定运行过一段时间的子进程再次异常时，重新给予完整的重启预算
    if ran_long {
        state.watch.restart_attempts.store(0, Ordering::SeqCst);
    }

    let exit_code = match &exit {
        WatchExit::Code(status) => status.code(),
        WatchExit::Unknown => None,
    };
    if exit_code == Some(WATCH_EXIT_AUTH_ERROR) {
        // watch 在服务端对上报返回 401/403 后以退出码 3 自行退出：与心跳 401/403 同等处理——
        // 停止托管、不自动重启、切换状态并通知。具体是 401 还是 403 取自其最后一条结果。
        let auth_status = wait_for_watch_auth_status(state, Duration::from_secs(2));
        let quarantined = auth_status == Some(403);
        let detail = match auth_status {
            Some(code) => format!("后台采集上报被服务端拒绝（HTTP {code}）"),
            None => "后台采集上报被服务端拒绝，设备凭证无效或已被隔离".to_string(),
        };
        handle_auth_revoked_or_quarantined(app, quarantined, detail);
        if auth_status.is_none() {
            // 退出前未拿到具体状态码：立即补一次心跳，由服务端裁决是「已隔离」还是「凭证失效」
            let handle = app.clone();
            thread::spawn(move || send_heartbeat_once(&handle));
        }
        return;
    }

    let exit_desc = describe_watch_exit(&exit);
    if state.stop_heartbeat.load(Ordering::SeqCst) {
        return;
    }
    let attempts = state.watch.restart_attempts.fetch_add(1, Ordering::SeqCst);
    if attempts >= WATCH_MAX_RESTARTS {
        state.watch.restart_attempts.store(0, Ordering::SeqCst);
        update_runtime(app, |rt| {
            rt.watch_note = None;
            rt.watch_error = Some(format!(
                "后台日志采集连续异常退出（{exit_desc}），已停止自动重启，请在排查后重新开启"
            ));
        });
        emit_status(app);
        return;
    }
    let delay_secs = WATCH_RESTART_BACKOFF_SECS
        .get(attempts as usize)
        .copied()
        .unwrap_or(120);
    update_runtime(app, |rt| {
        rt.watch_note = Some(format!(
            "后台采集异常退出（{exit_desc}），{delay_secs} 秒后自动重启"
        ));
    });
    emit_status(app);

    // 分片等待；期间若用户重新开关、退出登录或应用退出（代数变化）则放弃重启
    let mut waited_ms: u64 = 0;
    while waited_ms < delay_secs * 1000 {
        thread::sleep(Duration::from_millis(500));
        waited_ms += 500;
        if state.stop_heartbeat.load(Ordering::SeqCst)
            || state.watch.generation.load(Ordering::SeqCst) != generation
        {
            return;
        }
    }
    // 重启前再确认仍处于已绑定状态
    match load_config() {
        Ok(cfg) if !cfg.token.is_empty() => {}
        _ => return,
    }
    update_runtime(app, |rt| rt.watch_note = None);
    if let Err(error) = start_watch(app, sources) {
        update_runtime(app, |rt| rt.watch_error = Some(error));
    }
    emit_status(app);
}

/// 开机自启或重新打开应用时，按上次的开关状态恢复后台采集。
fn restore_watch_after_launch(app: AppHandle) {
    thread::spawn(move || {
        // 稍作等待，避免与首帧渲染争抢
        thread::sleep(Duration::from_millis(1500));
        let Some(state) = app.try_state::<AppState>() else {
            return;
        };
        if state.stop_heartbeat.load(Ordering::SeqCst) || !load_app_settings(&app).watch_enabled {
            return;
        }
        let sources = match load_config() {
            Ok(cfg) if !cfg.token.is_empty() => cfg.sources,
            _ => return,
        };
        state.watch.restart_attempts.store(0, Ordering::SeqCst);
        if let Err(error) = start_watch(&app, sources) {
            update_runtime(&app, |rt| rt.watch_error = Some(error));
        }
        emit_status(&app);
    });
}

// ---------------------------------------------------------------------------
// 策略快照与心跳
// ---------------------------------------------------------------------------

fn save_snapshot(snapshot: &serde_json::Value) -> Result<(), String> {
    if !snapshot.is_object() {
        return Err("策略快照格式无效（非 JSON 对象）".to_string());
    }
    atomic_write_json(&snapshot_file_path(), snapshot)
}

fn fetch_and_save_snapshot_blocking(app: &AppHandle) -> Result<(), String> {
    let cfg = load_config()?;
    if cfg.token.is_empty() {
        return Err("尚未绑定设备，无法同步策略".to_string());
    }
    let client = build_http_client(&cfg.server_url, cfg.timeout_s)?;
    let url = format!("{}/api/policies/snapshot", cfg.server_url);
    let request = client
        .get(&url)
        .header("X-Probe-Token", cfg.token.as_str());
    let response = match send_json_request(request) {
        Ok(value) => value,
        Err(error) => return Err(apply_http_failure(app, error)),
    };
    save_snapshot(&response)?;
    update_runtime(app, |rt| {
        rt.connection_state = STATE_ONLINE.to_string();
        rt.last_error = None;
        rt.last_notified_state = None;
        rt.last_refreshed_policies_at = rt.policies_updated_at.clone();
    });
    // 快照已更新：立即补一次心跳，把新的 snapshot_synced_at 上报给看板
    send_heartbeat_once(app);
    emit_status(app);
    Ok(())
}

fn send_heartbeat_once(app: &AppHandle) {
    let mut cfg = match load_config() {
        Ok(cfg) => cfg,
        Err(error) => {
            update_runtime(app, |rt| rt.last_error = Some(error));
            emit_status(app);
            return;
        }
    };
    if cfg.token.is_empty() {
        update_runtime(app, |rt| {
            rt.connection_state = STATE_UNAUTHENTICATED.to_string()
        });
        return;
    }
    if cfg.device_id.is_empty() {
        if let Ok(device_id) = update_config(|current| {
            ensure_device_id(current);
            current.device_id.clone()
        }) {
            cfg.device_id = device_id;
        }
    }

    let state = app.try_state::<AppState>();
    let watch_running = state
        .as_ref()
        .map(|s| is_watch_running(s))
        .unwrap_or(false);
    let active_sources: Vec<String> = match state.as_ref().filter(|_| watch_running) {
        Some(s) => lock(&s.watch.proc)
            .as_ref()
            .map(|proc| proc.sources.clone())
            .unwrap_or_default(),
        None => Vec::new(),
    };

    let (snapshot_present, _, snapshot_synced_at) = load_snapshot_meta();
    let payload = serde_json::json!({
        "device_id": cfg.device_id.clone(),
        "hostname": detect_hostname(),
        "os_platform": detect_os_platform(),
        "app_version": APP_VERSION,
        "hook_installed": is_hook_installed(),
        "watch_running": watch_running,
        "active_sources": active_sources,
        "detected_agents": detect_local_agents(),
        "snapshot_synced_at": snapshot_synced_at.clone(),
        "fail_mode": cfg.fail_mode.clone(),
    });

    let client = match build_http_client(&cfg.server_url, cfg.timeout_s) {
        Ok(client) => client,
        Err(error) => {
            update_runtime(app, |rt| {
                rt.connection_state = STATE_OFFLINE.to_string();
                rt.last_error = Some(error);
            });
            emit_status(app);
            return;
        }
    };
    let url = format!("{}/api/probe/heartbeat", cfg.server_url);
    let request = client
        .post(&url)
        .header("X-Probe-Token", cfg.token.as_str())
        .json(&payload);
    let response = match send_json_request(request) {
        Ok(value) => value,
        Err(error) => {
            apply_http_failure(app, error);
            return;
        }
    };

    // 服务端在 2xx 里也应明确给出状态；quarantined 说明主体或设备在两次心跳之间被隔离
    let server_status = response
        .get("status")
        .and_then(|v| v.as_str())
        .unwrap_or_default();
    if server_status == "quarantined" {
        handle_auth_revoked_or_quarantined(
            app,
            true,
            "设备已被管理员隔离".to_string(),
        );
        return;
    }

    let server_actor = response
        .get("actor_id")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(String::from);
    if let Some(actor_id) = server_actor {
        if actor_id != cfg.actor_id {
            let _ = update_config(|current| current.actor_id = actor_id.clone());
        }
    }

    let server_time = response
        .get("server_time")
        .and_then(|v| v.as_str())
        .map(String::from);
    let policies_updated_at = response
        .get("policies_updated_at")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(String::from);
    let last_refreshed_at: Option<String> = state
        .as_ref()
        .map(|s| lock(&s.runtime).last_refreshed_policies_at.clone())
        .unwrap_or(None);
    let remote_policies_at = policies_updated_at.as_deref();
    // 同一策略版本只自动拉取一次：即使服务端时间戳恒新于本地快照时间（如策略文件 mtime 异常）也不会循环拉取
    let already_refreshed =
        remote_policies_at.is_some() && remote_policies_at == last_refreshed_at.as_deref();
    let newer_than_snapshot = remote_policies_at
        .map(|remote| is_remote_timestamp_newer(remote, snapshot_synced_at.as_deref()))
        .unwrap_or(false);
    let need_refresh = !already_refreshed && (!snapshot_present || newer_than_snapshot);

    update_runtime(app, |rt| {
        rt.connection_state = STATE_ONLINE.to_string();
        rt.last_heartbeat_at = server_time;
        rt.policies_updated_at = policies_updated_at;
        rt.last_error = None;
        rt.last_notified_state = None;
    });
    emit_status(app);

    // 服务端策略比本地快照新（或本地尚无快照）时自动拉取一次
    if need_refresh {
        let _ = fetch_and_save_snapshot_blocking(app);
    }
}

fn spawn_heartbeat_thread(app: AppHandle, stop_flag: Arc<AtomicBool>) {
    thread::spawn(move || {
        // 启动后先上报一次，随后每 30s 一次；以 500ms 切片睡眠，保证退出时能及时结束
        send_heartbeat_once(&app);
        let ticks_per_interval = (HEARTBEAT_INTERVAL_SECS * 1000) / HEARTBEAT_TICK_MS;
        let mut ticks: u64 = 0;
        while !stop_flag.load(Ordering::SeqCst) {
            thread::sleep(Duration::from_millis(HEARTBEAT_TICK_MS));
            ticks += 1;
            if ticks >= ticks_per_interval {
                ticks = 0;
                if !stop_flag.load(Ordering::SeqCst) {
                    send_heartbeat_once(&app);
                }
            }
        }
    });
}

// ---------------------------------------------------------------------------
// 窗口与托盘
// ---------------------------------------------------------------------------

fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

/// 托盘左键：窗口位于前台时收起，否则（隐藏、被遮挡或失焦）唤起并置前。
fn toggle_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let in_front = window.is_visible().unwrap_or(false) && window.is_focused().unwrap_or(false);
        if in_front {
            let _ = window.hide();
        } else {
            let _ = window.unminimize();
            let _ = window.show();
            let _ = window.set_focus();
        }
    }
}

fn shutdown_background_tasks(app: &AppHandle) {
    if let Some(state) = app.try_state::<AppState>() {
        state.stop_heartbeat.store(true, Ordering::SeqCst);
        stop_watch(&state);
    }
}

fn begin_exit(app: &AppHandle) {
    shutdown_background_tasks(app);
    app.exit(0);
}

// ---------------------------------------------------------------------------
// IPC 命令（参数在 JS 侧为 camelCase，Tauri 默认转换为 snake_case）
// ---------------------------------------------------------------------------

#[tauri::command]
async fn probe_status(app: AppHandle) -> Result<ProbeStatusPayload, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<ProbeStatusPayload, String> {
        Ok(build_status_payload(&app))
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn probe_test_server(server_url: String) -> Result<TestServerResult, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<TestServerResult, String> {
        let base = match validate_server_url(&server_url) {
            Ok(url) => url,
            Err(message) => {
                return Ok(TestServerResult {
                    ok: false,
                    status_code: None,
                    latency_ms: 0,
                    message,
                })
            }
        };
        let client = build_http_client(&base, 5.0)?;
        let start = Instant::now();
        let request = client.get(format!("{base}/api/health"));
        let (ok, status_code, message) = match request.send() {
            Ok(resp) => {
                let code = resp.status().as_u16();
                if resp.status().is_success() {
                    (
                        true,
                        Some(code),
                        format!("连接成功（{} ms）", start.elapsed().as_millis()),
                    )
                } else if resp.status().is_redirection() {
                    (
                        false,
                        Some(code),
                        "服务端地址有误（发生重定向），请填写最终地址".to_string(),
                    )
                } else {
                    (false, Some(code), format!("服务端响应异常（HTTP {code}）"))
                }
            }
            Err(e) => (false, None, format!("无法连接服务端：{e}。{CONNECT_HINT}")),
        };
        let latency_ms = start.elapsed().as_millis() as u64;
        Ok(TestServerResult {
            ok,
            status_code,
            latency_ms,
            message,
        })
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn probe_enroll(
    app: AppHandle,
    server_url: String,
    username: String,
    password: String,
    target_actor_id: Option<String>,
    label: Option<String>,
) -> Result<ProbeStatusPayload, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<ProbeStatusPayload, String> {
        let clean_server = validate_server_url(&server_url)?;
        let clean_user = username.trim().to_string();
        if clean_user.is_empty() || password.is_empty() {
            return Err("请输入用户名和密码".to_string());
        }
        let target_actor = target_actor_id
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty());
        let dev_label = label
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty());

        // 请求前先把 device_id 落盘：同一 device_id + actor_id 重新登录时，服务端据此自动吊销旧 Token
        let (device_id, timeout_s) = update_config(|cfg| {
            ensure_device_id(cfg);
            (cfg.device_id.clone(), cfg.timeout_s)
        })?;

        // 管理员密码只进入这一次请求体；请求构造完成即释放明文——不落盘、不写日志
        let mut body = serde_json::Map::new();
        body.insert(
            "username".to_string(),
            serde_json::Value::String(clean_user),
        );
        body.insert(
            "password".to_string(),
            serde_json::Value::String(password),
        );
        body.insert(
            "target_actor_id".to_string(),
            serde_json::Value::String(target_actor.clone().unwrap_or_default()),
        );
        body.insert(
            "device_id".to_string(),
            serde_json::Value::String(device_id.clone()),
        );
        body.insert(
            "hostname".to_string(),
            serde_json::Value::String(detect_hostname()),
        );
        body.insert(
            "os_platform".to_string(),
            serde_json::Value::String(detect_os_platform()),
        );
        body.insert(
            "app_version".to_string(),
            serde_json::Value::String(APP_VERSION.to_string()),
        );
        body.insert(
            "label".to_string(),
            serde_json::Value::String(dev_label.clone().unwrap_or_default()),
        );

        // .json() 在此已完成序列化（请求体持有的是字节副本），随即释放含明文密码的 JSON 值
        let body = serde_json::Value::Object(body);
        let client = build_http_client(&clean_server, timeout_s.max(8.0))?;
        let url = format!("{clean_server}/api/probe/enroll");
        let request = client.post(&url).json(&body);
        drop(body);
        let response = match send_json_request(request) {
            Ok(value) => value,
            Err(error) => return Err(error.message),
        };

        let token = response
            .get("token")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|t| !t.is_empty())
            .ok_or_else(|| "服务端未返回有效设备 Token".to_string())?
            .to_string();
        let server_device_id = response
            .get("device_id")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(device_id.as_str());
        let actor_id = response
            .get("actor_id")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .unwrap_or_default()
            .to_string();
        let final_label = response
            .get("label")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .or(dev_label)
            .unwrap_or_default();
        let policies_updated_at = response
            .get("policies_updated_at")
            .and_then(|v| v.as_str())
            .map(String::from);

        // 仅持久化设备 Token 与非敏感元数据；管理员密码与管理员会话 Cookie 绝不落盘
        update_config(|cfg| {
            cfg.server_url = clean_server.clone();
            cfg.token = token;
            cfg.device_id = server_device_id.to_string();
            cfg.actor_id = actor_id.clone();
            cfg.label = final_label.clone();
        })?;
        if let Some(snapshot) = response.get("snapshot").filter(|v| v.is_object()) {
            save_snapshot(snapshot)?;
        }

        // 重新登录会轮换设备 Token：若此前已有采集子进程在跑，需要用新 Token 重启
        let mut resume_sources: Option<Vec<String>> = None;
        if let Some(state) = app.try_state::<AppState>() {
            let running_sources = lock(&state.watch.proc)
                .as_ref()
                .map(|proc| proc.sources.clone());
            stop_watch(&state);
            resume_sources = running_sources;
        }
        update_runtime(&app, |rt| {
            rt.connection_state = STATE_ONLINE.to_string();
            rt.last_error = None;
            rt.last_notified_state = None;
            rt.policies_updated_at = policies_updated_at.clone();
            // 绑定响应已内含当前策略快照，这一版策略无需再拉取
            rt.last_refreshed_policies_at = policies_updated_at;
        });
        if let Some(sources) = resume_sources {
            if let Err(error) = start_watch(&app, sources) {
                update_runtime(&app, |rt| rt.watch_error = Some(error));
            }
        }

        // 绑定成功后立刻上报一次心跳（附带 Hook / Agent 状态）
        send_heartbeat_once(&app);
        let payload = build_status_payload(&app);
        let _ = app.emit(EVENT_STATUS_CHANGED, payload.clone());
        Ok(payload)
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn probe_logout(app: AppHandle, uninstall_hook: bool) -> Result<ProbeStatusPayload, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<ProbeStatusPayload, String> {
        if let Some(state) = app.try_state::<AppState>() {
            stop_watch(&state);
        }

        let cfg = load_config()?;
        if !cfg.token.is_empty() {
            // 通知服务端吊销当前 Token；失败（如离线）不阻塞本地解绑
            if let Ok(client) = build_http_client(&cfg.server_url, 4.0) {
                let url = format!("{}/api/probe/logout", cfg.server_url);
                let request = client
                    .post(&url)
                    .header("X-Probe-Token", cfg.token.as_str());
                let _ = request.send();
            }
        }

        let mut hook_error: Option<String> = None;
        if uninstall_hook && is_hook_installed() {
            let runner = resolve_probe_runner(&app);
            if let Err(error) = set_hook_installed(&runner, false) {
                hook_error = Some(error);
            }
        }

        update_config(|current| {
            current.token.clear();
            current.actor_id.clear();
        })?;
        set_watch_preference(&app, false);
        update_runtime(&app, |rt| {
            rt.connection_state = STATE_UNAUTHENTICATED.to_string();
            rt.last_heartbeat_at = None;
            rt.last_error = None;
            rt.watch_note = None;
            rt.last_notified_state = None;
            rt.policies_updated_at = None;
            rt.last_refreshed_policies_at = None;
        });

        let payload = build_status_payload(&app);
        let _ = app.emit(EVENT_STATUS_CHANGED, payload.clone());
        match hook_error {
            Some(error) => Err(error),
            None => Ok(payload),
        }
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn probe_refresh_snapshot(app: AppHandle) -> Result<ProbeStatusPayload, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<ProbeStatusPayload, String> {
        fetch_and_save_snapshot_blocking(&app)?;
        Ok(build_status_payload(&app))
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn probe_set_fail_mode(app: AppHandle, fail_mode: String) -> Result<ProbeStatusPayload, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<ProbeStatusPayload, String> {
        let normalized = fail_mode.trim().to_lowercase();
        if !VALID_FAIL_MODES.contains(&normalized.as_str()) {
            return Err(format!("不支持的降级模式：{fail_mode}"));
        }
        update_config(|cfg| cfg.fail_mode = normalized)?;
        send_heartbeat_once(&app);
        let payload = build_status_payload(&app);
        let _ = app.emit(EVENT_STATUS_CHANGED, payload.clone());
        Ok(payload)
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn probe_toggle_hook(app: AppHandle, enabled: bool) -> Result<ProbeStatusPayload, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<ProbeStatusPayload, String> {
        if enabled {
            let cfg = load_config()?;
            if cfg.token.is_empty() {
                return Err("请先登录绑定设备，再开启 Claude Code 实时拦截 Hook".to_string());
            }
        }
        let runner = resolve_probe_runner(&app);
        set_hook_installed(&runner, enabled)?;
        send_heartbeat_once(&app);
        let payload = build_status_payload(&app);
        let _ = app.emit(EVENT_STATUS_CHANGED, payload.clone());
        Ok(payload)
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn probe_toggle_watch(
    app: AppHandle,
    enabled: bool,
    sources: Vec<String>,
) -> Result<ProbeStatusPayload, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<ProbeStatusPayload, String> {
        let cleaned = sanitize_sources_input(&sources);
        if enabled && cleaned.is_empty() {
            return Err("请至少选择一个采集源".to_string());
        }
        let persisted = if cleaned.is_empty() {
            default_sources()
        } else {
            cleaned.clone()
        };
        update_config(|cfg| cfg.sources = persisted.clone())?;
        update_runtime(&app, |rt| rt.watch_error = None);

        if enabled {
            let state = app
                .try_state::<AppState>()
                .ok_or_else(|| "应用状态未初始化".to_string())?;
            state.watch.restart_attempts.store(0, Ordering::SeqCst);
            start_watch(&app, cleaned)?;
            set_watch_preference(&app, true);
        } else {
            if let Some(state) = app.try_state::<AppState>() {
                stop_watch(&state);
            }
            set_watch_preference(&app, false);
            update_runtime(&app, |rt| rt.watch_note = None);
        }

        send_heartbeat_once(&app);
        let payload = build_status_payload(&app);
        let _ = app.emit(EVENT_STATUS_CHANGED, payload.clone());
        Ok(payload)
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn probe_set_autostart(app: AppHandle, enabled: bool) -> Result<ProbeStatusPayload, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<ProbeStatusPayload, String> {
        let manager = app.autolaunch();
        if enabled {
            manager
                .enable()
                .map_err(|e| format!("启用开机自启失败：{e}"))?;
        } else {
            manager
                .disable()
                .map_err(|e| format!("关闭开机自启失败：{e}"))?;
        }
        let payload = build_status_payload(&app);
        let _ = app.emit(EVENT_STATUS_CHANGED, payload.clone());
        Ok(payload)
    })
    .await
    .map_err(|e| format!("任务执行异常：{e}"))?
}

#[tauri::command]
async fn window_hide(app: AppHandle) -> Result<(), String> {
    if let Some(window) = app.get_webview_window("main") {
        window
            .hide()
            .map_err(|e| format!("隐藏面板失败：{e}"))?;
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// 应用入口
// ---------------------------------------------------------------------------

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    // 托盘菜单：打开面板 / 立即同步策略 / 退出
    let open_item = MenuItem::with_id(app, MENU_OPEN, "打开面板", true, None::<&str>)?;
    let sync_item = MenuItem::with_id(app, MENU_SYNC, "立即同步策略", true, None::<&str>)?;
    let separator = PredefinedMenuItem::separator(app)?;
    let quit_item = MenuItem::with_id(app, MENU_QUIT, "退出", true, None::<&str>)?;
    let tray_menu = Menu::with_items(app, &[&open_item, &sync_item, &separator, &quit_item])?;

    let mut tray_builder = TrayIconBuilder::with_id(TRAY_ID)
        .tooltip("AgentLens Probe")
        .menu(&tray_menu)
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                toggle_main_window(tray.app_handle());
            }
        })
        .on_menu_event(|app_handle, event| match event.id.as_ref() {
            MENU_OPEN => show_main_window(app_handle),
            MENU_SYNC => {
                let handle = app_handle.clone();
                thread::spawn(move || {
                    let _ = fetch_and_save_snapshot_blocking(&handle);
                });
            }
            MENU_QUIT => begin_exit(app_handle),
            _ => {}
        });
    if let Some(icon) = app.default_window_icon() {
        tray_builder = tray_builder.icon(icon.clone());
    }
    // 托盘图标由应用资源表持有（引用计数），局部句柄离开作用域后不会消失
    let _tray = tray_builder.build(app)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .manage(AppState::default())
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            show_main_window(app);
        }))
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec!["--hidden"]),
        ))
        .plugin(tauri_plugin_notification::init())
        .invoke_handler(tauri::generate_handler![
            probe_status,
            probe_test_server,
            probe_enroll,
            probe_logout,
            probe_refresh_snapshot,
            probe_set_fail_mode,
            probe_toggle_hook,
            probe_toggle_watch,
            probe_set_autostart,
            window_hide
        ])
        .setup(|app| {
            let handle = app.handle();
            build_tray(handle)?;

            // 窗口在配置里默认不可见：由开机自启携带 --hidden 时保持隐藏，否则在此唤起
            if !env::args().any(|arg| arg == "--hidden") {
                show_main_window(handle);
            }

            // 启动后台 30s 心跳守护线程
            let stop_flag = handle
                .try_state::<AppState>()
                .map(|state| Arc::clone(&state.stop_heartbeat))
                .unwrap_or_else(|| Arc::new(AtomicBool::new(false)));
            spawn_heartbeat_thread(handle.clone(), stop_flag);
            restore_watch_after_launch(handle.clone());

            Ok(())
        })
        .on_window_event(|window, event| {
            // 关闭面板只是隐藏到托盘，守护进程继续运行
            if let WindowEvent::CloseRequested { api, .. } = event {
                let _ = window.hide();
                api.prevent_close();
            }
        })
        .build(tauri::generate_context!())
        .expect("构建 AgentLens Probe 托盘应用失败");

    app.run(|app_handle, event| match event {
        RunEvent::Exit => shutdown_background_tasks(app_handle),
        RunEvent::ExitRequested { .. } => shutdown_background_tasks(app_handle),
        // macOS：点击 Dock 图标时唤起（或置前）面板
        #[cfg(target_os = "macos")]
        RunEvent::Reopen { .. } => show_main_window(app_handle),
        _ => {}
    });
}
