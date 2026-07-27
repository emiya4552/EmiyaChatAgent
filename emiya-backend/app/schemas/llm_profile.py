# -*- coding: utf-8 -*-
"""LLM 供应商配置的请求/响应模型（ADR-7）。

**响应模型里没有任何字段能回显明文或密文 API Key** —— 只有 `has_key` + `masked_key`。
这是有意的：一旦某个响应模型多出 `api_key` 字段，整套加密存储就白做了。
"""
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class LlmProfileResponse(BaseModel):
    """一条 LLM 配置的对外表示。**绝不含 Key 明文 / 密文。**"""

    id: UUID
    name: str
    provider: str
    base_url: str
    model: str
    timeout_seconds: float
    is_default: bool
    # 是否填过 Key + 掩码（`sk-…7f3a`），供 UI 显示「已配置」而不必回显真值。
    has_key: bool
    masked_key: str
    # 本条配置最终生效的能力位（已合并 provider 默认与用户覆盖）。
    supports_tools: bool
    supports_prefill: bool
    # ADR-8：能不能**请求**思考 / 调深浅档位。接收思考无条件，与这两位无关。
    supports_reasoning: bool = False
    supports_reasoning_effort: bool = False
    # 用户显式覆盖值；None = 跟随 provider 默认。
    supports_tools_override: bool | None = None
    temperature: float | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    max_tokens: int | None = None
    created_at: datetime
    updated_at: datetime


class LlmProfileCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    provider: str = Field(..., min_length=1, max_length=32)
    # 留空时用 provider 预设的 base_url（custom 没有预设，必须自己填）。
    base_url: str | None = Field(None, max_length=2000)
    api_key: str | None = Field(None, max_length=512, description="明文 Key，加密后落库，永不回显")
    model: str = Field(..., min_length=1, max_length=128)
    timeout_seconds: float | None = Field(None, gt=0)
    is_default: bool = False
    supports_tools_override: bool | None = None
    temperature: float | None = Field(None, ge=0, le=2)
    top_p: float | None = Field(None, ge=0, le=1)
    frequency_penalty: float | None = Field(None, ge=-2, le=2)
    presence_penalty: float | None = Field(None, ge=-2, le=2)
    max_tokens: int | None = Field(None, ge=1, le=1_000_000)


class LlmProfileUpdateRequest(BaseModel):
    """PATCH 语义：只有显式给出的字段才改。

    `api_key` 的三态很关键：
    - 不传（缺字段）→ 保持原 Key 不动（用户改模型名时不用重填 Key）。
    - 传空字符串    → 清空 Key。
    - 传新值        → 换 Key。
    """

    name: str | None = Field(None, min_length=1, max_length=64)
    provider: str | None = Field(None, min_length=1, max_length=32)
    base_url: str | None = Field(None, max_length=2000)
    api_key: str | None = Field(None, max_length=512)
    model: str | None = Field(None, min_length=1, max_length=128)
    timeout_seconds: float | None = Field(None, gt=0)
    is_default: bool | None = None
    supports_tools_override: bool | None = None
    temperature: float | None = Field(None, ge=0, le=2)
    top_p: float | None = Field(None, ge=0, le=1)
    frequency_penalty: float | None = Field(None, ge=-2, le=2)
    presence_penalty: float | None = Field(None, ge=-2, le=2)
    max_tokens: int | None = Field(None, ge=1, le=1_000_000)


class LlmProviderOption(BaseModel):
    """供 UI 渲染供应商下拉：预设 base_url + 能力位 + 模型名示例。"""

    id: str
    label: str
    default_base_url: str
    supports_tools: bool
    supports_prefill: bool
    # ADR-8：能不能**请求**思考 / 调深浅档位（UI 据此禁用 effort 下拉）。
    supports_reasoning: bool = False
    supports_reasoning_effort: bool = False
    example_models: list[str]


class LlmConnectionTestRequest(BaseModel):
    """连通性测试。

    两种用法：
    - 给 `profile_id`：测已存的配置（Key 从库里取，前端不用回传）。
    - 给完整字段：测「还没保存」的草稿。此时 `api_key` 可留空表示
      「沿用 `profile_id` 那条已存的 Key」——用户改 base_url 时不必重输 Key。
    """

    profile_id: UUID | None = None
    provider: str | None = None
    base_url: str | None = Field(None, max_length=2000)
    api_key: str | None = Field(None, max_length=512)
    model: str | None = Field(None, max_length=128)
    timeout_seconds: float | None = Field(None, gt=0)
    supports_tools_override: bool | None = None


class LlmConnectionTestResponse(BaseModel):
    ok: bool
    # 失败原因（可读中文）；成功时为空。
    error: str | None = None
    # 失败分类：auth / not_found / rate_limit / connect / timeout / upstream / config
    error_kind: str | None = None
    # 成功时回模型实际吐出的一小段文本，作为「真的通了」的实证。
    sample: str | None = None
    latency_ms: int | None = None
    provider: str | None = None
    model: str | None = None
