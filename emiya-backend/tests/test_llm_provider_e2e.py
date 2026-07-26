# -*- coding: utf-8 -*-
"""多供应商全链路 e2e（ADR-7 的 P4）。

与 `test_llm_provider.py` 的区别：那边用 `httpx.MockTransport`（不出网络栈），
**这里起一个真的 HTTP 服务器**，走真实 TCP + 真实 SSE 分帧 + 真实 httpx 客户端，
用两套**能力矩阵不同**的供应商配置跑完整条链路：

| profile          | provider  | supports_tools | prefill  | 代表 |
|------------------|-----------|----------------|----------|------|
| `vendor-a`       | deepseek  | ✅ 原生         | ✅ 原生   | DeepSeek 这类全能力供应商 |
| `vendor-b`       | openai    | ❌（显式覆盖）   | ❌       | OpenAI / Gemini 等兼容层 |

覆盖子系统：聊天流式、对话摘要、情绪+好感、记忆抽取、Query 改写、矛盾检测、
MVU 工具调用（原生 + JSON 文本降级）、输出契约尾部补全（原生 prefill + 指令式续写降级）。

假供应商服务器只认假 Key，**不需要任何真实第三方凭证**。
"""
import asyncio
import json
import socket
import threading

import pytest
import uvicorn
from fastapi import FastAPI, Request

from app.config import settings
from app.database import AsyncSessionLocal
from app.services.llm.context import llm_config_scope
from app.services.llm.resolver import resolve_llm_config
from app.services.llm.types import LlmConfig

FAKE_KEY = "sk-e2e-fake-key-0123456789"


# ═══════════════════════════════════════════════════════════════════
# 假供应商：一个真的 OpenAI 兼容 Chat Completions 服务
# ═══════════════════════════════════════════════════════════════════

class FakeVendor:
    """记录收到的每一个请求，并按 prompt 内容返回像样的响应。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []

    def record(self, path: str, auth: str, body: dict) -> None:
        self.requests.append({"path": path, "auth": auth, "body": body})

    def paths(self) -> list[str]:
        return [r["path"] for r in self.requests]

    def last_body(self) -> dict:
        return self.requests[-1]["body"]

    def reset(self) -> None:
        self.requests.clear()


def _reply_for(body: dict) -> str:
    """按最后一条消息的内容猜该回什么（模仿各子系统期望的输出格式）。"""
    messages = body.get("messages") or []
    text = " ".join(str(m.get("content") or "") for m in messages)

    if "情绪" in text and "affinity_delta" in text:
        return json.dumps({
            "emotion": "开心", "intensity": 7, "confidence": 0.9, "triggers": ["好消息"],
            "affinity_delta": 2, "affinity_reason": "分享了好消息",
        }, ensure_ascii=False)
    if "摘要" in text:
        return "用户分享了升职的好消息，情绪积极向上。"
    if "记忆" in text and ("提取" in text or "JSON" in text):
        return json.dumps([
            {"content": "用户最近升职了", "category": "事件", "importance": 0.8}
        ], ensure_ascii=False)
    if "矛盾" in text:
        # 有意回「有矛盾」：_detect_contradiction 吞异常后返回 (False, "")，
        # 若断言 False 则调用失败也会「通过」。回 True 才能证明真的往返成功了。
        return json.dumps(
            {"contradiction": True, "reason": "岗位状态冲突"}, ensure_ascii=False
        )
    if "结构化" in text or "改写" in text:
        return "升职 工作 好消息"
    return "好呀，恭喜你！"


def build_fake_vendor_app(vendor: FakeVendor) -> FastAPI:
    app = FastAPI()

    async def _handle(request: Request, path: str):
        body = await request.json()
        vendor.record(path, request.headers.get("authorization", ""), body)

        # 鉴权：Key 不对就像真供应商那样回 401
        if request.headers.get("authorization") != f"Bearer {FAKE_KEY}":
            return _json_response(401, {"error": {"message": "invalid api key"}})

        # 工具调用：请求带 tools 就回一个 tool_call
        if body.get("tools"):
            return _json_response(200, {"choices": [{"message": {
                "content": "",
                "tool_calls": [{
                    "id": "call_e2e", "type": "function",
                    "function": {
                        "name": "update_variables",
                        "arguments": json.dumps(
                            {"patch": [{"op": "replace", "path": "/score", "value": 77}]}
                        ),
                    },
                }],
            }}]})

        content = _reply_for(body)

        # JSON 文本模式降级：system 指令里点名了 update_variables 却没给 tools
        last = (body.get("messages") or [])[-1] if body.get("messages") else {}
        if "update_variables" in str(last.get("content") or ""):
            content = json.dumps({
                "name": "update_variables",
                "arguments": {"patch": [{"op": "replace", "path": "/score", "value": 77}]},
            }, ensure_ascii=False)

        if body.get("stream"):
            return _sse_response(content)
        return _json_response(200, {"choices": [{"message": {"content": content}}]})

    @app.post("/v1/chat/completions")
    async def v1(request: Request):
        return await _handle(request, "/v1/chat/completions")

    @app.post("/beta/chat/completions")
    async def beta(request: Request):
        """DeepSeek 风格的 prefix completion 端点，只有 vendor-a 会被打到。"""
        return await _handle(request, "/beta/chat/completions")

    return app


def _json_response(status: int, payload: dict):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=status, content=payload)


def _sse_response(content: str):
    """把内容切成多帧真 SSE，验证流式分帧解析。"""
    from fastapi.responses import StreamingResponse

    async def gen():
        for ch in content:
            frame = {"choices": [{"delta": {"content": ch}}]}
            yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"
            await asyncio.sleep(0)
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def fake_vendor():
    """在后台线程里跑一个真的 uvicorn 服务，整模块共用。"""
    vendor = FakeVendor()
    port = _free_port()
    config = uvicorn.Config(
        build_fake_vendor_app(vendor), host="127.0.0.1", port=port,
        log_level="warning", lifespan="off",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    import time
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:  # pragma: no cover
        raise RuntimeError("假供应商服务未能启动")

    vendor.base_url = f"http://127.0.0.1:{port}/v1"  # type: ignore[attr-defined]
    yield vendor

    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(autouse=True)
def allow_local_base_url(monkeypatch):
    """假供应商跑在 127.0.0.1 上，需要开发模式放行 http + 环回。"""
    monkeypatch.setattr(settings, "LLM_ALLOW_LOCAL_BASE_URL", True)


@pytest.fixture(autouse=True)
async def real_http_client(monkeypatch):
    """真 httpx 客户端（不被别处的 mock 污染），用完关掉。

    `trust_env=False`：CI / 开发机上常设了 `all_proxy`，httpx 会连 127.0.0.1 也往代理送
    （本机就因此报 `Using SOCKS proxy, but the 'socksio' package is not installed`）。
    假供应商跑在环回地址上，直连即可。这是测试环境的取舍，不影响业务代码——
    生产的共享 client 照旧读环境代理设置。
    """
    import httpx

    from app.services import llm_service

    client = httpx.AsyncClient(
        limits=httpx.Limits(max_keepalive_connections=5, max_connections=20),
        trust_env=False,
    )
    monkeypatch.setattr(llm_service, "_llm_client", client)
    yield
    await client.aclose()


def vendor_a_cfg(vendor) -> LlmConfig:
    """全能力供应商（DeepSeek 那一档）：原生 tools + 原生 prefill。"""
    from app.services.llm.providers import get_provider_spec
    spec = get_provider_spec("deepseek")
    return LlmConfig(
        provider="deepseek", base_url=vendor.base_url, api_key=FAKE_KEY,
        model="vendor-a-model", timeout=15.0,
        supports_tools=spec.supports_tools, prefill_style=spec.prefill_style,
        source="profile", profile_name="vendor-a",
    )


def vendor_b_cfg(vendor) -> LlmConfig:
    """受限供应商（OpenAI 兼容层那一档）：无 tools、无 prefill，两条降级都要走到。"""
    from app.services.llm.providers import PREFILL_NONE
    return LlmConfig(
        provider="openai", base_url=vendor.base_url, api_key=FAKE_KEY,
        model="vendor-b-model", timeout=15.0,
        supports_tools=False, prefill_style=PREFILL_NONE,
        source="profile", profile_name="vendor-b",
    )


@pytest.fixture(params=["vendor-a", "vendor-b"])
def any_vendor(request, fake_vendor):
    """两套配置各跑一遍——「至少 2 个供应商跑通全链路」的执行体。"""
    fake_vendor.reset()
    cfg = vendor_a_cfg(fake_vendor) if request.param == "vendor-a" else vendor_b_cfg(fake_vendor)
    return fake_vendor, cfg


# ═══════════════════════════════════════════════════════════════════
# 各子系统 × 两个供应商
# ═══════════════════════════════════════════════════════════════════


async def test_streaming_chat_over_real_http(any_vendor):
    """聊天主流程：真 SSE 逐帧解析。"""
    from app.services.llm_service import call_deepseek_stream

    vendor, cfg = any_vendor
    with llm_config_scope(cfg):
        tokens = [t async for t in call_deepseek_stream(
            [{"role": "user", "content": "我升职了"}], max_tokens=64
        )]

    assert "".join(tokens) == "好呀，恭喜你！"
    assert len(tokens) > 1, "应逐帧到达，而不是一次性整段"
    assert vendor.last_body()["model"] == cfg.model
    assert vendor.last_body()["stream"] is True


async def test_dialogue_summary(any_vendor):
    """对话摘要（context_service）。"""
    from app.models.message import Message
    from app.services.context_service import compress_history

    vendor, cfg = any_vendor
    messages = [
        Message(conversation_id=None, role="user", content="我升职了"),
        Message(conversation_id=None, role="assistant", content="恭喜！"),
    ]
    with llm_config_scope(cfg):
        summary = await compress_history(messages)

    assert "升职" in summary
    assert vendor.requests, "摘要应真的打到了供应商"


async def test_emotion_and_affinity(any_vendor):
    """情绪 + 好感度（emotion_service.assess_turn）。"""
    from app.services.emotion_service import assess_turn

    _, cfg = any_vendor
    with llm_config_scope(cfg):
        result = await assess_turn(
            recent_messages=[("user", "我升职了！")],
            assistant_reply="恭喜你！",
            persona_name="伶伶", persona_desc="温柔", scenario="",
            affinity_score=10.0, assess_affinity=True,
        )

    assert result.emotion == "开心"
    assert result.affinity_delta == 2


async def test_memory_extraction(any_vendor):
    """记忆抽取（memory.extraction）。"""
    from app.services.memory.extraction import extract_memories_from_dialogues

    _, cfg = any_vendor
    with llm_config_scope(cfg):
        memories = await extract_memories_from_dialogues(
            [{"role": "user", "content": "我最近升职了"}]
        )

    assert len(memories) == 1
    assert "升职" in memories[0].content


async def test_query_rewriting(any_vendor):
    """检索前的 Query 改写。"""
    from app.services.memory.extraction import rewrite_query_for_retrieval

    _, cfg = any_vendor
    with llm_config_scope(cfg):
        out = await rewrite_query_for_retrieval("我升职了", enabled=True)
    assert out


async def test_contradiction_detection(any_vendor):
    """记忆矛盾检测。"""
    from app.services.memory.extraction import _detect_contradiction

    vendor, cfg = any_vendor
    with llm_config_scope(cfg):
        is_contradiction, reason = await _detect_contradiction(
            "用户升职了", "用户还在原岗位", enabled=True
        )

    assert is_contradiction is True
    assert reason == "岗位状态冲突"
    assert vendor.requests


async def test_mvu_update_pass(any_vendor):
    """MVU 变量更新：vendor-a 走原生 tool call，vendor-b 走 JSON 文本降级。

    **两条路径产出的 ops 必须一致** —— 这正是「降级要有实质作用」的意义。
    """
    from app.services.mvu_runtime.update_pass import run_update_pass

    vendor, cfg = any_vendor
    with llm_config_scope(cfg):
        ops, meta = await run_update_pass(
            reply="你的分数涨到了 77。",
            wi_activated=[{
                "comment": "[mvu_update] rules",
                "content": "rules:\n  score:\n    type: number\n",
            }],
            stat_data={"score": 40},
        )

    assert ops == [{"op": "replace", "path": "/score", "value": 77}]
    assert meta["ops"] == 1

    sent = vendor.last_body()
    if cfg.supports_tools:
        assert "tools" in sent, "全能力供应商应下发 tools"
    else:
        assert "tools" not in sent, "不支持 tools 的供应商不该收到 tools 字段"
        # 降级形态：工具 schema 变成最后一条 system 指令
        assert sent["messages"][-1]["role"] == "system"
        assert "update_variables" in sent["messages"][-1]["content"]


async def test_output_contract_tail_continuation(any_vendor):
    """输出契约尾部补全：vendor-a 走 /beta 原生 prefill，vendor-b 走指令式续写降级。"""
    from app.services.llm_service import call_deepseek_stream_prefix

    vendor, cfg = any_vendor
    with llm_config_scope(cfg):
        tokens = [t async for t in call_deepseek_stream_prefix(
            [{"role": "user", "content": "写个状态栏"}],
            prefix_text="正文已经写好了\n<details><summary>【状态栏】</summary>",
            stop=["</details>"],
        )]

    assert "".join(tokens)  # 两条路径都必须真的补出内容

    if cfg.supports_prefill:
        assert vendor.paths()[-1] == "/beta/chat/completions"
        last_msg = vendor.last_body()["messages"][-1]
        assert last_msg["role"] == "assistant" and last_msg.get("prefix") is True
    else:
        assert vendor.paths()[-1] == "/v1/chat/completions", "降级不该去戳 /beta"
        msgs = vendor.last_body()["messages"]
        assert msgs[-2]["role"] == "assistant"
        assert msgs[-1]["role"] == "user" and "继续写" in msgs[-1]["content"]
        assert all("prefix" not in m for m in msgs), "普通端点不认 prefix 标记"


async def test_full_chat_endpoint_through_profile(
    client, auth_headers, test_conversation, fake_vendor, monkeypatch
):
    """端到端：经 HTTP API 建 profile → 绑到对话 → 真聊天走到假供应商。"""
    fake_vendor.reset()

    created = await client.post("/api/v1/llm/profiles", json={
        "name": "e2e-vendor", "provider": "custom", "model": "e2e-model",
        "api_key": FAKE_KEY, "base_url": fake_vendor.base_url,
    }, headers=auth_headers)
    assert created.status_code == 201, created.text

    res = await client.post(
        f"/api/v1/conversations/{test_conversation.id}/chat",
        json={"content": "我升职了", "reply_length": "short"},
        headers=auth_headers,
    )
    assert res.status_code == 200

    assert "message_delta" in res.text
    assert "好呀，恭喜你！" in res.text.replace('\\u", "', "")
    # 真的打到了假供应商，且用的是我们存的 Key 与模型
    assert fake_vendor.requests, "聊天应打到用户配置的供应商"
    assert fake_vendor.requests[0]["auth"] == f"Bearer {FAKE_KEY}"
    assert fake_vendor.requests[0]["body"]["model"] == "e2e-model"


async def test_connection_test_endpoint_against_real_server(
    client, auth_headers, fake_vendor
):
    """「测试连接」按钮打到真服务器：成功与鉴权失败两条路径。"""
    fake_vendor.reset()

    ok = (await client.post("/api/v1/llm/test", json={
        "provider": "custom", "model": "e2e-model",
        "api_key": FAKE_KEY, "base_url": fake_vendor.base_url,
    }, headers=auth_headers)).json()
    assert ok["ok"] is True
    assert ok["latency_ms"] is not None
    assert ok["sample"]

    bad = (await client.post("/api/v1/llm/test", json={
        "provider": "custom", "model": "e2e-model",
        "api_key": "sk-wrong-key-value", "base_url": fake_vendor.base_url,
    }, headers=auth_headers)).json()
    assert bad["ok"] is False
    assert bad["error_kind"] == "auth"
    assert "API Key" in bad["error"]


async def test_chat_reports_readable_error_on_bad_key(
    client, auth_headers, test_conversation, fake_vendor
):
    """Key 错时聊天要给**可读错误**，不是裸 500、也不是笼统「生成中断」。"""
    fake_vendor.reset()

    await client.post("/api/v1/llm/profiles", json={
        "name": "bad-key", "provider": "custom", "model": "e2e-model",
        "api_key": "sk-wrong-key-value", "base_url": fake_vendor.base_url,
    }, headers=auth_headers)

    res = await client.post(
        f"/api/v1/conversations/{test_conversation.id}/chat",
        json={"content": "你好", "reply_length": "short"},
        headers=auth_headers,
    )
    assert res.status_code == 200          # SSE 通道本身是通的
    assert "event: error" in res.text
    assert "API Key" in res.text           # 用户看得懂该去改什么


async def test_unconfigured_user_still_uses_env(test_user):
    """回归：没配 profile 的用户仍走全局 env 配置，存量部署行为不变。"""
    async with AsyncSessionLocal() as session:
        cfg = await resolve_llm_config(session, test_user.id)
    assert cfg.source == "env"
    assert cfg.base_url == settings.DEEPSEEK_BASE_URL.rstrip("/")
    assert cfg.model == settings.DEEPSEEK_MODEL
