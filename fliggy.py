"""飞猪 PC 列表页查询：sjipiao.fliggy.com 列表 DOM 解析。

实测：游客态即渲染全量航班（.flight-list-item 172 行），价格取每行
.J_FlightListPrice 的 ¥数字（页面标注「不含税费」，与携程含税口径不同，
通知里按平台分别标注）。登录后走同 profile，可享会员价。

每行 innerText 结构（实测稳定）：
  航班名行 吉祥HO1881 / 厦航MF5739 共享
  机型行   中型机 321 [共享|经停]
  起飞时刻 08:15
  到达时刻 10:35 [第2天]
  出发机场 虹桥国际机场T2
  到达机场 宝安国际机场T3
  [准点率] [时长]
  价格行   ¥957 4.3折
  [余票]   订票
"""
import logging
import os
import re
import time

from playwright.sync_api import sync_playwright

from ctrip import CITY, resolve_code, LoginRequired, Busy, Blocked
from session import DESKTOP_UA, PROFILE_LOCK, ROOT

LOG = logging.getLogger("fliggy")

URL_LIST = ("https://sjipiao.fliggy.com/flight_search_result.htm"
            "?tripType=0&depCity={fc}&arrCity={tc}&depDate={date}"
            "&depCityName={fn}&arrCityName={tn}")

# 三字码 → 中文名（URL 需要 depCityName；缺省回退用码本身）
_NAME = {}
for _n, _c in CITY.items():
    _NAME.setdefault(_c, _n)

# 航班名行：可选 1-3 汉字航司名 + 航班号（二字/字母数字组合 + 3-4 位）
_RE_FNO = re.compile(
    r"([\u4e00-\u9fa5]{1,3})?((?:[A-Z][A-Z0-9]?|\d[A-Z])\d{3,4})")
_RE_HHMM = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d")
_RE_PRICE = re.compile(r"¥\s*(\d+)")

_JS_ROWS = "() => [...document.querySelectorAll('.flight-list-item')]" \
           ".map(el => el.innerText)"


def search_flights(from_code: str, to_code: str, date: str,
                   user_data_dir: str) -> list:
    """查询某日航线全部航班，返回行列表（按起飞时间排序）。"""
    if not PROFILE_LOCK.acquire(timeout=5):
        raise Busy("浏览器正忙（登录或其他查询进行中），稍后再试")
    try:
        return _search(from_code, to_code, date, user_data_dir)
    finally:
        PROFILE_LOCK.release()


def _search(from_code, to_code, date, user_data_dir):
    os.makedirs(user_data_dir, exist_ok=True)
    import urllib.parse as up
    url = URL_LIST.format(
        fc=from_code, tc=to_code, date=date,
        fn=up.quote(_NAME.get(from_code, from_code)),
        tn=up.quote(_NAME.get(to_code, to_code)))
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
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            if not _wait_list(page, 45):
                try:
                    page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
                if not _wait_list(page, 30):
                    _diagnose(page, from_code, to_code, date)
            texts = _scroll_all(page)
            rows = [_row(t) for t in texts]
            flights = [f for f in rows if f and f["price"]]
            # 共享航班去重：同一架飞机（起飞/到达时刻 + 起降机场完全相同）
            # 会被多家航司以不同航班号同时销售（页面标「共享」），
            # 实测 CTU→CAN 58 行里 25 行是共享，导致班次数量虚高。
            # 按实际航班归并，保留最低价那条（监控目的就是找便宜票）。
            best = {}
            for f in flights:
                key = (f["dep"], f["arr"], f["dep_ap"], f["arr_ap"])
                if key not in best or f["price"] < best[key]["price"]:
                    best[key] = f
            flights = sorted(best.values(), key=lambda x: x["dep"])
            if not flights:
                # 有数据行但全被过滤 = 该日只有中转/经停，明确告知而非报渲染失败
                if texts:
                    raise Blocked(
                        f"{from_code}→{to_code} {date} 无直飞航班"
                        f"（共 {len(texts)} 班均为中转/经停）")
                _diagnose(page, from_code, to_code, date)
            return flights
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _wait_list(page, budget_s):
    """轮询等列表行出现；出现后再等 1.5s 让价格落位。"""
    t0 = time.time()
    while time.time() - t0 < budget_s:
        try:
            if page.locator(".flight-list-item").count() > 0:
                page.wait_for_timeout(1500)
                return True
        except Exception:
            pass
        page.wait_for_timeout(1500)
    return False


def _diagnose(page, from_code, to_code, date):
    try:
        body = page.inner_text("body", timeout=5000)[:1500]
    except Exception:
        body = ""
    if "login" in (page.url or "").lower() or "请先登录" in body \
            or "扫码登录" in body:
        raise LoginRequired(
            f"飞猪要求登录：{from_code}→{to_code} {date} 被登录墙拦截，"
            "请先扫码登录")
    try:
        os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
        page.screenshot(path=os.path.join(ROOT, "data", "blocked-fliggy.png"))
    except Exception:
        pass
    raise Blocked(
        f"飞猪列表未渲染（{from_code}→{to_code} {date}）：可能触发风控或"
        "当日无航班；截图已存 data/blocked-fliggy.png，稍后再试")


def _scroll_all(page):
    """滚动加载全部行：数量连续 3 轮不变即到底，返回各行 innerText。"""
    last, stable = -1, 0
    for _ in range(25):
        try:
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        except Exception:
            break
        page.wait_for_timeout(1200)
        try:
            n = page.locator(".flight-list-item").count()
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
        return page.evaluate(_JS_ROWS)
    except Exception:
        return []


def _row(text: str):
    """单行 innerText → 结构化行；只保留直飞，中转/经停行一律丢弃。

    实测中转行特征（与直飞行明显不同）：
      - 两个航班号（如 春秋9C6409 + 东海DZ6256）
      - 四个时刻（去程起降 + 转机段起降）
      - 机场栏中间夹中转城市（如「遵义中转」）
      - 价格行额外带「机建燃油」
    早期只取前两个时刻，导致中转被当成 07:10→10:15 的直飞（真实到达是
    19:00），既错价又错时间。现在按上述特征显式排除。
    """
    raw = str(text or "")
    # 含中转/经停字样的直接排除（经停虽同一航班，但不是真直飞）
    if "中转" in raw or "经停" in raw:
        return None
    lines = [l.strip() for l in raw.splitlines() if l.strip()]
    if not lines:
        return None
    codes, times, aps = [], [], []
    price = None
    cabin = ""
    cross = 0
    for ln in lines:
        m = _RE_FNO.search(ln)
        if m and len(ln) <= 16 and "机" not in ln:
            codes.append((m.group(2), (m.group(1) or "").strip()))
            continue
        if "机场" in ln and len(aps) < 2:
            aps.append(ln.replace("\xa0", " ").strip())
            continue
        if _RE_HHMM.match(ln) and len(ln) <= 10:
            times.append(ln[:5])
            continue
        pm = _RE_PRICE.search(ln)
        if pm and price is None:
            price = int(pm.group(1))
            dm = re.search(r"(\d+(?:\.\d+)?\s*折|全价|公务|头等)", ln)
            cabin = dm.group(0).replace(" ", "") if dm else ""
            continue
        if "第" in ln and "天" in ln:
            cross = 1
    # 直飞必须恰好 1 个航班号、2 个时刻、2 个机场
    if len(codes) != 1 or len(times) != 2 or len(aps) != 2:
        return None
    if not price:
        return None
    code, airline = codes[0]
    dep, arr = times
    return {
        "code": code,
        "airline": airline,
        "dep": dep,
        "arr": arr,
        "cross": cross,
        "price": price,
        "cabin": cabin or "—",
        "stops": 0,
        "transfer": "",
        "dep_ap": aps[0],
        "arr_ap": aps[1],
    }
