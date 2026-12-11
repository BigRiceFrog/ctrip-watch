"""QQ 开放平台 Webhook 回调：Ed25519 签名校验 + 事件解析。

官方算法：BotSecret 重复到 32 字节作为 Ed25519 seed；
回调验证签名 = sign(event_ts + plain_token)；
事件推送签名 = sign(X-Signature-Timestamp + 原始 body)。
"""
import binascii
import json
import logging

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

LOG = logging.getLogger("qq_callback")


def _key(secret: str) -> Ed25519PrivateKey:
    """按官方 Go 示例：secret 重复至 32 字节后截取，生成私钥。"""
    seed = str(secret or "").encode("utf-8")
    while len(seed) < 32:
        seed += seed
    return Ed25519PrivateKey.from_private_bytes(seed[:32])


def validation_response(secret: str, body: bytes) -> dict | None:
    """回调地址验证（op=13）：返回 plain_token + signature。"""
    try:
        payload = json.loads(body)
        d = payload.get("d") or {}
        token = str(d.get("plain_token") or "")
        ts = str(d.get("event_ts") or "")
        if not token or not ts:
            return None
        sig = _key(secret).sign((ts + token).encode("utf-8")).hex()
        return {"plain_token": token, "signature": sig}
    except Exception as e:
        LOG.error("QQ 回调验证失败：%s", e)
        return None


def verify_event(secret: str, body: bytes, signature: str,
                 timestamp: str) -> bool:
    """校验事件推送签名：X-Signature-Timestamp + 原始 HTTP body。"""
    if not signature or not timestamp:
        return False
    try:
        sig = binascii.unhexlify(signature)
    except (binascii.Error, ValueError):
        return False
    if len(sig) != 64:
        return False
    try:
        msg = timestamp.encode("utf-8") + body
        _key(secret).public_key().verify(sig, msg)
        return True
    except (InvalidSignature, ValueError, TypeError) as e:
        LOG.warning("QQ 回调签名校验失败：%s", e)
        return False


def extract_openids(payload: dict) -> tuple:
    """从事件体里提取 (group_openid, user_openid)，兼容不同事件包装。

    GROUP_AT_MESSAGE_CREATE / GROUP_MESSAGE_CREATE 的事件体在 d 里；
    C2C_MESSAGE_CREATE 的用户 openid 在 d.author.user_openid。
    做成递归查找，避免官方调整包装层级后取不到。
    """
    group = user = ""

    def walk(obj):
        nonlocal group, user
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "group_openid" and isinstance(v, str) and not group:
                    group = v
                elif k == "user_openid" and isinstance(v, str) and not user:
                    user = v
                elif k == "member_openid" and isinstance(v, str) and not user:
                    # 群事件里的 author.member_openid 是群成员 openid，
                    # 不能当私聊 openid 用，这里忽略。
                    pass
                walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(payload)
    return group, user
