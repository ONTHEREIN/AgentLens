use serde::{Deserialize, Serialize};
use std::fs::{self, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
#[cfg(target_os = "macos")]
use tauri::menu::{MenuBuilder, MenuItemBuilder, PredefinedMenuItem, SubmenuBuilder};
use tauri::{AppHandle, Emitter, Manager, RunEvent, State, Url};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_notification::{NotificationExt, PermissionState};
use tauri_plugin_opener::OpenerExt;
use uuid::Uuid;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const MAX_LOG_BYTES: u64 = 5 * 1024 * 1024;
const STARTUP_TIMEOUT_SECS: u64 = 20;

const MENU_SWITCH_WORKSPACE: &str = "switch_workspace";
const MENU_OPEN_WORKSPACE: &str = "open_workspace";
const MENU_DEFAULT_WORKSPACE: &str = "default_workspace";
const MENU_RESET_DEMO: &str = "reset_demo";
const MENU_RELOAD_PAGE: &str = "reload_page";
const MENU_OPEN_LOGS: &str = "open_logs";

const LAN_ACCESS_MODES: [&str; 3] = ["off", "probe", "full"];

#[derive(Debug, Default, Serialize, Deserialize)]
struct DesktopSettings {
    #[serde(default)]
    workspace_dir: Option<String>,
    /// 局域网接入模式：off（默认仅回环）/ probe（仅放行探针接口）/ full（完整审计台）
    #[serde(default)]
    lan_access_mode: String,
}

fn normalize_lan_access_mode(raw: &str) -> String {
    match raw.trim().to_ascii_lowercase().as_str() {
        "probe" => "probe".to_string(),
        "full" => "full".to_string(),
        _ => "off".to_string(),
    }
}

fn active_lan_access_mode(app: &AppHandle) -> String {
    normalize_lan_access_mode(&load_settings(app).lan_access_mode)
}

fn is_rfc1918_ipv4(ip: std::net::Ipv4Addr) -> bool {
    let octets = ip.octets();
    octets[0] == 10
        || (octets[0] == 172 && (16..=31).contains(&octets[1]))
        || (octets[0] == 192 && octets[1] == 168)
}

/// 从 ifconfig/ip/ipconfig 文本里提取 RFC1918 私网 IPv4（过滤回环、198.18 等 fake-ip 网段）。
fn parse_lan_ipv4_candidates(text: &str) -> Vec<String> {
    let mut found: Vec<String> = Vec::new();
    for token in text.split(|c: char| !(c.is_ascii_digit() || c == '.')) {
        if token.is_empty() {
            continue;
        }
        if let Ok(ip) = token.parse::<std::net::Ipv4Addr>() {
            if is_rfc1918_ipv4(ip) {
                let rendered = ip.to_string();
                if !found.contains(&rendered) {
                    found.push(rendered);
                }
            }
        }
    }
    found
}

fn detect_lan_ipv4_candidates() -> Vec<String> {
    let mut found: Vec<String> = Vec::new();
    let mut commands: Vec<(&str, Vec<&str>)> = Vec::new();
    #[cfg(target_os = "macos")]
    {
        commands.push(("/sbin/ifconfig", vec![]));
    }
    #[cfg(target_os = "linux")]
    {
        commands.push(("ip", vec!["-o", "-4", "addr", "show"]));
        commands.push(("ifconfig", vec![]));
    }
    #[cfg(target_os = "windows")]
    {
        commands.push(("ipconfig", vec![]));
    }
    for (program, args) in commands {
        let mut cmd = Command::new(program);
        cmd.args(&args);
        #[cfg(target_os = "windows")]
        cmd.creation_flags(CREATE_NO_WINDOW);
        if let Ok(output) = cmd.output() {
            if output.status.success() {
                let text = String::from_utf8_lossy(&output.stdout);
                for ip in parse_lan_ipv4_candidates(&text) {
                    if !found.contains(&ip) {
                        found.push(ip);
                    }
                }
            }
        }
    }
    if found.is_empty() {
        // 兜底：默认路由出口地址（UDP connect 不发包；仅接受 RFC1918）
        if let Ok(sock) = std::net::UdpSocket::bind("0.0.0.0:0") {
            if sock.connect("8.8.8.8:80").is_ok() {
                if let Ok(addr) = sock.local_addr() {
                    if let std::net::IpAddr::V4(v4) = addr.ip() {
                        if is_rfc1918_ipv4(v4) {
                            found.push(v4.to_string());
                        }
                    }
                }
            }
        }
    }
    found.sort_by_key(|ip| {
        if ip.starts_with("192.168.") {
            0
        } else if ip.starts_with("10.") {
            1
        } else {
            2
        }
    });
    found
}

fn detect_hostname() -> String {
    for key in ["HOSTNAME", "COMPUTERNAME"] {
        if let Ok(value) = std::env::var(key) {
            let trimmed = value.trim();
            if !trimmed.is_empty() {
                return trimmed.to_string();
            }
        }
    }
    if let Ok(output) = Command::new("hostname").output() {
        let name = String::from_utf8_lossy(&output.stdout).trim().to_string();
        if !name.is_empty() {
            return name;
        }
    }
    "unknown-host".to_string()
}

#[derive(Debug, Clone, Serialize)]
struct LanAccessInfoPayload {
    mode: String,
    port: Option<u16>,
    local_url: Option<String>,
    lan_urls: Vec<String>,
    hostname: String,
}

fn collect_lan_access_info(app: &AppHandle) -> LanAccessInfoPayload {
    let mode = active_lan_access_mode(app);
    let (port, local_url) = match app.try_state::<BackendManager>() {
        Some(manager) => {
            let port = manager
                .running
                .lock()
                .ok()
                .and_then(|guard| guard.as_ref().map(|backend| backend.port));
            let url = manager
                .status
                .lock()
                .ok()
                .and_then(|status| status.url.clone());
            (port, url)
        }
        None => (None, None),
    };
    let mut lan_urls = Vec::new();
    if mode != "off" {
        if let Some(p) = port {
            for ip in detect_lan_ipv4_candidates() {
                lan_urls.push(format!("http://{ip}:{p}"));
            }
        }
    }
    LanAccessInfoPayload {
        mode,
        port,
        local_url,
        lan_urls,
        hostname: detect_hostname(),
    }
}

#[derive(Debug, Clone, Serialize)]
struct StartupStatePayload {
    status: String,
    error: Option<String>,
    logs: Option<String>,
    url: Option<String>,
    first_run: bool,
}

#[derive(Debug, Deserialize)]
struct ReadySignal {
    #[allow(dead_code)]
    host: String,
    port: u16,
}

struct RunningBackend {
    child: Child,
    port: u16,
    shutdown_token: String,
}

struct BackendManager {
    running: Mutex<Option<RunningBackend>>,
    status: Mutex<StartupStatePayload>,
    splash_active: Mutex<bool>,
}

impl Default for BackendManager {
    fn default() -> Self {
        Self {
            running: Mutex::new(None),
            status: Mutex::new(StartupStatePayload {
                status: "正在启动本地审计服务…".to_string(),
                error: None,
                logs: None,
                url: None,
                first_run: false,
            }),
            splash_active: Mutex::new(true),
        }
    }
}

fn settings_file(app: &AppHandle) -> Result<PathBuf, String> {
    let dir = app
        .path()
        .app_config_dir()
        .map_err(|e| format!("无法获取配置目录：{e}"))?;
    fs::create_dir_all(&dir).map_err(|e| format!("无法创建配置目录：{e}"))?;
    Ok(dir.join("settings.json"))
}

fn load_settings(app: &AppHandle) -> DesktopSettings {
    settings_file(app)
        .ok()
        .and_then(|p| fs::read_to_string(p).ok())
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

fn save_settings(app: &AppHandle, settings: &DesktopSettings) -> Result<(), String> {
    let path = settings_file(app)?;
    let content = serde_json::to_string_pretty(settings)
        .map_err(|e| format!("序列化配置失败：{e}"))?;
    fs::write(path, content).map_err(|e| format!("写入配置失败：{e}"))
}

fn default_workspace_dir(app: &AppHandle) -> Result<PathBuf, String> {
    let base = app
        .path()
        .app_data_dir()
        .map_err(|e| format!("无法获取应用数据目录：{e}"))?;
    Ok(base.join("workspace"))
}

fn active_workspace_dir(app: &AppHandle) -> Result<PathBuf, String> {
    let settings = load_settings(app);
    if let Some(custom) = settings.workspace_dir {
        let p = PathBuf::from(custom);
        if !p.as_os_str().is_empty() {
            return Ok(p);
        }
    }
    default_workspace_dir(app)
}

fn log_dir(app: &AppHandle) -> Result<PathBuf, String> {
    let dir = app
        .path()
        .app_log_dir()
        .map_err(|e| format!("无法获取日志目录：{e}"))?;
    fs::create_dir_all(&dir).map_err(|e| format!("无法创建日志目录：{e}"))?;
    Ok(dir)
}

fn log_file_path(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(log_dir(app)?.join("server.log"))
}

fn rotate_log_if_needed(path: &Path) {
    if let Ok(meta) = fs::metadata(path) {
        if meta.len() > MAX_LOG_BYTES {
            let backup = path.with_extension("log.1");
            let _ = fs::remove_file(&backup);
            let _ = fs::rename(path, backup);
        }
    }
}

fn append_log_line(path: &Path, line: &str) {
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(path) {
        let _ = writeln!(file, "{line}");
    }
}

fn tail_log(path: &Path, max_lines: usize) -> String {
    let Ok(content) = fs::read_to_string(path) else {
        return String::new();
    };
    let lines: Vec<&str> = content.lines().collect();
    let start = lines.len().saturating_sub(max_lines);
    lines[start..].join("\n")
}

fn resolve_resources_root(app: &AppHandle) -> Result<PathBuf, String> {
    if let Ok(res_dir) = app.path().resource_dir() {
        let bundled = res_dir.join("resources");
        if bundled.join("app").is_dir() && bundled.join("python").is_dir() {
            return Ok(bundled);
        }
        if res_dir.join("app").is_dir() && res_dir.join("python").is_dir() {
            return Ok(res_dir);
        }
    }
    let dev_res = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("resources");
    if dev_res.join("app").is_dir() && dev_res.join("python").is_dir() {
        return Ok(dev_res);
    }
    Err("未找到内置 Python 运行时资源目录，请先运行 scripts/prepare_desktop_runtime.py".to_string())
}

fn resolve_python_exe(resources_root: &Path) -> Result<PathBuf, String> {
    let py_root = resources_root.join("python");
    #[cfg(target_os = "windows")]
    let candidates = [py_root.join("python.exe")];
    #[cfg(not(target_os = "windows"))]
    let candidates = [
        py_root.join("bin").join("python3"),
        py_root.join("bin").join("python"),
    ];
    for cand in candidates {
        if cand.is_file() {
            return Ok(cand);
        }
    }
    Err(format!("内置 Python 可执行文件缺失：{}", py_root.display()))
}

fn build_local_http_client(timeout_secs: u64) -> Result<reqwest::blocking::Client, String> {
    reqwest::blocking::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(timeout_secs))
        .build()
        .map_err(|e| format!("创建本地 HTTP 客户端失败：{e}"))
}

fn is_workspace_first_run(workspace: &Path) -> bool {
    !workspace.join(".agentlens-workspace.json").is_file()
        && !workspace.join(".local").join("auth.db").is_file()
}

fn handoff_url(base_url: &str, query: &str) -> String {
    if base_url.contains('?') {
        format!("{base_url}&{query}")
    } else {
        format!("{base_url}?{query}")
    }
}

fn set_status(
    app: &AppHandle,
    status: &str,
    error: Option<String>,
    logs: Option<String>,
    url: Option<String>,
    first_run: bool,
) {
    let payload = StartupStatePayload {
        status: status.to_string(),
        error: error.clone(),
        logs: logs.clone(),
        url: url.clone(),
        first_run,
    };
    if let Some(state) = app.try_state::<BackendManager>() {
        if let Ok(mut guard) = state.status.lock() {
            *guard = payload.clone();
        }
    }
    if let Some(err_msg) = error {
        let _ = app.emit(
            "backend-error",
            serde_json::json!({
                "message": err_msg,
                "logs": logs.unwrap_or_default(),
                "first_run": first_run,
            }),
        );
    } else if let Some(ready_url) = url {
        let _ = app.emit(
            "backend-ready",
            serde_json::json!({
                "status": status,
                "url": ready_url,
                "first_run": first_run,
            }),
        );
    } else {
        let _ = app.emit("backend-status", status);
    }
}

fn stop_backend(app: &AppHandle) {
    let Some(manager) = app.try_state::<BackendManager>() else {
        return;
    };
    let taken = {
        let Ok(mut guard) = manager.running.lock() else {
            return;
        };
        guard.take()
    };
    let Some(mut backend) = taken else {
        return;
    };

    if let Ok(client) = build_local_http_client(2) {
        let shutdown_url = format!("http://127.0.0.1:{}/api/internal/shutdown", backend.port);
        let _ = client
            .post(&shutdown_url)
            .header("X-AgentLens-Shutdown-Token", &backend.shutdown_token)
            .send();
    }

    let deadline = Instant::now() + Duration::from_secs(3);
    while Instant::now() < deadline {
        match backend.child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) => thread::sleep(Duration::from_millis(80)),
            Err(_) => break,
        }
    }

    let _ = backend.child.kill();
    let _ = backend.child.wait();
}

fn start_backend_blocking(app: &AppHandle, workspace: PathBuf) -> Result<String, String> {
    stop_backend(app);

    let resources_root = resolve_resources_root(app)?;
    let python_exe = resolve_python_exe(&resources_root)?;
    let app_dir = resources_root.join("app");
    let seed_dir = resources_root.join("seed");
    let server_py = app_dir.join("web_demo").join("server.py");
    if !server_py.is_file() {
        return Err(format!("服务端入口缺失：{}", server_py.display()));
    }

    fs::create_dir_all(&workspace).map_err(|e| format!("无法创建工作区目录：{e}"))?;
    let log_path = log_file_path(app)?;
    rotate_log_if_needed(&log_path);
    let lan_mode = active_lan_access_mode(app);
    let bind_host = if lan_mode == "off" { "127.0.0.1" } else { "0.0.0.0" };
    append_log_line(
        &log_path,
        &format!(
            "--- 启动 AgentLens 后端 (workspace={}, lan_access_mode={}, bind={}) ---",
            workspace.display(),
            lan_mode,
            bind_host
        ),
    );

    let shutdown_token = Uuid::new_v4().to_string();
    let mut cmd = Command::new(&python_exe);
    cmd.arg("-u")
        .arg(&server_py)
        .arg("--host")
        .arg(bind_host)
        .arg("--port")
        .arg("0")
        .arg("--preferred-port")
        .arg("8765")
        .arg("--init-workspace")
        .arg("--seed-dir")
        .arg(&seed_dir)
        .current_dir(&app_dir)
        .env("AGENTLENS_BUNDLE_DIR", &app_dir)
        .env("AGENTLENS_DATA_DIR", &workspace)
        .env("AGENTLENS_SHUTDOWN_TOKEN", &shutdown_token)
        .env("PYTHONPATH", &app_dir)
        .env("PYTHONUTF8", "1")
        .env("PYTHONNOUSERSITE", "1")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if lan_mode != "off" {
        cmd.arg("--lan-access-mode").arg(&lan_mode);
    }

    #[cfg(target_os = "windows")]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("拉起内置 Python 服务失败：{e}"))?;

    let ready_slot: Arc<Mutex<Option<ReadySignal>>> = Arc::new(Mutex::new(None));

    if let Some(stdout) = child.stdout.take() {
        let log_copy = log_path.clone();
        let ready_copy = Arc::clone(&ready_slot);
        thread::spawn(move || {
            let reader = BufReader::new(stdout);
            for line in reader.lines().map_while(Result::ok) {
                append_log_line(&log_copy, &format!("[stdout] {line}"));
                if let Some(json_part) = line.strip_prefix("AGENTLENS_READY ") {
                    if let Ok(sig) = serde_json::from_str::<ReadySignal>(json_part.trim()) {
                        if let Ok(mut guard) = ready_copy.lock() {
                            *guard = Some(sig);
                        }
                    }
                }
            }
        });
    }

    if let Some(stderr) = child.stderr.take() {
        let log_copy = log_path.clone();
        thread::spawn(move || {
            let reader = BufReader::new(stderr);
            for line in reader.lines().map_while(Result::ok) {
                append_log_line(&log_copy, &format!("[stderr] {line}"));
            }
        });
    }

    let deadline = Instant::now() + Duration::from_secs(STARTUP_TIMEOUT_SECS);
    let mut ready_signal: Option<ReadySignal> = None;
    while Instant::now() < deadline {
        if let Ok(mut guard) = ready_slot.lock() {
            if guard.is_some() {
                ready_signal = guard.take();
                break;
            }
        }
        if let Ok(Some(exit_status)) = child.try_wait() {
            return Err(format!("本地审计服务异常退出（状态码：{exit_status}）"));
        }
        thread::sleep(Duration::from_millis(80));
    }

    let Some(sig) = ready_signal else {
        let _ = child.kill();
        let _ = child.wait();
        return Err(format!("等待本地审计服务就绪超时（>{STARTUP_TIMEOUT_SECS}s）"));
    };

    // 界面与健康检查固定走回环：Tauri capability 仅放行 http://127.0.0.1:*，
    // 即使服务监听 0.0.0.0，webview 也绝不能导航到 0.0.0.0 或局域网 IP。
    let url = format!("http://127.0.0.1:{}", sig.port);
    let health_url = format!("{url}/api/health");
    let client = build_local_http_client(3)?;
    let mut healthy = false;
    for _ in 0..15 {
        if let Ok(resp) = client.get(&health_url).send() {
            if resp.status().is_success() {
                healthy = true;
                break;
            }
        }
        thread::sleep(Duration::from_millis(120));
    }
    if !healthy {
        let _ = child.kill();
        let _ = child.wait();
        return Err("本地审计服务健康检查 /api/health 未通过".to_string());
    }

    if let Some(manager) = app.try_state::<BackendManager>() {
        if let Ok(mut guard) = manager.running.lock() {
            *guard = Some(RunningBackend {
                child,
                port: sig.port,
                shutdown_token,
            });
        }
    }

    Ok(url)
}

fn reset_default_demo_blocking(app: &AppHandle) -> Result<PathBuf, String> {
    stop_backend(app);

    let resources_root = resolve_resources_root(app)?;
    let python_exe = resolve_python_exe(&resources_root)?;
    let app_dir = resources_root.join("app");
    let seed_dir = resources_root.join("seed");
    let server_py = app_dir.join("web_demo").join("server.py");
    let workspace = default_workspace_dir(app)?;

    let mut cmd = Command::new(&python_exe);
    cmd.arg(&server_py)
        .arg("--reset-demo")
        .arg("--seed-dir")
        .arg(&seed_dir)
        .current_dir(&app_dir)
        .env("AGENTLENS_BUNDLE_DIR", &app_dir)
        .env("AGENTLENS_DATA_DIR", &workspace)
        .env("PYTHONPATH", &app_dir)
        .env("PYTHONUTF8", "1")
        .env("PYTHONNOUSERSITE", "1");

    #[cfg(target_os = "windows")]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let output = cmd
        .output()
        .map_err(|e| format!("执行重置命令失败：{e}"))?;
    if !output.status.success() {
        let err = String::from_utf8_lossy(&output.stderr);
        return Err(format!("重置演示数据失败：{err}"));
    }

    let mut settings = load_settings(app);
    settings.workspace_dir = None;
    let _ = save_settings(app, &settings);
    Ok(workspace)
}

fn is_splash_active(app: &AppHandle) -> bool {
    let Some(manager) = app.try_state::<BackendManager>() else {
        return false;
    };
    let active = match manager.splash_active.lock() {
        Ok(guard) => *guard,
        Err(_) => false,
    };
    active
}

fn navigate_main_window(app: &AppHandle, target_url: &str) {
    if let Some(manager) = app.try_state::<BackendManager>() {
        if let Ok(mut splash_guard) = manager.splash_active.lock() {
            *splash_guard = false;
        }
    }
    if let Some(window) = app.get_webview_window("main") {
        if let Ok(parsed) = Url::parse(target_url) {
            let _ = window.navigate(parsed);
        }
    }
}

fn launch_backend_async(app: AppHandle, workspace: PathBuf) {
    let first_run = is_workspace_first_run(&workspace);
    let on_splash = is_splash_active(&app);
    let init_msg = if first_run {
        "首次启动：正在初始化工作区与内置演示数据…"
    } else {
        "正在连接本地审计引擎…"
    };
    set_status(&app, init_msg, None, None, None, first_run);
    thread::spawn(move || match start_backend_blocking(&app, workspace) {
        Ok(url) => {
            set_status(&app, "服务已就绪", None, None, Some(url.clone()), first_run);
            if on_splash {
                // 由启动页完成当前档位动画淡出后调用 enter_audit_console 跳转；此处保留兜底防最小化挂起
                let app_fallback = app.clone();
                let fallback_target = handoff_url(&url, "from_desktop=1");
                let wait_ms = if first_run { 4200 } else { 1800 };
                thread::spawn(move || {
                    thread::sleep(Duration::from_millis(wait_ms));
                    if is_splash_active(&app_fallback) {
                        navigate_main_window(&app_fallback, &fallback_target);
                    }
                });
            } else {
                // 会话中切换工作区或重置演示数据：直接跳往新端口并播放精简过渡
                let switch_target = handoff_url(&url, "splash=daily");
                navigate_main_window(&app, &switch_target);
            }
        }
        Err(err) => {
            let logs = log_file_path(&app)
                .map(|p| tail_log(&p, 35))
                .unwrap_or_default();
            set_status(&app, "启动失败", Some(err), Some(logs), None, first_run);
        }
    });
}

#[tauri::command]
fn get_startup_state(state: State<'_, BackendManager>) -> StartupStatePayload {
    state
        .status
        .lock()
        .map(|s| s.clone())
        .unwrap_or(StartupStatePayload {
            status: "正在启动…".to_string(),
            error: None,
            logs: None,
            url: None,
            first_run: false,
        })
}

#[tauri::command]
fn enter_audit_console(app: AppHandle, state: State<'_, BackendManager>) {
    let url = state
        .status
        .lock()
        .ok()
        .and_then(|s| s.url.clone());
    if let Some(base) = url {
        let target = handoff_url(&base, "from_desktop=1");
        navigate_main_window(&app, &target);
    }
}

#[tauri::command]
fn retry_backend(app: AppHandle) {
    if let Some(manager) = app.try_state::<BackendManager>() {
        if let Ok(mut splash_guard) = manager.splash_active.lock() {
            *splash_guard = true;
        }
    }
    if let Ok(ws) = active_workspace_dir(&app) {
        launch_backend_async(app, ws);
    }
}

#[tauri::command]
fn get_lan_access_info(app: AppHandle) -> LanAccessInfoPayload {
    collect_lan_access_info(&app)
}

#[tauri::command]
fn set_lan_access_mode(app: AppHandle, mode: String) -> Result<LanAccessInfoPayload, String> {
    let normalized = mode.trim().to_ascii_lowercase();
    if !LAN_ACCESS_MODES.contains(&normalized.as_str()) {
        return Err(format!("不支持的局域网接入模式：{mode}"));
    }
    let mut settings = load_settings(&app);
    settings.lan_access_mode = normalized;
    save_settings(&app, &settings)?;
    if let Ok(ws) = active_workspace_dir(&app) {
        launch_backend_async(app.clone(), ws);
    }
    Ok(collect_lan_access_info(&app))
}

#[tauri::command]
fn open_logs_dir(app: AppHandle) -> Result<(), String> {
    let dir = log_dir(&app)?;
    app.opener()
        .open_path(dir.to_string_lossy().to_string(), None::<&str>)
        .map_err(|e| format!("无法打开日志目录：{e}"))
}

#[tauri::command]
fn notification_permission_state(app: AppHandle) -> Result<String, String> {
    match app.notification().permission_state() {
        Ok(state) => {
            let label = match state {
                PermissionState::Granted => "granted",
                PermissionState::Denied => "denied",
                PermissionState::Prompt | PermissionState::PromptWithRationale => "prompt",
                #[allow(unreachable_patterns)]
                _ => "unknown",
            };
            Ok(label.to_string())
        }
        Err(_) => Ok("unknown".to_string()),
    }
}

#[tauri::command]
fn send_native_notification(
    app: AppHandle,
    title: String,
    body: String,
    route: Option<String>,
) -> Result<bool, String> {
    let trimmed_title = title.trim();
    let final_title = if trimmed_title.is_empty() {
        "AgentLens"
    } else {
        trimmed_title
    };
    app.notification()
        .builder()
        .title(final_title)
        .body(body)
        .show()
        .map_err(|e| format!("发送系统通知失败：{e}"))?;

    // 保留 route 参数签名以兼容前端调用及后续点击跳转/聚焦扩展；不主动抢占当前窗口焦点。
    let _ = route.as_deref();
    Ok(true)
}

#[tauri::command]
fn run_menu_action(app: AppHandle, id: String) {
    handle_menu_event(&app, &id);
}

#[cfg(target_os = "macos")]
fn build_app_menu(app: &AppHandle) -> tauri::Result<tauri::menu::Menu<tauri::Wry>> {
    let switch_ws = MenuItemBuilder::with_id(MENU_SWITCH_WORKSPACE, "切换工作区目录…").build(app)?;
    let open_ws = MenuItemBuilder::with_id(MENU_OPEN_WORKSPACE, "打开当前工作区文件夹").build(app)?;
    let default_ws = MenuItemBuilder::with_id(MENU_DEFAULT_WORKSPACE, "切回默认演示工作区").build(app)?;
    let reset_demo = MenuItemBuilder::with_id(MENU_RESET_DEMO, "重置演示数据…").build(app)?;

    let workspace_menu = SubmenuBuilder::new(app, "工作区")
        .item(&switch_ws)
        .item(&open_ws)
        .separator()
        .item(&default_ws)
        .item(&reset_demo)
        .build()?;

    let reload_page = MenuItemBuilder::with_id(MENU_RELOAD_PAGE, "刷新页面")
        .accelerator("CmdOrCtrl+R")
        .build(app)?;
    let open_logs = MenuItemBuilder::with_id(MENU_OPEN_LOGS, "打开日志目录").build(app)?;

    let view_menu = SubmenuBuilder::new(app, "视图")
        .item(&reload_page)
        .item(&open_logs)
        .build()?;

    #[allow(unused_mut)]
    let mut builder = MenuBuilder::new(app);
    #[cfg(target_os = "macos")]
    {
        let app_menu = SubmenuBuilder::new(app, "AgentLens")
            .item(&PredefinedMenuItem::about(app, None, None)?)
            .separator()
            .item(&PredefinedMenuItem::hide(app, None)?)
            .item(&PredefinedMenuItem::hide_others(app, None)?)
            .item(&PredefinedMenuItem::show_all(app, None)?)
            .separator()
            .item(&PredefinedMenuItem::quit(app, None)?)
            .build()?;
        let edit_menu = SubmenuBuilder::new(app, "编辑")
            .item(&PredefinedMenuItem::undo(app, None)?)
            .item(&PredefinedMenuItem::redo(app, None)?)
            .separator()
            .item(&PredefinedMenuItem::cut(app, None)?)
            .item(&PredefinedMenuItem::copy(app, None)?)
            .item(&PredefinedMenuItem::paste(app, None)?)
            .item(&PredefinedMenuItem::select_all(app, None)?)
            .build()?;
        builder = builder.item(&app_menu).item(&edit_menu);
    }

    builder.item(&workspace_menu).item(&view_menu).build()
}

fn handle_menu_event(app: &AppHandle, id: &str) {
    match id {
        MENU_SWITCH_WORKSPACE => {
            let app_clone = app.clone();
            app.dialog().file().pick_folder(move |picked| {
                if let Some(folder) = picked {
                    if let Ok(path) = folder.into_path() {
                        let mut settings = load_settings(&app_clone);
                        settings.workspace_dir = Some(path.to_string_lossy().to_string());
                        let _ = save_settings(&app_clone, &settings);
                        launch_backend_async(app_clone, path);
                    }
                }
            });
        }
        MENU_OPEN_WORKSPACE => {
            if let Ok(ws) = active_workspace_dir(app) {
                let _ = fs::create_dir_all(&ws);
                let _ = app
                    .opener()
                    .open_path(ws.to_string_lossy().to_string(), None::<&str>);
            }
        }
        MENU_DEFAULT_WORKSPACE => {
            if let Ok(ws) = default_workspace_dir(app) {
                let mut settings = load_settings(app);
                settings.workspace_dir = None;
                let _ = save_settings(app, &settings);
                launch_backend_async(app.clone(), ws);
            }
        }
        MENU_RESET_DEMO => {
            let app_clone = app.clone();
            app.dialog()
                .message("将恢复默认演示工作区中的用例、录制缓存与基线运行结果；已创建的本地账号与 .env 密钥将被保留。确定继续吗？")
                .title("重置演示数据")
                .kind(MessageDialogKind::Warning)
                .buttons(MessageDialogButtons::OkCancelCustom(
                    "确认重置".to_string(),
                    "取消".to_string(),
                ))
                .show(move |confirmed| {
                    if !confirmed {
                        return;
                    }
                    let app_bg = app_clone.clone();
                    thread::spawn(move || match reset_default_demo_blocking(&app_bg) {
                        Ok(ws) => launch_backend_async(app_bg, ws),
                        Err(err) => {
                            let logs = log_file_path(&app_bg)
                                .map(|p| tail_log(&p, 35))
                                .unwrap_or_default();
                            set_status(&app_bg, "重置失败", Some(err), Some(logs), None, false);
                        }
                    });
                });
        }
        MENU_RELOAD_PAGE => {
            if let Some(window) = app.get_webview_window("main") {
                if let Some(manager) = app.try_state::<BackendManager>() {
                    let url = manager
                        .status
                        .lock()
                        .ok()
                        .and_then(|s| s.url.clone());
                    if let Some(u) = url {
                        if let Ok(parsed) = Url::parse(&u) {
                            let _ = window.navigate(parsed);
                        }
                    }
                }
            }
        }
        MENU_OPEN_LOGS => {
            let _ = open_logs_dir(app.clone());
        }
        _ => {}
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .manage(BackendManager::default())
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![
            get_startup_state,
            enter_audit_console,
            retry_backend,
            get_lan_access_info,
            set_lan_access_mode,
            open_logs_dir,
            notification_permission_state,
            send_native_notification,
            run_menu_action
        ])
        .setup(|app| {
            let handle = app.handle();
            #[cfg(target_os = "macos")]
            {
                let menu = build_app_menu(handle)?;
                app.set_menu(menu)?;
            }

            let ws = active_workspace_dir(handle).unwrap_or_else(|_| PathBuf::from("."));
            launch_backend_async(handle.clone(), ws);
            Ok(())
        })
        .on_menu_event(|app, event| {
            handle_menu_event(app, event.id().as_ref());
        })
        .build(tauri::generate_context!())
        .expect("构建 AgentLens 桌面应用失败");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            stop_backend(app_handle);
        }
    });
}
