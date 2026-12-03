# 精简镜像：只用 Chromium（不需要 Firefox/WebKit），体积约 1GB
# （官方 playwright 全功能镜像约 2.7GB）
FROM python:3.12-slim

# 国内本地构建时可取消下面两行注释以使用镜像源（GitHub Actions 无需）
# ENV PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
# ENV PIP_TRUSTED_HOST=mirrors.aliyun.com

# PLAYWRIGHT_BROWSERS_PATH 与官方 playwright 镜像保持一致：
# 旧容器若保留了这个环境变量（Portainer 重建会继承），浏览器也必须装在
# 同一位置，否则报 Executable doesn't exist at /ms-playwright/...
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# libatomic1：Playwright 的 driver(node) 必需，slim 镜像默认没有，
# 缺了连 `playwright install` 都跑不起来（exit 127）
# fonts-wqy-zenhei：通知渲染价格图片需要中文字体，slim 默认没有任何中文字体
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 tzdata \
    fonts-wqy-zenhei \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
 && echo $TZ > /etc/timezone \
 && rm -rf /var/lib/apt/lists/*

# 装依赖：pip 包 + Chromium 及其系统库，并清理 apt 缓存。
# 最后一条 ls 是构建期自检：headless shell 不存在就让构建直接失败，
# 不要等到部署后查询才暴露缺浏览器。
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps chromium \
 && ls -d /ms-playwright/chromium_headless_shell-* \
 && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# 再拷源码（改动频繁，放最后以复用上面这层缓存）
COPY *.py ./
COPY web ./web
COPY config.yaml.example ./

EXPOSE 8800

CMD ["python", "app.py"]
