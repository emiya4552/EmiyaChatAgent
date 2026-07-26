# -*- coding: utf-8 -*-
"""供应商注册表：base_url 预设 + 能力位。

**内部只有一套协议：OpenAI 兼容 Chat Completions**（ADR-7 决策 A）。Claude / Gemini /
Qwen / GLM 都走各自的 OpenAI 兼容端点，因此本表的每一项只需回答三个问题：

1. `default_base_url` —— UI 里选中该供应商时预填什么（用户仍可改）。
2. `supports_tools`   —— 能不能用 function calling（MVU double_ai 更新依赖它）。
3. `prefill_style`    —— 能不能让模型「从给定前缀续写」（输出契约尾部补全依赖它）。

⚠️ **能力位一律保守**：只有确有依据的才标 True。标错 True 会让用户撞到静默失败；
标 False 最多是走一次降级路径（见 `llm_service` 的两条降级），代价小得多。
prefill 目前只有 DeepSeek 是 True —— 那是现状代码已在生产跑通的唯一一家。
"""
from __future__ import annotations

from dataclasses import dataclass

# prefill（让模型从给定前缀往下写）的实现风格。
#   "none"          —— 不支持，调用方走指令式续写降级。
#   "deepseek_beta" —— DeepSeek Chat Prefix Completion：base_url 换 /beta，
#                      messages 末尾追加 {"role":"assistant","prefix":True}。
PREFILL_NONE = "none"
PREFILL_DEEPSEEK_BETA = "deepseek_beta"


@dataclass(frozen=True)
class ProviderSpec:
    """一个已知供应商的静态元数据。"""

    id: str
    label: str
    # 空串表示「无预设，用户必填」（custom）。
    default_base_url: str
    supports_tools: bool
    prefill_style: str
    # UI 上给用户的模型名示例（不是白名单，用户可填任意模型）。
    example_models: tuple[str, ...] = ()

    @property
    def supports_prefill(self) -> bool:
        return self.prefill_style != PREFILL_NONE


PROVIDER_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="deepseek",
        label="DeepSeek",
        default_base_url="https://api.deepseek.com/v1",
        supports_tools=True,
        prefill_style=PREFILL_DEEPSEEK_BETA,
        # 2026-07-25 实测：官方端点对 deepseek-chat 回 400「The supported API model
        # names are deepseek-v4-pro or deepseek-v4-flash」——旧名已下线。
        example_models=("deepseek-v4-flash", "deepseek-v4-pro"),
    ),
    ProviderSpec(
        id="openai",
        label="OpenAI",
        default_base_url="https://api.openai.com/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("gpt-4o", "gpt-4o-mini"),
    ),
    ProviderSpec(
        id="anthropic",
        label="Claude (Anthropic)",
        # Anthropic 的 OpenAI 兼容层（POST {base}/chat/completions）。
        # 原生 Messages 协议才有 assistant prefill，本轮不做（ADR-7 否决项）。
        default_base_url="https://api.anthropic.com/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("claude-sonnet-4-5", "claude-opus-4-5"),
    ),
    ProviderSpec(
        id="gemini",
        label="Gemini (Google)",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("gemini-2.5-flash", "gemini-2.5-pro"),
    ),
    ProviderSpec(
        id="qwen",
        label="通义千问 (阿里云百炼)",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("qwen-plus", "qwen-max"),
    ),
    ProviderSpec(
        id="glm",
        label="智谱 GLM",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("glm-4.6", "glm-4-plus"),
    ),
    ProviderSpec(
        id="moonshot",
        label="月之暗面 Kimi",
        default_base_url="https://api.moonshot.cn/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("moonshot-v1-8k", "kimi-k2-0905-preview"),
    ),
    ProviderSpec(
        id="openrouter",
        label="OpenRouter",
        default_base_url="https://openrouter.ai/api/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("openai/gpt-4o", "anthropic/claude-sonnet-4.5"),
    ),
    ProviderSpec(
        id="custom",
        label="自定义（OpenAI 兼容）",
        default_base_url="",
        # 自建 / 代理 / 本地推理端点是否支持 tools 只有用户知道，
        # 故 profile 上允许显式覆盖 supports_tools。
        supports_tools=True,
        prefill_style=PREFILL_NONE,
    ),
)

_BY_ID: dict[str, ProviderSpec] = {}
for _spec in PROVIDER_SPECS:
    if _spec.id in _BY_ID:
        raise RuntimeError(f"llm.providers: 重复的 provider id {_spec.id!r}")
    _BY_ID[_spec.id] = _spec

CUSTOM_PROVIDER_ID = "custom"
DEFAULT_PROVIDER_ID = "deepseek"


def provider_ids() -> tuple[str, ...]:
    return tuple(_BY_ID)


def get_provider_spec(provider_id: str | None) -> ProviderSpec:
    """取供应商元数据；未知 id 一律按 custom 处理（保守能力位 + 无预设 base_url）。"""
    return _BY_ID.get((provider_id or "").strip().lower(), _BY_ID[CUSTOM_PROVIDER_ID])


def is_known_provider(provider_id: str | None) -> bool:
    return (provider_id or "").strip().lower() in _BY_ID
