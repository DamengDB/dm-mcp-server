# PyPI 镜像源地址，默认使用清华镜像以避开国内访问官方源超时；
# 构建时可通过 --build-arg PYPI_INDEX_URL=<url> 覆盖
ARG PYPI_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

FROM python:3.12-slim AS builder

WORKDIR /app

COPY pyproject.toml /app/pyproject.toml
COPY uv.lock /app/uv.lock
COPY README.md /app/README.md

# 构建 wheel 需要源代码；但最终镜像里不会保留 /app/src（只拷贝 wheel + resources）
COPY src /app/src
COPY resources /app/resources

ARG PYPI_INDEX_URL

# 依赖版本以 uv.lock 为准（与本地开发和测试一致）：pip 不读 uv.lock，由 uv 导出成锁定
# 版本的依赖清单交给运行期镜像安装。不锁的话 pip 会取最新版本，例如 SQLAlchemy 2.1 起
# 不再默认安装 greenlet，服务启动即失败。dmparser 不进清单：它在 pyproject 里由
# [tool.uv] find-links 解析，导出会写成构建机的本地路径，运行期镜像改用 --find-links
RUN pip install --no-cache-dir -i "${PYPI_INDEX_URL}" --upgrade pip uv \
  && uv export --frozen --no-dev --no-emit-project --no-hashes --no-annotate \
       --no-emit-package dmparser --output-file /wheels/requirements.txt \
  && pip wheel --no-deps -i "${PYPI_INDEX_URL}" --wheel-dir /wheels .


FROM python:3.12-slim

WORKDIR /app

# 方便 healthcheck 与排障
RUN apt-get update \
  && LIBAIO_PKG="$(if apt-cache show libaio1 >/dev/null 2>&1; then echo libaio1; else echo libaio1t64; fi)" \
  && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    "${LIBAIO_PKG}" \
    openssl \
    libssl-dev \
  && rm -rf /var/lib/apt/lists/*

# 只拷贝运行期需要的内容：resources + wheel 安装产物
COPY --from=builder /app/resources /app/resources
COPY --from=builder /wheels /wheels
# dmparser 未发布到包仓库，wheel 随项目分发在 vendor/wheels（见 vendor/wheels/README.md）；
# pip 不读 pyproject.toml 的 [tool.uv]，由下面的 --find-links 在该目录找到 Linux wheel
COPY vendor/wheels /app/vendor/wheels

ARG PYPI_INDEX_URL

# 按锁定的依赖清单安装，再装项目自身的 wheel（它的依赖 dmparser 由 --find-links 找到）
RUN pip install --no-cache-dir -i "${PYPI_INDEX_URL}" --find-links /app/vendor/wheels \
       -r /wheels/requirements.txt /wheels/*.whl \
  && rm -rf /wheels /app/vendor/wheels \
  # 运行时不需要 pip，卸载它以减少镜像体积
  && python -m pip uninstall -y pip || true \
  && rm -rf /usr/local/lib/python3.12/site-packages/pip* \
  && rm -rf /usr/local/bin/pip*

# 默认启用 HTTP 传输（使容器对外提供 Web/API）
ENV SERVER__TRANSPORT=http \
  SERVER__HOST=0.0.0.0 \
  SERVER__PORT=18081 \
  SERVER__BASE_URL=/dm-mcp

# 由 pyproject.toml 的 entrypoint 脚本启动
CMD ["dm-mcp-server"]

