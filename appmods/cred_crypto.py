# -*- coding: utf-8 -*-
"""轻量可逆加密（零依赖，标准库实现），用于本地存储查询账号/密码。

方案：HMAC-SHA256 派生密钥流 + XOR + 随机 12 字节盐 + base64。
密钥来自环境变量 COC_WEB_SECRET（服务器已有），不硬编码真实密钥。
注意：这不是军用级加密，但足以避免密码在数据库里明文可见。
"""
import os
import base64
import hmac
import hashlib


def _key():
    secret = os.environ.get("COC_WEB_SECRET", "") or "coc-local-dev-key-change-me"
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _keystream(nonce, length):
    """用 HMAC(key, nonce + counter) 生成 length 字节密钥流。"""
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hmac.new(_key(), nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def encrypt(plain):
    """加密字符串，返回 base64 串（含盐）；空串原样返回。"""
    if plain is None:
        return ""
    plain = str(plain)
    if plain == "":
        return ""
    nonce = os.urandom(12)
    data = plain.encode("utf-8")
    ks = _keystream(nonce, len(data))
    cipher = bytes(a ^ b for a, b in zip(data, ks))
    return base64.b64encode(nonce + cipher).decode("ascii")


def decrypt(token):
    """解密 encrypt() 的产物；任何异常返回空串（不泄露）。"""
    if not token:
        return ""
    try:
        raw = base64.b64decode(token)
        nonce, cipher = raw[:12], raw[12:]
        ks = _keystream(nonce, len(cipher))
        plain = bytes(a ^ b for a, b in zip(cipher, ks))
        return plain.decode("utf-8")
    except Exception:
        return ""
