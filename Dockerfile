# AgentLens 轻量云端部署镜像（单实例容器化）
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENTLENS_BUNDLE_DIR=/app \
    AGENTLENS_DATA_DIR=/data \
    AGENTLENS_DEPLOY_MODE=cloud

WORKDIR /app

# 先安装依赖以充分利用镜像层缓存
COPY pyproject.toml requirements.txt README.md ./
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码与只读演示种子数据（.dockerignore 已排除 .env* / .local / results / judgements/local）
COPY agentlens ./agentlens
COPY web_demo ./web_demo
COPY fixtures ./fixtures
COPY agents ./agents
COPY cases ./cases
COPY recordings ./recordings
COPY judgements ./judgements
COPY reviews ./reviews
COPY docs/缺陷清单.md ./docs/缺陷清单.md

RUN pip install --no-cache-dir --no-deps . \
    && useradd --create-home --uid 1000 --shell /usr/sbin/nologin agentlens \
    && mkdir -p /data \
    && chown -R agentlens:agentlens /data

USER agentlens

EXPOSE 8765
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=3)" || exit 1

CMD ["python", "web_demo/server.py", "--cloud", "--host", "0.0.0.0", "--port", "8765", "--init-workspace", "--seed-dir", "/app"]
