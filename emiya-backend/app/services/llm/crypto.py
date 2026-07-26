# -*- coding: utf-8 -*-
"""API Key 应用层对称加密（Fernet / AES-128-CBC + HMAC）。

选型理由：`cryptography` 已经是依赖树里的既有包（`python-jose[cryptography]` 带进来的），
Fernet 自带版本号 + 时间戳 + HMAC 完整性校验，比自己拼 AES 少踩坑，且不引入新依赖、
不需要外部 KMS——与本项目「单机 Docker Compose 部署」的现实相称。

**密钥来源**（`_secret_material()`）：

1. `LLM_SECRET_KEY`（env）——生产应显式设置。可以是 Fernet 的 44 字符 base64 密钥，
   也可以是任意长口令（内部 HKDF 派生）。
2. 未设置时从 `JWT_SECRET_KEY` 派生。`JWT_SECRET_KEY` 本来就是必填且必须稳定的
   （它一变全站会话失效），所以派生值同样稳定，开发环境零配置即可用。

⚠️ 换 `LLM_SECRET_KEY`（或在没设它的情况下换 `JWT_SECRET_KEY`）会让**已存的密文解不开**，
表现为用户的 profile 提示「API Key 解密失败，请重新填写」。这是有意的显式失败，
不是静默回退——静默回退成空 Key 只会让用户对着「401」抓瞎。
"""
from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings
from app.services.llm.errors import LlmConfigError

logger = logging.getLogger(__name__)

_fernet_cache: tuple[str, Fernet] | None = None
_derivation_warned = False

# HKDF-ish 的固定 salt/info：只要输入密钥不变，派生出的加密密钥就稳定。
_DERIVE_INFO = b"emiya.llm.api_key.v1"


def _secret_material() -> str:
    explicit = (settings.LLM_SECRET_KEY or "").strip()
    if explicit:
        return explicit

    global _derivation_warned
    if not _derivation_warned:
        _derivation_warned = True
        logger.info(
            "[核心] 未设置 LLM_SECRET_KEY，LLM API Key 的加密密钥由 JWT_SECRET_KEY 派生。"
            "生产环境建议显式配置 LLM_SECRET_KEY（换 JWT_SECRET_KEY 会导致已存密钥解不开）。"
        )
    return settings.JWT_SECRET_KEY


def _build_fernet(material: str) -> Fernet:
    """把任意口令收敛成 Fernet 需要的 32 字节 urlsafe-base64 密钥。"""
    raw = material.encode("utf-8")
    # 已经是标准 Fernet 密钥就直接用，避免多一层派生导致的密钥漂移。
    try:
        if len(raw) == 44 and len(base64.urlsafe_b64decode(raw)) == 32:
            return Fernet(raw)
    except Exception:
        pass
    digest = hashlib.sha256(_DERIVE_INFO + raw).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _fernet() -> Fernet:
    global _fernet_cache
    material = _secret_material()
    if _fernet_cache is None or _fernet_cache[0] != material:
        _fernet_cache = (material, _build_fernet(material))
    return _fernet_cache[1]


def encrypt_api_key(plaintext: str) -> str:
    """加密 API Key。空串 → 空串（表示「该 profile 没配 Key」）。"""
    value = (plaintext or "").strip()
    if not value:
        return ""
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_api_key(ciphertext: str | None) -> str:
    """解密 API Key。空 → 空；密文损坏 / 密钥换过 → `LlmConfigError`（显式失败）。"""
    token = (ciphertext or "").strip()
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise LlmConfigError(
            "API Key 解密失败（加密密钥可能已更换），请在设置里重新填写 API Key"
        ) from exc
