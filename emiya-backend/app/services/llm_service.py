# -*- coding: utf-8 -*-
"""LLM 调用封装（OpenAI 兼容 Chat Completions），支持非流式 / 流式 / 工具调用 / 前缀补全。

**这是全仓唯一的 LLM 出口**：10 个模块约 12 处调用都只用下面 4 个函数。

生效配置来自 `app.services.llm.context.current_llm_config()`（API 入口用
`llm_config_scope` 绑定用户 profile），未绑定时回退环境变量全局配置——即老的
`DEEPSEEK_*`，所以未配置用户与存量部署行为完全不变。4 个函数额外接受可选 `cfg=`，
供连通性测试这类「拿一份还没落库的配置试一下」的场景直接指定。

函数名保留历史的 `call_deepseek_*`：它们早已不是 DeepSeek 专用，但改名会波及 12 处调用点
与测试里的 monkeypatch 目标，收益仅是好看一点。真要改名应单独做一次纯重命名提交。

**两条能力降级**（ADR-7 决策 2，都会打 WARNING，不静默失败）：

- 供应商不支持 prefill → `call_deepseek_stream_prefix` 走**指令式续写**。
- 供应商不支持 tools   → `call_deepseek_tools_non_stream` 走 **JSON 文本模式**，
  把模型吐的 JSON 对象合成一个 tool_call 返回，调用方拿到的结构不变。

**思维链（ADR-8）**：流式解析在协议层就把 `delta.reasoning_content` / `delta.reasoning`
分流成 `LlmStreamChunk.reasoning`，**永远不混进 content** —— 这是「思考不污染正文」这条
硬红线在最上游的落点。`call_deepseek_stream_chunks` 是拿到两条流的入口；老的
`call_deepseek_stream` 保持只吐正文字符串，签名与语义一字不变。

非流式的三个入口**有意继续丢弃** reasoning：它们只服务记忆抽取 / 摘要 / 情绪 / 输出契约
这些内部任务，思考对它们是纯噪声，接住反而要给每个调用点加处理分支。
"""
import json
import logging
from dataclasses import dataclass
from typing import Any, AsyncGenerator

import httpx

from app.services.llm.context import current_llm_config
from app.services.llm.errors import (
    LlmConfigError,
    LlmError,
    translate_http_error,
    translate_request_error,
)
from app.services.llm.providers import PREFILL_DEEPSEEK_BETA, build_reasoning_params
from app.services.llm.types import LlmConfig

logger = logging.getLogger(__name__)

_llm_client: httpx.AsyncClient | None = None
_local_llm_client: httpx.AsyncClient | None = None

_LIMITS = httpx.Limits(max_keepalive_connections=5, max_connections=20)


def _get_llm_client() -> httpx.AsyncClient:
    """共享的 httpx AsyncClient（懒初始化 + 连接池复用）。

    **不设默认 timeout**：超时是 per-config 的（不同 profile 可以不同），
    统一在每次请求上用 `timeout=` 传，这样一个连接池就能服务所有供应商。

    走系统 / 环境代理设置（`trust_env` 默认 True）——公司网络里访问外部供应商通常要经代理。
    """
    global _llm_client
    if _llm_client is None:
        _llm_client = httpx.AsyncClient(limits=_LIMITS)
    return _llm_client


def _get_local_llm_client() -> httpx.AsyncClient:
    """给**环回地址**用的直连客户端（`trust_env=False`，绕开代理）。

    `LLM_ALLOW_LOCAL_BASE_URL` 存在的意义就是接本机的 Ollama / vLLM / LM Studio 等
    OpenAI 兼容端点。但只要机器上配了系统代理，`trust_env=True` 的客户端会把
    `127.0.0.1` 的请求也塞进代理，于是本地端点必然连不上
    （2026-07-25 实测：同一请求 trust_env=True → 503，trust_env=False → 200）。
    因此按目标主机分流：环回走直连，其余照旧走代理。
    """
    global _local_llm_client
    if _local_llm_client is None:
        _local_llm_client = httpx.AsyncClient(limits=_LIMITS, trust_env=False)
    return _local_llm_client


def _client_for(url: str) -> httpx.AsyncClient:
    from urllib.parse import urlsplit

    host = (urlsplit(url).hostname or "").lower()
    if host in ("localhost", "localhost.localdomain"):
        return _get_local_llm_client()
    try:
        import ipaddress

        if ipaddress.ip_address(host).is_loopback:
            return _get_local_llm_client()
    except ValueError:
        pass
    return _get_llm_client()


async def close_llm_client() -> None:
    """关闭共享的 httpx AsyncClient。"""
    global _llm_client, _local_llm_client
    for client in (_llm_client, _local_llm_client):
        if client is not None:
            await client.aclose()
    _llm_client = None
    _local_llm_client = None


# ── 请求构造 ─────────────────────────────────────────────────────


def _resolve(cfg: LlmConfig | None) -> LlmConfig:
    resolved = cfg if cfg is not None else current_llm_config()
    if not resolved.has_key:
        raise LlmConfigError(
            "未配置 LLM API Key。请到「设置 → 模型与接口」添加一个供应商配置"
        )
    if not (resolved.model or "").strip():
        raise LlmConfigError("未配置模型名。请到「设置 → 模型与接口」填写要使用的模型")
    return resolved


def _chat_url(cfg: LlmConfig) -> str:
    return f"{cfg.base_url.rstrip('/')}/chat/completions"


def _prefill_url(cfg: LlmConfig) -> str:
    """DeepSeek Chat Prefix Completion 端点：把 `/v1` 换成 `/beta`。"""
    base = cfg.base_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")] + "/beta"
    elif not base.endswith("/beta"):
        base = base + "/beta"
    return f"{base}/chat/completions"


def _headers(cfg: LlmConfig) -> dict:
    return {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }


def _payload(
    cfg: LlmConfig,
    messages: list[dict],
    *,
    temperature: float,
    max_tokens: int,
    stream: bool,
    model: str | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
) -> dict:
    payload: dict = {
        "model": (model or cfg.model),
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if top_p is not None:
        payload["top_p"] = top_p
    if frequency_penalty is not None:
        payload["frequency_penalty"] = frequency_penalty
    if presence_penalty is not None:
        payload["presence_penalty"] = presence_penalty
    return payload


def _fail(exc: Exception, cfg: LlmConfig, op: str) -> LlmError:
    """把 httpx 异常翻译成可读 `LlmError`，并记一条**不含密钥**的日志。"""
    if isinstance(exc, httpx.HTTPStatusError):
        err = translate_http_error(exc, api_key=cfg.api_key)
    elif isinstance(exc, httpx.RequestError):
        err = translate_request_error(exc)
    else:  # pragma: no cover —— 兜底，理论上不会走到
        err = LlmError(f"LLM 调用失败（{type(exc).__name__}）")
    logger.error(
        "[核心] LLM %s 失败 %s kind=%s: %s", op, cfg.describe(), err.kind, err.message
    )
    return err


async def _post_json(cfg: LlmConfig, url: str, payload: dict, op: str) -> dict:
    client = _client_for(url)
    try:
        response = await client.post(
            url, json=payload, headers=_headers(cfg), timeout=cfg.timeout
        )
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _fail(exc, cfg, op) from exc


@dataclass(frozen=True)
class LlmStreamChunk:
    """流式响应的一个增量。**两条流互斥**：一个 chunk 要么是正文、要么是思考。

    分开传是「思考不污染正文」的协议层保证（ADR-8）：调用方拿到的 `content` 里
    结构性地不可能混进原生思考，无需在下游再过滤一遍。
    """

    content: str = ""
    reasoning: str = ""


# 原生思考在流式 delta 里的字段名。各家不统一：DeepSeek / GLM / Kimi / 百炼用
# `reasoning_content`，OpenRouter 用 `reasoning`。两个都读，先到先得。
_REASONING_DELTA_KEYS = ("reasoning_content", "reasoning")


def _extract_reasoning_delta(delta: dict) -> str:
    for key in _REASONING_DELTA_KEYS:
        value = delta.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


async def _stream_chunks(
    cfg: LlmConfig,
    url: str,
    payload: dict,
    op: str,
    *,
    tool_call_acc: dict | None = None,
) -> AsyncGenerator[LlmStreamChunk, None]:
    """公共 SSE 解析：逐块 yield `LlmStreamChunk`，可选累积 `delta.tool_calls`。

    同一个 delta 里 content 与 reasoning 都非空时（少见但合法）分两个 chunk 吐出，
    保证「一个 chunk 只属于一条流」这个不变量。
    """
    client = _client_for(url)
    try:
        async with client.stream(
            "POST", url, json=payload, headers=_headers(cfg), timeout=cfg.timeout
        ) as response:
            if response.status_code >= 400:
                # 流式响应体是懒读的，不先 aread() 的话报错正文拿不到（只剩状态码）。
                await response.aread()
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break
                try:
                    data = json.loads(data_str)
                    delta = data["choices"][0].get("delta", {})
                    reasoning = _extract_reasoning_delta(delta)
                    if reasoning:
                        yield LlmStreamChunk(reasoning=reasoning)
                    content = delta.get("content", "")
                    if content:
                        yield LlmStreamChunk(content=content)
                    if tool_call_acc is not None and delta.get("tool_calls"):
                        _accumulate_tool_call_deltas(tool_call_acc, delta["tool_calls"])
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _fail(exc, cfg, op) from exc


async def _stream_content(
    cfg: LlmConfig,
    url: str,
    payload: dict,
    op: str,
    *,
    tool_call_acc: dict | None = None,
) -> AsyncGenerator[str, None]:
    """只要正文的薄包装（丢弃思考）。给不关心思考的调用路径用。"""
    async for chunk in _stream_chunks(
        cfg, url, payload, op, tool_call_acc=tool_call_acc
    ):
        if chunk.content:
            yield chunk.content


# ── 入口 1：非流式文本 ────────────────────────────────────────────


async def call_deepseek_non_stream(
    messages: list[dict],
    temperature: float = 0.7,
    max_tokens: int = 2000,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    cfg: LlmConfig | None = None,
) -> str:
    """非流式调用，返回完整回复文本。"""
    resolved = _resolve(cfg)
    payload = _payload(
        resolved, messages,
        temperature=temperature, max_tokens=max_tokens, stream=False,
        top_p=top_p, frequency_penalty=frequency_penalty,
        presence_penalty=presence_penalty,
    )
    data = await _post_json(resolved, _chat_url(resolved), payload, "非流式调用")
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as exc:
        logger.error("[核心] LLM 返回结构异常 %s", resolved.describe())
        raise LlmError("供应商返回了无法解析的响应结构，请检查模型名是否正确") from exc


# ── 入口 2：工具调用（非流式）────────────────────────────────────

_JSON_TOOL_INSTRUCTION = (
    "本次不要使用函数调用能力。请**只**输出一个 JSON 对象，形如："
    '{{"name": "{name}", "arguments": {{…}}}}，其中 arguments 必须满足下面的 JSON Schema。'
    "不要输出 Markdown 代码块、解释或任何其它文字。若本回合无需调用，输出 {{}}。\n\n"
    "函数名：{name}\n函数说明：{description}\narguments 的 JSON Schema：\n{schema}"
)


def _is_tool_choice_rejection(exc: LlmError) -> bool:
    """判断上游是不是在抱怨 `tool_choice` 本身（而非 Key / 模型名 / 限流）。

    各家措辞不同，统一按「4xx 拒绝 + 报错正文点名 tool_choice」判定。
    """
    return exc.kind == "upstream" and "tool_choice" in (exc.message or "")


def _tools_fallback_messages(messages: list[dict], tools: list[dict]) -> list[dict]:
    """supports_tools=False 时，把工具定义降级成一条 system 指令。"""
    fn = (tools[0] or {}).get("function") or {}
    instruction = _JSON_TOOL_INSTRUCTION.format(
        name=fn.get("name") or "tool",
        description=fn.get("description") or "（无说明）",
        schema=json.dumps(fn.get("parameters") or {}, ensure_ascii=False, indent=2),
    )
    return list(messages) + [{"role": "system", "content": instruction}]


def _synthesize_tool_call(content: str, tools: list[dict]) -> list[dict]:
    """把 JSON 文本模式的回复合成成标准 tool_calls 结构。

    解析不出来就回空 list —— 调用方（`update_pass`）本来就有纯文本 ops 兜底，
    在这里硬造一个空 tool_call 只会掩盖问题。
    """
    text = (content or "").strip()
    if not text:
        return []
    # 模型常不听话地套一层 ```json 代码块，剥掉再解析。
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, dict) or not parsed:
        return []

    expected = ((tools[0] or {}).get("function") or {}).get("name") or "tool"
    name = parsed.get("name") or expected
    arguments = parsed.get("arguments")
    if arguments is None:
        # 模型直接把 arguments 摊平成顶层对象（很常见），整体当参数用。
        arguments = {k: v for k, v in parsed.items() if k != "name"}
    if not arguments:
        return []
    return [{
        "id": "fallback_0",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments, ensure_ascii=False),
        },
    }]


async def call_deepseek_tools_non_stream(
    messages: list[dict],
    tools: list[dict] | None = None,
    tool_choice: str | dict = "auto",
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int = 1000,
    cfg: LlmConfig | None = None,
) -> tuple[str, list[dict]]:
    """一次调用同时拿 content 与 tool_calls。

    供应商不支持 tools 时降级为 JSON 文本模式，返回结构保持 `(content, tool_calls)` 不变。
    """
    resolved = _resolve(cfg)
    degraded = bool(tools) and not resolved.supports_tools

    if degraded:
        logger.warning(
            "[核心] provider=%s 不支持 function calling，降级为 JSON 文本模式（%s）",
            resolved.provider, resolved.describe(),
        )
        request_messages = _tools_fallback_messages(messages, tools)
    else:
        request_messages = messages

    payload = _payload(
        resolved, request_messages,
        temperature=temperature, max_tokens=max_tokens, stream=False, model=model,
    )
    if tools and not degraded:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice

    try:
        data = await _post_json(resolved, _chat_url(resolved), payload, "工具调用")
    except LlmError as exc:
        # 强制指定函数（tool_choice={"type":"function",...}）并非所有模型都支持：
        # DeepSeek 的 thinking 系模型会回 400「Thinking mode does not support this
        # tool_choice」，而同一个请求换成 "auto" 就能正常吐 tool_call（2026-07-25 实测）。
        # 这类拒绝无法从静态能力矩阵预判（同供应商不同模型行为不同），只能按响应降级：
        # 退一次 "auto" 重试。不降级的话 MVU 变量更新会每轮静默失败（ops 恒为 0）。
        if not (_is_tool_choice_rejection(exc) and isinstance(tool_choice, dict)):
            raise
        logger.warning(
            "[核心] model=%s 不支持强制 tool_choice，降级为 auto 重试（%s）",
            payload["model"], resolved.describe(),
        )
        payload["tool_choice"] = "auto"
        data = await _post_json(resolved, _chat_url(resolved), payload, "工具调用(auto 降级)")

    try:
        message = data["choices"][0].get("message") or {}
    except (KeyError, IndexError, TypeError) as exc:
        logger.error("[核心] LLM 工具调用返回结构异常 %s", resolved.describe())
        raise LlmError("供应商返回了无法解析的响应结构，请检查模型名是否正确") from exc

    content = message.get("content") or ""
    if degraded:
        synthesized = _synthesize_tool_call(content, tools)
        logger.info(
            "[核心] JSON 文本模式降级结果：解析出 %s 个调用（provider=%s）",
            len(synthesized), resolved.provider,
        )
        return content, synthesized
    return content, list(message.get("tool_calls") or [])


# ── 入口 3：流式主回复 ───────────────────────────────────────────


def _accumulate_tool_call_deltas(acc: dict, deltas: list) -> None:
    """把流式 delta.tool_calls 片段按 index 累积（OpenAI 约定）。

    acc: {index: {"id","type","function":{"name","arguments"}}}；arguments 分片拼接。
    """
    for d in deltas or []:
        if not isinstance(d, dict):
            continue
        idx = d.get("index", 0)
        slot = acc.setdefault(
            idx, {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
        )
        if d.get("id"):
            slot["id"] = d["id"]
        if d.get("type"):
            slot["type"] = d["type"]
        fn = d.get("function") or {}
        if fn.get("name"):
            slot["function"]["name"] = fn["name"]
        if fn.get("arguments"):
            slot["function"]["arguments"] += fn["arguments"]


async def call_deepseek_stream_chunks(
    messages: list[dict],
    temperature: float = 0.7,
    max_tokens: int = 2000,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    tools: list[dict] | None = None,
    tool_calls_out: list | None = None,
    reasoning_effort: str | None = None,
    cfg: LlmConfig | None = None,
) -> AsyncGenerator[LlmStreamChunk, None]:
    """流式调用，逐块返回 `LlmStreamChunk`（正文与思考**分开**，ADR-8）。

    与 `call_deepseek_stream` 是同一个请求，只是不丢弃思考。聊天主回复走这个入口，
    别的调用点用老的字符串版即可。

    `reasoning_effort`（`auto`/`minimum`/…/`maximum`）经 `build_reasoning_params` 翻译成
    当前供应商能吃的字段；**不支持的供应商翻译成空 dict = 什么都不发，不报错**。
    """
    resolved = _resolve(cfg)
    payload = _payload(
        resolved, messages,
        temperature=temperature, max_tokens=max_tokens, stream=True,
        top_p=top_p, frequency_penalty=frequency_penalty,
        presence_penalty=presence_penalty,
    )
    if reasoning_effort:
        params = build_reasoning_params(
            resolved.reasoning_style, reasoning_effort,
            max_tokens=max_tokens, stream=True,
        )
        if params:
            payload.update(params)
            logger.info(
                "[核心] reasoning effort=%s → %s（provider=%s style=%s）",
                reasoning_effort, sorted(params), resolved.provider,
                resolved.reasoning_style,
            )
        elif reasoning_effort != "auto" and not resolved.supports_reasoning:
            # 不静默：用户在设置里明确调了档位，但这家供应商没有可发的字段。
            logger.warning(
                "[核心] provider=%s 不支持指定思考强度，本次不下发 reasoning 参数（%s）",
                resolved.provider, resolved.describe(),
            )

    use_tools = bool(tools) and resolved.supports_tools
    if tools and not resolved.supports_tools:
        logger.warning(
            "[核心] provider=%s 不支持 function calling，本次流式调用不下发 tools（%s）",
            resolved.provider, resolved.describe(),
        )
    if use_tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    tc_acc: dict = {}
    try:
        async for chunk in _stream_chunks(
            resolved, _chat_url(resolved), payload, "流式调用",
            tool_call_acc=tc_acc if use_tools else None,
        ):
            yield chunk
    finally:
        if tool_calls_out is not None and tc_acc:
            tool_calls_out.extend(tc_acc[k] for k in sorted(tc_acc))


async def call_deepseek_stream(
    messages: list[dict],
    temperature: float = 0.7,
    max_tokens: int = 2000,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    tools: list[dict] | None = None,
    tool_calls_out: list | None = None,
    reasoning_effort: str | None = None,
    cfg: LlmConfig | None = None,
) -> AsyncGenerator[str, None]:
    """流式调用，逐 token 返回回复内容。

    传入 `tools` 时启用 function calling；`tool_calls_out` 若给了一个 list，
    流结束后会被填入本次累积好的 tool_calls（单次调用同时拿 content + tool_call）。

    供应商不支持 tools 时不下发 `tools` 字段并打 WARNING —— 流式主回复没有 JSON 文本
    降级的余地（正文要原样呈现给用户，不能塞进 JSON 里）。

    原生思考（若有）在这里被**丢弃**；要接住它用 `call_deepseek_stream_chunks`。
    """
    async for chunk in call_deepseek_stream_chunks(
        messages,
        temperature=temperature, max_tokens=max_tokens,
        top_p=top_p, frequency_penalty=frequency_penalty,
        presence_penalty=presence_penalty,
        tools=tools, tool_calls_out=tool_calls_out,
        reasoning_effort=reasoning_effort, cfg=cfg,
    ):
        if chunk.content:
            yield chunk.content


# ── 入口 4：前缀续写（能力降级的主战场）─────────────────────────

_CONTINUATION_INSTRUCTION = (
    "上面那条 assistant 消息是你**尚未写完**的回复。请**紧接着它的最后一个字**继续写下去，"
    "直到把当前这段结构补完为止。严格遵守：\n"
    "1. 不要重复已经写过的任何内容，也不要重新开头；\n"
    "2. 只输出续写部分的正文，不要加解释、前言、Markdown 代码块或任何标记；\n"
    "3. 补完当前结构就立刻停止，不要另起新话题。"
)


async def call_deepseek_stream_prefix(
    messages: list[dict],
    prefix_text: str,
    temperature: float = 0.7,
    max_tokens: int = 800,
    stop: list[str] | None = None,
    cfg: LlmConfig | None = None,
) -> AsyncGenerator[str, None]:
    """从给定前缀续写（流式）。用于「主回复缺世界书要求的尾部模板时强制补」。

    两条路径：

    - **原生 prefill**（目前只有 DeepSeek）：走 `/beta` 端点，messages 末尾追加
      `{"role":"assistant","content":prefix,"prefix":True}`，模型从该前缀无缝续写。
    - **指令式续写降级**（其余全部供应商）：把前缀作为一条普通 assistant 消息放进上下文，
      再追加一条 user 指令要求「接着写、别重复、别解释」。拿到的不是逐字符无缝续写，
      但对「补一个缺失的尾部模板块」这个实际用途足够——模型看得到要补的 scaffold 开头。

    Args:
        messages: 主回复用的完整 messages（含 system + history + user）
        prefix_text: 已生成的回复文本；模型从其末尾继续
        stop: 停止序列（如 `["</details>"]` 让模型填完模板就停）
    """
    resolved = _resolve(cfg)

    if resolved.prefill_style == PREFILL_DEEPSEEK_BETA:
        url = _prefill_url(resolved)
        augmented = list(messages) + [
            {"role": "assistant", "content": prefix_text, "prefix": True}
        ]
    else:
        logger.warning(
            "[尾部模板续写] provider=%s 不支持原生 prefix 补全，降级为指令式续写（%s）",
            resolved.provider, resolved.describe(),
        )
        url = _chat_url(resolved)
        augmented = list(messages) + [
            {"role": "assistant", "content": prefix_text},
            {"role": "user", "content": _CONTINUATION_INSTRUCTION},
        ]

    payload = _payload(
        resolved, augmented,
        temperature=temperature, max_tokens=max_tokens, stream=True,
    )
    if stop:
        payload["stop"] = stop

    async for content in _stream_content(resolved, url, payload, "前缀续写"):
        yield content


def describe_current_config() -> dict[str, Any]:
    """当前生效配置的**脱敏**摘要，供诊断使用。绝不含明文 Key。"""
    cfg = current_llm_config()
    return {
        "provider": cfg.provider,
        "model": cfg.model,
        "base_url": cfg.base_url,
        "source": cfg.source,
        "profile_id": cfg.profile_id,
        "profile_name": cfg.profile_name,
        "supports_tools": cfg.supports_tools,
        "supports_prefill": cfg.supports_prefill,
        "supports_reasoning": cfg.supports_reasoning,
        "supports_reasoning_effort": cfg.supports_reasoning_effort,
        "has_key": cfg.has_key,
        "masked_key": cfg.masked_key,
    }
