#!/usr/bin/env bash
# 前端验证入口：语法检查 → Node 单测 → 无头浏览器冒烟。
# 用法（在仓库根目录）：tests/web/run.sh [--only base,wave1] [--no-smoke] [--restart]
#   --restart   先重建隔离实例（改了服务端或种子数据时用）
#   --no-smoke  只跑语法与单测
# 其余参数原样传给 tests/web/smoke.mjs。
set -euo pipefail
cd "$(dirname "$0")/../.."
PY=.venv/bin/python

restart=0
run_smoke=1
pass=()
while [ $# -gt 0 ]; do
  case "$1" in
    --restart) restart=1 ;;
    --no-smoke) run_smoke=0 ;;
    *) pass+=("$1") ;;
  esac
  shift
done

echo "== 语法 =="
for f in web_demo/static/*.js tests/web/*.mjs; do node --check "$f"; done
echo "ok"

echo "== Node 单测 =="
if [ -d tests/web/unit ]; then
  node --test tests/web/unit/
else
  echo "(暂无)"
fi

if [ "$run_smoke" = 1 ]; then
  echo "== 冒烟 =="
  if [ "$restart" = 1 ]; then "$PY" tests/web/serve_isolated.py stop >/dev/null 2>&1 || true; fi
  if ! "$PY" tests/web/serve_isolated.py status >/dev/null 2>&1; then
    "$PY" tests/web/serve_isolated.py start >/dev/null
  fi
  node tests/web/smoke.mjs ${pass[@]+"${pass[@]}"}
fi
