# 精简镜像：只用 Chromium（不需要 Firefox/WebKit），体积约 1GB
# （官方 playwright 全功能镜像约 2.7GB）
FROM python:3.12-slim

# 国内本地构建时可取消下面两行注释以使用镜像源（GitHub Actions 无需）
# ENV PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
# ENV PIP_TRUSTED_HOST=mirrors.aliyun.com

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1

WORKDIR /app

# libatomic1：Playwright 的 driver(node) 必需，slim 镜像默认没有，
# 缺了连 `playwright install` 都跑不起来（exit 127）
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 tzdata \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
 && echo $TZ > /etc/timezone \
 && rm -rf /var/lib/apt/lists/*

# 装依赖：pip 包 + Chromium 及其系统库，并清理 apt 缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# 再拷源码（改动频繁，放最后以复用上面这层缓存）
COPY *.py ./
COPY web ./web
COPY config.yaml.example ./

EXPOSE 8800

CMD ["python", "app.py"]
