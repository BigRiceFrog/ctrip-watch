"""企业微信「接收消息」回调校验。

本项目只主动发消息，这个接口仅用于在企微后台保存「接收消息服务器配置」
时通过 URL 校验（企业可信IP 只能在该弹窗里配置）。事件消息不处理，
统一回 success。加密方式遵循企微官方 AES-256-CBC + PKCS7 协议。
"""
import base64
import hashlib
import hmac
import socket
import struct
import xml.etree.ElementTree as ET

try:
    from Crypto.Cipher import AES
except ImportError:  # 未安装 pycryptodome 时不阻塞主服务启动
    AES = None


class WeComCrypto:
    def __init__(self, token: str, encoding_aes_key: str):
        if AES is None:
            raise RuntimeError("缺少依赖 pycryptodome，请先安装")
        self.token = token
        self.key = base64.b64decode(encoding_aes_key + "=")
        if len(self.key) != 32:
            raise ValueError("EncodingAESKey 应为 43 位")
        self.iv = self.key[:16]

    def signature(self, timestamp: str, nonce: str, encrypt: str) -> str:
        parts = sorted([self.token, str(timestamp), str(nonce), encrypt])
        return hashlib.sha1("".join(parts).encode()).hexdigest()

    def verify(self, msg_signature: str, timestamp: str, nonce: str,
               encrypt: str) -> bool:
        return hmac.compare_digest(self.signature(timestamp, nonce, encrypt),
                                   msg_signature or "")

    def decrypt(self, encrypt_b64: str) -> tuple:
        cipher = AES.new(self.key, AES.MODE_CBC, self.iv)
        raw = cipher.decrypt(base64.b64decode(encrypt_b64))
        pad = raw[-1]
        raw = raw[:-pad] if 1 <= pad <= 32 else raw
        msg_len = socket.ntohl(struct.unpack("I", raw[16:20])[0])
        msg = raw[20:20 + msg_len].decode("utf-8")
        receive_id = raw[20 + msg_len:].decode("utf-8")
        return msg, receive_id


def parse_encrypt(xml_text: str) -> str:
    """从回调 XML 里取 <Encrypt> 密文，取不到返回空串。"""
    try:
        node = ET.fromstring(xml_text).find("Encrypt")
        return (node.text or "") if node is not None else ""
    except Exception:
        return ""
