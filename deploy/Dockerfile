# quanti 服务镜像:前端 Vite 构建 + FastAPI 运行时
#
# 构建上下文必须是仓库根(compose 里 context: ..),因为运行时要把
# quanti/ web/dist/ strategies/ 等按源码目录结构放好 —— api/app.py 用
# Path(__file__).parents[2] 推 web/dist,CLI 用相对路径 data/*.db。
#
#   docker compose -f deploy/docker-compose.yml up -d --build
#
# syntax=docker/dockerfile:1

# ---------------------------------------------------------------- 前端构建
FROM node:22-alpine AS web
WORKDIR /build/web
# 国内网络 registry.npmjs.org 常不通;构建时可用 --build-arg 换镜像源:
#   docker compose -f deploy/docker-compose.yml build \
#     --build-arg NPM_REGISTRY=https://registry.npmmirror.com
ARG NPM_REGISTRY=https://registry.npmjs.org
# 先只拷 lockfile,依赖层可缓存
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund --registry=$NPM_REGISTRY
COPY web/ ./
RUN npm run build

# ------------------------------------------------------------------ 运行时
FROM python:3.12-slim AS runtime
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# akshare/tushare 的依赖里偶尔有 sdist 需要编译,加上 curl 给 HEALTHCHECK 用
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential curl \
    && rm -rf /var/lib/apt/lists/*

# 先装依赖(源码变了也不失效):editable 安装让 _PROJECT_ROOT 指向 /app,
# 否则 api/app.py 会在 site-packages 下找 web/dist 而找不到。
COPY pyproject.toml README.md ./
COPY quanti/ ./quanti/
RUN pip install --no-cache-dir -e '.[data]'

COPY bridge/ ./bridge/
COPY screeners/ ./screeners/
COPY strategies/ ./strategies/
COPY scripts/ ./scripts/
COPY --from=web /build/web/dist ./web/dist/

# 数据目录由 compose 挂载;容器内自建空库也能跑起来
RUN mkdir -p /app/data /app/logs

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

# 绑 0.0.0.0 容器外才连得上;宿主机端口映射由 compose 的 ports 决定
CMD ["python", "-m", "quanti.cli", "serve", "--host", "0.0.0.0", "--port", "8000"]
