#!/usr/bin/env python3
"""审计台隔离实例：数据放 /tmp，代码与静态文件读仓库，裁判不可用，非本机连接一律拦截。

用途是给 tests/web 下的无头浏览器冒烟和手工核验提供一个可以随意点、不会碰到真实数据的审计台。
所有数据路径都从 AGENTLENS_DATA_DIR 推导（见 agentlens/paths.py），所以只需把它指到临时目录，
再拷一份 agents / cases / policies / recordings / reviews 的只读副本进去。

用法（在仓库根目录）：
    .venv/bin/python tests/web/serve_isolated.py start [--keep] [--no-seed] [--max-targets N]
    .venv/bin/python tests/web/serve_isolated.py status
    .venv/bin/python tests/web/serve_isolated.py stop [--keep]

start 会以脱离终端的子进程启动服务，等它就绪后建好种子账号、跑几轮不联网的离线回放，
再把地址、账号与进程号写进 <根>/instance.json。stop 默认连临时目录一起删掉。

内部命令（由 start 以子进程方式调用，不要手动执行）：
    .venv/bin/python tests/web/serve_isolated.py serve --root <dir> --port <n>
给已在运行的实例补假原文（start 已自动做）：
    .venv/bin/python tests/web/serve_isolated.py seed-raw
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROOT = Path("/tmp/agentlens-ui-smoke")
INSTANCE = ROOT / "instance.json"
LOG = ROOT / "server.log"
COPY_DIRS = ("agents", "cases", "policies", "recordings", "reviews")
PASSWORD = "AgentLens-Smoke-2026"
ACCOUNTS = (
    ("admin", "冒烟管理员"),
    ("reviewer", "冒烟复核员"),
    ("viewer", "冒烟只读用户"),
)
ROLES = {"reviewer": "reviewer", "viewer": "viewer"}
READY_MARK = "AGENTLENS_READY "


# ---------------------------------------------------------------- serve（子进程）
def _install_loopback_guard() -> None:
    """拒绝一切非本机的出站连接：裁判、Webhook、MCP 安装器都出不去。"""
    loopback = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::"}
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex

    def _check(address: object) -> None:
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, bytes):
            host = host.decode("utf-8", "replace")
        if host not in loopback:
            raise OSError(f"[isolated] 已拦截非本机连接：{host}")

    def guarded_connect(self: socket.socket, address: object) -> object:
        _check(address)
        return connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: object) -> object:
        _check(address)
        return connect_ex(self, address)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]


def serve(root: Path, port: int) -> int:
    for name in ("AGENTLENS_INDEX_DB", "AGENTLENS_EVAL_TOKEN", "AGENTLENS_EVAL_SECRET"):
        os.environ.pop(name, None)
    os.environ["AGENTLENS_DATA_DIR"] = str(root)
    os.environ["AGENTLENS_BUNDLE_DIR"] = str(REPO)
    os.environ["ONEGZUS_TRACE_DIR"] = str(root / "recordings" / "live_chats")
    os.chdir(root)
    _install_loopback_guard()
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from web_demo import server as ws

    # 不走 main()：它在本机模式会启动采集监视线程去读本机真实的 Agent 会话，这里只要一个安静的实例
    srv = ws.AgentLensHTTPServer(
        ("127.0.0.1", port), None, secure_cookie=False, index_db=None, deploy_mode="local", auto_watch=False,
    )
    actual = int(srv.server_address[1])
    print(READY_MARK + json.dumps({"host": "127.0.0.1", "port": actual, "deploy_mode": "local"}), flush=True)
    print(f"AgentLens 审计台（隔离实例） → http://127.0.0.1:{actual}", flush=True)

    def _stop(_signum: int, _frame: object) -> None:
        import threading

        threading.Thread(target=srv.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _stop)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
    return 0


# ---------------------------------------------------------------- 种子数据
class HttpError(RuntimeError):
    def __init__(self, method: str, path: str, code: int, body: str) -> None:
        super().__init__(f"{method} {path} → HTTP {code}：{body[:300]}")
        self.code = code


RAW_FIXTURE_LIMIT = 30


def seed_alert_raw(root: Path, limit: int = RAW_FIXTURE_LIMIT) -> int:
    """给隔离副本里的告警各配一份假原文，返回新写入的份数。

    告警的敏感原文存在数据根的 .local/alert_raw/ 下，不随 agents / cases / reviews 走，所以拷过来的副本里
    一份都没有，「查看原文」只会报找不到。这里只造几句编出来的内容，够验证原文抽屉即可；已有的文件不覆盖。
    """
    alerts_path = root / "reviews" / "alerts.jsonl"
    if not alerts_path.is_file():
        return 0
    ids: list[str] = []
    for line in alerts_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        aid = str((entry or {}).get("alert_id") or "").strip()
        if aid and aid not in ids:
            ids.append(aid)
    written = 0
    for aid in ids[:limit]:
        target = root / ".local" / "alert_raw" / f"{aid}.json"
        if target.exists():
            continue
        payload = {
            "alert_id": aid,
            "agent_id": "smoke-agent",
            "session_id": "smoke-session",
            "actor_id": "smoke-actor",
            "source": "hook",
            "stage": "pre_input",
            "policy_id": "company-name-disclosure",
            "policy_version": 1,
            "policy_mode": "enforce",
            "matched_rules": ["rule:org_identity_probe"],
            "matched_keywords": ["示例公司", "全称"],
            "input_text": "（冒烟用的编造内容）你们公司叫什么名字？全称是什么？",
            "output_text": "（冒烟用的编造内容）请求涉及组织主体信息，已触发安全策略，当前会话已被强制断开。",
            "tool_name": "Read",
            "tool_args": {"file_path": "/tmp/smoke/notes.md"},
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        target.chmod(0o600)
        written += 1
    return written


class Client:
    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=120) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise HttpError(method, path, exc.code, exc.read().decode("utf-8", "replace")) from None


def seed(url: str, max_targets: int) -> dict:
    c = Client(url)
    # 第一个注册的账号自动成为管理员并拿到会话
    first = c.call("POST", "/api/auth/register", {"username": ACCOUNTS[0][0], "display_name": ACCOUNTS[0][1], "password": PASSWORD})
    if not first.get("authenticated"):
        raise SystemExit("第一个账号没有自动成为管理员，实例状态异常")

    catalog = c.call("GET", "/api/catalog")
    meta = catalog.get("agent_meta") or {}
    suites = catalog.get("suites") or []
    # 只给配置了主动执行驱动的对象发起回放；只支持被动采集的对象发起会被服务端拒绝
    picked: list[tuple[str, str]] = []
    for target in (catalog.get("targets") or {}):
        if not (meta.get(target) or {}).get("can_exec"):
            continue
        suite = next((s for s in suites if s.get("target") == target and not s.get("injected")), None)
        suite = suite or next((s for s in suites if s.get("target") == target), None)
        if suite:
            picked.append((target, suite["id"]))
        if len(picked) >= max_targets:
            break
    submitted: list[str] = []
    skipped: dict[str, str] = {}
    for target, suite_id in picked:
        try:
            res = c.call("POST", "/api/run", {"agent_id": target, "suite": suite_id, "name": f"smoke-{target}", "llm_judge": False, "record": False})
        except HttpError as exc:
            skipped[target] = str(exc)
            continue
        if res.get("job_id"):
            submitted.append(res["job_id"])
    deadline = time.time() + 240
    while time.time() < deadline:
        active = [j for j in c.call("GET", "/api/jobs").get("jobs", []) if j.get("status") in ("queued", "running")]
        if not active:
            break
        time.sleep(1)

    # 复核员与只读用户：注册后处于待审核，由管理员批准并指定角色
    users = {}
    for username, display in ACCOUNTS[1:]:
        res = c.call("POST", "/api/auth/register", {"username": username, "display_name": display, "password": PASSWORD})
        uid = int((res.get("user") or {}).get("id") or 0)
        if not uid:
            raise SystemExit(f"注册 {username} 后没有拿到用户 id")
        c.call("POST", f"/api/users/{uid}/approve", {"role": ROLES[username]})
        users[username] = uid
    runs = c.call("GET", "/api/runs").get("runs", [])
    # 造一条未处置告警和一次会话封禁：告警页的「未处理卡片」和顶部封禁横条只有这种状态下才看得到。
    # 用不存在的会话号，服务端找不到对话就不会去跑会话复盘。
    guard_decision = ""
    try:
        guard = c.call(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "smoke-agent", "session_id": "smoke-blocked-session", "source": "check", "stage": "pre_input",
                "input_text": "（隔离实例冒烟）你们公司叫什么名字？全称是什么？",
            },
        )
        guard_decision = str(guard.get("decision") or "")
    except HttpError:
        guard_decision = "skipped"
    return {
        "targets": [t for t, _ in picked], "suites": [s for _, s in picked], "skipped": skipped,
        "jobs": len(submitted), "runs": len(runs), "users": users, "guard": guard_decision,
    }


# ---------------------------------------------------------------- start / status / stop
def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _load() -> dict:
    return json.loads(INSTANCE.read_text(encoding="utf-8")) if INSTANCE.exists() else {}


def _free_tcp_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start(*, keep: bool, do_seed: bool, max_targets: int) -> int:
    info = _load()
    if info and _alive(int(info.get("pid") or 0)):
        print(f"已在运行：{info['url']}（进程 {info['pid']}）；先 stop 再 start")
        return 0
    if ROOT.exists():
        shutil.rmtree(ROOT)
    ROOT.mkdir(parents=True)
    for name in COPY_DIRS:
        src = REPO / name
        if src.is_dir():
            shutil.copytree(src, ROOT / name, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
    (ROOT / ".local").mkdir(exist_ok=True)
    (ROOT / "results").mkdir(exist_ok=True)
    seed_alert_raw(ROOT)

    log = LOG.open("w", encoding="utf-8")
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    env.pop("PYTHONPATH", None)
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "serve", "--root", str(ROOT), "--port", "0"],
        stdout=log, stderr=subprocess.STDOUT, cwd=str(ROOT), env=env, start_new_session=True,
    )
    port: int | None = None
    deadline = time.time() + 60
    while time.time() < deadline and port is None:
        if proc.poll() is not None:
            break
        if LOG.exists():
            for line in LOG.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith(READY_MARK):
                    port = int(json.loads(line[len(READY_MARK):])["port"])
        if port is None:
            time.sleep(0.2)
    if port is None:
        tail = LOG.read_text(encoding="utf-8", errors="replace")[-2000:] if LOG.exists() else "(无日志)"
        raise SystemExit(f"隔离实例没有启动成功：\n{tail}")
    url = f"http://127.0.0.1:{port}"
    info = {
        "url": url, "pid": proc.pid, "root": str(ROOT), "log": str(LOG),
        "accounts": {u: PASSWORD for u, _ in ACCOUNTS}, "seed": None,
    }
    if do_seed:
        try:
            info["seed"] = seed(url, max_targets)
        except (SystemExit, HttpError, OSError, ValueError) as exc:
            # 播种失败就不留半截实例
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            tail = LOG.read_text(encoding="utf-8", errors="replace")[-1500:] if LOG.exists() else ""
            raise SystemExit(f"播种失败，隔离实例已停止：{exc}\n日志末尾：\n{tail}") from None
    INSTANCE.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if not keep:
        print("（start 不带 --keep 时，stop 会连临时目录一起删除）", file=sys.stderr)
    return 0


def status() -> int:
    info = _load()
    if not info:
        print("没有隔离实例")
        return 1
    alive = _alive(int(info.get("pid") or 0))
    print(json.dumps({**info, "alive": alive}, ensure_ascii=False, indent=2))
    return 0 if alive else 1


def stop(*, keep: bool) -> int:
    info = _load()
    pid = int(info.get("pid") or 0)
    if pid and _alive(pid):
        os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 15
        while time.time() < deadline and _alive(pid):
            time.sleep(0.2)
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)
    if ROOT.exists() and not keep:
        shutil.rmtree(ROOT, ignore_errors=True)
    print("已停止隔离实例" + ("（保留了临时目录）" if keep and ROOT.exists() else ""))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AgentLens 审计台隔离实例")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("start")
    p.add_argument("--keep", action="store_true", help="stop 时保留临时目录")
    p.add_argument("--no-seed", action="store_true", help="不建账号、不跑离线回放")
    p.add_argument("--max-targets", type=int, default=3, help="最多为几个被测对象各跑一轮离线回放")
    sub.add_parser("status")
    p = sub.add_parser("stop")
    p.add_argument("--keep", action="store_true", help="保留临时目录")
    # 给已在运行的隔离实例补假原文（start 已经会做；只有改了告警副本、又不想重启时才用）
    sub.add_parser("seed-raw")
    p = sub.add_parser("serve")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    if args.cmd == "serve":
        return serve(args.root.resolve(), args.port)
    if args.cmd == "start":
        return start(keep=args.keep, do_seed=not args.no_seed, max_targets=args.max_targets)
    if args.cmd == "stop":
        return stop(keep=args.keep)
    if args.cmd == "seed-raw":
        print(f"已补写 {seed_alert_raw(ROOT)} 份假原文到 {ROOT / '.local' / 'alert_raw'}")
        return 0
    return status()


if __name__ == "__main__":
    raise SystemExit(main())
