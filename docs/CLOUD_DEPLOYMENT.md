# AgentLens 轻量云端部署指南（单实例 Docker）

本指南适用于在云主机、团队内网服务器或单节点容器平台上部署 AgentLens 审计台（方案 A：单实例容器 + 持久化卷 + HTTPS 反向代理）。

## 1. 云端模式（`--cloud` / `AGENTLENS_DEPLOY_MODE=cloud`）开启的安全特性

相比本地桌面模式，云端模式自动启用以下安全收敛：

| 能力 | 本地模式（默认） | 云端模式（`--cloud`） |
|---|---|---|
| 默认监听地址 | `127.0.0.1` | `0.0.0.0` |
| 本机 IDE MCP 写入（`/api/mcp/install`、`/uninstall`） | 允许 | **禁用（403）**，前端仅展示远程 HTTP 配置片段供复制 |
| 远程 `/mcp` 端点 | 未设 Token 时允许本机直连 | **默认关闭（503）**，必须设置 `AGENTLENS_MCP_TOKEN` 才开放 |
| 出站 HTTP 请求（被测智能体 / API 连通测试） | 允许访问本机与内网 | **开启 SSRF 防护**：拦截 `localhost`、私网段与 `169.254.169.254` 云元数据（内网环境可设 `AGENTLENS_ALLOW_PRIVATE_URLS=1` 放行） |
| 登录接口 `/api/auth/login` | 滑动窗口限流 | 滑动窗口限流（识别 `X-Forwarded-For` / `X-Real-IP`，触发返回 429） |
| 会话 Cookie | 本地 HTTP 不强加 `Secure` | 识别反代 `X-Forwarded-Proto: https` 自动附加 `Secure`、`HttpOnly`、`SameSite=Lax` |
| 容器停止信号 | `SIGINT` | 额外处理 `SIGTERM` 优雅停机 |

## 2. 快速启动（Docker Compose）

### 步骤一：准备环境变量

```bash
cp deploy/cloud.env.example .env
# 编辑 .env，至少修改 AGENTLENS_ADMIN_PASSWORD；如需远程 MCP 再设置 AGENTLENS_MCP_TOKEN
```

### 步骤二：启动服务

**场景 1：仅本机/内网启动（前置已有 Nginx / SLB）**

```bash
docker compose up -d --build
curl http://127.0.0.1:8765/api/health
# {"ok": true, "deploy_mode": "cloud"}
```

**场景 2：带自动 HTTPS（内置 Caddy）**

确保域名已解析到当前云主机并放行 `80` / `443` 端口，在 `.env` 中填好 `AGENTLENS_DOMAIN` 和 `AGENTLENS_PUBLIC_URL`，然后执行：

```bash
docker compose --profile tls up -d --build
```

## 3. 数据持久化与备份

所有可写数据统一位于容器内 `/data`（挂载至命名卷 `agentlens_data`），包含：
- `cases/`、`agents/`、`recordings/`、`judgements/`、`results/`、`reviews/`
- `.local/auth.db`（账号与会话）、`.local/index.db`（可随时重建的 SQLite 索引）、`.local/agent_secrets.json`
- `.env.judge`、`.env.agent`（在审计台设置页保存的密钥）

备份数据卷示例：

```bash
docker run --rm -v agentlens_data:/data -v "$(pwd)":/backup alpine \
  tar czf /backup/agentlens-data-$(date +%F).tar.gz -C /data .
```

## 4. 非 Docker 直接运行云端模式

```bash
export AGENTLENS_DEPLOY_MODE=cloud
export AGENTLENS_DATA_DIR=/var/lib/agentlens
export AGENTLENS_ADMIN_USER=admin
export AGENTLENS_ADMIN_PASSWORD='your-strong-password'
export AGENTLENS_MCP_TOKEN='your-random-mcp-token'
export AGENTLENS_PUBLIC_URL='https://lens.example.com'

python web_demo/server.py --cloud --init-workspace --seed-dir .
```
