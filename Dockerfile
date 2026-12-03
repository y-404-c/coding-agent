# 多阶段构建：builder 装依赖，runtime 只保留运行所需，不含 pip 缓存/编译器。

FROM python:3.12-slim AS builder

# 构建期走代理下载 wheel；--build-arg HTTP_PROXY/HTTPS_PROXY 可覆盖。
ARG HTTP_PROXY
ARG HTTPS_PROXY
ENV PIP_INDEX_URL=https://pypi.org/simple \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src

RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir --prefix=/install .


FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src

# 非 root 运行；数据集与 SQLite 写在 /app/var，目录需可写。
RUN groupadd --system app && useradd --system --gid app --home-dir /app app \
    && mkdir -p /app/var /app/data/quixbugs && chown -R app:app /app

WORKDIR /app

COPY --from=builder /install/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /install/bin /usr/local/bin
COPY src ./src
COPY configs ./configs
COPY pyproject.toml README.md ./

# 项目代码由 PYTHONPATH=/app/src 加载，确保 PROJECT_ROOT 解析到 /app；
# 删掉 builder 顺带装进 site-packages 的副本，避免两份代码。
RUN rm -rf /usr/local/lib/python3.12/site-packages/codingagent* \
    && chown -R app:app /app

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=2).status==200 else 1)"

ENTRYPOINT ["python", "-m", "codingagent"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8000"]
