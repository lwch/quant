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
    WECHAT_CONFIG_PATH=/app/config/wechat_config.json \
    GLOBAL_CONFIG_PATH=/app/config/global_config.json \
    REPORT_ARCHIVE_DIR=/app/reports \
    REPORT_ARCHIVE_KEEP=100

# 国内 pip 源（默认清华 TUNA，可构建时用 --build-arg 覆盖为阿里云等）
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn
RUN pip config set global.index-url "${PIP_INDEX_URL}" \
    && pip config set global.trusted-host "${PIP_TRUSTED_HOST}"

WORKDIR /app

# 先拷贝依赖清单，代码变动时复用依赖安装层
COPY requirements.txt ./
RUN pip install -r requirements.txt

# 拷贝代码与本地行情缓存（data/cache 已随镜像内置，离线也能回测默认区间）
COPY . /app

# 以非 root 用户运行，并赋予缓存、报告输出与配置目录写权限
# WECHAT_CONFIG_PATH、GLOBAL_CONFIG_PATH 与 SCHEDULER_CONFIG_PATH（默认同目录）指向 /app/config，
# 配合 docker-compose.yml 的命名卷持久化微信凭据、全局配置与每日定时设置；
# /app/reports 保存每日自动存档的日报 HTML，由 quant_reports 卷持久化
RUN groupadd --system quant && useradd --system --gid quant --home-dir /app quant \
    && mkdir -p /app/data/cache /app/output /app/config /app/reports \
    && chown -R quant:quant /app/data /app/output /app/config /app/reports
USER quant

EXPOSE 9000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '9000') + '/api/health', timeout=3)"

# web.py 默认绑定 127.0.0.1，容器内需绑定 0.0.0.0 才能对外访问
CMD ["sh", "-c", "exec python web.py --host 0.0.0.0 --port ${PORT:-9000}"]
