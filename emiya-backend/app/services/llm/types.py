# -*- coding: utf-8 -*-
"""`LlmConfig` —— 一次 LLM 调用真正生效的配置快照。

**安全约束（硬红线）**：`api_key` 字段带 `repr=False`。dataclass 默认 `repr` 会把所有字段
拼进字符串，任何一句 `logger.info("cfg=%s", cfg)` 或异常回溯都会把明文 Key 落进日志文件。
改这个类时务必保持 `repr=False`，并用 `masked_key` / `describe()` 打日志。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.services.llm.providers import PREFILL_NONE, REASONING_NONE, REASONING_THINKING_TYPE

# 配置来源，仅用于日志/诊断与前端「当前生效配置」回显。
SOURCE_PROFILE = "profile"
SOURCE_ENV = "env"


def mask_key(api_key: str | None) -> str:
    """把 API Key 压成可安全外泄的掩码：`sk-ant…7f3a`。

    规则：保留前 3 位与后 4 位，中间一律省略；长度不足 8 位时整串打码
    （短 Key 保留任何片段都可能泄露有效信息）。空 Key 回 ""。
    """
    key = (api_key or "").strip()
    if not key:
        return ""
    if len(key) < 8:
        return "*" * len(key)
    return f"{key[:3]}…{key[-4:]}"


@dataclass(frozen=True)
class LlmConfig:
    """解析后的生效配置。不可变——绑定进 ContextVar 后被并发协程共享。"""

    provider: str
    base_url: str
    # repr=False：绝不能进日志 / 异常回溯，见模块 docstring。
    api_key: str = field(repr=False)
    model: str
    timeout: float
    supports_tools: bool
    prefill_style: str
    # 思维链 effort 的请求风格（ADR-8）。默认 none = 只收思考、不发 effort 参数，
    # 这样存量代码里手搓 LlmConfig 的地方（测试 / 连通性探测）行为完全不变。
    reasoning_style: str = REASONING_NONE
    source: str = SOURCE_ENV
    profile_id: str | None = None
    profile_name: str | None = None
    # 主聊天调用的采样默认层（None = 不下发该参数，由对话 chat_config / 全局 settings 决定）。
    # 只作用于 chat_service 的主回复调用；情绪 / 摘要 / 记忆 / 契约等内部调用保留各自
    # 的任务专用温度，不受这里影响（ADR-7 决策 3）。
    temperature: float | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    max_tokens: int | None = None

    @property
    def supports_prefill(self) -> bool:
        return self.prefill_style != PREFILL_NONE

    @property
    def supports_reasoning(self) -> bool:
        """能不能**请求**思考。接收思考与这一位无关（见 `llm.providers` docstring）。"""
        return self.reasoning_style != REASONING_NONE

    @property
    def supports_reasoning_effort(self) -> bool:
        """能不能调思考的深浅档位（GLM / Kimi 只能开关，故为 False）。"""
        return self.reasoning_style not in (REASONING_NONE, REASONING_THINKING_TYPE)

    @property
    def masked_key(self) -> str:
        return mask_key(self.api_key)

    @property
    def has_key(self) -> bool:
        return bool((self.api_key or "").strip())

    def describe(self) -> str:
        """日志用的一行描述——**只含非敏感字段**。"""
        who = self.profile_name or self.source
        return (
            f"provider={self.provider} model={self.model} "
            f"base_url={self.base_url} source={self.source} profile={who}"
        )
