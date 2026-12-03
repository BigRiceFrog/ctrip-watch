"""企业微信通知：群机器人 webhook 与自建应用（corpid/secret/agentid）。

两种渠道可任选其一，也可同时配置（都填则两边都发）。消息格式三选一：
「图片消息」（推荐，渲染成含航司 logo 的图片，企业微信与个人微信都支持）、
纯文本、Markdown。
"""
import base64
import hashlib
import io
import logging
import os
import re
import time

import httpx

LOG = logging.getLogger("notify")

# 画图用中文字体候选（容器里装 fonts-wqy-zenhei 即为第一个可用项）
_FONTS = (
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)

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


def _font(size: int):
    from PIL import ImageFont
    for p in _FONTS:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return ImageFont.load_default()


_LOGO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "web", "logos")

# 微信把图片消息缩略图固定显示为约 165pt 宽，字号相对图宽越大越清晰。
# 逻辑宽 480、2 倍超采样到 960 实际像素：缩略图里字号 ≈ 字体px/960*165pt，
# 48px 字体在缩略图上约 8pt，不用点开也能读；放大查看仍是高清像素。
_W, _PAD, _ROW = 960, 44, 150


def render_price_image(route: str, date: str, label: str, basis: str,
                       head: str, rows: list) -> bytes:
    """把航班价目表画成一张 PNG（每行左侧航司 logo）。

    个人微信不支持图文(news)/模板卡片，但支持图片消息，因此把内容
    渲染成图片是唯一能在「企业微信 + 个人微信」都带 logo 的方案。
    rows 元素: (code, airline, dep_ap, dep, arr_ap, arr, price, tag, cabin)
    """
    from PIL import Image, ImageDraw

    # 最多 6 行：行数越多图越高，微信缩略图会整体缩小反而更看不清
    rows = rows[:6]
    h = 232 + _ROW * max(1, len(rows)) + 56
    img = Image.new("RGB", (_W, h), "#ffffff")
    d = ImageDraw.Draw(img)
    f_title, f_sub = _font(56), _font(32)
    f_name, f_meta, f_price, f_tag = (_font(46), _font(32),
                                      _font(54), _font(40))
    d.text((_PAD, 40), f"{route}  {date}", font=f_title, fill="#111111")
    d.text((_PAD, 122), f"{head}", font=f_sub, fill="#666666")
    d.text((_PAD, 172), f"[{label}{basis}]", font=f_sub, fill="#999999")
    d.line((0, 228, _W, 228), fill="#eeeeee", width=2)
    for i, (code, airline, dap, dep, aap, arr, price, tag, cabin) in enumerate(rows):
        y = 232 + i * _ROW
        if i:
            d.line((_PAD, y, _W - _PAD, y), fill="#f2f2f2", width=1)
        # 航司 logo（本地文件，缺图则画灰色占位）
        lp = os.path.join(_LOGO_DIR, f"{str(code)[:2].upper()}.png")
        try:
            lg = Image.open(lp).convert("RGBA").resize((88, 88))
            img.paste(lg, (_PAD, y + 31), lg)
        except Exception:
            d.rounded_rectangle((_PAD, y + 31, _PAD + 88, y + 119),
                                radius=16, fill="#e8eaee")
        tx = _PAD + 104
        d.text((tx, y + 24), f"{code}  {airline}", font=f_name,
               fill="#111111")
        cross = " +1天" if str(arr) and str(dep) and str(arr) < str(dep) else ""
        d.text((tx, y + 88),
               f"{dap} {dep} → {aap} {arr}{cross}",
               font=f_meta, fill="#666666")
        # 右侧价格与涨跌
        ptxt = f"¥{price}"
        pw = d.textlength(ptxt, font=f_price)
        d.text((_W - _PAD - pw, y + 22), ptxt, font=f_price,
               fill="#1a1a1a")
        if tag:
            tw = d.textlength(tag, font=f_tag)
            color = "#0a9d58" if tag.startswith("↓") else (
                "#d93025" if tag.startswith("↑") else "#8a8a8a")
            d.text((_W - _PAD - tw, y + 92), tag, font=f_tag, fill=color)
    d.text((_PAD, h - 46), "ctrip-watch", font=_font(28), fill="#bbbbbb")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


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

_URL_TOKEN = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
_URL_SEND = "https://qyapi.weixin.qq.com/cgi-bin/message/send"
# (corpid, secret) → (access_token, 过期时间)
_TOKENS = {}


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
        # mock=1 时只打日志不真发（本机验证用）
        self.mock = bool(n.get("mock", False))

    @property
    def app_ready(self) -> bool:
        return bool(self.corp_id and self.app_secret and self.agent_id)

    @property
    def enabled(self) -> bool:
        return bool(self.webhook) or self.app_ready

    def send(self, text: str) -> bool:
        if self.mock:
            LOG.info("[mock 通知]\n%s", text)
            return True
        if not self.app_ready and not self.webhook:
            LOG.warning("未配置通知渠道（webhook 或企业微信应用），跳过推送")
            return False
        # 两种渠道都配置时同时发送，任一渠道失败都记日志并返回 False
        ok = True
        if self.app_ready:
            ok = self._send_app(text) and ok
        if self.webhook:
            ok = self._send_webhook(text) and ok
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

    def _send_app_image(self, png: bytes) -> bool:
        """自建应用发图片：先上传临时素材拿 media_id，再发 image 消息。"""
        try:
            tok = _app_token(self.corp_id, self.app_secret)
        except Exception as e:
            LOG.error("企业微信应用鉴权失败：%s", e)
            return False
        try:
            r = httpx.post(
                "https://qyapi.weixin.qq.com/cgi-bin/media/upload",
                params={"access_token": tok, "type": "image"},
                files={"media": ("price.png", png, "image/png")},
                timeout=20)
            j = r.json()
            mid = j.get("media_id")
            if not mid:
                LOG.error("企业微信素材上传失败：%s", j)
                return False
            body = {"touser": self.touser, "msgtype": "image",
                    "agentid": self.agent_id, "image": {"media_id": mid}}
            r = httpx.post(_URL_SEND, params={"access_token": tok},
                           json=body, timeout=10)
            j = r.json()
            if j.get("errcode") != 0:
                LOG.error("企业微信应用图片推送失败：%s", j)
                return False
            return True
        except Exception as e:
            LOG.error("企业微信应用图片推送异常：%s", e)
            return False

    def _send_webhook_image(self, png: bytes) -> bool:
        """群机器人发图片：base64 + md5（原始字节）；上限 2MB。"""
        if len(png) > 2 * 1024 * 1024:
            LOG.warning("图片过大（%d 字节），跳过机器人图片推送", len(png))
            return False
        try:
            r = httpx.post(self.webhook, json={
                "msgtype": "image",
                "image": {"base64": base64.b64encode(png).decode(),
                          "md5": hashlib.md5(png).hexdigest()}}, timeout=20)
            j = r.json() if r.headers.get("content-type", "") \
                .startswith("application/json") else {}
            if j.get("errcode") != 0:
                LOG.error("企业微信机器人图片推送失败：%s", j)
                return False
            return True
        except Exception as e:
            LOG.error("企业微信机器人图片推送异常：%s", e)
            return False

    def push_price_change(self, watch: dict, old_low, new_low,
                          flights: list, prev: list = None) -> bool:
        """按配置的格式推送：card=图片（带航司 logo），其余走长文本。

        图片消息是唯一在企业微信与个人微信都支持的类型；图片渲染失败
        （缺 Pillow / 中文字体）时退回纯文本。
        """
        if self.msg_type != "card":
            return self.send(
                self.price_change(watch, old_low, new_low, flights, prev))
        if self.mock:
            LOG.info("[mock 通知] 图片消息（不实际渲染）")
            return True
        if not self.app_ready and not self.webhook:
            LOG.warning("未配置通知渠道，跳过推送")
            return False
        png = self._build_image(watch, old_low, new_low, flights, prev)
        if png:
            ok = True
            if self.app_ready:
                ok = self._send_app_image(png) and ok
            if self.webhook:
                ok = self._send_webhook_image(png) and ok
            if ok:
                return True
            LOG.warning("图片推送失败，回退纯文本重试")
        else:
            LOG.warning("图片渲染不可用（缺 Pillow/字体），回退纯文本")
        return self.send(
            self.price_change(watch, old_low, new_low, flights, prev))

    def _build_image(self, watch: dict, old_low, new_low, flights: list,
                     prev: list):
        """渲染价目表图片；返回 PNG 字节，失败返回 None。"""
        try:
            plat = str(watch.get("platform", "ctrip")).lower()
            label, basis = _PLAT.get(plat, ("携程", "含税"))
            exact, bycode, bygroup = prev_index(prev)
            top = sorted(flights, key=lambda f: f["price"])
            disp = []
            for f in top:
                old = old_price(f, exact, bycode, bygroup)
                tag = ""
                if old is None:
                    if prev:
                        tag = "新"  # 图片字体不含 emoji，用汉字替代
                elif f["price"] < old:
                    tag = f"↓{int(old - f['price'])}"
                elif f["price"] > old:
                    tag = f"↑{int(f['price'] - old)}"
                if prev and not tag:
                    continue  # 只列有变化的航班
                disp.append((f, tag))
            changed = sum(1 for _, t in disp if t)
            if prev and not disp:
                disp = [(f, "") for f in top[:6]]
            if old_low is None:
                head = f"开始监控 · 当前最低价 ¥{new_low} · 共 {len(top)} 班"
            else:
                diff = new_low - int(old_low)
                arrow = (f"↓{-diff}" if diff < 0
                         else f"↑{diff}" if diff > 0 else "持平")
                head = (f"最低价 ¥{int(old_low)} → ¥{new_low}（{arrow}）· "
                        f"共 {len(top)} 班"
                        + (f"，{changed} 班有变化" if changed else ""))
            rows = [(f["code"], f.get("airline", ""),
                     _ap(f.get("dep_ap")), f["dep"],
                     _ap(f.get("arr_ap")), f["arr"],
                     f["price"], tag, f.get("cabin", ""))
                    for f, tag in disp]
            route = (f"{_city(watch['from_code'])}→"
                     f"{_city(watch['to_code'])}")
            return render_price_image(
                route, str(watch.get("dep_date", "")), label, basis,
                head, rows)
        except Exception as e:
            LOG.error("生成价格图片失败：%s", e)
            return None


def _ap(name: str) -> str:
    """机场名精简：'浦东国际机场T2' → '浦东T2'，'金湾机场' → '金湾'。"""
    s = str(name or "").strip()
    for junk in ("国际机场", "机场"):
        s = s.replace(junk, "")
    return s.strip() or "?"


def time_str() -> str:
    import datetime
    return datetime.datetime.now().strftime("%m-%d %H:%M")
