"""SQLite 存储：用户 / 每用户设置 / 关注航线 / 价格点 / 通知去抖。

多用户模型：
  - users：登录账户（pbkdf2 口令散列），is_admin 管用户
  - user_settings：每用户独立的通知与轮询配置
  - watches 带 user_id，所有查询按用户隔离
"""
import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "data", "ctrip-watch.db")

_LOCK = threading.Lock()

DEFAULT_SETTINGS = {"webhook": "", "corp_id": "", "agent_id": "",
                    "app_secret": "", "touser": "@all", "msg_type": "card",
                    "web_url": "",
                    "wecom_token": "", "wecom_aes_key": "",
                    "qq_app_id": "", "qq_app_secret": "",
                    "qq_recv_type": "group", "qq_recv_id": "",
                    "qq_last_group_openid": "", "qq_last_user_openid": "",
                    "use_webhook": 1, "use_app": 1, "use_qq": 0,
                    "min_change": 0, "mock": 0,
                    "interval_minutes": 300, "jitter_minutes": 5}


def _conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    return c


# ---------- 口令散列 ----------
def hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200000)
    return f"pbkdf2$200000${salt}${dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, iters, salt, hexhash = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(),
                                 int(iters))
        return hmac.compare_digest(dk.hex(), hexhash)
    except Exception:
        return False


# ---------- 建表 ----------
def init():
    with _LOCK, _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            pw_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_settings(
            user_id INTEGER PRIMARY KEY,
            webhook TEXT DEFAULT '',
            corp_id TEXT DEFAULT '',
            agent_id TEXT DEFAULT '',
            app_secret TEXT DEFAULT '',
            touser TEXT DEFAULT '@all',
            msg_type TEXT DEFAULT 'card',
            web_url TEXT DEFAULT '',
            qq_app_id TEXT DEFAULT '',
            qq_app_secret TEXT DEFAULT '',
            qq_recv_type TEXT DEFAULT 'group',
            qq_recv_id TEXT DEFAULT '',
            qq_last_group_openid TEXT DEFAULT '',
            qq_last_user_openid TEXT DEFAULT '',
            use_qq INTEGER DEFAULT 0,
            min_change REAL DEFAULT 0,
            mock INTEGER DEFAULT 0,
            interval_minutes INTEGER DEFAULT 300,
            jitter_minutes INTEGER DEFAULT 5,
            last_poll REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS watches(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL DEFAULT 1,
            platform TEXT NOT NULL DEFAULT 'ctrip',
            from_code TEXT NOT NULL,
            to_code TEXT NOT NULL,
            dep_date TEXT NOT NULL,
            created_at REAL NOT NULL,
            last_check REAL,
            last_low REAL,
            last_error TEXT
        );
        CREATE TABLE IF NOT EXISTS points(
            watch_id INTEGER NOT NULL,
            flight_no TEXT NOT NULL,
            dep_time TEXT,
            arr_time TEXT,
            dep_ap TEXT,
            arr_ap TEXT,
            price REAL NOT NULL,
            cabin TEXT,
            captured_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_points_w ON points(watch_id, captured_at);
        CREATE TABLE IF NOT EXISTS notify_state(
            watch_id INTEGER PRIMARY KEY,
            last_push_low REAL,
            last_push_at REAL
        );
        """)
        # 旧库迁移：watches 补 user_id 列
        cols = [r["name"] for r in c.execute("PRAGMA table_info(watches)")]
        if "user_id" not in cols:
            c.execute("ALTER TABLE watches ADD COLUMN user_id INTEGER "
                      "NOT NULL DEFAULT 1")
        if "platform" not in cols:
            c.execute("ALTER TABLE watches ADD COLUMN platform TEXT "
                      "NOT NULL DEFAULT 'ctrip'")
        # 旧库迁移：points 补到达时刻/机场，用于按「实际航班」比对价格
        pcols = [r["name"] for r in c.execute("PRAGMA table_info(points)")]
        for col in ("arr_time", "dep_ap", "arr_ap"):
            if col not in pcols:
                c.execute(f"ALTER TABLE points ADD COLUMN {col} TEXT")
        # 旧库迁移：user_settings 补企业微信自建应用通知字段
        scols = [r["name"] for r in c.execute(
            "PRAGMA table_info(user_settings)")]
        for col, ddl in (("corp_id", "TEXT DEFAULT ''"),
                         ("agent_id", "TEXT DEFAULT ''"),
                         ("app_secret", "TEXT DEFAULT ''"),
                         ("touser", "TEXT DEFAULT '@all'"),
                         ("msg_type", "TEXT DEFAULT 'card'"),
                         ("web_url", "TEXT DEFAULT ''"),
                         ("wecom_token", "TEXT DEFAULT ''"),
                         ("wecom_aes_key", "TEXT DEFAULT ''"),
                         ("use_webhook", "INTEGER DEFAULT 1"),
                         ("use_app", "INTEGER DEFAULT 1"),
                         ("qq_app_id", "TEXT DEFAULT ''"),
                         ("qq_app_secret", "TEXT DEFAULT ''"),
                         ("qq_recv_type", "TEXT DEFAULT 'group'"),
                         ("qq_recv_id", "TEXT DEFAULT ''"),
                         ("qq_last_group_openid", "TEXT DEFAULT ''"),
                         ("qq_last_user_openid", "TEXT DEFAULT ''"),
                         ("use_qq", "INTEGER DEFAULT 0")):
            if col not in scols:
                c.execute(
                    f"ALTER TABLE user_settings ADD COLUMN {col} {ddl}")
                # 一次性迁移：本次升级才加入 card 格式，历史 msg_type='text'
                # 是当时的唯一默认值而非用户主动选择，统一升级为卡片；
                # 之后用户再主动选 text 不会再被覆盖
                if col == "web_url":
                    c.execute("UPDATE user_settings SET msg_type='card' "
                              "WHERE msg_type='text'")


def bootstrap_admin(username: str, password: str):
    """users 表为空时创建首个管理员（env USER/PASSWORD 引导）。"""
    with _LOCK, _conn() as c:
        n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        if n:
            return
        cur = c.execute(
            "INSERT INTO users(username,pw_hash,is_admin,created_at)"
            " VALUES(?,?,1,?)",
            (username, hash_password(password), time.time()))
        _ensure_settings(c, cur.lastrowid)
        # 旧版单用户配置迁入管理员
        try:
            import yaml
            with open(os.path.join(ROOT, "config.yaml"),
                      encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            p, ntf = cfg.get("poll") or {}, cfg.get("notify") or {}
            c.execute(
                "UPDATE user_settings SET webhook=?,min_change=?,mock=?,"
                "interval_minutes=?,jitter_minutes=?,qq_app_id=?,"
                "qq_app_secret=?,qq_recv_type=?,qq_recv_id=?,use_qq=? "
                "WHERE user_id=?",
                (str(ntf.get("webhook", "") or ""),
                 float(ntf.get("min_change", 0)),
                 int(bool(ntf.get("mock", False))),
                 int(p.get("interval_minutes", 300)),
                 int(p.get("jitter_minutes", 5)),
                 str(ntf.get("qq_app_id", "") or ""),
                 str(ntf.get("qq_app_secret", "") or ""),
                 str(ntf.get("qq_recv_type", "group") or "group"),
                 str(ntf.get("qq_recv_id", "") or ""),
                 int(bool(ntf.get("use_qq", False))),
                 cur.lastrowid))
        except Exception:
            pass


# ---------- 用户 ----------
def _ensure_settings(c, uid):
    c.execute("INSERT OR IGNORE INTO user_settings(user_id) VALUES(?)",
              (uid,))


def get_user_by_name(username: str):
    with _LOCK, _conn() as c:
        r = c.execute("SELECT * FROM users WHERE username=?",
                      (username,)).fetchone()
        return dict(r) if r else None


def get_user(uid: int):
    with _LOCK, _conn() as c:
        r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return dict(r) if r else None


def list_users() -> list:
    with _LOCK, _conn() as c:
        rows = c.execute(
            "SELECT u.id,u.username,u.is_admin,u.created_at,"
            " (SELECT COUNT(*) FROM watches w WHERE w.user_id=u.id)"
            " AS watch_count FROM users u ORDER BY u.id").fetchall()
        return [dict(r) for r in rows]


def create_user(username: str, password: str, is_admin: bool = False):
    username = str(username or "").strip()
    if not username or len(username) > 32:
        raise ValueError("用户名需为 1-32 字符")
    if not password or len(password) < 4:
        raise ValueError("密码至少 4 位")
    with _LOCK, _conn() as c:
        if c.execute("SELECT 1 FROM users WHERE username=?",
                     (username,)).fetchone():
            raise ValueError(f"用户「{username}」已存在")
        cur = c.execute(
            "INSERT INTO users(username,pw_hash,is_admin,created_at)"
            " VALUES(?,?,?,?)",
            (username, hash_password(password), int(is_admin), time.time()))
        _ensure_settings(c, cur.lastrowid)
        return cur.lastrowid


def set_password(uid: int, password: str):
    if not password or len(password) < 4:
        raise ValueError("密码至少 4 位")
    with _LOCK, _conn() as c:
        c.execute("UPDATE users SET pw_hash=? WHERE id=?",
                  (hash_password(password), uid))


def delete_user(uid: int):
    """删用户并级联清理其关注、价格点、通知状态。"""
    with _LOCK, _conn() as c:
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM watches WHERE user_id=?", (uid,))]
        c.execute("DELETE FROM users WHERE id=?", (uid,))
        c.execute("DELETE FROM user_settings WHERE user_id=?", (uid,))
        if ids:
            q = ",".join("?" * len(ids))
            c.execute(f"DELETE FROM watches WHERE id IN ({q})", ids)
            c.execute(f"DELETE FROM points WHERE watch_id IN ({q})", ids)
            c.execute(f"DELETE FROM notify_state WHERE watch_id IN ({q})",
                      ids)


def admin_count() -> int:
    with _LOCK, _conn() as c:
        return c.execute("SELECT COUNT(*) n FROM users WHERE is_admin=1"
                         ).fetchone()["n"]


# ---------- 每用户设置 ----------
def get_settings(uid: int) -> dict:
    with _LOCK, _conn() as c:
        _ensure_settings(c, uid)
        r = c.execute("SELECT * FROM user_settings WHERE user_id=?",
                      (uid,)).fetchone()
        d = dict(r) if r else {}
    out = dict(DEFAULT_SETTINGS)
    for k in out:
        if d.get(k) is not None:
            out[k] = d[k]
    out["last_poll"] = d.get("last_poll", 0)
    for k in ("mock", "use_webhook", "use_app", "use_qq"):
        out[k] = bool(out[k])
    return out


def update_settings(uid: int, **kw):
    fields = {"webhook": str, "corp_id": str, "agent_id": str,
              "app_secret": str, "touser": str, "msg_type": str,
              "web_url": str,
              "wecom_token": str, "wecom_aes_key": str,
              "qq_app_id": str, "qq_app_secret": str,
              "qq_recv_type": str, "qq_recv_id": str,
              "qq_last_group_openid": str, "qq_last_user_openid": str,
              "use_webhook": int, "use_app": int, "use_qq": int,
              "min_change": float, "mock": int,
              "interval_minutes": int, "jitter_minutes": int}
    with _LOCK, _conn() as c:
        _ensure_settings(c, uid)
        for k, cast in fields.items():
            if k in kw and kw[k] is not None:
                c.execute(f"UPDATE user_settings SET {k}=? WHERE user_id=?",
                          (cast(kw[k]), uid))


def touch_poll(uid: int):
    with _LOCK, _conn() as c:
        c.execute("UPDATE user_settings SET last_poll=? WHERE user_id=?",
                  (time.time(), uid))


# ---------- 关注（按用户隔离）----------
def add_watch(user_id: int, from_code, to_code, dep_date,
              platform: str = "ctrip") -> int:
    with _LOCK, _conn() as c:
        cur = c.execute(
            "INSERT INTO watches(user_id,platform,from_code,to_code,"
            "dep_date,created_at) VALUES(?,?,?,?,?,?)",
            (user_id, platform, from_code, to_code, dep_date, time.time()))
        return cur.lastrowid


def list_watches(user_id: int) -> list:
    with _LOCK, _conn() as c:
        rows = c.execute(
            "SELECT * FROM watches WHERE user_id=? ORDER BY id DESC",
            (user_id,)).fetchall()
        return [dict(r) for r in rows]


def get_watch(wid: int, user_id: int):
    """按 id+user_id 取关注，跨用户访问返回 None。"""
    with _LOCK, _conn() as c:
        r = c.execute("SELECT * FROM watches WHERE id=? AND user_id=?",
                      (wid, user_id)).fetchone()
        return dict(r) if r else None


def delete_watch(wid: int, user_id: int):
    with _LOCK, _conn() as c:
        c.execute("DELETE FROM watches WHERE id=? AND user_id=?",
                  (wid, user_id))
        c.execute("DELETE FROM points WHERE watch_id=?", (wid,))
        c.execute("DELETE FROM notify_state WHERE watch_id=?", (wid,))


def mark_check(wid: int, err: str = ""):
    with _LOCK, _conn() as c:
        c.execute("UPDATE watches SET last_check=?, last_error=? WHERE id=?",
                  (time.time(), err or None, wid))


def save_results(wid: int, flights: list) -> float:
    """落一次查询的全部航班价，返回本次最低价（空列表返回 None）。"""
    if not flights:
        return None
    ts = time.time()
    with _LOCK, _conn() as c:
        c.executemany(
            "INSERT INTO points(watch_id,flight_no,dep_time,arr_time,"
            "dep_ap,arr_ap,price,cabin,captured_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            [(wid, f["code"], f["dep"], f.get("arr", ""),
              f.get("dep_ap", ""), f.get("arr_ap", ""),
              f["price"], f["cabin"], ts) for f in flights])
        low = min(f["price"] for f in flights)
        c.execute("UPDATE watches SET last_check=?, last_low=?, "
                  "last_error=NULL WHERE id=?", (ts, low, wid))
    return low


def latest_snapshot(wid: int) -> list:
    """最近一次查询的航班行（从 points 还原）。"""
    with _LOCK, _conn() as c:
        r = c.execute("SELECT MAX(captured_at) t FROM points "
                      "WHERE watch_id=?", (wid,)).fetchone()
        if not r or not r["t"]:
            return []
        rows = c.execute(
            "SELECT flight_no code, dep_time dep, arr_time arr, "
            "dep_ap, arr_ap, price, cabin "
            "FROM points WHERE watch_id=? AND captured_at=? "
            "ORDER BY price", (wid, r["t"])).fetchall()
        return [dict(x) for x in rows]


def history(wid: int, limit: int = 120) -> list:
    """按查询批次聚合的最低价走势：[{t, low, count}]。"""
    with _LOCK, _conn() as c:
        rows = c.execute(
            "SELECT captured_at t, MIN(price) low, COUNT(*) count "
            "FROM points WHERE watch_id=? GROUP BY captured_at "
            "ORDER BY captured_at DESC LIMIT ?", (wid, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]


def get_push_state(wid: int):
    with _LOCK, _conn() as c:
        r = c.execute("SELECT * FROM notify_state WHERE watch_id=?",
                      (wid,)).fetchone()
        return dict(r) if r else None


def set_push_state(wid: int, low: float):
    with _LOCK, _conn() as c:
        c.execute("INSERT INTO notify_state(watch_id,last_push_low,"
                  "last_push_at) VALUES(?,?,?) "
                  "ON CONFLICT(watch_id) DO UPDATE SET "
                  "last_push_low=excluded.last_push_low,"
                  "last_push_at=excluded.last_push_at",
                  (wid, low, time.time()))
