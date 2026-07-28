# -*- coding: utf-8 -*-
"""会话级 Reasoning 配置装配边界。

纯标签推断与配置合并留在 :mod:`app.services.reasoning`；本模块只负责读取当前会话生效的
RegexPreset，以及在其无法推断时读取 persona 原始角色卡作为兜底。这样聊天、编辑、Continue
共享同一个 I/O 入口，且不把数据库依赖塞进 ADR-8 的纯逻辑模块。
"""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.persona import Persona
from app.services.reasoning import (
    ReasoningConfig,
    infer_reasoning_tags,
    resolve_reasoning_config,
)
from app.services.regex_preset_service import get_effective_reply_scripts


def card_regex_scripts(card_data: dict | None) -> list[dict]:
    """从 v2/v3 原始 ``Persona.card_data`` 安全取出 ``extensions.regex_scripts``。"""
    if not isinstance(card_data, dict):
        return []
    data = card_data.get("data", card_data)
    if not isinstance(data, dict):
        return []
    extensions = data.get("extensions") or {}
    if not isinstance(extensions, dict):
        return []
    scripts = extensions.get("regex_scripts") or []
    return [script for script in scripts if isinstance(script, dict)] if isinstance(scripts, list) else []


async def resolve_conversation_reasoning_config(
    db: AsyncSession,
    conv,
    account_config: dict | None,
    reasoning_scripts: list[dict] | None = None,
) -> ReasoningConfig:
    """解析一轮对话生效配置：会话 > 当前卡标签 > 账户 > 全局。"""
    scripts = (
        reasoning_scripts
        if reasoning_scripts is not None
        else await get_conversation_reasoning_scripts(db, conv)
    )
    persona_tags = infer_reasoning_tags(scripts)
    if persona_tags is None:
        # 显式 RegexPreset 可能只含别的清洗脚本；卡原始剥离规则仍是标签属性，继续兜底。
        persona = await db.get(Persona, conv.persona_id)
        if persona is not None:
            persona_tags = infer_reasoning_tags(card_regex_scripts(persona.card_data))

    return resolve_reasoning_config(
        account_config,
        conv.chat_config,
        persona_tags=persona_tags,
    )


async def get_conversation_reasoning_scripts(db: AsyncSession, conv) -> list[dict]:
    """返回当前对话用于 reasoning 的脚本，生效 RegexPreset 优先、原始卡兜底。

    P1 的标签探针与 P4 的 display/prompt 派生必须共享同一来源，否则会出现「能切分却
    不运行卡的 reasoning 正则」的分叉。返回原始条目，placement/视图过滤留给消费方。
    """
    scripts = await get_effective_reply_scripts(db, conv)
    if scripts:
        return scripts

    persona = await db.get(Persona, conv.persona_id)
    if persona is None:
        return []
    return card_regex_scripts(persona.card_data)
