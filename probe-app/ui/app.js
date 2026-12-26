/* AgentLens Probe 托盘面板前端（零构建、无外部依赖，通过 withGlobalTauri 使用 window.__TAURI__）。
 *
 * 约定：
 * - 所有动态文本一律经 textContent 写入：服务端 / 探针返回的字符串不会被当作 HTML 解析；
 * - 密码只在提交时读取一次，随 IPC 请求发出后立即丢弃引用，绝不写入本地存储；
 * - 界面是后端状态的纯投影：每次 probe-status-changed 事件 / 命令返回都用全量状态重绘，
 *   重绘只更新展示节点，不覆盖用户正在输入的表单内容；
 * - Tauri 命令参数在 Rust 侧为 snake_case，这里按 Tauri 默认约定传 camelCase。 */
(function () {
  'use strict';

  const STATUS_EVENT = 'probe-status-changed';
  const DEFAULT_SERVER_URL = 'http://127.0.0.1:8765';
  const TAURI_READY_TIMEOUT_MS = 8000;
  const TOAST_MS = 4200;
  const TEST_HINT_DEFAULT = '填写审计台的最终访问地址（例如反向代理后的地址）。';

  // 连接状态 → 标题栏胶囊 / 状态灯语义色（绿=在线 · 琥珀=离线降级 · 红=隔离/失效 · 灰=未绑定/连接中）
  const STATE_META = {
    unauthenticated: { label: '未绑定', tone: 'idle' },
    connecting: { label: '连接中', tone: 'idle' },
    online: { label: '在线', tone: 'pass' },
    offline: { label: '离线降级', tone: 'warn' },
    quarantined: { label: '已隔离', tone: 'fail' },
    invalid: { label: '凭证失效', tone: 'fail' },
  };

  const state = {
    status: null,      // 最近一次 probe_status / 状态事件返回的快照
    busy: false,       // 是否有命令在途（期间禁用全部可写控件）
    loginError: '',    // 登录失败信息（仅存于内存）
    testResult: null,  // 「测试连接」结果
    tauri: null,
    unlisten: null,
    toastTimer: 0,
    lastFocused: null,
  };

  const byId = (id) => document.getElementById(id);
  const el = {
    content: byId('content'),
    titlebar: byId('titlebar'),
    titleState: byId('titleState'),
    titleStateText: byId('titleStateText'),
    hideBtn: byId('hideBtn'),
    // 视图 1：登录绑定
    viewLogin: byId('view-login'),
    loginAlert: byId('loginAlert'),
    loginForm: byId('loginForm'),
    serverUrl: byId('serverUrl'),
    serverHint: byId('serverHint'),
    testBtn: byId('testBtn'),
    username: byId('username'),
    password: byId('password'),
    targetActorId: byId('targetActorId'),
    deviceLabel: byId('deviceLabel'),
    loginBtn: byId('loginBtn'),
    // 视图 2：状态面板
    viewStatus: byId('view-status'),
    statusDot: byId('statusDot'),
    statusLabel: byId('statusLabel'),
    devHostname: byId('devHostname'),
    devOwner: byId('devOwner'),
    devServer: byId('devServer'),
    statusAlert: byId('statusAlert'),
    policyCount: byId('policyCount'),
    snapshotTime: byId('snapshotTime'),
    refreshBtn: byId('refreshBtn'),
    failMode: byId('failMode'),
    hookToggle: byId('hookToggle'),
    hookHint: byId('hookHint'),
    watchToggle: byId('watchToggle'),
    watchHint: byId('watchHint'),
    watchNote: byId('watchNote'),
    sourcesField: byId('sourcesField'),
    autostartToggle: byId('autostartToggle'),
    lastSyncSummary: byId('lastSyncSummary'),
    lastSyncTime: byId('lastSyncTime'),
    deviceMeta: byId('deviceMeta'),
    logoutBtn: byId('logoutBtn'),
    // 退出登录确认
    logoutOverlay: byId('logoutOverlay'),
    uninstallHookCheck: byId('uninstallHookCheck'),
    uninstallHookHint: byId('uninstallHookHint'),
    logoutCancel: byId('logoutCancel'),
    logoutConfirm: byId('logoutConfirm'),
    // 轻提示
    toast: byId('toast'),
  };
  const sourceBoxes = Array.from(el.sourcesField.querySelectorAll('input[data-source]'));
  const detectedBadges = Array.from(el.sourcesField.querySelectorAll('[data-detected]'));

  // ------------------------------------------------------------------ 基础工具

  function setText(node, text) {
    const value = text == null ? '' : String(text);
    if (node.textContent !== value) node.textContent = value;
  }

  function stateMeta(name) {
    return STATE_META[name] || { label: name || '未知状态', tone: 'idle' };
  }

  // Tauri 命令出错时 reject 的通常是 Rust 返回的 String；这里统一转成可展示文本
  function errorText(error) {
    if (error == null) return '未知错误';
    if (typeof error === 'string') return error;
    if (error instanceof Error) return error.message || String(error);
    if (typeof error === 'object' && typeof error.message === 'string' && error.message) {
      return error.message;
    }
    try {
      return JSON.stringify(error);
    } catch (_) {
      return String(error);
    }
  }

  function fmtTime(iso) {
    if (!iso) return '—';
    const ms = Date.parse(iso);
    if (!Number.isFinite(ms)) return iso;
    const d = new Date(ms);
    const pad = (n) => String(n).padStart(2, '0');
    const hm = pad(d.getHours()) + ':' + pad(d.getMinutes());
    const now = new Date();
    const sameDay = d.getFullYear() === now.getFullYear()
      && d.getMonth() === now.getMonth()
      && d.getDate() === now.getDate();
    return sameDay ? hm : pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + hm;
  }

  function shortId(id) {
    return id && id.length > 14 ? id.slice(0, 8) + '…' + id.slice(-4) : (id || '—');
  }

  // 把 settings.json 绝对路径收敛成 ~/.claude/settings.json 这类可读形式
  function friendlySettingsPath(path) {
    if (!path) return '';
    const marker = path.indexOf('\\') >= 0 ? '\\.claude\\' : '/.claude/';
    const index = path.indexOf(marker);
    return index > 0 ? '~' + path.slice(index) : path;
  }

  function isLoopback(host) {
    return host === 'localhost' || host === '[::1]' || host === '::1'
      || /^127\./.test(host) || host === '0.0.0.0';
  }

  function insecureHttpWarning(text) {
    if (!/^http:\/\//i.test(text)) return '';
    let host = '';
    try {
      host = new URL(text).hostname;
    } catch (_) {
      return '';
    }
    if (!host || isLoopback(host)) return '';
    return '非本机地址使用 http:// 为明文传输，账号密码与设备 Token 会被明文发送，建议改用 https://。';
  }

  function selectedSources() {
    return sourceBoxes.filter((box) => box.checked).map((box) => box.value);
  }

  function setSwitchDisabled(control, row, disabled) {
    control.disabled = disabled;
    if (row) row.classList.toggle('is-disabled', disabled);
  }

  // ------------------------------------------------------------------ 轻提示

  function showToast(message, tone) {
    const text = typeof message === 'string' ? message : errorText(message);
    if (!text) return;
    el.toast.dataset.tone = tone || '';
    setText(el.toast, text);
    el.toast.hidden = false;
    requestAnimationFrame(() => el.toast.classList.add('is-visible'));
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      el.toast.classList.remove('is-visible');
      state.toastTimer = setTimeout(() => {
        el.toast.hidden = true;
      }, 200);
    }, TOAST_MS);
  }

  // ------------------------------------------------------------------ 状态与渲染

  function applyStatus(status) {
    if (!status || typeof status !== 'object' || typeof status.connection_state !== 'string') return;
    // 连接恢复后清掉上一次的登录错误，避免下次打开登录页仍显示旧提示
    if (status.connection_state === 'online') state.loginError = '';
    state.status = status;
    render();
  }

  function render() {
    renderTitle();
    renderLogin();
    renderStatus();
    renderControls();
  }

  function renderTitle() {
    const meta = state.status ? stateMeta(state.status.connection_state) : { label: '加载中', tone: 'idle' };
    el.titleState.dataset.tone = meta.tone;
    setText(el.titleStateText, meta.label);
  }

  function shouldShowLogin() {
    const s = state.status;
    // 首份状态到达前、未绑定、或 Token 已失效时显示登录绑定页
    return !s || !s.authenticated || s.connection_state === 'invalid';
  }

  function renderLogin() {
    const s = state.status;
    const showLogin = shouldShowLogin();
    el.viewLogin.hidden = !showLogin;
    el.viewStatus.hidden = showLogin;
    if (!showLogin) return;

    // 记忆上次使用的服务端地址：只在输入框为空时预填，不覆盖用户正在输入的内容
    if (s && s.server_url && el.serverUrl.value.trim() === '') {
      el.serverUrl.value = s.server_url;
    }

    let alertText = '';
    if (s && s.config_error) {
      alertText = '无法读取本机探针配置：' + s.config_error;
    } else if (s && s.connection_state === 'invalid') {
      alertText = '设备凭证已失效或已被吊销，请重新登录绑定。'
        + (s.last_error ? '\n' + s.last_error : '');
    } else if (state.loginError) {
      alertText = state.loginError;
    }
    el.loginAlert.hidden = !alertText;
    el.loginAlert.className = 'alert alert-fail';
    setText(el.loginAlert, alertText);
    renderTestHint();
  }

  function renderTestHint() {
    const result = state.testResult;
    if (result) {
      el.serverHint.dataset.tone = result.ok ? 'pass' : 'fail';
      setText(el.serverHint, result.message || (result.ok ? '连接成功' : '连接失败'));
      return;
    }
    const warning = insecureHttpWarning(el.serverUrl.value.trim() || DEFAULT_SERVER_URL);
    el.serverHint.dataset.tone = warning ? 'warn' : 'muted';
    setText(el.serverHint, warning || TEST_HINT_DEFAULT);
  }

  function renderStatus() {
    const s = state.status;
    if (!s || el.viewStatus.hidden) return;
    const meta = stateMeta(s.connection_state);

    el.statusDot.dataset.tone = meta.tone;
    setText(el.statusLabel, meta.label + (s.last_heartbeat_at ? ' · 最近心跳 ' + fmtTime(s.last_heartbeat_at) : ''));
    setText(el.devHostname, s.hostname || '未知设备');
    setText(el.devOwner, (s.actor_id ? '归属人 ' + s.actor_id : '归属人 —') + (s.label ? ' · ' + s.label : ''));
    setText(el.devServer, s.server_url || '');
    el.devServer.title = s.server_url || '';

    // 顶部提示条：隔离（红）/ 离线降级（琥珀）/ 采集子进程异常
    let alertText = '';
    let alertClass = 'alert alert-warn';
    if (s.connection_state === 'quarantined') {
      alertClass = 'alert alert-fail';
      alertText = '此设备已被管理员隔离，后台日志采集已停止。请联系管理员解封。';
      if (s.last_error) alertText += '\n' + s.last_error;
    } else if (s.connection_state === 'offline') {
      alertText = '无法连接服务端：实时拦截 Hook 与日志采集将按「离线降级模式」运行。';
      if (s.last_error) alertText += '\n' + s.last_error;
    }
    if (s.watch_error) alertText += (alertText ? '\n' : '') + s.watch_error;
    el.statusAlert.hidden = !alertText;
    if (alertText) {
      el.statusAlert.className = alertClass;
      setText(el.statusAlert, alertText);
    }

    // 策略快照
    setText(el.policyCount, String(s.snapshot_policy_count));
    setText(el.snapshotTime, s.snapshot_present
      ? '快照时间 ' + fmtTime(s.snapshot_synced_at) + (s.policies_updated_at ? ' · 服务端策略更新于 ' + fmtTime(s.policies_updated_at) : '')
      : '尚未同步策略快照');
    if (document.activeElement !== el.failMode) el.failMode.value = s.fail_mode || 'local-cache';

    // 防护与采集
    el.hookToggle.checked = !!s.hook_installed;
    const settingsPath = friendlySettingsPath(s.hook_settings_path);
    el.hookHint.dataset.tone = s.hook_installed ? 'pass' : 'muted';
    setText(el.hookHint, (s.hook_installed ? '已安装 · ' : '未安装 · ') + (settingsPath ? settingsPath : '未找到 Claude Code 配置'));

    el.watchToggle.checked = !!s.watch_running;
    if (s.watch_note) {
      el.watchHint.dataset.tone = 'warn';
      setText(el.watchHint, s.watch_note);
    } else if (s.watch_running) {
      el.watchHint.dataset.tone = 'pass';
      setText(el.watchHint, '运行中 · 每 15 秒增量同步');
    } else {
      el.watchHint.dataset.tone = 'muted';
      setText(el.watchHint, s.watch_enabled ? '等待恢复 · 下次启动时自动开启' : '未运行');
    }

    const sources = Array.isArray(s.sources) ? s.sources : [];
    const detected = Array.isArray(s.detected_agents) ? s.detected_agents : [];
    sourceBoxes.forEach((box) => { box.checked = sources.indexOf(box.value) >= 0; });
    detectedBadges.forEach((badge) => {
      const source = badge.parentElement && badge.parentElement.querySelector('input[data-source]');
      badge.hidden = !source || detected.indexOf(source.value) < 0;
    });

    el.autostartToggle.checked = !!s.autostart_enabled;

    setText(el.lastSyncSummary, s.last_sync_summary || '尚未同步');
    setText(el.lastSyncTime, s.last_sync_at ? '最近同步 ' + fmtTime(s.last_sync_at) : '—');
    const metaParts = ['设备 ID ' + shortId(s.device_id), s.os_platform, 'v' + s.app_version];
    if (!s.bundled_runtime) metaParts.push('开发模式（未使用内置探针运行时）');
    setText(el.deviceMeta, metaParts.filter(Boolean).join(' · '));
    el.deviceMeta.title = s.device_id || '';
  }

  function renderControls() {
    const s = state.status;
    const busy = state.busy;
    const bound = !!s && !!s.authenticated;
    const loginActive = !el.viewLogin.hidden;

    el.loginBtn.disabled = busy;
    el.testBtn.disabled = busy;
    el.serverUrl.disabled = busy;
    el.username.disabled = busy;
    el.password.disabled = busy;
    el.targetActorId.disabled = busy;
    el.deviceLabel.disabled = busy;

    el.refreshBtn.disabled = busy || !bound;
    el.logoutBtn.disabled = busy || !bound;
    setSwitchDisabled(el.hookToggle, el.hookToggle.closest('.switch-row'), busy || !bound);
    setSwitchDisabled(el.watchToggle, el.watchToggle.closest('.switch-row'), busy || !bound);
    setSwitchDisabled(el.autostartToggle, el.autostartToggle.closest('.switch-row'), busy);
    el.failMode.disabled = busy || !bound;
    sourceBoxes.forEach((box) => {
      const disabled = busy || !bound;
      box.disabled = disabled;
      const label = box.closest('.check');
      if (label) label.classList.toggle('is-disabled', disabled);
    });

    el.logoutCancel.disabled = busy;
    el.logoutConfirm.disabled = busy;
    // 未安装 Hook 时不允许勾选「同时卸载」
    el.uninstallHookCheck.disabled = busy || !s || !s.hook_installed;
    el.content.setAttribute('aria-busy', busy ? 'true' : 'false');
    el.loginBtn.textContent = busy && loginActive ? '正在绑定…' : '登录并绑定此设备';
  }

  // ------------------------------------------------------------------ Tauri 桥接

  function getTauri() {
    const tauri = window.__TAURI__;
    return tauri && tauri.core && tauri.event && tauri.window ? tauri : null;
  }

  function waitForTauri() {
    return new Promise((resolve, reject) => {
      const startedAt = performance.now();
      const poll = () => {
        const tauri = getTauri();
        if (tauri) {
          resolve(tauri);
        } else if (performance.now() - startedAt > TAURI_READY_TIMEOUT_MS) {
          reject(new Error('未检测到 Tauri 运行环境，请通过 AgentLens Probe 应用打开本面板。'));
        } else {
          setTimeout(poll, 50);
        }
      };
      poll();
    });
  }

  function invoke(cmd, args) {
    return window.__TAURI__.core.invoke(cmd, args || {});
  }

  async function refreshStatus() {
    try {
      applyStatus(await invoke('probe_status', null));
    } catch (_) {
      /* 状态刷新失败不打扰用户：下一次心跳事件会再次同步 */
    }
  }

  // 执行会返回状态快照的命令；失败时以轻提示展示错误，并重新同步一次状态
  async function call(cmd, args, okMessage) {
    state.busy = true;
    renderControls();
    try {
      const status = await invoke(cmd, args);
      applyStatus(status);
      if (okMessage) showToast(okMessage, 'pass');
      return status || null;
    } catch (error) {
      showToast(errorText(error), 'fail');
      refreshStatus();
      return null;
    } finally {
      state.busy = false;
      renderControls();
    }
  }

  // 开关 / 下拉的通用流程：失败时回退到用户点击前的值
  async function runControl(cmd, args, okMessage, revert) {
    if (state.busy) {
      render();
      return;
    }
    const result = await call(cmd, args, okMessage);
    if (!result && typeof revert === 'function') revert();
  }

  // ------------------------------------------------------------------ 交互绑定

  function bindLogin() {
    el.serverUrl.addEventListener('input', () => {
      state.testResult = null;
      renderTestHint();
    });

    el.testBtn.addEventListener('click', async () => {
      if (state.busy) return;
      const serverUrl = el.serverUrl.value.trim() || DEFAULT_SERVER_URL;
      state.busy = true;
      renderControls();
      setText(el.testBtn, '测试中…');
      try {
        state.testResult = await invoke('probe_test_server', { serverUrl });
      } catch (error) {
        state.testResult = { ok: false, statusCode: null, latencyMs: 0, message: errorText(error) };
      } finally {
        setText(el.testBtn, '测试连接');
        state.busy = false;
        renderControls();
      }
      renderTestHint();
    });

    el.loginForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (state.busy) return;
      const serverUrl = el.serverUrl.value.trim() || DEFAULT_SERVER_URL;
      const username = el.username.value.trim();
      // 密码只在这里读取一次：输入框立即清空，请求发出后丢弃引用
      let password = el.password.value;
      el.password.value = '';
      const targetActorId = el.targetActorId.value.trim();
      const label = el.deviceLabel.value.trim();

      if (!username) {
        state.loginError = '请输入用户名。';
        render();
        el.username.focus();
        return;
      }
      if (!password) {
        state.loginError = '请输入密码。';
        render();
        el.password.focus();
        return;
      }
      state.loginError = '';
      state.testResult = null;

      state.busy = true;
      renderControls();
      const pending = invoke('probe_enroll', {
        serverUrl,
        username,
        password,
        targetActorId: targetActorId || null,
        label: label || null,
      });
      password = null;
      try {
        applyStatus(await pending);
        showToast('设备绑定成功', 'pass');
      } catch (error) {
        state.loginError = errorText(error);
        render();
        el.username.focus();
        el.username.select();
      } finally {
        state.busy = false;
        renderControls();
      }
    });
  }

  function bindStatus() {
    el.refreshBtn.addEventListener('click', () => {
      call('probe_refresh_snapshot', null, '策略快照已更新');
    });

    el.failMode.addEventListener('change', () => {
      const previous = state.status ? state.status.fail_mode : 'local-cache';
      runControl('probe_set_fail_mode', { failMode: el.failMode.value }, '离线降级模式已更新', () => {
        el.failMode.value = previous || 'local-cache';
      });
    });

    el.hookToggle.addEventListener('change', () => {
      const enabled = el.hookToggle.checked;
      runControl('probe_toggle_hook', { enabled },
        enabled ? 'Claude Code Hook 已安装' : 'Claude Code Hook 已卸载',
        () => { el.hookToggle.checked = !enabled; });
    });

    el.watchToggle.addEventListener('change', () => {
      const enabled = el.watchToggle.checked;
      const sources = selectedSources();
      if (enabled && sources.length === 0) {
        el.watchToggle.checked = false;
        showToast('请至少勾选一个采集源', 'fail');
        return;
      }
      runControl('probe_toggle_watch', { enabled, sources },
        enabled ? '后台日志采集已启动' : '后台日志采集已停止',
        () => { el.watchToggle.checked = !enabled; });
    });

    // 采集源变更立即持久化；采集运行中会用新的源重启子进程
    sourceBoxes.forEach((box) => {
      box.addEventListener('change', () => {
        const sources = selectedSources();
        const before = !box.checked;
        if (sources.length === 0) {
          box.checked = before;
          showToast('至少保留一个采集源', 'fail');
          return;
        }
        const running = !!(state.status && state.status.watch_running);
        runControl('probe_toggle_watch', { enabled: running, sources }, null, () => {
          box.checked = before;
        });
      });
    });

    el.autostartToggle.addEventListener('change', () => {
      const enabled = el.autostartToggle.checked;
      runControl('probe_set_autostart', { enabled },
        enabled ? '开机自启已开启' : '开机自启已关闭',
        () => { el.autostartToggle.checked = !enabled; });
    });

    el.logoutBtn.addEventListener('click', openLogoutDialog);
    el.logoutCancel.addEventListener('click', closeLogoutDialog);
    el.logoutConfirm.addEventListener('click', submitLogout);
    // 点击遮罩空白处视为取消
    el.logoutOverlay.addEventListener('mousedown', (event) => {
      if (event.target === el.logoutOverlay) closeLogoutDialog();
    });
  }

  // ------------------------------------------------------------------ 退出登录确认

  function openLogoutDialog() {
    const s = state.status;
    if (!s || state.busy || !el.logoutOverlay.hidden) return;
    const installed = !!s.hook_installed;
    el.uninstallHookCheck.checked = installed;
    setText(el.uninstallHookHint, installed
      ? '建议勾选：若保留 Hook，退出后 Claude Code 的工具调用会因凭证失效被强制阻断，直至重新登录。'
      : '当前未安装 Claude Code Hook，无需卸载。');
    state.lastFocused = document.activeElement;
    el.logoutOverlay.hidden = false;
    requestAnimationFrame(() => el.logoutOverlay.classList.add('is-visible'));
    renderControls();
    el.logoutCancel.focus();
  }

  function closeLogoutDialog() {
    if (el.logoutOverlay.hidden) return;
    el.logoutOverlay.classList.remove('is-visible');
    el.logoutOverlay.hidden = true;
    const target = state.lastFocused;
    if (target && typeof target.focus === 'function') target.focus();
    state.lastFocused = null;
  }

  async function submitLogout() {
    if (state.busy) return;
    const uninstallHook = el.uninstallHookCheck.checked;
    // 先收起对话框，避免命令在途期间被重复提交
    closeLogoutDialog();
    await call('probe_logout', { uninstallHook }, '已退出登录并解绑本机设备');
  }

  function bindDialogKeys() {
    document.addEventListener('keydown', (event) => {
      if (el.logoutOverlay.hidden) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        closeLogoutDialog();
        return;
      }
      if (event.key !== 'Tab') return;
      // 焦点限制在对话框内循环
      const focusable = Array.from(el.logoutOverlay.querySelectorAll('button, input')).filter((node) => !node.disabled);
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    });
  }

  // ------------------------------------------------------------------ 窗口

  function bindWindow() {
    el.hideBtn.addEventListener('click', () => {
      invoke('window_hide', null).catch((error) => showToast(errorText(error), 'fail'));
    });

    // 无边框标题栏拖动：左键按在非交互区域上即开始拖动窗口
    el.titlebar.addEventListener('mousedown', (event) => {
      if (event.button !== 0) return;
      if (event.target.closest('button, input, select, summary, a, [role="switch"]')) return;
      const tauri = state.tauri || getTauri();
      if (!tauri) return;
      try {
        const result = tauri.window.getCurrentWindow().startDragging();
        if (result && typeof result.catch === 'function') result.catch(() => {});
      } catch (_) {
        /* 拖动失败不影响其他交互 */
      }
    });
  }

  // ------------------------------------------------------------------ 启动

  async function init() {
    try {
      state.tauri = await waitForTauri();
    } catch (error) {
      setText(el.titleStateText, '不可用');
      showToast(errorText(error), 'fail');
      return;
    }

    try {
      const unlisten = await state.tauri.event.listen(STATUS_EVENT, (event) => {
        // Tauri v2 事件 payload 是 JSON 字符串；兼容未来直接传对象的情况
        let payload = event && event.payload;
        if (typeof payload === 'string') {
          try {
            payload = JSON.parse(payload);
          } catch (_) {
            return;
          }
        }
        applyStatus(payload);
      });
      state.unlisten = typeof unlisten === 'function' ? unlisten : null;
    } catch (error) {
      showToast('无法订阅状态更新：' + errorText(error), 'fail');
    }

    await refreshStatus();
    window.addEventListener('beforeunload', () => {
      if (state.unlisten) state.unlisten();
    });
  }

  bindLogin();
  bindStatus();
  bindDialogKeys();
  bindWindow();
  render();
  init();
})();
