"""企业微信群机器人 webhook 通知（出站 HTTPS POST，无需公网回调）。"""
import logging
import re

import httpx

LOG = logging.getLogger("notify")

# 平台 → (中文名, 价格口径)：携程列表是含税「起」价，飞猪标注不含税费
_PLAT = {"ctrip": ("携程", "含税"), "fliggy": ("飞猪", "不含税")}


def _norm_time(s) -> str:
    """起降时刻规范化：'8:15' / '08:15' 统一成 '08:15'。"""
    t = str(s or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})", t)
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else t


def _norm_ap(s) -> str:
    """机场名规范化：去空白，并去掉城市前缀，只保留机场名前两字+航站楼。

    '成都天府国际机场T2' 与 '天府国际机场T2' 都是同一个机场，
    但不同批次的渲染文案可能不同，不归一化会导致匹配失败。
    """
    t = re.sub(r"[\s\u00a0\u3000]+", "", str(s or ""))
    m = re.search(r"([\u4e00-\u9fa5]{2})(?:国际)?机场(.*)$", t)
    return (m.group(1) + m.group(2)) if m else t


def flight_key(rec: dict) -> tuple:
    """同一实际航班的比对键：起降时刻 + 起降机场。"""
    return (_norm_time(rec.get("dep")), _norm_time(rec.get("arr")),
            _norm_ap(rec.get("dep_ap")), _norm_ap(rec.get("arr_ap")))


def prev_index(prev: list) -> tuple:
    """把上次快照建成索引：(时刻+机场+航班号 → 价, 时刻+航班号 → 价,
    时刻+机场 → 价)。

    携程同一组「起降时刻+机场」会被多家航司共享（代码共享），4 元组
    键不唯一；若只按 4 元组匹配，组内最低价会被当成组里每班的上次价，
    凭空造出涨跌。所以主键必须带航班号，4 元组只在组内唯一时兜底。
    """
    exact, bycode, groups = {}, {}, {}
    for p in prev or []:
        pr = p.get("price")
        if pr is None:
            continue
        k = flight_key(p)
        code = str(p.get("code") or "").strip()
        exact.setdefault(k + (code,), pr)
        bycode.setdefault((k[0], k[1], code), pr)
        groups.setdefault(k, []).append(pr)
    # 组内有多班（共享航班）时，4 元组无法区分是哪一班，不能用作兜底
    bygroup = {k: v[0] for k, v in groups.items() if len(v) == 1}
    return exact, bycode, bygroup


def old_price(rec: dict, exact: dict, bycode: dict, bygroup: dict):
    """本次航班在上次快照中的价格；找不到返回 None。"""
    k = flight_key(rec)
    code = str(rec.get("code") or "").strip()
    if k + (code,) in exact:
        return exact[k + (code,)]
    if (k[0], k[1], code) in bycode:
        return bycode[(k[0], k[1], code)]
    return bygroup.get(k)


def _strip_md(text: str) -> str:
    """markdown → 纯文本：去掉 ** 加粗与行首 > 引用，避免个人微信原样显示。"""
    out = []
    for ln in str(text or "").splitlines():
        ln = ln.replace("**", "")
        if ln.startswith(">"):
            ln = ln.lstrip(">").lstrip()
        out.append(ln)
    return "\n".join(out)


class Notifier:
    def __init__(self, cfg: dict):
        n = cfg.get("notify", {}) or {}
        self.webhook = str(n.get("webhook", "") or "").strip()
        self.min_change = float(n.get("min_change", 10))
        # mock=1 时只打日志不真发（本机验证用）
        self.mock = bool(n.get("mock", False))

    @property
    def enabled(self) -> bool:
        return bool(self.webhook)

    def send(self, text: str) -> bool:
        if self.mock:
            LOG.info("[mock 通知]\n%s", text)
            return True
        if not self.webhook:
            LOG.warning("未配置 notify.webhook，跳过推送")
            return False
        # 用 text 而非 markdown：企业微信消息经常转发到个人微信查看，
        # 个人微信不渲染 markdown（** 和 > 会原样显示），text 类型
        # 在两端都能正常显示。text 上限 2048 字节，中文每字 3 字节，
        # 按 600 字分段。
        plain = _strip_md(text)
        for i in range(0, len(plain), 600):
            body = {"msgtype": "text",
                    "text": {"content": plain[i:i + 600]}}
            try:
                r = httpx.post(self.webhook, json=body, timeout=10)
                j = r.json() if r.headers.get("content-type", "") \
                    .startswith("application/json") else {}
                if j.get("errcode") != 0:
                    LOG.error("企业微信推送失败：%s", j)
                    return False
            except Exception as e:
                LOG.error("企业微信推送异常：%s", e)
                return False
        return True

    def price_change(self, watch: dict, old_low, new_low: int,
                     flights: list, prev: list = None) -> str:
        """构造价格变动提醒文本（含平台标注、价格口径与逐班涨跌）。"""
        plat = str(watch.get("platform", "ctrip")).lower()
        label, basis = _PLAT.get(plat, ("携程", "含税"))
        route = (f"[{label}] {watch['from_code']}→{watch['to_code']} "
                 f"{watch['dep_date']}（{basis}）")
        lines = []
        # 上次同一实际航班（起降时刻 + 机场）的价，标出 ↓/↑/🆕。
        # 键不用航班号：共享航班去重后保留最低价那条，航班号会随价格切换。
        exact, bycode, bygroup = prev_index(prev)
        top = sorted(flights, key=lambda f: f["price"])
        changed = 0
        body = []
        for f in top:
            cross = "（+1天）" if f.get("cross") else ""
            seg = " ".join(x for x in (f["code"], f.get("airline", "")) if x)
            route2 = f"{_ap(f.get('dep_ap'))} {f['dep']}→" \
                     f"{_ap(f.get('arr_ap'))} {f['arr']}{cross}"
            old = old_price(f, exact, bycode, bygroup)
            if old is None:
                tag = " 🆕"
                changed += 1
            elif f["price"] < old:
                tag = f" ↓{int(old - f['price'])}"
                changed += 1
            elif f["price"] > old:
                tag = f" ↑{int(f['price'] - old)}"
                changed += 1
            else:
                tag = ""
            body.append(f"> {seg} {route2} ¥{f['price']}{tag} {f['cabin']}")
        # 标题放在统计之后构造：最低价没变但个别航班变了时，
        # 不能写「无变化」，否则与「N 班有变化」自相矛盾
        if old_low is None:
            head = f"✈️ 开始监控 {route}\n当前最低价 **¥{new_low}**"
        else:
            diff = new_low - int(old_low)
            if diff < 0:
                arrow = f"🔻降 ¥{-diff}"
            elif diff > 0:
                arrow = f"🔺涨 ¥{diff}"
            elif changed:
                arrow = f"{changed} 班价格有变化"
            else:
                arrow = "无变化"
            head = (f"✈️ 机票价格提醒 {route}\n"
                    f"最低价 ¥{int(old_low)} → **¥{new_low}**（{arrow}）")
        lines.append(head)
        matched = sum(
            1 for f in top
            if old_price(f, exact, bycode, bygroup) is not None)
        if prev and matched:
            lines.append(f"\n共 {len(top)} 班，其中 {changed} 班价格有变化：")
        else:
            lines.append(f"\n全部 {len(top)} 班（按价格排序）：")
        lines.extend(body)
        lines.append(f"\n{time_str()}")
        return "\n".join(lines)


def _ap(name: str) -> str:
    """机场名精简：'浦东国际机场T2' → '浦东T2'，'金湾机场' → '金湾'。"""
    s = str(name or "").strip()
    for junk in ("国际机场", "机场"):
        s = s.replace(junk, "")
    return s.strip() or "?"


def time_str() -> str:
    import datetime
    return datetime.datetime.now().strftime("%m-%d %H:%M")
