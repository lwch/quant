# 行业 ETF 量化回测系统
# 构建：docker build -t quant-etf .
# 运行：docker run -d --name quant-etf -p 9000:9000 quant-etf
FROM python:3.13-slim

LABEL org.opencontainers.image.title="quant-etf" \
      org.opencontainers.image.description="行业 ETF 量化回测系统（Web + CLI）"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=9000 \
    WECHAT_CONFIG_PATH=/app/config/wechat_config.json

# pip 源默认为官方 PyPI；网络环境需要时可构建时指定镜像源，如：
#   docker build -t quant-etf --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple .
ARG PIP_INDEX_URL=""
ARG PIP_TRUSTED_HOST=""
RUN if [ -n "${PIP_INDEX_URL}" ]; then pip config set global.index-url "${PIP_INDEX_URL}"; \
        if [ -n "${PIP_TRUSTED_HOST}" ]; then pip config set global.trusted-host "${PIP_TRUSTED_HOST}"; fi; \
    fi

WORKDIR /app

# 先拷贝依赖清单，代码变动时复用依赖安装层
COPY requirements.txt ./
RUN pip install -r requirements.txt

# 拷贝代码与本地行情缓存（data/cache 已随镜像内置，离线也能回测默认区间）
COPY . /app

# 以非 root 用户运行，并赋予缓存、报告输出与配置目录写权限
# WECHAT_CONFIG_PATH 与 SCHEDULER_CONFIG_PATH（默认同目录）指向 /app/config，
# 配合 docker-compose.yml 的命名卷持久化微信凭据与每日定时设置
RUN groupadd --system quant && useradd --system --gid quant --home-dir /app quant \
    && mkdir -p /app/data/cache /app/output /app/config \
    && chown -R quant:quant /app/data /app/output /app/config
USER quant

EXPOSE 9000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import os, urllib.request, ssl; scheme = 'https' if os.environ.get('SSL_CERTFILE') else 'http'; ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE; urllib.request.urlopen(scheme + '://127.0.0.1:' + os.environ.get('PORT', '9000') + '/api/health', timeout=3, context=ctx)"

# web.py 默认绑定 127.0.0.1，容器内需绑定 0.0.0.0 才能对外访问
CMD ["sh", "-c", "exec python web.py --host 0.0.0.0 --port ${PORT:-9000}"]
