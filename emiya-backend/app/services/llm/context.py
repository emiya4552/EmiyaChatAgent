# -*- coding: utf-8 -*-
"""生效 LLM 配置的传播：ContextVar + 环境变量兜底。

**为什么是 ContextVar 而不是逐层透传参数**（ADR-7 决策 5）：
`llm_service` 的 4 个入口被 10 个模块约 12 处调用，其中记忆抽取、输出契约修复、MVU
update pass 等都在调用链深处，根本不持有 `user_id`。要把 `cfg` 透传下去等于重写这 10 个
模块，与「本任务是在 llm_service 下方换发动机、不重写上层」的硬约束直接冲突。

用法：在**会触发 LLM 的 API 入口**处 `async with llm_config_scope(cfg):`，包住整段业务。
`asyncio.create_task` 会复制当前 Context，所以聊天里 fire-and-forget 的后台摘要 / 记忆抽取
任务会自动继承同一份配置。

没绑定时回退 `env_llm_config()` —— 即老的全局 `DEEPSEEK_*`，存量部署与未配置用户零影响。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from app.config import settings
from app.services.llm.providers import get_provider_spec
from app.services.llm.types import SOURCE_ENV, LlmConfig

_current_config: ContextVar[LlmConfig | None] = ContextVar(
    "emiya_llm_config", default=None
)


def env_llm_config() -> LlmConfig:
    """环境变量兜底配置（老的全局 `DEEPSEEK_*`）。

    能力位固定按 deepseek spec 取：现状代码无论 `DEEPSEEK_BASE_URL` 指向哪，都会走
    `/beta` 前缀补全 + tool calling。照搬这一行为，保证「未配置用户行为完全不变」。
    """
    spec = get_provider_spec("deepseek")
    return LlmConfig(
        provider=spec.id,
        base_url=(settings.DEEPSEEK_BASE_URL or "").rstrip("/"),
        api_key=settings.DEEPSEEK_API_KEY or "",
        model=settings.DEEPSEEK_MODEL or "",
        timeout=float(settings.DEEPSEEK_TIMEOUT),
        supports_tools=spec.supports_tools,
        prefill_style=spec.prefill_style,
        reasoning_style=spec.reasoning_style,
        source=SOURCE_ENV,
    )


def current_llm_config() -> LlmConfig:
    """当前上下文生效的配置；未绑定则回退环境变量全局配置。"""
    cfg = _current_config.get()
    return cfg if cfg is not None else env_llm_config()


def bind_llm_config(cfg: LlmConfig):
    """把配置绑到当前 Context，返回 token（调用方负责 reset）。"""
    return _current_config.set(cfg)


def reset_llm_config(token) -> None:
    _current_config.reset(token)


@contextmanager
def llm_config_scope(cfg: LlmConfig | None) -> Iterator[LlmConfig]:
    """作用域绑定。`cfg=None` 表示不覆盖（沿用外层 / 环境变量）。"""
    if cfg is None:
        yield current_llm_config()
        return
    token = _current_config.set(cfg)
    try:
        yield cfg
    finally:
        _current_config.reset(token)
