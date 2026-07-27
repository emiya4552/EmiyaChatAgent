# -*- coding: utf-8 -*-
"""把「用户 + 对话」解析成一份生效的 `LlmConfig`。

继承链与 ADR-3/4 的配置系统保持一致：

    对话 chat_config.llm_profile_id  >  账户默认 profile（is_default）  >  环境变量全局配置

任一层解析不出可用配置就往下掉，最终一定能拿到 `env_llm_config()`——所以未配置的用户、
存量部署、以及「profile 被删了但对话还指着它」这类脏数据，行为都退回改造前的样子。
"""
from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.llm_profile import LlmProfile
from app.services.llm.context import env_llm_config
from app.services.llm.crypto import decrypt_api_key
from app.services.llm.errors import LlmConfigError
from app.services.llm.providers import get_provider_spec
from app.services.llm.types import SOURCE_PROFILE, LlmConfig

logger = logging.getLogger(__name__)

# 对话覆盖键：存在 chat_config 里，null / 缺失 = 继承账户默认。
CHAT_CONFIG_PROFILE_KEY = "llm_profile_id"


def config_from_profile(profile: LlmProfile) -> LlmConfig:
    """`LlmProfile` 行 → `LlmConfig`（解密 Key，能力位按 provider + 覆盖计算）。"""
    spec = get_provider_spec(profile.provider)
    supports_tools = (
        spec.supports_tools
        if profile.supports_tools_override is None
        else bool(profile.supports_tools_override)
    )
    return LlmConfig(
        provider=profile.provider,
        base_url=(profile.base_url or "").rstrip("/"),
        api_key=decrypt_api_key(profile.api_key_encrypted),
        model=profile.model or "",
        timeout=float(profile.timeout_seconds),
        supports_tools=supports_tools,
        prefill_style=spec.prefill_style,
        reasoning_style=spec.reasoning_style,
        source=SOURCE_PROFILE,
        profile_id=str(profile.id),
        profile_name=profile.name,
        temperature=profile.temperature,
        top_p=profile.top_p,
        frequency_penalty=profile.frequency_penalty,
        presence_penalty=profile.presence_penalty,
        max_tokens=profile.max_tokens,
    )


async def get_profile(
    db: AsyncSession, user_id: UUID, profile_id: UUID
) -> LlmProfile | None:
    """按 id 取 profile，并校验属主（越权直接当不存在处理）。"""
    return await db.scalar(
        select(LlmProfile).where(
            LlmProfile.id == profile_id, LlmProfile.user_id == user_id
        )
    )


async def get_default_profile(db: AsyncSession, user_id: UUID) -> LlmProfile | None:
    return await db.scalar(
        select(LlmProfile).where(
            LlmProfile.user_id == user_id, LlmProfile.is_default.is_(True)
        )
    )


def _parse_profile_id(raw) -> UUID | None:
    if not raw:
        return None
    try:
        return UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        return None


async def resolve_llm_config(
    db: AsyncSession,
    user_id: UUID,
    chat_config: dict | None = None,
) -> LlmConfig:
    """解析生效配置。**永不抛异常**——任何一层出问题都退回环境变量全局配置。

    这里之所以吞掉解密失败：聊天主流程不该因为「某条 profile 的密文坏了」整个 500。
    用户在设置页保存 / 测试连接时会拿到明确的 `LlmConfigError`（那条路径不吞），
    这里只负责让对话继续能跑。
    """
    override_id = _parse_profile_id((chat_config or {}).get(CHAT_CONFIG_PROFILE_KEY))

    profile: LlmProfile | None = None
    if override_id is not None:
        profile = await get_profile(db, user_id, override_id)
        if profile is None:
            logger.warning(
                "[核心] 对话指定的 LLM 配置 %s 不存在或不属于用户 %s，回退账户默认",
                override_id, user_id,
            )
    if profile is None:
        profile = await get_default_profile(db, user_id)
    if profile is None:
        return env_llm_config()

    try:
        cfg = config_from_profile(profile)
    except LlmConfigError as exc:
        logger.error(
            "[核心] LLM 配置 %s（%s）不可用，本次回退全局环境变量配置：%s",
            profile.id, profile.name, exc.message,
        )
        return env_llm_config()

    if not cfg.has_key:
        logger.warning(
            "[核心] LLM 配置 %s（%s）未填 API Key，本次回退全局环境变量配置",
            profile.id, profile.name,
        )
        return env_llm_config()
    return cfg
