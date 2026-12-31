"""扫码登录中继（多平台 × 多用户隔离）。

无图形环境的服务器上打不开可见窗口，但扫码登录只需要「页面被看见」：
服务端 headless 打开登录页、（携程）切到扫码页签，周期把二维码元素截图
原子写入 data/login-shot-{platform}-{uid}.png，前端轮询展示；用户手机
App 扫码后，循环检测到登录凭证 cookie 即保存会话（持久化 profile 自动
落盘在 user_data/{platform}-{uid}，每平台每用户一个独立账号）。

平台差异集中在 PLATFORMS：登录 URL、二维码选择器、是否需切页签、凭证
cookie 名。携程凭证 cticket（.ctrip.com），飞猪走淘宝账号 unb（.taobao.com）。
"""
import json
import logging
import os
import tempfile
import threading
import time

from playwright.sync_api import sync_playwright

LOG = logging.getLogger("session")

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
# 浏览器 profile 也放进 data/，容器只需挂载这一个目录
USER_DATA_ROOT = os.path.join(DATA_DIR, "user_data")

DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/126.0.0.0 Safari/537.36")

# 同一时刻全局只跑一个浏览器任务（登录/查询串行，降资源与风控面）
PROFILE_LOCK = threading.Lock()

# 平台注册表：登录通路差异都收在这里
PLATFORMS = {
    "ctrip": {
        "label": "携程",
        "login_url": "https://passport.ctrip.com/user/login",
        "shot_selector": ".lg_loginbox",
        "prepare_tab": True,      # 默认停在账密，需点「扫码登录」页签
        "auth_cookie": "cticket",
        "auth_domain": "ctrip.com",
    },
    "fliggy": {
        "label": "飞猪",
        "login_url": ("https://login.taobao.com/member/login.jhtml"
                      "?redirectURL=https%3A%2F%2Fwww.fliggy.com%2F"),
        "shot_selector": "#qrcode-img",
        "prepare_tab": False,     # 二维码直接渲染，无需切页签
        "auth_cookie": "unb",
        "auth_domain": "taobao.com",
    },
}


def valid_platform(name: str) -> str:
    name = str(name or "ctrip").strip().lower()
    if name not in PLATFORMS:
        raise ValueError(f"未知平台「{name}」")
    return name


def profile_dir(platform: str, uid: int) -> str:
    d = os.path.join(USER_DATA_ROOT, f"{platform}-{uid}")
    os.makedirs(d, exist_ok=True)
    return d


def shot_path(platform: str, uid: int) -> str:
    return os.path.join(DATA_DIR, f"login-shot-{platform}-{uid}.png")


def state_path(platform: str, uid: int) -> str:
    return os.path.join(DATA_DIR, f"login-state-{platform}-{uid}.json")


def _migrate_legacy():
    """旧命名迁到带平台前缀的新命名。"""
    import re as _re
    try:
        old_dir = os.path.join(USER_DATA_ROOT, "ctrip")
        new_dir = os.path.join(USER_DATA_ROOT, "ctrip-1")
        if os.path.isdir(old_dir) and not os.path.isdir(new_dir):
            os.replace(old_dir, new_dir)
            LOG.info("旧携程 profile 已迁移为 ctrip-1")
        # 最早期无 uid 的文件名
        for old, new in ((os.path.join(DATA_DIR, "login-shot.png"),
                          shot_path("ctrip", 1)),
                         (os.path.join(DATA_DIR, "login-state.json"),
                          state_path("ctrip", 1))):
            if os.path.exists(old) and not os.path.exists(new):
                os.replace(old, new)
        # 单用户版 login-shot-{uid}.png → login-shot-ctrip-{uid}.png
        if os.path.isdir(DATA_DIR):
            for fn in os.listdir(DATA_DIR):
                m = _re.fullmatch(r"login-(shot|state)-(\d+)\.(png|json)", fn)
                if not m:
                    continue
                kind, uid, ext = m.group(1), int(m.group(2)), m.group(3)
                new = (shot_path("ctrip", uid) if kind == "shot"
                       else state_path("ctrip", uid))
                if not os.path.exists(new):
                    os.replace(os.path.join(DATA_DIR, fn), new)
                    LOG.info("登录态文件迁移：%s → %s", fn,
                             os.path.basename(new))
    except OSError as e:
        LOG.warning("旧数据迁移跳过：%s", e)


def read_state(platform: str, uid: int) -> dict:
    try:
        with open(state_path(platform, uid), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def write_state(platform: str, uid: int, **kw):
    st = read_state(platform, uid)
    st.update(kw)
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = state_path(platform, uid) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, state_path(platform, uid))


def mark_logged_out(platform: str, uid: int):
    """查询被登录墙拦截时失效本地登录态，避免页面继续显示假的“已登录”。"""
    write_state(platform, uid, logged_in=False, logged_out_at=time.time())


def has_auth_cookie(ctx, name: str, domain: str) -> bool:
    """profile 里是否已有该平台登录凭证。"""
    try:
        for c in ctx.cookies() or []:
            if c.get("name") == name and domain in str(c.get("domain", "")):
                return True
    except Exception:
        pass
    return False


class LoginRelay:
    """后台线程运行的扫码登录中继；同一时刻全局只允许一个在扫。"""

    def __init__(self, cfg: dict):
        c = cfg.get("ctrip", {}) or {}
        self.timeout_s = float(c.get("login_timeout_s", 600))
        os.makedirs(DATA_DIR, exist_ok=True)
        _migrate_legacy()
        self._threads = {}     # (platform, uid) -> Thread
        self._stops = {}       # (platform, uid) -> Event
        self.errors = {}       # (platform, uid) -> str

    def running(self, platform: str = None, uid: int = None) -> bool:
        """都不传＝是否有任何人在扫；传则查具体 (platform,uid)。"""
        if platform is None or uid is None:
            return any(t.is_alive() for t in self._threads.values())
        t = self._threads.get((platform, uid))
        return bool(t and t.is_alive())

    def start(self, platform: str, uid: int) -> str:
        key = (platform, uid)
        if self.running(platform, uid):
            return "登录中继已在运行"
        if self.running():
            return "其他登录进行中，请稍后再试"
        # 不能只凭 login-state.json 的 logged_in 直接拦截：Cookie 可能已过期，
        # 查询侧撞到登录墙后也可能还没回写状态。这里始终启动中继，
        # 让用户可以重新扫码换号或续期。
        self.errors[key] = ""
        stop = threading.Event()
        self._stops[key] = stop
        t = threading.Thread(target=self._run, daemon=True,
                             args=(platform, uid, stop),
                             name=f"login-{platform}-{uid}")
        self._threads[key] = t
        t.start()
        return "已打开登录页，请用手机 App 扫码"

    def stop(self, platform: str, uid: int):
        s = self._stops.get((platform, uid))
        if s:
            s.set()

    def _run(self, platform: str, uid: int, stop: threading.Event):
        key = (platform, uid)
        if not PROFILE_LOCK.acquire(timeout=30):
            self.errors[key] = "浏览器正被查询占用，请稍后再试"
            return
        try:
            self._relay(platform, uid, stop)
        except Exception as e:
            self.errors[key] = str(e)[:200]
            LOG.exception("登录中继异常 %s u%d", platform, uid)
        finally:
            PROFILE_LOCK.release()

    def _relay(self, platform: str, uid: int, stop: threading.Event):
        pc = PLATFORMS[platform]
        key = (platform, uid)
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=profile_dir(platform, uid),
                headless=True,
                user_agent=DESKTOP_UA,
                viewport={"width": 1280, "height": 900},
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                args=["--disable-blink-features=AutomationControlled",
                     "--no-sandbox", "--disable-dev-shm-usage"],
            )
            ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',"
                "{get:()=>undefined});")
            try:
                page = ctx.new_page()
                page.goto(pc["login_url"], wait_until="domcontentloaded",
                          timeout=45000)
                if pc["prepare_tab"]:
                    # 携程 passport 默认停在「账号密码登录」，二维码藏在
                    # 页签后，静态截图点不动——服务端替它切过去
                    try:
                        page.get_by_text("扫码登录", exact=False).first \
                            .click(timeout=5000)
                        page.wait_for_timeout(1500)
                    except Exception as e:
                        LOG.info("切扫码页签失败（保持原样）：%s",
                                 str(e)[:120])
                deadline = time.time() + self.timeout_s
                last_shot = 0.0
                while not stop.is_set():
                    if time.time() >= deadline:
                        self.errors[key] = "登录超时，请重新打开扫码"
                        return
                    now = time.time()
                    if now - last_shot >= 1.5:
                        if _shot(ctx, page, pc["shot_selector"],
                                 shot_path(platform, uid)):
                            last_shot = now
                    if has_auth_cookie(ctx, pc["auth_cookie"],
                                       pc["auth_domain"]):
                        write_state(platform, uid, logged_in=True,
                                    saved_at=now)
                        LOG.info("登录中继 %s u%d 检测到凭证，会话已保存",
                                 platform, uid)
                        return
                    time.sleep(0.5)
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass


def _shot(ctx, page, selector: str, path: str) -> bool:
    """截二维码元素（原尺寸即可扫），原子写入 path。"""
    try:
        pg = (ctx.pages[-1] if ctx.pages else page)
        try:
            png = pg.locator(selector).first.screenshot(timeout=5000)
        except Exception:
            png = pg.screenshot(type="png", timeout=5000)
        with tempfile.NamedTemporaryFile(
                dir=DATA_DIR, prefix=".shot-", suffix=".png",
                delete=False) as f:
            f.write(png)
            tmp = f.name
        os.replace(tmp, path)
        return True
    except Exception:
        return False
