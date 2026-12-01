"""企业微信群机器人 webhook 通知（出站 HTTPS POST，无需公网回调）。"""
import logging

import httpx

LOG = logging.getLogger("notify")

# 平台 → (中文名, 价格口径)：携程列表是含税「起」价，飞猪标注不含税费
_PLAT = {"ctrip": ("携程", "含税"), "fliggy": ("飞猪", "不含税")}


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
        # 企业微信 markdown 上限 4096 字节；中文每字 3 字节，按 1200 字分段
        for i in range(0, len(text), 1200):
            body = {"msgtype": "markdown",
                    "markdown": {"content": text[i:i + 1200]}}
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
        prev_map = {(p.get("dep"), p.get("arr"), p.get("dep_ap"),
                     p.get("arr_ap")): p.get("price")
                    for p in (prev or [])}
        top = sorted(flights, key=lambda f: f["price"])
        changed = 0
        body = []
        for f in top:
            cross = "（+1天）" if f.get("cross") else ""
            seg = " ".join(x for x in (f["code"], f.get("airline", "")) if x)
            route2 = f"{_ap(f.get('dep_ap'))} {f['dep']}→" \
                     f"{_ap(f.get('arr_ap'))} {f['arr']}{cross}"
            old = prev_map.get((f.get("dep"), f.get("arr"),
                                f.get("dep_ap"), f.get("arr_ap")))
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
            if (f.get("dep"), f.get("arr"), f.get("dep_ap"),
                f.get("arr_ap")) in prev_map)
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
