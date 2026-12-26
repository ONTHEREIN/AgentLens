/* AgentLens 前端核心纯逻辑模块（零依赖，浏览器与 Node 单测共用）。
 *
 * 职责：
 * 1. Lucide 24×24 统一线宽纯 SVG 图标字典与渲染器 icon()
 * 2. 右下角通知栈队列 NotifyQueue（最多 3 条叠放、独立倒计时、悬停暂停）与语义推断 toastTone()
 * 3. 全局 Escape 自顶向下逐层剥离判定 nextEscape()
 * 4. 旧设置/策略/成员路由向后兼容重定向 redirectLegacy()
 * 5. 右侧栏抽屉状态机 DrawerState（区分 URL 驱动与动作驱动、铺满工作区切换、未保存草稿拦截）
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.AgentLensUI = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const escAttr = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));

  // Lucide 24×24 标准路径（stroke-linecap="round" stroke-linejoin="round"）
  const ICONS = Object.freeze({
    "x": '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    "maximize-2": '<polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" x2="14" y1="3" y2="10"/><line x1="3" x2="10" y1="21" y2="14"/>',
    "minimize-2": '<polyline points="4 14 10 14 10 20"/><polyline points="20 10 14 10 14 4"/><line x1="14" x2="21" y1="10" y2="3"/><line x1="3" x2="10" y1="21" y2="14"/>',
    "chevron-up": '<path d="m18 15-6-6-6 6"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "chevron-left": '<path d="m15 18-6-6 6-6"/>',
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    "plus": '<path d="M5 12h14"/><path d="M12 5v14"/>',
    "refresh-cw": '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
    "search": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    "sliders-horizontal": '<line x1="21" x2="14" y1="4" y2="4"/><line x1="10" x2="3" y1="4" y2="4"/><line x1="21" x2="12" y1="12" y2="12"/><line x1="8" x2="3" y1="12" y2="12"/><line x1="21" x2="16" y1="20" y2="20"/><line x1="12" x2="3" y1="20" y2="20"/><line x1="14" x2="14" y1="2" y2="6"/><line x1="8" x2="8" y1="10" y2="14"/><line x1="16" x2="16" y1="18" y2="22"/>',
    "settings": '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
    "sparkles": '<path d="M9.937 15.5A2 2 0 0 0 8.5 14.063l-6.135-1.582a.5.5 0 0 1 0-.962L8.5 9.936A2 2 0 0 0 9.937 8.5l1.582-6.135a.5.5 0 0 1 .963 0L14.063 8.5A2 2 0 0 0 15.5 9.937l6.135 1.581a.5.5 0 0 1 0 .964L15.5 14.063a2 2 0 0 0-1.437 1.437l-1.582 6.135a.5.5 0 0 1-.963 0z"/><path d="M20 3v4"/><path d="M22 5h-4"/>',
    "check-circle-2": '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
    "alert-triangle": '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
    "x-circle": '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
    "info": '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
    "external-link": '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
    "copy": '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
    "trash-2": '<path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/><line x1="10" x2="10" y1="11" y2="17"/><line x1="14" x2="14" y1="11" y2="17"/>',
    "history": '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l4 2"/>',
    "arrow-left": '<path d="m12 19-7-7 7-7"/><path d="M19 12H5"/>',
    "user-cog": '<circle cx="18" cy="15" r="3"/><circle cx="9" cy="7" r="4"/><path d="M10 15H6a4 4 0 0 0-4 4v2"/><path d="m21.7 16.4-.9-.3"/><path d="m15.2 13.9-.9-.3"/><path d="m16.6 18.7.3-.9"/><path d="m19.1 12.2.3-.9"/><path d="m19.6 18.7-.4-1"/><path d="m16.8 12.3-.4-1"/><path d="m14.3 16.6 1-.4"/><path d="m20.7 13.8 1-.4"/>',
    "log-out": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" x2="9" y1="12" y2="12"/>',
    "layout-grid": '<rect width="7" height="7" x="3" y="3" rx="1"/><rect width="7" height="7" x="14" y="3" rx="1"/><rect width="7" height="7" x="14" y="14" rx="1"/><rect width="7" height="7" x="3" y="14" rx="1"/>',
    "folder": '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
    "list": '<path d="M3 12h.01"/><path d="M3 18h.01"/><path d="M3 6h.01"/><path d="M8 12h13"/><path d="M8 18h13"/><path d="M8 6h13"/>',
    "check": '<path d="M20 6 9 17l-5-5"/>',
    "shield-alert": '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
    "monitor": '<rect width="20" height="14" x="2" y="3" rx="2"/><line x1="8" x2="16" y1="21" y2="21"/><line x1="12" x2="12" y1="17" y2="21"/>',
    "help-circle": '<circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><path d="M12 17h.01"/>',
    "panel-left": '<rect width="18" height="18" x="3" y="3" rx="2"/><path d="M9 3v18"/>',
  });

  function icon(name, { size = 16, cls = "", strokeWidth = 2, label = "" } = {}) {
    const body = ICONS[name] || ICONS.info;
    const s = Number(size) > 0 ? Number(size) : 16;
    const sw = Number(strokeWidth) > 0 ? Number(strokeWidth) : 2;
    const classAttr = cls ? ` class="${escAttr(cls)}"` : "";
    const aria = label
      ? ` role="img" aria-label="${escAttr(label)}"`
      : ' aria-hidden="true"';
    return `<svg${classAttr}${aria} width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${sw}" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;
  }

  const VALID_TONES = new Set(["info", "pass", "warn", "fail"]);
  const FAIL_RE = /(失败|错误|无法|未找到|异常|权限不足|无权限|不可用|超时|无效|损坏)/;
  const WARN_RE = /(警告|稍后|降级|注意)/;

  function toastTone(message, explicitTone) {
    if (explicitTone && VALID_TONES.has(explicitTone)) return explicitTone;
    const text = String(message ?? "");
    if (FAIL_RE.test(text)) return "fail";
    if (WARN_RE.test(text)) return "warn";
    return "info";
  }

  class NotifyQueue {
    constructor({ maxVisible = 3, defaultDuration = 2600, failDuration = 4200, onChange = null } = {}) {
      this.maxVisible = Math.max(1, Number(maxVisible) || 3);
      this.defaultDuration = Math.max(0, Number(defaultDuration) || 2600);
      this.failDuration = Math.max(0, Number(failDuration) || 4200);
      this.onChange = typeof onChange === "function" ? onChange : null;
      this.items = [];
      this.paused = false;
      this._seq = 0;
    }

    _emit() {
      if (this.onChange) this.onChange(this.list());
    }

    list() {
      return this.items.map((it) => ({ ...it }));
    }

    push(entry) {
      const raw = typeof entry === "string" ? { message: entry } : (entry || {});
      const message = raw.message != null ? String(raw.message) : "";
      const html = raw.html != null ? String(raw.html) : "";
      const tone = toastTone(message || html.replace(/<[^>]*>/g, ""), raw.tone);
      const fallbackDur = tone === "fail" ? this.failDuration : this.defaultDuration;
      const duration = raw.duration != null ? Math.max(0, Number(raw.duration)) : fallbackDur;
      const item = {
        id: `t_${++this._seq}`,
        message,
        html,
        tone,
        duration,
        remaining: duration,
        action: raw.action || null,
      };
      while (this.items.length >= this.maxVisible) {
        this.items.shift();
      }
      this.items.push(item);
      this._emit();
      return item.id;
    }

    dismiss(id) {
      const before = this.items.length;
      this.items = this.items.filter((it) => it.id !== id);
      if (this.items.length !== before) {
        this._emit();
        return true;
      }
      return false;
    }

    clear() {
      if (!this.items.length) return;
      this.items = [];
      this._emit();
    }

    setPaused(paused) {
      this.paused = Boolean(paused);
    }

    pause() { this.setPaused(true); }
    resume() { this.setPaused(false); }

    tick(deltaMs) {
      if (this.paused || !this.items.length) return false;
      const dt = Math.max(0, Number(deltaMs) || 0);
      if (!dt) return false;
      let removed = false;
      const kept = [];
      for (const it of this.items) {
        if (it.duration <= 0) {
          kept.push(it);
          continue;
        }
        it.remaining -= dt;
        if (it.remaining > 0) kept.push(it);
        else removed = true;
      }
      this.items = kept;
      if (removed) this._emit();
      return removed;
    }
  }

  function nextEscape(state = {}) {
    if (state.menuOpen || state.userMenuOpen || state.titlebarMenuOpen) return "menu";
    if (state.modalOpen) return "modal";
    if (state.mobileNavOpen) return "mobile-nav";
    if ((state.drawerOpen && state.drawerFull) || (state.assistantOpen && state.assistantFull)) {
      return "exit-full";
    }
    if (state.drawerOpen) return "drawer";
    if (state.assistantOpen) return "assistant";
    if (state.focusMode) return "focus";
    return null;
  }

  function toSearchParams(q) {
    if (q instanceof URLSearchParams) return new URLSearchParams(q.toString());
    if (typeof q === "string") return new URLSearchParams(q.replace(/^\?/, ""));
    const sp = new URLSearchParams();
    if (q && typeof q === "object") {
      for (const [k, v] of Object.entries(q)) {
        if (v != null && v !== "") sp.set(k, String(v));
      }
    }
    return sp;
  }

  function redirectLegacy(parts = [], q = "") {
    const page = parts[0] || "";
    const sp = toSearchParams(q);
    if (page === "policies") {
      const tab = sp.get("tab") || "";
      if (tab === "webhooks") {
        sp.delete("tab");
        const next = new URLSearchParams();
        next.set("tab", "notifications");
        for (const [k, v] of sp.entries()) next.set(k, v);
        return `#/settings?${next.toString()}`;
      }
      if (tab === "tokens") {
        sp.delete("tab");
        const next = new URLSearchParams();
        next.set("tab", "integrations");
        next.set("sec", "tokens");
        for (const [k, v] of sp.entries()) {
          if (k !== "sec") next.set(k, v);
        }
        return `#/settings?${next.toString()}`;
      }
      return null;
    }
    if (page === "users") {
      const next = new URLSearchParams();
      next.set("tab", "members");
      for (const [k, v] of sp.entries()) {
        if (k !== "tab") next.set(k, v);
      }
      return `#/settings?${next.toString()}`;
    }
    return null;
  }

  const VALID_SIZES = new Set(["sm", "md", "lg"]);

  class DrawerState {
    constructor() {
      this.open = false;
      this.mode = null; // "url" | "action" | null
      this.size = "lg";
      this.isFull = false;
      this.rememberFull = false;
      this.dirty = false;
      this.dirtyCheck = null;
      this.pendingConfirm = false;
    }

    openDrawer({ mode = "action", size = "md", isFull, dirty = false, dirtyCheck = null } = {}) {
      this.open = true;
      this.mode = mode === "url" ? "url" : "action";
      this.size = VALID_SIZES.has(size) ? size : "md";
      this.isFull = typeof isFull === "boolean" ? isFull : (this.mode === "url" ? this.rememberFull : false);
      this.dirty = Boolean(dirty);
      this.dirtyCheck = typeof dirtyCheck === "function" ? dirtyCheck : null;
      this.pendingConfirm = false;
      return this.snapshot();
    }

    isDirty() {
      if (!this.open) return false;
      if (this.dirty) return true;
      if (typeof this.dirtyCheck === "function") {
        try { return Boolean(this.dirtyCheck()); } catch { return false; }
      }
      return false;
    }

    setDirty(flag) {
      this.dirty = Boolean(flag);
      if (!this.dirty) this.pendingConfirm = false;
    }

    canClose({ force = false } = {}) {
      if (!this.open || force) {
        this.pendingConfirm = false;
        return true;
      }
      if (this.isDirty()) {
        this.pendingConfirm = true;
        return false;
      }
      this.pendingConfirm = false;
      return true;
    }

    close({ force = false } = {}) {
      if (!this.canClose({ force })) return false;
      this.open = false;
      this.mode = null;
      this.isFull = false;
      this.dirty = false;
      this.dirtyCheck = null;
      this.pendingConfirm = false;
      return true;
    }

    // 供路由 syncPeek 调用：无 URL 目标时绝不误关动作驱动型抽屉
    shouldCloseOnEmptyUrl() {
      return this.open && this.mode === "url";
    }

    toggleFull() {
      if (!this.open) return false;
      this.isFull = !this.isFull;
      if (this.mode === "url") this.rememberFull = this.isFull;
      return this.isFull;
    }

    snapshot() {
      return {
        open: this.open,
        mode: this.mode,
        size: this.size,
        isFull: this.isFull,
        dirty: this.isDirty(),
        pendingConfirm: this.pendingConfirm,
      };
    }
  }

  return {
    ICONS,
    icon,
    toastTone,
    NotifyQueue,
    nextEscape,
    redirectLegacy,
    DrawerState,
  };
});
