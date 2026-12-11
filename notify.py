"""通知渠道：企业微信（群机器人 webhook / 自建应用）与 QQ 官方机器人。

各渠道可任选其一，也可同时配置（都填则两边都发）。消息格式三选一：
「图文消息」（每班一条，缩略图为航司 logo）、纯文本、Markdown；
QQ 官方机器人不支持企微图文卡片，统一按纯文本或 Markdown 发送。
"""
import logging
import re
import time
from urllib.parse import quote

import httpx

LOG = logging.getLogger("notify")

# 平台 → (中文名, 价格口径)：携程列表是含税「起」价，飞猪标注不含税费
_PLAT = {"ctrip": ("携程", "含税"), "fliggy": ("飞猪", "不含税")}

# 三字码 → 城市名（仅用于展示，未知码原样显示）
_CITY = {
    "CTU": "成都", "TFU": "成都", "ZUH": "珠海", "PEK": "北京", "PKX": "北京",
    "SHA": "上海", "PVG": "上海", "CAN": "广州", "SZX": "深圳", "HGH": "杭州",
    "NKG": "南京", "WUH": "武汉", "CSX": "长沙", "CKG": "重庆", "XIY": "西安",
    "KMG": "昆明", "XMN": "厦门", "TAO": "青岛", "TSN": "天津", "CGO": "郑州",
    "SYX": "三亚", "HAK": "海口", "DLC": "大连", "SHE": "沈阳", "HRB": "哈尔滨",
    "CZX": "常州", "WUX": "无锡", "NGB": "宁波", "FOC": "福州", "TNA": "济南",
    "HFE": "合肥", "LHW": "兰州", "URC": "乌鲁木齐", "LXA": "拉萨", "KWE": "贵阳",
    "NNG": "南宁", "HET": "呼和浩特", "TYN": "太原", "SJW": "石家庄", "YNT": "烟台",
    "WEH": "威海", "LYG": "连云港", "XUZ": "徐州", "JJN": "泉州", "SWA": "揭阳",
    "ZHA": "湛江", "BHY": "北海", "LJG": "丽江", "DLU": "大理", "JHG": "西双版纳",
    "HKG": "香港", "MFM": "澳门", "TPE": "台北",
}


def _clean_url(s) -> str:
    """清洗用户粘贴的站点地址：去掉反引号/引号/尖括号和空白。"""
    s = str(s or "")
    for ch in ("`", "'", '"', "<", ">", " ", "\t", "\r", "\n"):
        s = s.replace(ch, "")
    return s.rstrip("/")


def _clip(s, n: int) -> str:
    """按字符截断（企微对卡片各字段有字数上限，超长会整条被拒）。"""
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


def _city(code) -> str:
    return _CITY.get(str(code or "").upper(), str(code or ""))


def _date_md(s) -> str:
    """'2026-02-02' → '2月2日'（图文标题里省空间，未知格式原样返回）。"""
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", str(s or ""))
    if not m:
        return str(s or "")
    return f"{int(m.group(2))}月{int(m.group(3))}日"

_URL_TOKEN = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
_URL_SEND = "https://qyapi.weixin.qq.com/cgi-bin/message/send"
# (corpid, secret) → (access_token, 过期时间)
_TOKENS = {}

# QQ 官方机器人 v2：统一网关 https://api.bot.qq.com
# 鉴权：Authorization: QQBot {access_token}，token 有效期 7200 秒
_QQ_TOKEN_URL = "https://api.bot.qq.com/app/getAppAccessToken"
_QQ_API = "https://api.bot.qq.com"
# (app_id, app_secret) → (access_token, 过期时间)
_QQ_TOKENS = {}


def _app_token(corp_id: str, secret: str, refresh: bool = False) -> str:
    """获取/复用企业微信应用 access_token（有效期 7200 秒，提前 60 秒刷新）。"""
    key = (corp_id, secret)
    now = time.time()
    if not refresh:
        cached = _TOKENS.get(key)
        if cached and cached[1] - 60 > now:
            return cached[0]
    r = httpx.get(_URL_TOKEN, timeout=10,
                  params={"corpid": corp_id, "corpsecret": secret})
    j = r.json()
    if j.get("errcode") != 0:
        raise RuntimeError(f"gettoken 失败：{j}")
    _TOKENS[key] = (j["access_token"],
                    now + int(j.get("expires_in", 7200)))
    return j["access_token"]


def _qq_token(app_id: str, app_secret: str, refresh: bool = False) -> str:
    """获取/复用 QQ 开放平台 access_token（提前 60 秒刷新）。

    token 接口失败时仍返回 HTTP 200，业务错误在响应体的 code 里，
    不能只看 HTTP 状态码；成功响应只有 access_token / expires_in。
    """
    key = (app_id, app_secret)
    now = time.time()
    if not refresh:
        cached = _QQ_TOKENS.get(key)
        if cached and cached[1] - 60 > now:
            return cached[0]
    r = httpx.post(_QQ_TOKEN_URL, timeout=10,
                   json={"appId": app_id, "clientSecret": app_secret})
    j = r.json()
    if not j.get("access_token"):
        raise RuntimeError(f"QQ getAppAccessToken 失败：code={j.get('code')}, "
                           f"message={j.get('message')}")
    _QQ_TOKENS[key] = (j["access_token"],
                       now + int(j.get("expires_in", 7200)))
    return j["access_token"]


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


_RE_FONT = re.compile(r"</?font[^>]*>")


def _strip_md(text: str) -> str:
    """markdown → 纯文本：去掉 ** 加粗、<font> 颜色标签、行首 > 与 # 标题。

    个人微信不渲染 markdown，发纯文本前必须先清洗，否则标签会原样显示。
    """
    out = []
    for ln in str(text or "").splitlines():
        ln = _RE_FONT.sub("", ln.replace("**", ""))
        ln = ln.lstrip("#").strip() if ln.startswith("#") else ln
        if ln.startswith(">"):
            ln = ln.lstrip(">").lstrip()
        out.append(ln)
    return "\n".join(out)


def _qq_md(text: str) -> str:
    """企微 markdown → QQ markdown：QQ 不渲染 <font color>，去掉即可；
    其余 ** 加粗、# 标题、> 引用都是 QQ 支持的语法，原样保留。
    """
    return _RE_FONT.sub("", str(text or ""))


class Notifier:
    def __init__(self, cfg: dict):
        n = cfg.get("notify", {}) or {}
        self.webhook = str(n.get("webhook", "") or "").strip()
        # 企业微信自建应用（与群机器人 webhook 二选一，应用优先）
        self.corp_id = str(n.get("corp_id", "") or "").strip()
        self.app_secret = str(n.get("app_secret", "") or "").strip()
        try:
            self.agent_id = int(n.get("agent_id") or 0)
        except (TypeError, ValueError):
            self.agent_id = 0
        self.touser = str(n.get("touser", "") or "").strip() or "@all"
        mt = str(n.get("msg_type", "card") or "card").strip().lower()
        self.msg_type = mt if mt in ("card", "text", "markdown") else "card"
        # 站点对外地址（DDNS/反代），用于卡片点击跳转；留空则卡片不带链接。
        # 用户常把地址连着 Markdown 反引号一起粘进来（`https://x`），
        # 会让 URL 非法导致卡片图标/跳转全部失效，这里统一清洗。
        self.web_url = _clean_url(n.get("web_url", ""))
        self.min_change = float(n.get("min_change", 10))
        # 渠道独立开关：企微默认都开（保持旧行为），QQ 默认关（需显式启用）
        self.use_webhook = bool(n.get("use_webhook", True))
        self.use_app = bool(n.get("use_app", True))
        # QQ 官方机器人：AppID + AppSecret + 群/用户 OpenID（默认关）
        self.qq_app_id = str(n.get("qq_app_id", "") or "").strip()
        self.qq_app_secret = str(n.get("qq_app_secret", "") or "").strip()
        rt = str(n.get("qq_recv_type", "group") or "group").strip().lower()
        self.qq_recv_type = rt if rt in ("group", "c2c") else "group"
        self.qq_recv_id = str(n.get("qq_recv_id", "") or "").strip()
        self.use_qq = bool(n.get("use_qq", False))
        # mock=1 时只打日志不真发（本机验证用）
        self.mock = bool(n.get("mock", False))

    @property
    def app_ready(self) -> bool:
        return bool(self.corp_id and self.app_secret and self.agent_id)

    @property
    def webhook_ready(self) -> bool:
        return bool(self.webhook) and self.use_webhook

    @property
    def qq_ready(self) -> bool:
        return bool(self.use_qq and self.qq_app_id and self.qq_app_secret
                    and self.qq_recv_id)

    @property
    def enabled(self) -> bool:
        return (self.webhook_ready or (self.app_ready and self.use_app)
                or self.qq_ready)

    def send(self, text: str) -> bool:
        if self.mock:
            LOG.info("[mock 通知]\n%s", text)
            return True
        if not self.enabled:
            LOG.warning("未启用任何通知渠道（检查开关与 webhook/应用/QQ 配置），"
                        "跳过推送")
            return False
        # 多渠道同时发送，任一渠道失败都记日志并返回 False
        chans = []
        ok = True
        if self.app_ready and self.use_app:
            chans.append("企业微信应用")
            ok = self._send_app(text) and ok
        if self.webhook_ready:
            chans.append("群机器人")
            ok = self._send_webhook(text) and ok
        if self.qq_ready:
            chans.append("QQ机器人")
            ok = self._send_qq(text) and ok
        LOG.info("推送渠道：%s", " + ".join(chans))
        return ok

    def _send_webhook(self, text: str) -> bool:
        # 群机器人也支持 markdown（msgtype=markdown）：选 markdown 时原样发，
        # 上限 4096 字节按 1200 字分段；选 text 时剥离标记（** 和行首 >），
        # 保证转发到个人微信也能正常显示，上限 2048 字节按 600 字分段。
        # card 模式下这里只是回退通道，统一按 text 发送。
        mt = "markdown" if self.msg_type == "markdown" else "text"
        if mt == "markdown":
            content, size = text, 1200
        else:
            content, size = _strip_md(text), 600
        for i in range(0, len(content), size):
            body = {"msgtype": mt,
                    mt: {"content": content[i:i + size]}}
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

    def _send_app(self, text: str) -> bool:
        """自建应用发消息：支持 text / markdown（单条 2048 字节上限）。"""
        mt = "markdown" if self.msg_type == "markdown" else "text"
        content = text if mt == "markdown" else _strip_md(text)
        try:
            tok = _app_token(self.corp_id, self.app_secret)
        except Exception as e:
            LOG.error("企业微信应用鉴权失败：%s", e)
            return False
        for i in range(0, len(content), 600):
            body = {"touser": self.touser, "msgtype": mt,
                    "agentid": self.agent_id, "safe": 0,
                    mt: {"content": content[i:i + 600]}}
            try:
                r = httpx.post(_URL_SEND, params={"access_token": tok},
                               json=body, timeout=10)
                j = r.json()
                if j.get("errcode") in (40014, 42001):
                    # token 失效/过期：刷新后重试一次
                    tok = _app_token(self.corp_id, self.app_secret,
                                     refresh=True)
                    r = httpx.post(_URL_SEND,
                                   params={"access_token": tok},
                                   json=body, timeout=10)
                    j = r.json()
                if j.get("errcode") != 0:
                    LOG.error("企业微信应用推送失败：%s", j)
                    return False
            except Exception as e:
                LOG.error("企业微信应用推送异常：%s", e)
                return False
        return True

    def _send_qq(self, text: str, force_md: bool = False) -> bool:
        """QQ 官方机器人发消息：支持群聊 / 私聊，文本或 Markdown。

        msg_type=0 用 content；msg_type=2 用 markdown.content，
        两者不能同时有值。QQ 不认识企微的 <font color>，需先清洗。
        force_md=1 时无视全局 msg_type 强制走 Markdown（card 格式下的 QQ 专用图文）。
        """
        md = force_md or self.msg_type == "markdown"
        content = _qq_md(text) if md else _strip_md(text)
        scene = "groups" if self.qq_recv_type == "group" else "users"
        url = (f"{_QQ_API}/v2/{scene}/"
               f"{quote(self.qq_recv_id, safe='')}/messages")
        try:
            tok = _qq_token(self.qq_app_id, self.qq_app_secret)
        except Exception as e:
            LOG.error("QQ 机器人鉴权失败：%s", e)
            return False
        headers = {"Authorization": f"QQBot {tok}",
                   "Content-Type": "application/json; charset=utf-8"}
        for part in self._split_qq(content, 1800 if md else 1000):
            if not self._send_qq_part(url, headers, part, md):
                return False
        return True

    def _send_qq_part(self, url: str, headers: dict, content: str,
                      md: bool, depth: int = 0) -> bool:
        """发送单段；若官方报 40054007 长度超限则按行二分重试。"""
        body = {"msg_type": 2 if md else 0}
        if md:
            body["markdown"] = {"content": content}
        else:
            body["content"] = content
        try:
            r = httpx.post(url, headers=headers, json=body, timeout=10)
            j = r.json()
            err = j.get("err_code", j.get("code", 0))
            if err == 40054007 and depth < 3 and "\n" in content:
                lines = content.split("\n")
                mid = len(lines) // 2
                LOG.warning("QQ 消息长度超限，拆为两段重发（%d+%d 行）",
                            mid, len(lines) - mid)
                return (self._send_qq_part(
                    url, headers, "\n".join(lines[:mid]), md, depth + 1)
                    and self._send_qq_part(
                        url, headers, "\n".join(lines[mid:]), md, depth + 1))
            if err not in (0, None) or not j.get("id"):
                LOG.error("QQ 机器人推送失败：%s", j)
                return False
        except Exception as e:
            LOG.error("QQ 机器人推送异常：%s", e)
            return False
        return True

    @staticmethod
    def _split_qq(content: str, size: int) -> list:
        """按行切分，尽量不把同一行截成两段；单行超长再按字数切。"""
        parts, buf = [], ""
        for line in str(content or "").split("\n"):
            while len(line) > size:
                if buf:
                    parts.append(buf)
                    buf = ""
                parts.append(line[:size])
                line = line[size:]
            if buf and len(buf) + len(line) + 1 > size:
                parts.append(buf)
                buf = ""
            buf = f"{buf}\n{line}" if buf else line
        if buf or not parts:
            parts.append(buf)
        return parts

    def price_change(self, watch: dict, old_low, new_low: int,
                     flights: list, prev: list = None) -> str:
        """构造价格变动提醒文本（含平台标注、价格口径与逐班涨跌）。"""
        plat = str(watch.get("platform", "ctrip")).lower()
        label, basis = _PLAT.get(plat, ("携程", "含税"))
        fc, tc = watch["from_code"], watch["to_code"]
        route = (f"[{label}] {_CITY.get(fc, fc)}→{_CITY.get(tc, tc)} "
                 f"{watch['dep_date']}（{basis}）")
        # 上次同一实际航班（起降时刻 + 机场）的价，标出 ↓/↑/🆕。
        # 键不用航班号：共享航班去重后保留最低价那条，航班号会随价格切换。
        exact, bycode, bygroup = prev_index(prev)
        top = sorted(flights, key=lambda f: f["price"])
        changed = 0
        rows = []
        for f in top:
            old = old_price(f, exact, bycode, bygroup)
            # 涨跌用企微 markdown 支持的字体颜色标注（info 绿 / warning 橙红）
            if old is None:
                tag = ' <font color="comment">🆕</font>'
                changed += 1
            elif f["price"] < old:
                tag = f' <font color="info">↓{int(old - f["price"])}</font>'
                changed += 1
            elif f["price"] > old:
                tag = f' <font color="warning">↑{int(f["price"] - old)}</font>'
                changed += 1
            else:
                tag = ""
            rows.append((f, tag))
        # 标题放在统计之后构造：最低价没变但个别航班变了时，
        # 不能写「无变化」，否则与「N 班有变化」自相矛盾
        if old_low is None:
            head = f"### ✈️ 开始监控\n**{route}**\n当前最低价 **¥{new_low}**"
        else:
            diff = new_low - int(old_low)
            if diff < 0:
                arrow = f'<font color="info">🔻降 ¥{-diff}</font>'
            elif diff > 0:
                arrow = f'<font color="warning">🔺涨 ¥{diff}</font>'
            elif changed:
                arrow = f"{changed} 班价格有变化"
            else:
                arrow = "无变化"
            head = (f"### ✈️ 机票价格提醒\n**{route}**\n"
                    f"最低价 ¥{int(old_low)} → **¥{new_low}**（{arrow}）")
        lines = [head, ""]
        # 信息完整保留：有变化的航班单独成块（两行，涨跌彩色标注），
        # 无变化的航班按单行列出，既清楚又不至于把消息撑得过长
        hot = [r for r in rows if r[1]]
        cold = [r for r in rows if not r[1]]
        if hot:
            lines.append(f"**价格有变化（{len(hot)}）**")
            for f, tag in hot[:12]:
                seg = " ".join(x for x in (f["code"], f.get("airline", ""))
                               if x)
                cross = " +1天" if f.get("cross") else ""
                r2 = (f"{_ap(f.get('dep_ap'))} {f['dep']} → "
                      f"{_ap(f.get('arr_ap'))} {f['arr']}{cross}")
                lines.append(f"> **{seg}** ¥{f['price']}{tag}")
                lines.append(f"> {r2} · {f.get('cabin', '')}")
                lines.append("")
            if len(hot) > 12:
                lines.append(f"（另有 {len(hot) - 12} 班变化详见网页）")
                lines.append("")
        if cold:
            lines.append(f"**价格无变化（{len(cold)}）**")
            lines.append("")
            for f, _ in cold:
                seg = " ".join(x for x in (f["code"], f.get("airline", ""))
                               if x)
                cross = " +1天" if f.get("cross") else ""
                r2 = (f"{_ap(f.get('dep_ap'))} {f['dep']}→"
                      f"{_ap(f.get('arr_ap'))} {f['arr']}{cross}")
                lines.append(f"> {seg} · {r2} · ¥{f['price']}")
            lines.append("")
        lines.append(f"共 {len(rows)} 班，{len(hot)} 班有变化 · {time_str()}")
        return "\n".join(lines)

    def push_price_change(self, watch: dict, old_low, new_low,
                          flights: list, prev: list = None) -> bool:
        """按配置的格式推送：card=图文消息（每条带航司 logo），其余长文本。"""
        if self.msg_type != "card":
            return self.send(
                self.price_change(watch, old_low, new_low, flights, prev))
        if self.mock:
            LOG.info("[mock 通知] 图文消息（%d 条）",
                     len(self._build_news(watch, old_low, new_low,
                                          flights, prev) or []))
            return True
        if not self.enabled:
            LOG.warning("未启用任何通知渠道（检查开关与 webhook/应用/QQ 配置），"
                        "跳过推送")
            return False
        arts = self._build_news(watch, old_low, new_low, flights, prev)
        if not arts:
            LOG.info("未配置站点地址，图文消息无法带 logo，回退纯文本")
            return self.send(
                self.price_change(watch, old_low, new_low, flights, prev))
        chans = []
        ok = True
        if self.app_ready and self.use_app:
            chans.append("企业微信应用")
            ok = self._send_app_news(arts) and ok
        if self.webhook_ready:
            chans.append("群机器人")
            ok = self._send_webhook_news(arts) and ok
        if self.qq_ready:
            # QQ 无 news 卡片，用带航司 logo 的 Markdown 模拟图文混排；
            # 企微应用 / 群机器人的 news 推送路径保持原样
            chans.append("QQ机器人")
            ok = self._send_qq(self._build_qq_md(
                watch, old_low, new_low, flights, prev), force_md=True) and ok
        LOG.info("推送渠道：%s", " + ".join(chans))
        if not ok:
            LOG.warning("图文消息推送失败，回退纯文本重试")
            return self.send(
                self.price_change(watch, old_low, new_low, flights, prev))
        return True

    def _send_app_news(self, articles: list) -> bool:
        try:
            tok = _app_token(self.corp_id, self.app_secret)
        except Exception as e:
            LOG.error("企业微信应用鉴权失败：%s", e)
            return False
        body = {"touser": self.touser, "msgtype": "news",
                "agentid": self.agent_id,
                "news": {"articles": articles}}
        for attempt in (1, 2):
            try:
                r = httpx.post(_URL_SEND, params={"access_token": tok},
                               json=body, timeout=10)
                j = r.json()
                if j.get("errcode") in (40014, 42001) and attempt == 1:
                    tok = _app_token(self.corp_id, self.app_secret,
                                     refresh=True)
                    continue
                if j.get("errcode") != 0:
                    LOG.error("企业微信应用图文推送失败：%s", j)
                    return False
                return True
            except Exception as e:
                LOG.error("企业微信应用图文推送异常：%s", e)
                return False
        return False

    def _send_webhook_news(self, articles: list) -> bool:
        """群机器人同样支持 news 图文消息（最多 8 条图文）。"""
        try:
            r = httpx.post(self.webhook,
                           json={"msgtype": "news",
                                 "news": {"articles": articles}},
                           timeout=10)
            j = r.json() if r.headers.get("content-type", "") \
                .startswith("application/json") else {}
            if j.get("errcode") != 0:
                LOG.error("企业微信机器人图文推送失败：%s", j)
                return False
            return True
        except Exception as e:
            LOG.error("企业微信机器人图文推送异常：%s", e)
            return False

    def _build_news(self, watch: dict, old_low, new_low, flights: list,
                    prev: list):
        """构造图文消息 articles（企微上限 8 条），返回列表或 None。

        每条图文 = 一个航班：缩略图用航司 logo（显示在标题左侧），
        标题以航司名开头，描述为起降机场/时刻与舱位，点击跳网页详情。
        """
        if not self.web_url:
            return None  # 没有公网地址就取不到 logo/跳转，退回纯文本
        plat = str(watch.get("platform", "ctrip")).lower()
        label, basis = _PLAT.get(plat, ("携程", "含税"))
        exact, bycode, bygroup = prev_index(prev)
        top = sorted(flights, key=lambda f: f["price"])
        rows = []
        for f in top:
            old = old_price(f, exact, bycode, bygroup)
            tag, mag = "", 0.0
            if old is None:
                if prev:
                    # 新出现的航班按「变化最大」处理，优先展示
                    tag, mag = "🆕", 1e9
            elif f["price"] < old:
                tag, mag = f"↓{int(old - f['price'])}", old - f["price"]
            elif f["price"] > old:
                tag, mag = f"↑{int(f['price'] - old)}", f["price"] - old
            rows.append((f, tag, mag))
        # 有变化的按变化幅度降序；不足 8 条时用价格最低的未变化航班补足，
        # 超过 8 条则只取变化最大的 8 条（企微图文硬上限 8 条）
        hot = sorted([r for r in rows if r[1]], key=lambda r: -r[2])
        cold = [r for r in rows if not r[1]]  # top 已按价格升序
        changed = len(hot)
        disp = hot[:8]
        if len(disp) < 8:
            disp += cold[:8 - len(disp)]

        url = f"{self.web_url}/#watch/{watch['id']}"

        def _logo(f):
            return (f"{self.web_url}/logos/"
                    f"{str(f['code'])[:2].upper()}.png")

        route = (f"{_city(watch['from_code'])}→"
                 f"{_city(watch['to_code'])}")
        date = str(watch.get("dep_date", ""))
        if old_low is None:
            head = f"开始监控 · 当前最低价 ¥{new_low}"
        else:
            diff = new_low - int(old_low)
            arrow = (f"↓{-diff}" if diff < 0
                     else f"↑{diff}" if diff > 0 else "持平")
            head = f"最低价 ¥{int(old_low)} → ¥{new_low}（{arrow}）"
        arts = []
        for i, (f, tag, _mag) in enumerate(disp[:8]):
            cross = " +1天" if f.get("cross") else ""
            name = f.get("airline", "") or ""
            d, a = _ap(f.get("dep_ap")), _ap(f.get("arr_ap"))
            # 模仿携程航班卡片的阅读顺序：时刻/机场在前，航司+航班号+价格在后。
            # 微信图文列表第 2 条起不显示 description，所以信息全放标题。
            # 日期只放第一条：大图位空间大；其余条目标题只有两行，
            # 加日期会让第一行折行，把航司/价格那行挤没。
            line1 = f"{f['dep']} {d} → {f['arr']} {a}{cross}"
            cabin = str(f.get("cabin", "") or "").replace("经济舱", "")
            who = f"{name} {f['code']}".strip()
            line2 = f"{who} · ¥{f['price']}{tag}"
            if cabin:
                line2 += f" · {cabin}"
            if i == 0 and date:
                line2 = f"{_date_md(date)} {line2}"
            title = f"{line1}\n{line2}"
            if i == 0:
                desc = (f"[{label}{basis}] {route} {date} · {head} · "
                        f"共 {len(top)} 班"
                        + (f"，{changed} 班有变化" if changed else ""))
            else:
                desc = line2
            arts.append({
                "title": _clip(title.strip(), 80),
                "description": _clip(desc, 100),
                "url": url,
                "picurl": _logo(f),
            })
        return arts

    def _build_qq_md(self, watch: dict, old_low, new_low, flights: list,
                     prev: list) -> str:
        """构造 QQ 专用 Markdown：标题 + 内嵌航司 logo 的紧凑航班列表。

        QQ 官方机器人没有企微 news 卡片类型，用 Markdown 内嵌公网 logo
        模拟「图文混排」。每条航班压在一行、用 · 分隔，避免 QQ 渲染时把
        涨跌标记拆到下一行（截图里 ↓20 独占一行的难看排版）。
        企微的 _build_news / 图文推送完全不走这里。
        """
        plat = str(watch.get("platform", "ctrip")).lower()
        label, basis = _PLAT.get(plat, ("携程", "含税"))
        route = f"{_city(watch['from_code'])}→{_city(watch['to_code'])}"
        date = str(watch.get("dep_date", ""))
        if old_low is None:
            price_line = f"当前最低价 ¥{new_low}"
        else:
            diff = int(new_low) - int(old_low)
            arrow = (f"↓{abs(diff)}" if diff < 0
                     else f"↑{diff}" if diff > 0 else "持平")
            price_line = f"最低价 ¥{int(old_low)}→¥{new_low}（{arrow}）"

        exact, bycode, bygroup = prev_index(prev)
        top = sorted(flights, key=lambda f: f["price"])
        base = str(self.web_url or "").rstrip("/")
        url = f"{base}/#watch/{watch['id']}" if base else ""
        lines = [
            "# ✈️ 机票价格提醒",
            f"[{label}] {route} {date}（{basis}）",
            price_line,
            "",
        ]
        for f in top:
            old = old_price(f, exact, bycode, bygroup)
            if old is None:
                tag = " 🆕"
            elif f["price"] < old:
                tag = f" ↓{int(old - f['price'])}"
            elif f["price"] > old:
                tag = f" ↑{int(f['price'] - old)}"
            else:
                tag = ""
            d, a = _ap(f.get("dep_ap")), _ap(f.get("arr_ap"))
            cross = " +1天" if f.get("cross") else ""
            name = str(f.get("airline", "") or "")
            code = str(f.get("code", "") or "").upper()
            logo = f"{base}/logos/{code[:2]}.png" if base and code else ""
            img = f"![{name or code} #32px]({logo}) " if logo else ""
            # 一条航班压成一行：涨跌紧贴价格、时刻用 · 分隔。
            # 不能用「换行 + 全角空格缩进」，QQ markdown 会把它们拆成
            # 独立段落，导致 ↓20 单独一行、时刻行错位、内容被切断。
            lines.append(
                f"{img}**{name} {code}** ¥{f['price']}{tag} · "
                f"{f['dep']} {d}→{f['arr']} {a}{cross}")
        if url:
            lines += ["", f"[查看关注详情]({url})"]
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
