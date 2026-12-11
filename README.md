# ctrip-watch — 机票票价监控

携程 / 飞猪 双平台机票价格监控：手机 App 扫码登录、手动查价、关注航线定时轮询、变价推送到企业微信群机器人 / 自建应用或 QQ 官方机器人。

- 无图形环境服务器可用（登录二维码以截图形式在网页展示）
- 多用户：管理员建号，每个用户独立的携程/飞猪登录态、关注列表、通知配置
- 数据全部存本地 SQLite，不依赖外部数据库

## 镜像

```
ghcr.io/bigricefrog/ctrip-watch:latest
```

支持 `linux/amd64` 与 `linux/arm64`。

## 部署

### docker run

```bash
mkdir -p /opt/ctrip-watch/data && cd /opt/ctrip-watch

docker run -d --name ctrip-watch \
  -p 8800:8800 \
  -e TZ=Asia/Shanghai \
  -e USER=你的用户名 -e PASSWORD=你的密码 \
  -v $PWD/data:/app/data \
  --restart unless-stopped \
  ghcr.io/bigricefrog/ctrip-watch:latest
```

首次启动会在数据目录自动生成 `config.yaml`（模板）、数据库与登录态。

### docker compose

仓库已带 `docker-compose.yml`，直接用：

```bash
# 可选：在同目录建 .env 自定义账号密码
echo "CTW_USER=你的用户名" > .env
echo "CTW_PASSWORD=你的密码" >> .env

docker compose up -d
```

## 环境变量

| 变量 | 说明 | 默认 |
|---|---|---|
| `USER` | 容器内页面登录用户名 | `admin` |
| `PASSWORD` | 容器内页面登录密码 | `admin` |
| `TZ` | 时区 | `Asia/Shanghai` |

compose 中通过 `CTW_USER` / `CTW_PASSWORD` 传入（避免把宿主机自身的 `USER` 带进容器）；`docker run` 直接用 `-e USER=... -e PASSWORD=...`。

`USER`/`PASSWORD` 只在**首次启动、用户表为空**时用于创建首个管理员；之后在页面里新建用户、改密码。

> ⚠️ 公网部署务必改掉默认密码。

## 使用

1. 浏览器打开 `http://服务器IP:8800`，用上面的账号登录
2. 「1. 扫码登录」选携程或飞猪 → 打开扫码登录 → 用手机 App 扫网页上的二维码
   - 携程必须登录；**飞猪游客态也能查价**，登录后可享会员价
   - 两个平台可都登录，也可只登一个
3. 「2. 查询航班价格」选平台与航线日期 → 查询
4. 查到结果后点「＋关注该航线」→ 加入关注列表，按设定周期自动轮询
5. 「4. 设置」填企业微信群机器人 webhook 和/或勾选「启用 QQ 官方机器人」，设好轮询间隔、变价阈值 → 保存 → 点「测试通知」验证

## 数据持久化

只需挂载一个目录 `/app/data`，否则容器重建会丢失：

| 路径 | 内容 |
|---|---|
| `/app/data/config.yaml` | 服务端配置 |
| `/app/data/user_data/` | 携程/飞猪登录态（免重复扫码） |
| `/app/data/ctrip-watch.db` | SQLite 数据库 |
| `/app/data/secret.key` | 会话签名密钥 |
| `/app/data/login-*.png` | 登录二维码截图 |

## 通知

页面支持两种推送渠道，**可任选其一或都勾（单选/多选），每个用户独立配置**：

### 1. 企业微信群机器人 webhook

群 → 群设置 → 群机器人 → 添加「自定义机器人」→ 复制 Webhook 地址 → 填入页面设置并勾选「启用群机器人 webhook」。「格式」选图文消息时推送带航司 logo 的卡片（个人微信也能正常渲染），「站点地址」填 DDNS/反代地址后卡片可点击跳到对应关注页。

> 企业微信自建应用渠道目前已从页面隐藏（后端代码保留），暂不使用。

### 2. QQ 官方机器人（新增）

在 [QQ 开放平台](https://q.qq.com) 创建机器人，拿到 AppID / AppSecret（须为**正式环境**票据，沙箱 openid 与正式不通用）。配置步骤：

1. 开放平台「事件订阅与回调地址」把回调方式切到 **WebSocket**（无需公网地址、端口或反代）。
2. 页面填入 AppID / AppSecret 保存后，服务端自动建立长连接，设置页状态显示「已连接」。
3. 把机器人拉进群 @ 它一条消息，或给它发私聊（私聊需与机器人是好友关系）；设置页「最近收到」会显示 `group_openid` / `user_openid`，点「填入群 / 填入私聊」，接收方式选群聊或私聊。
4. 勾选「启用 QQ 官方机器人」→ 保存 → 点「测试通知」验证。

OpenID 由服务端 WebSocket 长连接自动获取，不用跑脚本也不用公网回调地址：底层用官方 `qq-botpy` 监听群 @ / 私聊事件，按 AppID 去重建连，配置变更自动重连。旧版 Webhook 回调（`/qq/callback/{用户ID}`，Ed25519 验签）仍保留作为备用，但官方回调端口只支持 80/443/8080/8443，端口受限时用 WebSocket 即可。

QQ 渠道默认关闭；不支持企微图文卡片，卡片格式下按纯文字推送同一份内容。两个渠道开关互相独立：只勾一个就只发那一个，都勾则两边都发。

规则：首次查询到价格推一条基线；之后仅在最低价变化（超出阈值）时推送，无变化不打扰。

## 说明

- 轮询间隔建议不低于 15 分钟，过于频繁会触发平台风控
- Chromium 峰值内存约 1GB，小内存机器建议加 swap
- 页面自带账号口令登录；公网暴露建议再套一层 Nginx/Caddy Basic Auth 或限制来源 IP
