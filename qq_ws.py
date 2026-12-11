"""QQ 官方机器人 WebSocket 长连接监听：不依赖公网回调地址与端口。

每个配置了 AppID/AppSecret 的机器人起一条 botpy 长连接（按 appid 去重，
多个用户共用同一机器人时共享连接），收到群 @ / 私聊事件后把 OpenID 写到
所有使用该 appid 的用户的 qq_last_group_openid / qq_last_user_openid，
页面「最近收到」即可填入。

连接由守护线程承载，与 FastAPI 主进程解耦；reload() 按 (appid, secret)
签名增量启停，配置变更不会重复建连（避免触发官方会话数限制）。
"""
import asyncio
import logging
import threading

import botpy
from botpy.message import GroupMessage, C2CMessage

import store

LOG = logging.getLogger("qq_ws")

# appid -> {"secret", "stop", "thread", "client", "loop"}
_CONNS = {}
_LOCK = threading.Lock()


def _signature() -> dict:
    """扫描所有用户，返回当前需要监听的 {appid: secret}。"""
    out = {}
    for u in store.list_users():
        s = store.get_settings(u["id"])
        appid = str(s.get("qq_app_id") or "").strip()
        secret = str(s.get("qq_app_secret") or "").strip()
        if appid and secret:
            out[appid] = secret
    return out


def _record(appid: str, group: str = "", user: str = ""):
    """把收到的 OpenID 写给所有使用该 appid 的用户。"""
    kw = {}
    if group:
        kw["qq_last_group_openid"] = group
    if user:
        kw["qq_last_user_openid"] = user
    if not kw:
        return
    for u in store.list_users():
        s = store.get_settings(u["id"])
        if str(s.get("qq_app_id") or "").strip() == appid:
            store.update_settings(u["id"], **kw)
            LOG.info("用户 %s 收到 QQ OpenID（appid %s）：%s",
                     u["id"], appid,
                     " / ".join(f"{k}={v}" for k, v in kw.items()))


def _make_client(appid: str):
    """构造绑定该 appid 的 botpy Client，事件回调回写 store。"""
    intents = botpy.Intents(public_messages=True)

    class OpenIDClient(botpy.Client):
        async def on_group_at_message_create(self, message: GroupMessage):
            oid = getattr(message, "group_openid", "") or ""
            LOG.info("QQ 群 @ 事件：appid=%s group_openid=%s", appid, oid)
            _record(appid, group=oid)

        async def on_c2c_message_create(self, message: C2CMessage):
            author = getattr(message, "author", None)
            oid = (getattr(author, "user_openid", "") or "") if author else ""
            LOG.info("QQ 私聊事件：appid=%s user_openid=%s", appid, oid)
            _record(appid, user=oid)

    return OpenIDClient(
        intents=intents,
        bot_log=False,        # 不写 botpy 自带 bot.log
        ext_handlers=False,   # 不改全局 logging handler
    )


def _run_conn(appid: str, secret: str, stop: threading.Event):
    """线程入口：独立事件循环跑 botpy 长连接。"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = None
    try:
        client = _make_client(appid)
        with _LOCK:
            if appid in _CONNS:
                _CONNS[appid]["client"] = client
                _CONNS[appid]["loop"] = loop
        LOG.info("QQ WebSocket 连接启动：appid=%s", appid)
        loop.run_until_complete(client.start(appid, secret))
    except BaseException as e:
        LOG.warning("QQ WebSocket 连接退出（appid=%s）：%s: %s",
                    appid, type(e).__name__, e)
    finally:
        try:
            if client and not client.is_closed():
                loop.run_until_complete(client.close())
        except BaseException:
            pass
        try:
            loop.close()
        except BaseException:
            pass
        with _LOCK:
            cur = _CONNS.get(appid)
            if cur and cur.get("stop") is stop:
                _CONNS.pop(appid, None)
        LOG.info("QQ WebSocket 连接已清理：appid=%s", appid)


def _start_conn(appid: str, secret: str):
    stop = threading.Event()
    entry = {"secret": secret, "stop": stop, "thread": None,
             "client": None, "loop": None}
    with _LOCK:
        _CONNS[appid] = entry
    t = threading.Thread(target=_run_conn, args=(appid, secret, stop),
                         daemon=True, name=f"qq-ws-{appid}")
    entry["thread"] = t
    t.start()


def _stop_conn(appid: str):
    entry = _CONNS.get(appid)
    if not entry:
        return
    entry["stop"].set()
    loop = entry.get("loop")
    client = entry.get("client")

    def _shutdown():
        try:
            if client:
                asyncio.ensure_future(client.close())
            for task in asyncio.all_tasks(loop):
                task.cancel()
        except BaseException:
            pass

    if loop and loop.is_running():
        try:
            loop.call_soon_threadsafe(_shutdown)
        except RuntimeError:
            pass
    with _LOCK:
        _CONNS.pop(appid, None)
    LOG.info("QQ WebSocket 连接已请求停止：appid=%s", appid)


def reload():
    """按当前用户配置增量启停连接（startup 与保存配置后调用）。"""
    try:
        want = _signature()
    except Exception as e:
        LOG.warning("扫描 QQ 配置失败：%s", e)
        return
    with _LOCK:
        current = {k: v["secret"] for k, v in _CONNS.items()}
    for appid in list(current):
        if appid not in want or want[appid] != current[appid]:
            _stop_conn(appid)
    for appid, secret in want.items():
        if appid not in current or current[appid] != secret:
            _start_conn(appid, secret)


def shutdown():
    """进程退出时停止全部连接。"""
    for appid in list(_CONNS):
        _stop_conn(appid)


def listening(appid: str) -> bool:
    """该 appid 是否有活跃 WebSocket 连接（页面状态提示用）。"""
    appid = str(appid or "").strip()
    with _LOCK:
        e = _CONNS.get(appid)
        return bool(e and e.get("thread") and e["thread"].is_alive())
