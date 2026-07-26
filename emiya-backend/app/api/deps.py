# -*- coding: utf-8 -*-
"""跨路由复用的 FastAPI 依赖。"""
import logging

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user
from app.database import get_db
from app.models.user import User
from app.services.llm.context import bind_llm_config
from app.services.llm.resolver import resolve_llm_config
from app.services.llm.types import LlmConfig

logger = logging.getLogger(__name__)


async def bind_account_llm_config(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> LlmConfig:
    """把当前用户的**账户默认** LLM 配置绑进请求 Context（ADR-7 决策 5）。

    给「会触发 LLM 但没有对话上下文」的端点用：世界书 / 角色卡导入时的输出契约识别。
    聊天与 MVU generateRaw 有对话，走 `resolve_llm_config(..., conversation.chat_config)`
    自己绑，能吃到会话级覆盖，不用这个依赖。

    可行性依据：FastAPI 的依赖与端点跑在**同一个 task** 里，故依赖里 `ContextVar.set()`
    对端点可见；`asyncio.create_task` 复制 Context，后台任务同样继承。
    （回归测试：`tests/test_llm_provider.py::test_dependency_binds_config_for_endpoint`）

    没配 profile 的用户会拿到环境变量兜底配置，行为与改造前一致。
    """
    cfg = await resolve_llm_config(db, current_user.id)
    bind_llm_config(cfg)
    return cfg
