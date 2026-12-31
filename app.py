"""ctrip-watch：携程票价监控（多用户：扫码登录 + 查询 + 关注轮询 + 企微通知）。

启动：python app.py   （读 config.yaml 的服务端配置）
首个管理员：环境变量 USER/PASSWORD（默认 admin/admin，仅用户表为空时生效）；
之后由管理员在页面新建用户，每用户独立的携程登录态/关注/通知配置。
"""
import json
import logging
import os
import shutil
import time

import yaml
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import (FileResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse)
from pydantic import BaseModel

import auth
import ctrip
import fliggy
import session
import store
import wecom_callback
import qq_callback
import qq_ws
from notify import Notifier
from scheduler import Poller, CRAWLERS
from session import LoginRelay

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx 的 INFO 日志会把 gettoken 的完整 URL（含 corpsecret）打进日志，
# 降到 WARNING 避免密钥泄露
logging.getLogger("httpx").setLevel(logging.WARNING)
LOG = logging.getLogger("app")

ROOT = os.path.dirname(os.path.abspath(__file__))
# 所有持久化数据统一放在 data/ 下，容器只需挂载一个目录
DATA_DIR = os.path.join(ROOT, "data")
CFG_PATH = os.path.join(DATA_DIR, "config.yaml")
EXAMPLE = os.path.join(ROOT, "config.yaml.example")


def load_config() -> dict:
    # 文件不存在或是空文件（如 docker 挂载时创建的空文件）都用模板填充
    os.makedirs(DATA_DIR, exist_ok=True)
    empty = (not os.path.exists(CFG_PATH)
             or os.path.getsize(CFG_PATH) == 0)
    if empty and os.path.exists(EXAMPLE):
        shutil.copyfile(EXAMPLE, CFG_PATH)
        LOG.info("已按模板生成 config.yaml")
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


cfg = load_config()
store.init()
store.bootstrap_admin(auth.BOOT_USER, auth.BOOT_PASS)
relay = LoginRelay(cfg)
poller = Poller(cfg, relay)

app = FastAPI(title="ctrip-watch")

# 航司 logo 等静态资源（打包在 web/logos，走同一套登录鉴权）
_LOGOS_DIR = os.path.join(ROOT, "web", "logos")
os.makedirs(_LOGOS_DIR, exist_ok=True)
app.mount("/logos", StaticFiles(directory=_LOGOS_DIR), name="logos")


@app.on_event("startup")
def _startup():
    poller.start()
    # 启动 QQ WebSocket 监听（按用户配置建连，失败不影响主服务）
    try:
        qq_ws.reload()
    except Exception as e:
        LOG.warning("QQ WebSocket 监听启动失败：%s", e)


@app.on_event("shutdown")
def _shutdown():
    poller.shutdown()
    qq_ws.shutdown()


# ---------- 访问鉴权（页面口令）----------
_OPEN_PATHS = {"/login", "/logout", "/favicon.ico", "/favicon.png",
               "/logo-icon.svg"}


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    path = request.url.path
    # 企微回调带用户 ID（/wecom/callback/{uid}），企微服务器无登录态，放行；
    # /logos 是航司 logo 静态图，企微卡片渲染时由其服务器抓取，同样放行
    if (path in _OPEN_PATHS or path.startswith("/wecom/callback")
            or path.startswith("/logos")):
        return await call_next(request)
    user = auth.verify(request.cookies.get(auth.COOKIE, ""))
    if user:
        request.state.user = user
        return await call_next(request)
    accept = request.headers.get("accept", "")
    if "text/html" in accept:
        return RedirectResponse("/login", status_code=302)
    return JSONResponse({"detail": "未登录"}, status_code=401)


def me(request: Request) -> dict:
    return request.state.user


def admin_only(user: dict):
    if not user.get("is_admin"):
        raise HTTPException(403, "仅管理员可操作")


def _notifier_for(uid: int) -> Notifier:
    s = store.get_settings(uid)
    return Notifier({"notify": s})


class LoginReq(BaseModel):
    user: str
    password: str


@app.get("/login")
def login_page():
    return FileResponse(os.path.join(ROOT, "web", "login.html"))


@app.get("/logo-icon.svg")
def logo_icon():
    return FileResponse(os.path.join(ROOT, "web", "logo-icon.svg"),
                        media_type="image/svg+xml")


@app.get("/favicon.png")
def favicon_png():
    return FileResponse(os.path.join(ROOT, "web", "favicon.png"),
                        media_type="image/png")


@app.post("/login")
def login_submit(req: LoginReq):
    user = auth.login(req.user, req.password)
    if not user:
        LOG.warning("登录失败：user=%r len(pw)=%d", req.user,
                    len(req.password or ""))
        raise HTTPException(401, "用户名或密码错误")
    resp = JSONResponse({"ok": True})
    resp.set_cookie(auth.COOKIE, auth.make_token(user),
                    max_age=auth.MAX_AGE, httponly=True, samesite="lax",
                    path="/")
    LOG.info("登录成功：%s (uid=%s)", user["username"], user["id"])
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


# ---------- 企业微信「接收消息」回调（仅用于后台保存回调 URL 时校验）----------
def _wecom_crypto(uid: int):
    """按用户读取 Token / AESKey（user_settings 表），未配置时回退环境变量。"""
    s = store.get_settings(uid)
    w = (cfg.get("wecom") or {}) if isinstance(cfg, dict) else {}
    token = str(s.get("wecom_token") or os.environ.get("WECOM_TOKEN")
                or w.get("token", "") or "").strip()
    aes_key = str(s.get("wecom_aes_key") or os.environ.get("WECOM_AES_KEY")
                  or w.get("aes_key", "") or "").strip()
    if not token or not aes_key:
        return None
    try:
        return wecom_callback.WeComCrypto(token, aes_key)
    except Exception:
        LOG.warning("用户 %s 的企微回调密钥格式错误", uid)
        return None


@app.get("/wecom/callback/{uid}")
def wecom_verify(uid: int, msg_signature: str = "", timestamp: str = "",
                 nonce: str = "", echostr: str = ""):
    """企微回调 URL 校验：验签后解密 echostr 并原样返回明文。"""
    c = _wecom_crypto(uid)
    if not c:
        raise HTTPException(500, f"用户 {uid} 未配置回调 Token / AESKey")
    if not c.verify(msg_signature, timestamp, nonce, echostr):
        LOG.warning("企微回调验签失败（uid=%s）", uid)
        raise HTTPException(403, "签名校验失败")
    msg, _ = c.decrypt(echostr)
    return PlainTextResponse(msg)


@app.post("/wecom/callback/{uid}")
async def wecom_event(request: Request, uid: int, msg_signature: str = "",
                      timestamp: str = "", nonce: str = ""):
    """企微推送的事件消息：验签后直接回 success（本项目不处理收信）。"""
    c = _wecom_crypto(uid)
    if not c:
        raise HTTPException(500, f"用户 {uid} 未配置回调 Token / AESKey")
    encrypt = wecom_callback.parse_encrypt(
        (await request.body()).decode("utf-8", "ignore"))
    if not encrypt or not c.verify(msg_signature, timestamp, nonce, encrypt):
        raise HTTPException(403, "签名校验失败")
    return PlainTextResponse("success")


@app.post("/qq/callback/{uid}")
async def qq_event(request: Request, uid: int):
    """QQ 官方机器人 Webhook：地址验证 + 群/私聊事件，记录收到的 OpenID。

    回调地址填 https://你的域名/qq/callback/{用户ID}；
    AppSecret 取该用户的设置，所以每个用户要用自己的回调 URL。
    """
    s = store.get_settings(uid)
    secret = str(s.get("qq_app_secret") or "")
    if not secret:
        raise HTTPException(500, f"用户 {uid} 未配置 QQ AppSecret")
    body = await request.body()
    try:
        payload = json.loads(body)
    except Exception:
        raise HTTPException(400, "invalid json")
    # 配置回调地址时平台发来的验证请求（op=13），不带事件签名头
    if payload.get("op") == 13:
        rsp = qq_callback.validation_response(secret, body)
        if not rsp:
            raise HTTPException(400, "invalid validation payload")
        return JSONResponse(rsp)
    sig = request.headers.get("X-Signature-Ed25519", "")
    ts = request.headers.get("X-Signature-Timestamp", "")
    if not qq_callback.verify_event(secret, body, sig, ts):
        raise HTTPException(403, "签名校验失败")
    group, user = qq_callback.extract_openids(payload)
    kw = {}
    if group:
        kw["qq_last_group_openid"] = group
    if user:
        kw["qq_last_user_openid"] = user
    if kw:
        store.update_settings(uid, **kw)
        LOG.info("用户 %s 收到 QQ OpenID：%s", uid,
                 " / ".join(f"{k}={v}" for k, v in kw.items()))
    return JSONResponse({"ok": True})


# ---------- 页面 ----------
@app.get("/")
def index():
    return FileResponse(os.path.join(ROOT, "web", "index.html"))


# ---------- 当前用户 ----------
@app.get("/api/me")
def api_me(request: Request):
    u = me(request)
    return {"username": u["username"], "is_admin": bool(u["is_admin"])}


@app.get("/api/state")
def api_state(request: Request):
    u = me(request)
    uid = u["id"]
    s = store.get_settings(uid)
    platforms = {}
    for p in session.PLATFORMS:
        st = session.read_state(p, uid)
        platforms[p] = {"logged_in": bool(st.get("logged_in")),
                        "saved_at": st.get("saved_at"),
                        "relay_running": relay.running(p, uid),
                        "relay_error": relay.errors.get((p, uid), "")}
    chans = _notify_channels(s)
    return {"platforms": platforms,
            "notify_enabled": bool(chans),
            "notify_channels": chans,
            "notify_mock": s["mock"],
            "interval_minutes": s["interval_minutes"],
            "server_time": time.time()}


# ---------- 扫码登录（按平台 × 用户）----------
class LoginStartReq(BaseModel):
    platform: str = "ctrip"


@app.post("/api/login/start")
def api_login_start(req: LoginStartReq, request: Request):
    try:
        p = session.valid_platform(req.platform)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"msg": relay.start(p, me(request)["id"])}


@app.post("/api/login/stop")
def api_login_stop(req: LoginStartReq, request: Request):
    try:
        p = session.valid_platform(req.platform)
    except ValueError as e:
        raise HTTPException(400, str(e))
    relay.stop(p, me(request)["id"])
    return {"ok": True}


@app.get("/api/login/shot")
def api_login_shot(request: Request, platform: str = "ctrip"):
    try:
        p = session.valid_platform(platform)
    except ValueError as e:
        raise HTTPException(400, str(e))
    path = session.shot_path(p, me(request)["id"])
    if not os.path.exists(path):
        raise HTTPException(404, "尚未生成截图")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-store"})


# ---------- 查询 ----------
class SearchReq(BaseModel):
    from_city: str
    to_city: str
    date: str
    platform: str = "ctrip"


@app.post("/api/search")
def api_search(req: SearchReq, request: Request):
    uid = me(request)["id"]
    try:
        p = session.valid_platform(req.platform)
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        fc = ctrip.resolve_code(req.from_city)
        tc = ctrip.resolve_code(req.to_city)
    except ValueError as e:
        raise HTTPException(400, str(e))
    crawler = CRAWLERS[p]
    try:
        flights = crawler.search_flights(fc, tc, req.date,
                                         session.profile_dir(p, uid))
    except (ctrip.Busy, fliggy.Busy) as e:
        raise HTTPException(409, str(e))
    except (ctrip.LoginRequired, fliggy.LoginRequired) as e:
        session.mark_logged_out(p, uid)
        raise HTTPException(401, str(e))
    return {"from": fc, "to": tc, "date": req.date,
            "platform": p, "flights": flights}


# ---------- 关注（按用户隔离）----------
class WatchReq(BaseModel):
    from_city: str
    to_city: str
    date: str
    platform: str = "ctrip"


@app.post("/api/watches")
def api_add_watch(req: WatchReq, request: Request):
    uid = me(request)["id"]
    try:
        p = session.valid_platform(req.platform)
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        fc = ctrip.resolve_code(req.from_city)
        tc = ctrip.resolve_code(req.to_city)
    except ValueError as e:
        raise HTTPException(400, str(e))
    wid = store.add_watch(uid, fc, tc, req.date, p)
    return {"id": wid}


@app.get("/api/watches")
def api_watches(request: Request):
    return store.list_watches(me(request)["id"])


@app.delete("/api/watches/{wid}")
def api_del_watch(wid: int, request: Request):
    _owned_watch(request, wid)
    store.delete_watch(wid, me(request)["id"])
    return {"ok": True}


def _owned_watch(request: Request, wid: int) -> dict:
    w = store.get_watch(wid, me(request)["id"])
    if not w:
        raise HTTPException(404, "关注不存在")
    return w


@app.post("/api/watches/{wid}/check")
def api_check_watch(wid: int, request: Request):
    u = me(request)
    w = _owned_watch(request, wid)
    if relay.running():
        raise HTTPException(409, "登录进行中，稍后再查")
    return poller.check_watch(w, u["id"], _notifier_for(u["id"]))


@app.post("/api/watches/{wid}/push")
def api_push_watch(wid: int, request: Request):
    """强制推送：立即查询并无视变价阈值推一条当前快照。"""
    u = me(request)
    w = _owned_watch(request, wid)
    if relay.running():
        raise HTTPException(409, "登录进行中，稍后再查")
    return poller.check_watch(w, u["id"], _notifier_for(u["id"]),
                              force=True)


@app.get("/api/watches/{wid}/latest")
def api_latest(wid: int, request: Request):
    _owned_watch(request, wid)
    return store.latest_snapshot(wid)


@app.get("/api/watches/{wid}/history")
def api_history(wid: int, request: Request):
    _owned_watch(request, wid)
    return store.history(wid)


@app.post("/api/notify/test")
def api_notify_test(request: Request):
    n = _notifier_for(me(request)["id"])
    if n.msg_type == "card":
        # 用一条演示航班渲染真实卡片样式，便于确认格式
        demo = [{"code": "3U8888", "airline": "四川航空", "dep": "09:00",
                 "arr": "11:30", "price": 680, "cabin": "经济舱4折",
                 "dep_ap": "天府国际机场T2", "arr_ap": "金湾机场",
                 "cross": 0}]
        prev = [dict(demo[0], price=700)]
        # id 用真实存在的关注（第 1 条），卡片才能带 logo 图标与跳转链接
        watch = {"id": 1, "platform": "ctrip", "from_code": "CTU",
                 "to_code": "ZUH", "dep_date": "2027-02-07"}
        ok = n.push_price_change(watch, 700, 680, demo, prev)
    else:
        ok = n.send("✅ ctrip-watch 测试消息：通知渠道可用")
    return {"ok": ok, "mock": n.mock, "enabled": n.enabled}


# ---------- 每用户设置（轮询周期 + 企业微信通知）----------
class ConfigReq(BaseModel):
    interval_minutes: int | None = None
    jitter_minutes: int | None = None
    webhook: str | None = None
    corp_id: str | None = None
    agent_id: str | None = None
    app_secret: str | None = None
    touser: str | None = None
    msg_type: str | None = None
    web_url: str | None = None
    wecom_token: str | None = None
    wecom_aes_key: str | None = None
    qq_app_id: str | None = None
    qq_app_secret: str | None = None
    qq_recv_type: str | None = None
    qq_recv_id: str | None = None
    use_webhook: bool | None = None
    use_app: bool | None = None
    use_qq: bool | None = None
    min_change: float | None = None
    mock: bool | None = None


def _notify_channels(s: dict) -> list:
    """按开关与必填项算出当前实际可用的通知渠道（页面状态提示用）。"""
    ch = []
    if s["use_webhook"] and s["webhook"]:
        ch.append("企微群机器人")
    if s["use_app"] and s["corp_id"] and s["agent_id"] and s["app_secret"]:
        ch.append("企微应用")
    if (s["use_qq"] and s["qq_app_id"] and s["qq_app_secret"]
            and s["qq_recv_id"]):
        ch.append("QQ机器人")
    return ch


def _settings_view(uid: int) -> dict:
    s = store.get_settings(uid)
    return {"interval_minutes": s["interval_minutes"],
            "jitter_minutes": s["jitter_minutes"],
            "webhook": s["webhook"],
            "corp_id": s["corp_id"],
            "agent_id": s["agent_id"],
            "app_secret": s["app_secret"],
            "touser": s["touser"],
            "msg_type": s["msg_type"],
            "web_url": s["web_url"],
            "wecom_token": s["wecom_token"],
            "wecom_aes_key": s["wecom_aes_key"],
            "qq_app_id": s["qq_app_id"],
            "qq_app_secret": s["qq_app_secret"],
            "qq_recv_type": s["qq_recv_type"],
            "qq_recv_id": s["qq_recv_id"],
            "qq_last_group_openid": s["qq_last_group_openid"],
            "qq_last_user_openid": s["qq_last_user_openid"],
            "qq_callback_path": f"/qq/callback/{uid}",
            "qq_ws_listening": qq_ws.listening(s["qq_app_id"]),
            "use_webhook": s["use_webhook"],
            "use_app": s["use_app"],
            "use_qq": s["use_qq"],
            "min_change": s["min_change"],
            "mock": s["mock"],
            "callback_path": f"/wecom/callback/{uid}",
            "notify_enabled": bool(_notify_channels(s)),
            "notify_channels": _notify_channels(s)}


@app.get("/api/config")
def api_get_config(request: Request):
    return _settings_view(me(request)["id"])


@app.post("/api/config")
def api_set_config(req: ConfigReq, request: Request):
    uid = me(request)["id"]
    kw = {}
    if req.interval_minutes is not None:
        # 轮询间隔最低 30 分钟（过于频繁易触发携程风控）
        kw["interval_minutes"] = max(30, int(req.interval_minutes))
    if req.jitter_minutes is not None:
        kw["jitter_minutes"] = max(0, int(req.jitter_minutes))
    if req.webhook is not None:
        kw["webhook"] = req.webhook.strip()
    if req.corp_id is not None:
        kw["corp_id"] = req.corp_id.strip()
    if req.agent_id is not None:
        kw["agent_id"] = req.agent_id.strip()
    if req.app_secret is not None:
        kw["app_secret"] = req.app_secret.strip()
    if req.touser is not None:
        kw["touser"] = req.touser.strip() or "@all"
    if req.msg_type is not None:
        mt = req.msg_type.strip().lower()
        kw["msg_type"] = mt if mt in ("card", "text", "markdown") else "card"
    if req.web_url is not None:
        # 去掉用户粘贴时可能带上的反引号/引号/空白，否则卡片图标和跳转全失效
        u = req.web_url
        for ch in ("`", "'", '"', "<", ">", " ", "\t", "\r", "\n"):
            u = u.replace(ch, "")
        u = u.strip().rstrip("/")
        if u and not u.startswith(("http://", "https://")):
            u = "https://" + u
        kw["web_url"] = u
    if req.wecom_token is not None:
        kw["wecom_token"] = req.wecom_token.strip()
    if req.wecom_aes_key is not None:
        kw["wecom_aes_key"] = req.wecom_aes_key.strip()
    if req.qq_app_id is not None:
        kw["qq_app_id"] = req.qq_app_id.strip()
    if req.qq_app_secret is not None:
        kw["qq_app_secret"] = req.qq_app_secret.strip()
    if req.qq_recv_id is not None:
        kw["qq_recv_id"] = req.qq_recv_id.strip()
    if req.qq_recv_type is not None:
        rt = req.qq_recv_type.strip().lower()
        kw["qq_recv_type"] = rt if rt in ("group", "c2c") else "group"
    if req.use_qq is not None:
        kw["use_qq"] = int(bool(req.use_qq))
    if req.use_webhook is not None:
        kw["use_webhook"] = int(bool(req.use_webhook))
    if req.use_app is not None:
        kw["use_app"] = int(bool(req.use_app))
    if req.min_change is not None:
        kw["min_change"] = max(0.0, float(req.min_change))
    if req.mock is not None:
        kw["mock"] = int(bool(req.mock))
    store.update_settings(uid, **kw)
    LOG.info("用户 %s 设置已更新", uid)
    # QQ AppID/Secret 变更或开关切换后，按新配置重建 WebSocket 长连接
    if any(k in kw for k in ("qq_app_id", "qq_app_secret", "use_qq")):
        try:
            qq_ws.reload()
        except Exception as e:
            LOG.warning("QQ WebSocket 监听重载失败：%s", e)
    return _settings_view(uid)


# ---------- 管理员：用户管理 ----------
class UserReq(BaseModel):
    username: str
    password: str
    is_admin: bool = False


class PassReq(BaseModel):
    password: str


@app.get("/api/users")
def api_users(request: Request):
    admin_only(me(request))
    return store.list_users()


@app.post("/api/users")
def api_add_user(req: UserReq, request: Request):
    admin_only(me(request))
    try:
        uid = store.create_user(req.username, req.password, req.is_admin)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": uid}


@app.post("/api/users/{uid}/password")
def api_user_password(uid: int, req: PassReq, request: Request):
    admin_only(me(request))
    if not store.get_user(uid):
        raise HTTPException(404, "用户不存在")
    try:
        store.set_password(uid, req.password)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.delete("/api/users/{uid}")
def api_del_user(uid: int, request: Request):
    cur = me(request)
    admin_only(cur)
    if uid == cur["id"]:
        raise HTTPException(400, "不能删除自己")
    target = store.get_user(uid)
    if not target:
        raise HTTPException(404, "用户不存在")
    if target["is_admin"] and store.admin_count() <= 1:
        raise HTTPException(400, "至少保留一个管理员")
    store.delete_user(uid)
    # 清理该用户各平台 profile 与登录截图/状态
    try:
        for p in session.PLATFORMS:
            d = os.path.join(session.USER_DATA_ROOT, f"{p}-{uid}")
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
            for f in (session.shot_path(p, uid), session.state_path(p, uid)):
                if os.path.exists(f):
                    os.remove(f)
    except OSError:
        pass
    LOG.info("管理员 %s 删除用户 uid=%s", cur["username"], uid)
    return {"ok": True}


def main():
    s = cfg.get("server", {}) or {}
    host = s.get("host", "0.0.0.0")
    port = int(s.get("port", 8800))
    LOG.info("ctrip-watch 启动 http://%s:%d  引导管理员：%s",
             host, port, auth.BOOT_USER)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
