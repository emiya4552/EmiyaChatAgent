# -*- coding: utf-8 -*-
"""多 LLM 供应商接入层单测（ADR-7）。

覆盖：
- 配置解析与回退链（对话覆盖 > 账户默认 profile > 环境变量）
- 密钥安全：`repr` 不泄漏、掩码规则、加解密往返、密钥换过时显式失败
- base_url SSRF 校验（协议 / 私网 / 元数据 / userinfo / DNS 解析复查）
- 请求构造：URL、鉴权头、采样参数、模型名
- 能力降级：不支持 prefill → 指令式续写；不支持 tools → JSON 文本模式
- 错误翻译：401/404/429/5xx/网络错误 → 可读中文
- ContextVar 经 FastAPI 依赖传播到端点与后台任务

**所有测试一律用假 Key + MockTransport，不发真实网络请求。**
"""
import json

import httpx
import pytest

from app.config import settings
from app.services import llm_service
from app.services.llm import crypto, urls
from app.services.llm.context import env_llm_config, llm_config_scope
from app.services.llm.errors import LlmConfigError, LlmError, scrub
from app.services.llm.providers import (
    PREFILL_DEEPSEEK_BETA,
    PREFILL_NONE,
    get_provider_spec,
    provider_ids,
)
from app.services.llm.types import LlmConfig, mask_key

FAKE_KEY = "sk-test-0123456789abcdef"


def make_cfg(**overrides) -> LlmConfig:
    base = dict(
        provider="openai",
        base_url="https://api.example.com/v1",
        api_key=FAKE_KEY,
        model="test-model",
        timeout=30.0,
        supports_tools=True,
        prefill_style=PREFILL_NONE,
    )
    base.update(overrides)
    return LlmConfig(**base)


@pytest.fixture
def captured(monkeypatch):
    """把 llm_service 的共享 client 换成 MockTransport，并录下每次请求。

    返回 `(requests, set_response)`：`set_response` 接受一个
    `(httpx.Request) -> httpx.Response` 的 handler。
    """
    requests: list[httpx.Request] = []
    state = {"handler": lambda req: httpx.Response(200, json={})}

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return state["handler"](request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(llm_service, "_llm_client", client)

    def set_response(handler):
        state["handler"] = handler

    return requests, set_response


def body_of(request: httpx.Request) -> dict:
    return json.loads(request.content.decode("utf-8"))


def sse(*chunks: dict) -> bytes:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def delta(content: str) -> dict:
    return {"choices": [{"delta": {"content": content}}]}


# ─── 供应商注册表 ────────────────────────────────────────────────


def test_provider_registry_has_expected_ids():
    ids = provider_ids()
    for expected in ("deepseek", "openai", "anthropic", "gemini", "qwen", "glm", "custom"):
        assert expected in ids


def test_only_deepseek_claims_prefill():
    """能力位保守原则的回归锁：prefill 只有 DeepSeek 敢标 True。

    标错 True 会让用户撞到 404（打到不存在的 /beta 端点）而不是走降级。
    新增供应商若要标 True，必须先有实测证据。
    """
    for pid in provider_ids():
        spec = get_provider_spec(pid)
        if pid == "deepseek":
            assert spec.prefill_style == PREFILL_DEEPSEEK_BETA
        else:
            assert spec.prefill_style == PREFILL_NONE, f"{pid} 不应声称支持 prefill"


def test_unknown_provider_falls_back_to_custom():
    spec = get_provider_spec("some-vendor-we-never-heard-of")
    assert spec.id == "custom"
    assert spec.default_base_url == ""


# ─── 密钥安全 ────────────────────────────────────────────────────


def test_repr_never_leaks_api_key():
    """硬红线：LlmConfig 的 repr 不得含明文 Key（否则一句 log 就泄密）。"""
    cfg = make_cfg()
    assert FAKE_KEY not in repr(cfg)
    assert FAKE_KEY not in str(cfg)
    assert FAKE_KEY not in cfg.describe()


def test_mask_key_rules():
    assert mask_key("sk-abcdefghijklmn") == "sk-…klmn"
    assert mask_key("short") == "*****"      # 不足 8 位整串打码
    assert mask_key("") == ""
    assert mask_key(None) == ""


def test_describe_contains_no_secret_but_useful_fields():
    cfg = make_cfg(provider="glm", model="glm-4.6")
    text = cfg.describe()
    assert "glm" in text and "glm-4.6" in text
    assert FAKE_KEY not in text


def test_crypto_roundtrip():
    token = crypto.encrypt_api_key(FAKE_KEY)
    assert token != FAKE_KEY
    assert FAKE_KEY not in token
    assert crypto.decrypt_api_key(token) == FAKE_KEY


def test_crypto_empty_is_empty():
    assert crypto.encrypt_api_key("") == ""
    assert crypto.decrypt_api_key("") == ""
    assert crypto.decrypt_api_key(None) == ""


def test_crypto_rejects_tampered_token():
    token = crypto.encrypt_api_key(FAKE_KEY)
    with pytest.raises(LlmConfigError):
        crypto.decrypt_api_key(token[:-4] + "AAAA")


def test_crypto_fails_loudly_when_secret_changes(monkeypatch):
    """换加密密钥后旧密文必须**显式**失败，而不是静默变成空 Key。"""
    monkeypatch.setattr(settings, "LLM_SECRET_KEY", "secret-one")
    token = crypto.encrypt_api_key(FAKE_KEY)
    monkeypatch.setattr(settings, "LLM_SECRET_KEY", "secret-two")
    with pytest.raises(LlmConfigError):
        crypto.decrypt_api_key(token)


def test_scrub_removes_secret_from_upstream_text():
    text = f"error: bad key {FAKE_KEY} rejected"
    assert FAKE_KEY not in scrub(text, FAKE_KEY)
    # 太短的串不当密钥处理，避免把正常文本打成马赛克
    assert scrub("abc def", "abc") == "abc def"


# ─── base_url 校验（SSRF）────────────────────────────────────────


@pytest.mark.parametrize("url", [
    "https://api.openai.com/v1",
    "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "https://example.com:8443/v1",
])
def test_validate_base_url_accepts_public_https(url):
    assert urls.validate_base_url(url) == url


def test_validate_base_url_strips_trailing_slash():
    assert urls.validate_base_url("https://api.example.com/v1/") == "https://api.example.com/v1"


@pytest.mark.parametrize("url,reason", [
    ("", "空"),
    ("ftp://api.example.com/v1", "协议"),
    ("http://api.example.com/v1", "必须 https"),
    ("https://user:pass@api.example.com/v1", "userinfo"),
    ("https://api.example.com/v1?key=1", "查询参数"),
    ("https://169.254.169.254/v1", "元数据"),
    ("https://100.100.100.200/v1", "元数据"),
    ("https://metadata.google.internal/v1", "元数据主机名"),
    ("https://10.0.0.5/v1", "私网"),
    ("https://192.168.1.10/v1", "私网"),
    ("https://172.16.3.4/v1", "私网"),
    ("https://127.0.0.1/v1", "环回"),
    ("https://[::1]/v1", "IPv6 环回"),
])
def test_validate_base_url_rejects(url, reason):
    with pytest.raises(LlmConfigError):
        urls.validate_base_url(url)


def test_validate_base_url_allows_loopback_in_dev_mode(monkeypatch):
    monkeypatch.setattr(settings, "LLM_ALLOW_LOCAL_BASE_URL", True)
    assert urls.validate_base_url("http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434/v1"
    assert urls.validate_base_url("http://localhost:8000/v1") == "http://localhost:8000/v1"
    # 开发模式也绝不放行元数据地址
    with pytest.raises(LlmConfigError):
        urls.validate_base_url("http://169.254.169.254/v1")


async def test_dns_check_rejects_host_resolving_to_loopback():
    """域名看着正常但解析到内网 → 拒绝（localhost 是最稳定的可测样本）。"""
    with pytest.raises(LlmConfigError):
        await urls.assert_host_resolves_public("https://localhost/v1")


async def test_dns_check_passes_for_literal_public_ip():
    # 字面公网 IP 无需再解析，直接放行
    await urls.assert_host_resolves_public("https://1.1.1.1/v1")


# ─── 环境变量兜底与 ContextVar ───────────────────────────────────


def test_env_config_mirrors_settings(monkeypatch):
    monkeypatch.setattr(settings, "DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setattr(settings, "DEEPSEEK_MODEL", "deepseek-chat")
    monkeypatch.setattr(settings, "DEEPSEEK_TIMEOUT", 42.0)
    cfg = env_llm_config()
    assert cfg.source == "env"
    assert cfg.base_url == "https://api.deepseek.com/v1"
    assert cfg.model == "deepseek-chat"
    assert cfg.timeout == 42.0
    # 兜底配置必须保持改造前的能力（DeepSeek 有 prefill + tools），否则老部署会退化
    assert cfg.supports_prefill is True
    assert cfg.supports_tools is True


def test_scope_binds_and_restores():
    outer = llm_service.current_llm_config()
    with llm_config_scope(make_cfg(model="inner-model")):
        assert llm_service.current_llm_config().model == "inner-model"
        with llm_config_scope(make_cfg(model="deeper")):
            assert llm_service.current_llm_config().model == "deeper"
        assert llm_service.current_llm_config().model == "inner-model"
    assert llm_service.current_llm_config().model == outer.model


def test_scope_with_none_keeps_outer():
    with llm_config_scope(make_cfg(model="outer")):
        with llm_config_scope(None):
            assert llm_service.current_llm_config().model == "outer"


# ─── 配置校验 ────────────────────────────────────────────────────


async def test_missing_key_raises_readable_error():
    with pytest.raises(LlmConfigError) as exc:
        await llm_service.call_deepseek_non_stream([], cfg=make_cfg(api_key=""))
    assert "API Key" in exc.value.message


async def test_missing_model_raises_readable_error():
    with pytest.raises(LlmConfigError) as exc:
        await llm_service.call_deepseek_non_stream([], cfg=make_cfg(model=""))
    assert "模型" in exc.value.message


# ─── 请求构造 ────────────────────────────────────────────────────


async def test_non_stream_builds_expected_request(captured):
    requests, set_response = captured
    set_response(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": "你好"}}]}
    ))

    out = await llm_service.call_deepseek_non_stream(
        [{"role": "user", "content": "hi"}],
        temperature=0.3, max_tokens=123, top_p=0.9,
        cfg=make_cfg(base_url="https://api.example.com/v1", model="m1"),
    )

    assert out == "你好"
    req = requests[0]
    assert str(req.url) == "https://api.example.com/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {FAKE_KEY}"
    payload = body_of(req)
    assert payload["model"] == "m1"
    assert payload["temperature"] == 0.3
    assert payload["max_tokens"] == 123
    assert payload["top_p"] == 0.9
    assert payload["stream"] is False
    # 未传的采样参数不应凭空出现（部分供应商见到不认识的字段会 400）
    assert "frequency_penalty" not in payload
    assert "presence_penalty" not in payload


async def test_non_stream_uses_context_config_when_cfg_omitted(captured):
    requests, set_response = captured
    set_response(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": "ok"}}]}
    ))
    with llm_config_scope(make_cfg(base_url="https://ctx.example.com/v1", model="ctx-model")):
        await llm_service.call_deepseek_non_stream([{"role": "user", "content": "hi"}])
    assert str(requests[0].url).startswith("https://ctx.example.com/v1")
    assert body_of(requests[0])["model"] == "ctx-model"


async def test_stream_yields_tokens(captured):
    _, set_response = captured
    set_response(lambda req: httpx.Response(200, content=sse(delta("你"), delta("好"))))

    tokens = [t async for t in llm_service.call_deepseek_stream(
        [{"role": "user", "content": "hi"}], cfg=make_cfg()
    )]
    assert tokens == ["你", "好"]


async def test_stream_accumulates_tool_call_fragments(captured):
    _, set_response = captured
    frames = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "type": "function",
             "function": {"name": "update_variables", "arguments": '{"pa'}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": 'tch": []}'}}
        ]}}]},
    ]
    set_response(lambda req: httpx.Response(200, content=sse(*frames)))

    out: list = []
    tokens = [t async for t in llm_service.call_deepseek_stream(
        [{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "update_variables"}}],
        tool_calls_out=out,
        cfg=make_cfg(supports_tools=True),
    )]
    assert tokens == []
    assert len(out) == 1
    assert out[0]["function"]["name"] == "update_variables"
    assert json.loads(out[0]["function"]["arguments"]) == {"patch": []}


async def test_stream_drops_tools_when_unsupported(captured, caplog):
    requests, set_response = captured
    set_response(lambda req: httpx.Response(200, content=sse(delta("x"))))

    with caplog.at_level("WARNING"):
        _ = [t async for t in llm_service.call_deepseek_stream(
            [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "f"}}],
            cfg=make_cfg(supports_tools=False),
        )]

    assert "tools" not in body_of(requests[0])
    assert any("不支持 function calling" in r.message for r in caplog.records)


# ─── 能力降级：prefill ───────────────────────────────────────────


async def test_prefill_native_path_for_deepseek(captured):
    requests, set_response = captured
    set_response(lambda req: httpx.Response(200, content=sse(delta("续"))))

    tokens = [t async for t in llm_service.call_deepseek_stream_prefix(
        [{"role": "user", "content": "hi"}],
        prefix_text="已经写了一半",
        stop=["</details>"],
        cfg=make_cfg(
            provider="deepseek",
            base_url="https://api.deepseek.com/v1",
            prefill_style=PREFILL_DEEPSEEK_BETA,
        ),
    )]

    assert tokens == ["续"]
    # /v1 → /beta
    assert str(requests[0].url) == "https://api.deepseek.com/beta/chat/completions"
    payload = body_of(requests[0])
    last = payload["messages"][-1]
    assert last == {"role": "assistant", "content": "已经写了一半", "prefix": True}
    assert payload["stop"] == ["</details>"]


async def test_prefill_degrades_to_instructed_continuation(captured, caplog):
    """不支持 prefill 的供应商必须走**实质性**降级，而不是静默失败。"""
    requests, set_response = captured
    set_response(lambda req: httpx.Response(200, content=sse(delta("补上的内容"))))

    with caplog.at_level("WARNING"):
        tokens = [t async for t in llm_service.call_deepseek_stream_prefix(
            [{"role": "user", "content": "hi"}],
            prefix_text="已经写了一半",
            cfg=make_cfg(provider="openai", prefill_style=PREFILL_NONE),
        )]

    assert tokens == ["补上的内容"]
    # 走普通 chat/completions，不去戳不存在的 /beta
    assert str(requests[0].url) == "https://api.example.com/v1/chat/completions"
    messages = body_of(requests[0])["messages"]
    assert messages[-2] == {"role": "assistant", "content": "已经写了一半"}
    assert messages[-1]["role"] == "user"
    assert "继续写下去" in messages[-1]["content"]
    # prefix 标记不能带出去——普通端点不认，部分供应商会直接 400
    assert all("prefix" not in m for m in messages)
    assert any("降级为指令式续写" in r.message for r in caplog.records)


# ─── 能力降级：tools ─────────────────────────────────────────────

TOOL = {
    "type": "function",
    "function": {
        "name": "update_variables",
        "description": "emit json patch ops",
        "parameters": {"type": "object", "properties": {"patch": {"type": "array"}}},
    },
}


async def test_tools_native_path(captured):
    requests, set_response = captured
    set_response(lambda req: httpx.Response(200, json={"choices": [{"message": {
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "update_variables", "arguments": '{"patch": [1]}'}}],
    }}]}))

    content, calls = await llm_service.call_deepseek_tools_non_stream(
        [{"role": "user", "content": "hi"}], tools=[TOOL], cfg=make_cfg(supports_tools=True)
    )
    assert content == ""
    assert len(calls) == 1
    payload = body_of(requests[0])
    assert payload["tools"] == [TOOL]
    assert payload["tool_choice"] == "auto"


async def test_forced_tool_choice_falls_back_to_auto(captured, caplog):
    """强制 tool_choice 被拒时退一次 auto 重试。

    实测依据（2026-07-25，真实 DeepSeek）：deepseek-v4-flash 对
    `tool_choice={"type":"function",...}` 回 400「Thinking mode does not support this
    tool_choice」，同一请求换 "auto" 正常返回 tool_call。不降级则 MVU 变量更新静默失效。
    """
    requests, set_response = captured

    def _handler(req):
        body = json.loads(req.content.decode())
        if isinstance(body.get("tool_choice"), dict):
            return httpx.Response(400, json={"error": {
                "message": "Thinking mode does not support this tool_choice"
            }})
        return httpx.Response(200, json={"choices": [{"message": {
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {
                "name": "update_variables", "arguments": '{"patch": []}'}}],
        }}]})

    set_response(_handler)

    with caplog.at_level("WARNING"):
        _, calls = await llm_service.call_deepseek_tools_non_stream(
            [{"role": "user", "content": "hi"}], tools=[TOOL],
            tool_choice={"type": "function", "function": {"name": "update_variables"}},
            cfg=make_cfg(supports_tools=True),
        )

    assert len(calls) == 1                                   # 降级后拿到了 tool_call
    assert len(requests) == 2                                # forced 一次 + auto 一次
    assert json.loads(requests[1].content.decode())["tool_choice"] == "auto"
    assert any("降级为 auto 重试" in r.message for r in caplog.records)


async def test_other_tool_errors_are_not_retried(captured):
    """只对 tool_choice 相关的拒绝降级；Key 错之类照常抛，别白白多打一次。"""
    requests, set_response = captured
    set_response(lambda req: httpx.Response(401, json={"error": "bad key"}))

    with pytest.raises(LlmError):
        await llm_service.call_deepseek_tools_non_stream(
            [{"role": "user", "content": "hi"}], tools=[TOOL],
            tool_choice={"type": "function", "function": {"name": "update_variables"}},
            cfg=make_cfg(supports_tools=True),
        )
    assert len(requests) == 1


async def test_tools_degrade_to_json_text_mode(captured, caplog):
    """不支持 tools 时用 JSON 文本模式补位，返回结构仍是 (content, tool_calls)。"""
    requests, set_response = captured
    reply = json.dumps({
        "name": "update_variables",
        "arguments": {"patch": [{"op": "replace", "path": "/score", "value": 100}]},
    })
    set_response(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": reply}}]}
    ))

    with caplog.at_level("WARNING"):
        content, calls = await llm_service.call_deepseek_tools_non_stream(
            [{"role": "user", "content": "hi"}], tools=[TOOL],
            cfg=make_cfg(supports_tools=False),
        )

    payload = body_of(requests[0])
    assert "tools" not in payload           # 不给不支持的供应商发 tools
    assert "tool_choice" not in payload
    # 工具定义降级成一条 system 指令，模型才知道要吐什么
    assert payload["messages"][-1]["role"] == "system"
    assert "update_variables" in payload["messages"][-1]["content"]

    assert content == reply
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "update_variables"
    args = json.loads(calls[0]["function"]["arguments"])
    assert args["patch"][0]["path"] == "/score"
    assert any("降级为 JSON 文本模式" in r.message for r in caplog.records)


async def test_tools_degrade_handles_markdown_fenced_json(captured):
    """模型爱套 ```json 代码块，降级解析要能剥掉。"""
    _, set_response = captured
    fenced = '```json\n{"patch": [{"op": "add", "path": "/a", "value": 1}]}\n```'
    set_response(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": fenced}}]}
    ))
    _, calls = await llm_service.call_deepseek_tools_non_stream(
        [{"role": "user", "content": "hi"}], tools=[TOOL],
        cfg=make_cfg(supports_tools=False),
    )
    assert len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"])["patch"][0]["op"] == "add"


async def test_tools_degrade_returns_no_calls_on_garbage(captured):
    """解析不出来就回空 —— 上层 update_pass 还有纯文本兜底，不要硬造假 tool_call。"""
    _, set_response = captured
    set_response(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": "本回合没有变化。"}}]}
    ))
    content, calls = await llm_service.call_deepseek_tools_non_stream(
        [{"role": "user", "content": "hi"}], tools=[TOOL],
        cfg=make_cfg(supports_tools=False),
    )
    assert calls == []
    assert content == "本回合没有变化。"


# ─── 错误翻译 ────────────────────────────────────────────────────


@pytest.mark.parametrize("status,keyword", [
    (401, "API Key"),
    (403, "API Key"),
    (404, "模型名"),
    (429, "限流"),
    (500, "供应商服务异常"),
])
async def test_http_errors_become_readable(captured, status, keyword):
    _, set_response = captured
    set_response(lambda req: httpx.Response(status, json={"error": "boom"}))

    with pytest.raises(LlmError) as exc:
        await llm_service.call_deepseek_non_stream([{"role": "user", "content": "x"}], cfg=make_cfg())
    assert keyword in exc.value.message
    assert exc.value.status_code == 502  # 不是裸 500


async def test_error_body_is_scrubbed_of_api_key(captured):
    _, set_response = captured
    set_response(lambda req: httpx.Response(
        401, text=f"invalid api key: {FAKE_KEY}"
    ))
    with pytest.raises(LlmError) as exc:
        await llm_service.call_deepseek_non_stream([{"role": "user", "content": "x"}], cfg=make_cfg())
    assert FAKE_KEY not in exc.value.message


async def test_connect_error_is_readable(captured):
    _, set_response = captured

    def _boom(req):
        raise httpx.ConnectError("nope", request=req)

    set_response(_boom)
    with pytest.raises(LlmError) as exc:
        await llm_service.call_deepseek_non_stream([{"role": "user", "content": "x"}], cfg=make_cfg())
    assert "无法连接" in exc.value.message
    assert exc.value.kind == "connect"


async def test_timeout_is_readable(captured):
    _, set_response = captured

    def _boom(req):
        raise httpx.ReadTimeout("slow", request=req)

    set_response(_boom)
    with pytest.raises(LlmError) as exc:
        await llm_service.call_deepseek_non_stream([{"role": "user", "content": "x"}], cfg=make_cfg())
    assert "超时" in exc.value.message


async def test_stream_http_error_is_readable(captured):
    """流式路径的报错也要能拿到正文（响应体是懒读的，忘了 aread 就只剩状态码）。"""
    _, set_response = captured
    set_response(lambda req: httpx.Response(429, json={"error": "rate limited"}))

    with pytest.raises(LlmError) as exc:
        _ = [t async for t in llm_service.call_deepseek_stream(
            [{"role": "user", "content": "x"}], cfg=make_cfg()
        )]
    assert "限流" in exc.value.message


async def test_malformed_response_structure_is_readable(captured):
    _, set_response = captured
    set_response(lambda req: httpx.Response(200, json={"unexpected": True}))
    with pytest.raises(LlmError) as exc:
        await llm_service.call_deepseek_non_stream([{"role": "user", "content": "x"}], cfg=make_cfg())
    assert "无法解析" in exc.value.message


# ─── 诊断输出 ────────────────────────────────────────────────────


def test_describe_current_config_masks_key():
    with llm_config_scope(make_cfg()):
        out = llm_service.describe_current_config()
    assert out["has_key"] is True
    assert out["masked_key"] == mask_key(FAKE_KEY)
    assert FAKE_KEY not in json.dumps(out, ensure_ascii=False)
