"""携程 PC 列表页查询：flights.ctrip.com 列表 DOM 解析。

通路选择：batchSearch XHR 响应体过大（数 MB），headless 下常被 inspector
缓存淘汰读不到；route 重放又会触发 whaleguard 风控。列表页 DOM 渲染的
`.flight-item` 卡片即用户所见（含税「起」价），滚动加载出全量，解析稳定。

注意：本通路依赖 profile 受信度。新 profile 先扫码登录再查询；轮询间隔
不要低于 15 分钟，频繁 headless 访问会被风控（表现为列表不出）。
"""
import logging
import os
import re
import time

from playwright.sync_api import sync_playwright

from session import DESKTOP_UA, PROFILE_LOCK, ROOT

LOG = logging.getLogger("ctrip")

URL_LIST = ("https://flights.ctrip.com/online/list/oneway-{fc}-{tc}"
            "?depdate={date}&cabin=y_s_c_f&adult=1&child=0&infant=0")

# 常用城市名 → 携程城市码（也直接接受 3 字母码输入）
CITY = {
    "北京": "BJS", "上海": "SHA", "广州": "CAN", "深圳": "SZX",
    "杭州": "HGH", "成都": "CTU", "重庆": "CKG", "南京": "NKG",
    "武汉": "WUH", "西安": "SIA", "长沙": "CSX", "厦门": "XMN",
    "青岛": "TAO", "大连": "DLC", "天津": "TSN", "昆明": "KMG",
    "贵阳": "KWE", "三亚": "SYX", "海口": "HAK", "哈尔滨": "HRB",
    "沈阳": "SHE", "郑州": "CGO", "合肥": "HFE", "福州": "FOC",
    "济南": "TNA", "宁波": "NGB", "温州": "WNZ", "桂林": "KWL",
    "兰州": "LHW", "乌鲁木齐": "URC", "呼和浩特": "HET",
    "银川": "INC", "西宁": "XNN", "拉萨": "LXA", "丽江": "LJG",
    "西双版纳": "JHG", "大理": "DLU", "烟台": "YNT", "无锡": "WUX",
    "常州": "CZX", "南通": "NTG", "扬州": "YTY", "珠海": "ZUH",
    "汕头": "SWA", "湛江": "ZHA", "绵阳": "MIG", "宜宾": "YBP",
    "泸州": "LZO", "西昌": "XIC", "遵义": "ZYI", "宜昌": "YIH",
    "襄阳": "XFN", "井冈山": "JGN", "赣州": "KHN", "九江": "JIU",
    "黄山": "TXN", "威海": "WEH", "临沂": "LYI", "盐城": "YNZ",
    "徐州": "XUZ", "泉州": "JJN", "龙岩": "LCX", "北海": "BHY",
    "柳州": "LZH", "芒市": "LUM", "腾冲": "TCZ", "香格里拉": "DIG",
    "天水": "THQ", "庆阳": "IQN", "敦煌": "DNH", "嘉峪关": "GNQ",
    "张掖": "YSY",
}

# 页面卡片 → 结构化行（在浏览器侧一次取全，避免逐卡多次往返）
_JS_CARDS = r"""
() => Array.from(document.querySelectorAll('.flight-item')).map(el => {
  const t = s => { const n = el.querySelector(s); return n ? n.innerText : ''; };
  return {
    airline: t('.airline-name'),
    plane:   t('.plane-No'),
    dep:     t('.depart-box .time'),
    depap:   t('.depart-box .airport'),
    arr:     t('.arrive-box .time'),
    arrap:   t('.arrive-box .airport'),
    transfer:t('[id^=transfer-text]'),
    price:   t('.flight-price span.price'),
    sub:     t('.sub-price-item'),
  };
})
"""

PRICE_RE = re.compile(r"(\d+)")


class LoginRequired(RuntimeError):
    """profile 无登录态，页面要求先登录。"""


class Busy(RuntimeError):
    """浏览器资料目录正被登录/其他查询占用。"""


class Blocked(RuntimeError):
    """列表未渲染：风控或当日确无航班。"""


def resolve_code(s: str) -> str:
    s = (s or "").strip()
    if not s:
        raise ValueError("城市不能为空")
    if re.fullmatch(r"[A-Za-z]{3}", s):
        return s.upper()
    s2 = s.rstrip("市")
    if s2 in CITY:
        return CITY[s2]
    raise ValueError(f"不认识的城市「{s}」，请直接填 3 字母机场/城市码")


def search_flights(from_code: str, to_code: str, date: str,
                   user_data_dir: str) -> list:
    """查询某日航线全部航班最低价，返回行列表（按起飞时间排序）。"""
    if not PROFILE_LOCK.acquire(timeout=5):
        raise Busy("浏览器正忙（登录或其他查询进行中），稍后再试")
    try:
        return _search(from_code, to_code, date, user_data_dir)
    finally:
        PROFILE_LOCK.release()


def _search(from_code, to_code, date, user_data_dir):
    os.makedirs(user_data_dir, exist_ok=True)
    url = URL_LIST.format(fc=from_code.lower(), tc=to_code.lower(),
                          date=date)
    LOG.info("GET %s", url)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=user_data_dir,
            headless=True,
            user_agent=DESKTOP_UA,
            viewport={"width": 1366, "height": 900},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            args=["--disable-blink-features=AutomationControlled",
                  "--no-sandbox", "--disable-dev-shm-usage"],
        )
        ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',"
            "{get:()=>undefined});")
        try:
            # 预热：先访问首页，模拟正常进站路径，降低风控概率
            warm = ctx.new_page()
            try:
                warm.goto("https://flights.ctrip.com/",
                          wait_until="domcontentloaded", timeout=30000)
                warm.wait_for_timeout(2500)
            except Exception:
                pass
            finally:
                try:
                    warm.close()
                except Exception:
                    pass

            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if not _wait_list(page, 45):
                # 首屏没出：重载一次再等（偶发渲染慢，实测同航线一成一败）
                try:
                    page.reload(wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    pass
                if not _wait_list(page, 30):
                    _diagnose(page, from_code, to_code, date)
            cards = _scroll_all(page)
            flights = [_row(c, date) for c in cards]
            flights = [f for f in flights if f and f["price"]]
            flights.sort(key=lambda x: x["dep"])
            if not flights:
                _diagnose(page, from_code, to_code, date)
            return flights
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _wait_list(page, budget_s):
    """轮询等列表卡片出现；出现后再等 1.5s 让价格异步落位。"""
    t0 = time.time()
    while time.time() - t0 < budget_s:
        try:
            if page.locator(".flight-item").count() > 0:
                page.wait_for_timeout(1500)
                return True
        except Exception:
            pass
        page.wait_for_timeout(1500)
    return False


def _diagnose(page, from_code, to_code, date):
    """列表没出来时区分：登录墙 / 风控空壳，给出可操作的报错。"""
    try:
        body = page.inner_text("body", timeout=5000)[:1500]
    except Exception:
        body = ""
    if "passport.ctrip.com" in (page.url or "") \
            or "账号密码登录" in body or "手机登录/注册" in body:
        raise LoginRequired(
            f"携程要求登录：{from_code}→{to_code} {date} 查询被登录墙拦截，"
            "请先扫码登录")
    try:
        os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
        page.screenshot(path=os.path.join(ROOT, "data", "blocked.png"))
    except Exception:
        pass
    raise Blocked(
        f"列表未渲染（{from_code}→{to_code} {date}）：可能触发风控或当日无"
        "航班；截图已存 data/blocked.png，稍后再试或加大轮询间隔")


def _scroll_all(page):
    """滚动加载全部卡片：数量连续 3 轮不变即认为到底。"""
    last, stable = -1, 0
    for _ in range(25):
        try:
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        except Exception:
            break
        page.wait_for_timeout(1200)
        try:
            n = page.locator(".flight-item").count()
        except Exception:
            break
        if n == last:
            stable += 1
            if stable >= 3:
                break
        else:
            stable = 0
        last = n
    try:
        return page.evaluate(_JS_CARDS)
    except Exception:
        return []


def _row(c, date):
    """卡片原始文本 → 行。plane: '9C8955 空客321(中)'；price: '¥390'。"""
    plane = (c.get("plane") or "").replace("\xa0", " ").strip()
    m = re.match(r"([A-Z0-9]{2,3}\d{3,4}[A-Z]?)\s*(.*)", plane)
    if not m:
        return None
    code, model = m.group(1), m.group(2).strip()
    pm = PRICE_RE.search(c.get("price") or "")
    if not pm:
        return None
    arr = (c.get("arr") or "").strip()
    cross = 1 if "+" in arr else 0
    arr = arr.split("\n")[0].strip()
    transfer = (c.get("transfer") or "").strip().replace("\n", " ")
    airline = (c.get("airline") or "").strip().split("\n")[0]
    airline = re.sub(r"[A-Z0-9]{2,3}\d{3,4}[A-Z]?.*$", "", airline).strip()
    return {
        "code": code,
        "airline": airline,
        "model": model,
        "dep": (c.get("dep") or "").strip()[:5],
        "arr": arr[:5],
        "cross": cross,
        "price": int(pm.group(1)),
        "cabin": (c.get("sub") or "").strip() or "—",
        "stops": 1 if transfer else 0,
        "transfer": transfer,
        "dep_ap": (c.get("depap") or "").strip().replace("\n", ""),
        "arr_ap": (c.get("arrap") or "").strip().replace("\n", ""),
    }
