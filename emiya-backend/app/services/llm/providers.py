# -*- coding: utf-8 -*-
"""供应商注册表：base_url 预设 + 能力位。

**内部只有一套协议：OpenAI 兼容 Chat Completions**（ADR-7 决策 A）。Claude / Gemini /
Qwen / GLM 都走各自的 OpenAI 兼容端点，因此本表的每一项只需回答四个问题：

1. `default_base_url` —— UI 里选中该供应商时预填什么（用户仍可改）。
2. `supports_tools`   —— 能不能用 function calling（MVU double_ai 更新依赖它）。
3. `prefill_style`    —— 能不能让模型「从给定前缀续写」（输出契约尾部补全依赖它）。
4. `reasoning_style`  —— 怎么**请求**思维链强度（ADR-8）。

⚠️ **能力位一律保守**：只有确有依据的才标 True。标错 True 会让用户撞到静默失败；
标 False 最多是走一次降级路径（见 `llm_service` 的两条降级），代价小得多。
prefill 目前只有 DeepSeek 是 True —— 那是现状代码已在生产跑通的唯一一家。

**reasoning 的能力位只管「发」，不管「收」**（ADR-8）：`delta.reasoning_content` /
`delta.reasoning` 的**接收是无条件的**——读一个可能不存在的字段零风险零成本，而且这样
未登记的自建端点也能白捡这个能力。`reasoning_style` 只决定要不要下发 effort 参数：
不确定就填 `REASONING_NONE`（收得到思考，但不主动指挥模型想多久），绝不瞎发参数害用户吃 400。
"""
from __future__ import annotations

from dataclasses import dataclass

# prefill（让模型从给定前缀往下写）的实现风格。
#   "none"          —— 不支持，调用方走指令式续写降级。
#   "deepseek_beta" —— DeepSeek Chat Prefix Completion：base_url 换 /beta，
#                      messages 末尾追加 {"role":"assistant","prefix":True}。
PREFILL_NONE = "none"
PREFILL_DEEPSEEK_BETA = "deepseek_beta"

# ── reasoning effort 的请求风格（ADR-8）────────────────────────────
#   "none"             —— 不下发任何 reasoning 参数（仍会接收回传的思考）。
#   "effort_keyword"   —— OpenAI 标准字段 `reasoning_effort: minimal|low|medium|high`。
#   "budget_percent"   —— `thinking: {type:"enabled", budget_tokens:N}`，N 按
#                         max_tokens 的百分比算（Claude 风格，ST 用 15/25/50/95%）。
#   "thinking_type"    —— `thinking: {type:"enabled"|"disabled"}`，**无强度档位**
#                         （GLM / Kimi：只能开关，不能调深浅）。
#   "enable_thinking"  —— `enable_thinking: bool` + `thinking_budget: N`（阿里云百炼）。
REASONING_NONE = "none"
REASONING_EFFORT_KEYWORD = "effort_keyword"
REASONING_BUDGET_PERCENT = "budget_percent"
REASONING_THINKING_TYPE = "thinking_type"
REASONING_ENABLE_THINKING = "enable_thinking"

# effort 档位 → OpenAI 风格关键字。
# ST 的 Minimum 映射到 OpenAI 的 `minimal`（GPT-5 系）；Maximum 无对应关键字 → 顶到 high。
_EFFORT_KEYWORD = {
    "minimum": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "maximum": "high",
}

# effort 档位 → 占 max_tokens 的比例（Claude 风格思考预算）。数值照 ST 官方文档。
_EFFORT_PERCENT = {
    "minimum": 0.15,
    "low": 0.25,
    "medium": 0.50,
    "high": 0.95,
    "maximum": 0.95,
}
# Claude 的 thinking budget 下限（低于 1024 会被 API 拒绝）。
THINKING_BUDGET_MIN = 1024
# 无流式时 Claude 的思考预算上限（ST 官方文档列出的实测值）。
THINKING_BUDGET_NON_STREAM_MAX = 21333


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
    # 怎么请求思维链强度（ADR-8）。默认 none = 只收不发，最保守。
    reasoning_style: str = REASONING_NONE

    @property
    def supports_prefill(self) -> bool:
        return self.prefill_style != PREFILL_NONE

    @property
    def supports_reasoning(self) -> bool:
        """能不能**请求**思考强度。收思考是无条件的，不看这一位（见模块 docstring）。"""
        return self.reasoning_style != REASONING_NONE

    @property
    def supports_reasoning_effort(self) -> bool:
        """能不能调**深浅档位**。GLM / Kimi 只能开关思考，故为 False。"""
        return self.reasoning_style not in (REASONING_NONE, REASONING_THINKING_TYPE)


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
        # 思考模型（reasoner 系）回 `reasoning_content`；强度用 OpenAI 风格关键字。
        reasoning_style=REASONING_EFFORT_KEYWORD,
    ),
    ProviderSpec(
        id="openai",
        label="OpenAI",
        default_base_url="https://api.openai.com/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("gpt-4o", "gpt-4o-mini"),
        # `reasoning_effort` 是 OpenAI 自家定义的字段，此处即其原生风格。
        reasoning_style=REASONING_EFFORT_KEYWORD,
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
        # extended thinking 用 `thinking.budget_tokens`（按 max_tokens 百分比换算）。
        reasoning_style=REASONING_BUDGET_PERCENT,
    ),
    ProviderSpec(
        id="gemini",
        label="Gemini (Google)",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("gemini-2.5-flash", "gemini-2.5-pro"),
        # Google 的 OpenAI 兼容层把 `reasoning_effort` 映射到 thinkingBudget。
        reasoning_style=REASONING_EFFORT_KEYWORD,
    ),
    ProviderSpec(
        id="qwen",
        label="通义千问 (阿里云百炼)",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("qwen-plus", "qwen-max"),
        # 百炼兼容模式用 `enable_thinking` + `thinking_budget`（不认 reasoning_effort）。
        reasoning_style=REASONING_ENABLE_THINKING,
    ),
    ProviderSpec(
        id="glm",
        label="智谱 GLM",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("glm-4.6", "glm-4-plus"),
        # 只有 thinking.type 开关，没有深浅档位（ST 官方文档同样列为「不支持 effort」）。
        reasoning_style=REASONING_THINKING_TYPE,
    ),
    ProviderSpec(
        id="moonshot",
        label="月之暗面 Kimi",
        default_base_url="https://api.moonshot.cn/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("moonshot-v1-8k", "kimi-k2-0905-preview"),
        # 同 GLM：只能开关思考。
        reasoning_style=REASONING_THINKING_TYPE,
    ),
    ProviderSpec(
        id="openrouter",
        label="OpenRouter",
        default_base_url="https://openrouter.ai/api/v1",
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        example_models=("openai/gpt-4o", "anthropic/claude-sonnet-4.5"),
        # OpenRouter 统一收 `reasoning_effort` 并按目标模型翻译；回传字段是 `reasoning`。
        reasoning_style=REASONING_EFFORT_KEYWORD,
    ),
    ProviderSpec(
        id="custom",
        label="自定义（OpenAI 兼容）",
        default_base_url="",
        # 自建 / 代理 / 本地推理端点是否支持 tools 只有用户知道，
        # 故 profile 上允许显式覆盖 supports_tools。
        supports_tools=True,
        prefill_style=PREFILL_NONE,
        # 不发 reasoning 参数（乱发会让不认这些字段的自建端点直接 400）；
        # 但仍会**接收**回传的思考，所以本地 R1 / 代理 OpenRouter 照样能用。
        reasoning_style=REASONING_NONE,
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


def build_reasoning_params(
    reasoning_style: str,
    effort: str,
    *,
    max_tokens: int | None = None,
    stream: bool = True,
) -> dict:
    """把「effort 档位」翻译成该供应商能吃的请求字段（ADR-8）。

    **回空 dict 就是「什么都不发」**，调用方直接 `payload.update(...)` 即可——不支持的
    供应商因此自动变成 no-op，既不报错也不静默改行为（验收标准之一）。

    Args:
        reasoning_style: `ProviderSpec.reasoning_style`。
        effort: `auto` / `minimum` / `low` / `medium` / `high` / `maximum`。
            `auto` = 完全交给供应商默认 → 回空 dict（与 ST 的 Auto 同义）。
        max_tokens: 本次请求的输出上限，`budget_percent` 风格按它算思考预算。
        stream: 非流式时 Claude 的思考预算另有上限（见 `THINKING_BUDGET_NON_STREAM_MAX`）。
    """
    if reasoning_style == REASONING_NONE:
        return {}

    # thinking_type 只有开关、没有档位：只要不是 auto 就当「开思考」，档位信息丢弃。
    if reasoning_style == REASONING_THINKING_TYPE:
        if effort == "auto":
            return {}
        return {"thinking": {"type": "enabled"}}

    if effort == "auto":
        return {}

    if reasoning_style == REASONING_EFFORT_KEYWORD:
        keyword = _EFFORT_KEYWORD.get(effort)
        return {"reasoning_effort": keyword} if keyword else {}

    if reasoning_style == REASONING_BUDGET_PERCENT:
        pct = _EFFORT_PERCENT.get(effort)
        if pct is None or not max_tokens or max_tokens <= 0:
            return {}
        budget = max(THINKING_BUDGET_MIN, int(max_tokens * pct))
        if not stream:
            budget = min(budget, THINKING_BUDGET_NON_STREAM_MAX)
        # 思考预算必须真的小于输出上限，否则模型没有额度写正文（ST 官方头号常见问题）。
        budget = min(budget, max(THINKING_BUDGET_MIN, max_tokens - 1))
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}

    if reasoning_style == REASONING_ENABLE_THINKING:
        params: dict = {"enable_thinking": True}
        pct = _EFFORT_PERCENT.get(effort)
        if pct is not None and max_tokens and max_tokens > 0:
            params["thinking_budget"] = max(1, int(max_tokens * pct))
        return params

    return {}
