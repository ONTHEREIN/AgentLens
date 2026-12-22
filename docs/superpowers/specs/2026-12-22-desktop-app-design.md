# AgentLens 跨平台桌面应用设计文档

- **日期**：2026-12-22
- **状态**：已批准
- **目标平台**：macOS（`.dmg`，暂不签名/公证）+ Windows（`.msi` / `.exe`，暂不签名）
- **Bundle Identifier**：`io.agentlens.desktop`（默认提案；在正式启用签名/公证对外发版前可随时修改）

---

## 1. 背景与目标（Why）

AgentLens 目前通过命令行启动本地 HTTP 服务（`web_demo/server.py`）并在浏览器访问审计台。对非 Python 开发者、评委或业务侧用户而言，配置 Python 3.10+ 环境、安装依赖、处理端口冲突和命令行启动门槛较高。

将 AgentLens 打包为独立桌面应用的核心目的，是让用户在 **macOS 和 Windows 上下载安装后即可双击运行完整审计台**，同时保留 AgentLens 轻量、离线可回放、支持后续扩展 CLI / MCP 与自定义被测智能体的长期演进能力。

### 1.1 目标（Goals）
1. **双平台首版交付**：首版同时产出 macOS（`.dmg`）与 Windows（`.msi` / NSIS `.exe`）安装包，并由 GitHub Actions 自动构建（双平台均暂不做商业签名与 Apple 公证，预留后续接入位）。
2. **开箱即用**：内置精简演示数据（用例、录制/裁判缓存、精选命名基线运行），首次启动自动初始化到用户可写工作区，打开即有完整数据可体验。
3. **支持工作区切换**：菜单栏支持切换本地工作区目录、打开当前工作区文件夹，以及恢复默认演示工作区。
4. **完整保留登录与权限体系**：桌面端沿用现有账号初始化、登录与 RBAC 角色管理流程，与 Web 版行为一致。
5. **零破坏兼容**：不破坏现有 `agentlens` CLI、`agentlens-mcp`、`web_demo/server.py` 本地开发方式及全部现有测试。
6. **保留 Python 生态扩展性**：不冻结 Python 字节码，保留未来从桌面端接入 `agentlens-mcp` 或加载自定义 Adapter 的能力。

### 1.2 非目标（Non-Goals）
- **不做前端 UI 重写**：完整复用现有 `web_demo/static/` 原生前端，不引入前端构建框架。
- **首版不做应用内自动更新（Auto-Updater）**：首版通过 GitHub Releases 手动下载更新，后续可按需接入 Tauri Updater。
- **首版不做代码签名与 Apple 公证**：macOS 与 Windows 安装包均先按未签名/ad-hoc 方式出包（首次打开需右键打开或跳过 SmartScreen），等正式对外发布阶段再启用 Apple Developer 签名与公证。
- **不内置第三方被测 Agent 服务**：如 `GZUS-PRO-agent` 等外部线上服务仍按原逻辑由环境变量或用户自行配置；内置演示统一走离线回放。

### 1.3 反目标（Anti-Goals）
- 不能在关闭桌面窗口后残留后台 Python 僵尸进程。
- 不能向 macOS `.app` 包内或 Windows `Program Files` 等只读目录写入任何运行时文件（SQLite、结果、日志、`.env.*`）。
- 不能引入 150 MB+ 的 Electron/Chromium 冗余包体或 PyInstaller `--onefile` 导致的冷启动慢与 Windows 杀毒高频误报。

---

## 2. 约束条件（Constraints）

1. **只读安装目录**：macOS 签名后的 `.app` 与 Windows `Program Files` 安装目录在运行时不可写；全仓现有 15 处基于 `Path(__file__).resolve()...` 的路径必须解耦为只读资源目录与可写数据目录。
2. **跨平台兼容性**：macOS 与 Windows 路径分隔符、文件权限（`os.chmod(0o600)`）、进程终止信号与换行/编码（强制 UTF-8）均需兼容。
3. **本机与 CI 工具链**：开发机为 Apple Silicon macOS（已装 `uv`、`node`/`pnpm`，需安装 Rust 用于 Tauri 本地联调）；Windows 安装包通过 GitHub Actions `windows-latest` 构建。
4. **未来签名/公证平滑演进**：虽然首版暂不做 Apple 公证，但 `desktop/src-tauri/` 保持规范的 `resources/` 布局并预留 `entitlements.plist` 与签名脚本扩展点，后续启用公证时无需重构打包架构。

---

## 3. 备选方案对比（Approaches）

在确定走“轻量原生壳 + 可扩展后端”方向后，评估了 3 条落地路线：

| 路线 | 方案 | 权衡 |
|---|---|---|
| **路线 A（已选定）** | **Tauri v2 + 内置 `python-build-standalone` 资源目录 + GitHub Actions** | 体积轻（~45–60 MB）、启动快、无 PyInstaller 隐藏导入与 Windows 杀毒误报、完整保留 CLI/MCP 与动态 Adapter 扩展能力、Tauri 签名公证与插件生态成熟。代价是本地开发需装 Rust，且 macOS 公证需对内置 Python 二进制和动态库做递归签名。 |
| 路线 B | Tauri v2 + PyInstaller `--onefile` Sidecar | Tauri 官方 Sidecar 模板直接可用，但 `--onefile` 每次冷启动需自解压（慢 2–4 秒）、Windows Defender 误报率高，且冻结后难以扩展 CLI/MCP 与自定义 Adapter。 |
| 路线 C | Wails (Go) + 内置 `python-build-standalone` | Go 编译快、上手门槛低于 Rust，但单实例锁、原生对话框、macOS 签名公证模板及长期插件生态不如 Tauri v2 完善。 |

**结论**：采用 **路线 A（Tauri v2 + `python-build-standalone` + GitHub Actions）**。

---

## 4. 详细架构设计

### 4.1 总体架构

```text
+------------------------------------------------------------------+
|  Tauri v2 主进程 (Rust)                                          |
|  - 单实例锁 (single-instance)                                    |
|  - 原生菜单栏 (工作区切换 / 打开数据目录 / 退出)                  |
|  - 生命周期管理: 拉起/监控/回收内置 Python 子进程                 |
|  - WebView 主窗口: 先显示轻量启动页 -> 就绪后跳转 127.0.0.1:<port> |
+-------------------------------+----------------------------------+
                                | spawn + stdout 就绪协议 + HTTP /api/health
                                v
+------------------------------------------------------------------+
|  内置 Python 运行时 (python-build-standalone + requirements.lock) |
|  - 运行 web_demo/server.py --host 127.0.0.1 --port 0             |
|  - 只读读取: BUNDLE_DIR (static/, fixtures/, docs/, seed/)       |
|  - 读写目录: DATA_DIR   (cases/, recordings/, judgements/,       |
|                         results/, reviews/, agents/, .local/,    |
|                         .env.judge, .env.agent)                  |
+------------------------------------------------------------------+
```

### 4.2 路径解耦与双目录模型（Python 侧）

新增统一路径解析模块 `agentlens/paths.py`，集中管理两类目录，取代全仓 15 处 `Path(__file__).resolve()...` 硬编码：

1. **`BUNDLE_DIR`（只读资源根目录）**
   - 优先级：`AGENTLENS_BUNDLE_DIR` 环境变量 → 默认仓库根目录（源码开发模式）。
   - 存放内容：`web_demo/static/`、`fixtures/`、`docs/缺陷清单.md`、以及打包后的演示种子目录 `seed/`。
2. **`DATA_DIR`（用户可写工作区目录）**
   - 优先级：`AGENTLENS_DATA_DIR` 环境变量 → 默认仓库根目录（源码开发模式，保证现有 CLI/测试 100% 不变）。
   - 桌面端默认路径（由 Tauri 在启动前确定并传入 `AGENTLENS_DATA_DIR`）：
     - macOS：`~/Library/Application Support/AgentLens/workspace`
     - Windows：`%APPDATA%\AgentLens\workspace`
   - 存放内容：`.local/auth.db`、`.local/index.db`、`.local/agent_secrets.json`、`agents/`、`cases/`、`recordings/`、`judgements/`、`results/`、`reviews/`、`.env.judge`、`.env.agent`。

**受影响的现有模块（统一改为从 `agentlens.paths` 获取）**：
- `web_demo/server.py`（静态目录用 `BUNDLE_DIR`，数据目录用 `DATA_DIR`，`docs/缺陷清单.md` 优先读 `DATA_DIR` 再回退 `BUNDLE_DIR`）
- `agentlens/auth.py`、`agentlens/index.py`、`agentlens/registry.py`、`agentlens/loop.py`、`agentlens/cli.py`、`agentlens/mcp_server.py`、`agentlens/generate.py`、`agentlens/tools.py`、`agentlens/judge/base.py`
- `agentlens/adapters/{onegzus,library,dsh,http_agent,otel}.py`

**Windows 兼容加固**：
- `agentlens/registry.py` 与 `web_demo/server.py` 中的 `os.chmod(..., 0o600)` 统一封装为安全辅助函数，在 Windows 下忽略 `OSError` / 权限位不支持的情况。
- 子进程启动时统一注入 `PYTHONUTF8=1` 与 `PYTHONNOUSERSITE=1`，避免 Windows 默认 GBK 编码导致读写中文用例/报告报错，也防止宿主机已有 Python 环境变量污染内置运行时。

### 4.3 演示数据裁剪与首次启动初始化

1. **内置种子数据（`BUNDLE_DIR/seed/`）**
   - 打包脚本组装精简演示集：
     - `cases/`（约 2.2 MB）
     - `recordings/`（约 2.3 MB）
     - `judgements/`（约 2.3 MB）
     - `reviews/`（约 160 KB）
     - `agents/`（约 16 KB）
     - `results/`：由于 `results/` 在 `.gitignore` 中不入库，**打包脚本在构建期（含 CI）直接运行离线回放**（零联网、零 API 消耗）动态生成各内置被测对象（`onegzus`、`library`、`dsh`、`campus_copilot`）的精选命名基线 run 写入 `resources/seed/results/`（约 2 MB，相比开发机全量 `results/` 的 64 MB 压缩 96%+），既保持 Git 干净又保证演示基线与当前代码版本严格一致。
   - 种子数据总计约 **9–10 MB**。
2. **首次启动、升级与重置语义**
   - 桌面端启动 Python 前（或 Python 服务启动入口内），检测目标 `DATA_DIR` 是否存在工作区标记文件 `.agentlens-workspace.json`。
   - **首次启动**：若为默认演示工作区且尚未初始化，自动将 `BUNDLE_DIR/seed/` 中的目录复制到 `DATA_DIR` 并写入标记文件（包含 seed 版本与创建时间）。
   - **版本升级**：检测到已有默认工作区时，**绝不自动覆盖或修改**现有文件，避免静默丢失用户自己跑出的 runs、人工标注和配置。
   - **切换外部目录**：
     - 如果目标目录已包含 `cases/` 或 `results/`（例如用户自己的 AgentLens 仓库），直接作为工作区加载，不覆盖任何已有文件；
     - 如果目标目录为空，自动创建最小空目录骨架（`cases/`、`results/`、`reviews/`、`agents/`、`.local/`）。
   - **重置演示数据**：仅在用户主动点击菜单「重置演示数据…」并通过原生二次确认弹窗后执行；重置 `cases/`、`recordings/`、`judgements/`、`reviews/`、`agents/`、`results/` 为当前版本内置 `seed/`，**保留 `.local/auth.db`（本地账号）与 `.env.judge` / `.env.agent`（已配置的 API 密钥）**。

### 4.4 进程生命周期、端口握手与安全退出

1. **动态端口与就绪协议**
   - `web_demo/server.py` 支持 `--port 0`（由操作系统分配 `127.0.0.1` 空闲端口）。
   - 绑定成功后，向 `stdout` 打印一行机器可读的就绪信号并立即 `flush()`：
     ```text
     AGENTLENS_READY {"host":"127.0.0.1","port":54321}
     ```
   - Tauri 侧同时等待该就绪行，并对 `http://127.0.0.1:<port>/api/health` 做一次 HTTP 200 校验，确认可用后将主 WebView 导航至 `http://127.0.0.1:<port>`。
2. **单实例保护**
   - 启用 `tauri-plugin-single-instance`：用户再次双击图标时，唤起并聚焦已有窗口，避免双进程并发写入同一个 SQLite（`auth.db` / `index.db`）。
3. **跨平台优雅退出（避免孤儿进程）**
   - Tauri 启动 Python 时通过环境变量传入一次性随机关闭令牌 `AGENTLENS_SHUTDOWN_TOKEN`。
   - `web_demo/server.py` 仅在设置了该环境变量时暴露内部接口 `POST /api/internal/shutdown`（校验 `X-AgentLens-Shutdown-Token` 头），收到后异步触发 `server.shutdown()` 优雅落盘并退出。
   - 当主窗口关闭或应用退出（含 macOS `Cmd+Q`）时，Tauri 先调用 `/api/internal/shutdown` 并等待最多 3 秒；超时则强制 kill 子进程（Windows 使用 Job Object 或进程树终止，macOS 发送 `SIGKILL`），确保零残留进程。
4. **认证与 Cookie 说明**
   - 保留现有完整登录、初始化管理员与 RBAC 体系，不做免登录旁路。
   - 浏览器/WebView 的 Cookie 作用域按 host（`127.0.0.1`）而非端口隔离，因此每次重启更换动态端口后，有效会话 Cookie 依然可正常保持；若在切换工作区时涉及不同 `auth.db`，后端在 session 无效时自动返回未登录状态并引导重新登录。
5. **异常与日志可诊断**
   - Python 子进程的 `stdout` / `stderr` 重定向写入系统应用日志目录（macOS `~/Library/Logs/AgentLens/server.log`，Windows `%LOCALAPPDATA%\AgentLens\logs\server.log`，按大小轮转）。
   - 若启动超时（默认 15 秒）或子进程非零退出，启动页展示中文错误提示、最后 30 行日志以及“打开日志目录 / 重试”按钮。

### 4.5 原生桌面交互（菜单栏）

首版菜单栏保持克制、实用：
- **文件 / 工作区**
  - `切换工作区目录…`：调用 Tauri 原生目录选择对话框，保存配置到 Tauri `app_config_dir/settings.json`，重启内部 Python 子进程并重新加载页面。
  - `在访达 / 资源管理器中打开工作区`：直接打开当前 `DATA_DIR`。
  - `切回默认演示工作区`：无损切回默认工作区路径，不改动现有数据。
  - `重置演示数据…`：弹出二次确认对话框，将默认演示工作区恢复为内置种子数据（保留账号与 `.env.*` 密钥）。
- **视图**
  - `刷新页面`（`Cmd+R` / `Ctrl+R`）、`打开日志目录`。

### 4.6 Python 运行时打包与目录布局

新增仓库目录与脚本（不污染原有 Python 包）：

```text
AgentLens/
├── agentlens/
│   └── paths.py                    # 新增：统一 BUNDLE_DIR / DATA_DIR 解析
├── scripts/
│   └── prepare_desktop_runtime.py  # 新增：按当前平台组装 Python 运行时 + 种子数据
├── desktop/                        # 新增：Tauri v2 工程
│   ├── package.json                # 仅用于 @tauri-apps/cli 脚本（可选直接 cargo tauri）
│   ├── ui/                         # 轻量启动页（splash.html）与错误诊断页
│   └── src-tauri/
│       ├── Cargo.toml
│       ├── tauri.conf.json
│       ├── entitlements.plist      # macOS Hardened Runtime 权限配置
│       ├── icons/                  # 由 web_demo/static/icon.svg 生成 .icns/.ico/.png
│       ├── src/                    # Rust 入口：子进程管理、菜单、工作区切换、单实例
│       └── resources/              # 构建期生成（.gitignore），含 python/ + app/ + seed/
└── .github/
    └── workflows/
        └── desktop-release.yml     # 新增：macOS + Windows 双平台构建与发布
```

**`prepare_desktop_runtime.py` 构建流程**（在 macOS 与 Windows runner 上各自执行）：
1. 使用 `uv python install 3.10`（或锁定具体补丁版本如 `3.10.x`）拉取当前平台的 `python-build-standalone`。
2. 复制独立 Python 解释器目录到 `desktop/src-tauri/resources/python/`，并清理 `test/`、`idlelib/`、`tkinter/`、`__pycache__/` 等非必要目录以瘦身。
3. 使用 `uv pip install --python <bundled_python> -r requirements.lock --no-deps`（或 `--target`）将锁定依赖直接安装到内置 Python 环境中。
4. 复制 `agentlens/`、`web_demo/`、`fixtures/`、`docs/缺陷清单.md` 到 `resources/app/`，组装精简演示集到 `resources/seed/`。

### 4.7 双平台 CI 流水线（GitHub Actions）

**GitHub Actions（`.github/workflows/desktop-release.yml`）**：
- **触发条件**：推送 `v*` 标签自动发布 Draft Release，并支持 `workflow_dispatch` 手动触发测试构建。
- **macOS 任务（`macos-14`）**：
  - 执行 `prepare_desktop_runtime.py`（组装内置 Python、依赖、源码及离线回放生成的基线演示数据）。
  - 执行 Tauri 构建，产出 `aarch64-apple-darwin` 的 `.dmg`（首版暂不做 Developer ID 签名与公证；后续正式发布时只需补齐 `APPLE_*` Secrets 并在打包前对 `resources/python/` 内的 Mach-O / `.dylib` / `.so` 开启 Hardened Runtime 递归签名即可平滑升级）。
- **Windows 任务（`windows-latest`）**：
  - 执行 `prepare_desktop_runtime.py` 与 Tauri 构建，产出 `x86_64-pc-windows-msvc` 的 `.msi` 与 NSIS `.exe` 安装包（未签名）。
  - Tauri 默认采用 WebView2 bootstrapper（Windows 10/11 基本已预装 Edge WebView2，缺失时自动引导下载）。

---

## 5. 本设计中的默认决策（供评审确认）

以下细节在未特别指定的前提下按最佳实践做了默认选择，如有不同想法可直接调整：
1. **Bundle Identifier**：默认暂定 `io.agentlens.desktop`（正式发版启签名/公证前可随时改名）。
2. **CI 基线演示数据来源**：在构建期通过离线回放动态生成 `resources/seed/results/`，不往 Git 里提交生成结果。
3. **升级与重置策略**：版本升级绝不覆盖用户现有工作区；「重置演示数据」仅重置演示数据集，保留 `.local/auth.db` 账号和 `.env.*` 密钥。
4. **macOS 架构**：首版先打 **Apple Silicon (`arm64`)**；如果需要同时支持老款 Intel Mac，CI 里加一行 `x86_64` 矩阵即可。
5. **优雅退出机制**：采用进程级随机 `AGENTLENS_SHUTDOWN_TOKEN` + 本地 `/api/internal/shutdown` 接口，保证 Windows 和 macOS 退出行为一致且不依赖 Windows 上不可靠的 `SIGTERM`。
6. **应用图标**：直接从现有 `web_demo/static/icon.svg` 通过 `tauri icon` 生成全套 `.icns` / `.ico` / `.png`。

---

## 6. 留给实现阶段的细节（What's Left to the Builder）

- 启动页（`splash.html`）与错误诊断页的具体排版与配色（延续 `web_demo/static/app.css` 视觉风格即可）。
- `Cargo.toml` 中 Tauri v2 及官方插件（`tauri-plugin-dialog`、`tauri-plugin-opener`、`tauri-plugin-single-instance`）的具体小版本锁定。
- `prepare_desktop_runtime.py` 中瘦身剔除列表的精确路径（以不破坏 `pydantic` / `PyYAML` / `rich` / `sqlite3` / `ssl` / `http.server` 导入为准，并在构建后跑一次冒烟导入检查）。
- `agentlens/paths.py` 的单元测试以及桌面端启动/关闭/工作区切换的自动化验证脚本。
