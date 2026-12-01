"""页面访问鉴权：多用户，账户存 SQLite（store.users）。

首个管理员由环境变量引导：USER / PASSWORD（未设置默认 admin/admin），
仅当用户表为空时创建；之后账户管理走页面（管理员新建用户）。

会话：签名 cookie，30 天有效，服务端无状态。
  - 签名密钥持久化在 data/secret.key（容器重建不掉登录态）
  - token 格式：base64(uid:username:exp).hmac_sha256_hex
"""
import base64
import hashlib
import hmac
import logging
import os
import secrets
import time

import store

LOG = logging.getLogger("auth")

COOKIE = "cw_session"
MAX_AGE = 60 * 60 * 24 * 30  # 30 天
SECRET_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "data", "secret.key")

BOOT_USER = os.environ.get("USER") or "admin"
BOOT_PASS = os.environ.get("PASSWORD") or "admin"


def _load_or_create_secret() -> bytes:
    try:
        os.makedirs(os.path.dirname(SECRET_PATH), exist_ok=True)
        if os.path.exists(SECRET_PATH):
            with open(SECRET_PATH, "rb") as f:
                data = f.read().strip()
            if len(data) >= 32:
                return data
    except OSError as e:
        LOG.warning("读取 secret.key 失败：%s，将重新生成", e)
    key = secrets.token_bytes(32)
    try:
        with open(SECRET_PATH, "wb") as f:
            f.write(key)
        os.chmod(SECRET_PATH, 0o600)
    except OSError as e:
        LOG.warning("写入 secret.key 失败：%s，仅当前进程有效", e)
    return key


SECRET = _load_or_create_secret()


def login(username: str, password: str):
    """校验口令，成功返回用户 dict，失败 None。"""
    u = store.get_user_by_name(str(username or "").strip())
    if not u:
        # 不存在的用户也跑一次散列，抹平响应时间差
        store.verify_password(password or "", store.hash_password("x"))
        return None
    if not store.verify_password(str(password or ""), u["pw_hash"]):
        return None
    return u


def make_token(user: dict) -> str:
    exp = int(time.time()) + MAX_AGE
    raw = f"{user['id']}:{user['username']}:{exp}"
    payload = base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()
    sig = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify(token: str):
    """校验 cookie token，返回数据库里的最新用户 dict；无效 None。"""
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expected = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        padded = payload + "=" * (-len(payload) % 4)
        uid_str, _name, exp_str = base64.urlsafe_b64decode(
            padded).decode().split(":")
        if int(exp_str) <= time.time():
            return None
    except Exception:
        return None
    return store.get_user(int(uid_str))
