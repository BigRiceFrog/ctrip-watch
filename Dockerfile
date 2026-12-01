# 官方 Playwright Python 镜像：自带 Chromium + 系统依赖，支持 amd64 与 arm64
# 标签必须与 requirements.txt 里的 playwright 版本一致，否则浏览器会重复下载
FROM mcr.microsoft.com/playwright/python:v1.65.2-noble

# 国内本地构建时可取消下面两行注释以使用镜像源（GitHub Actions 构建无需）
# ENV PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
# ENV PIP_TRUSTED_HOST=mirrors.aliyun.com

WORKDIR /app

# 先拷依赖文件，利用 Docker 层缓存：依赖不变则后续 COPY 不会重建这层
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 再拷源码（改动频繁，放最后）
COPY *.py ./
COPY web ./web
COPY config.yaml.example ./

EXPOSE 8800
ENV TZ=Asia/Shanghai

CMD ["python", "app.py"]
