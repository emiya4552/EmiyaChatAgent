# -*- coding: utf-8 -*-
"""LLM 配置持久化 + API + 解析链（ADR-7 的 P2）。

覆盖：
- CRUD、默认 profile 语义、越权隔离
- **密钥永不出站**：响应体全文里不得出现明文 Key；库里存的也不是明文
- base_url SSRF 校验在写入路径上真的生效
- 连通性测试端点（成功 / 各类失败）
- 解析链：对话覆盖 > 账户默认 > 环境变量兜底
- ContextVar 经依赖 / 聊天主流程真的传到了 `llm_service`

**全部用假 Key + MockTransport，不发真实网络请求。**
"""
import json
import uuid

import httpx
import pytest

from app.database import AsyncSessionLocal
from app.models.llm_profile import LlmProfile
from app.services import llm_service
from app.services.llm.context import current_llm_config
from app.services.llm.resolver import resolve_llm_config
from app.services.llm_service import LlmStreamChunk

FAKE_KEY = "sk-fake-abcdefghijklmnop"
OTHER_KEY = "sk-fake-zyxwvutsrqponmlk"


@pytest.fixture
def mock_http(monkeypatch):
    """替换 llm_service 的共享 client，录请求 + 可编排响应。"""
    requests: list[httpx.Request] = []
    state = {"handler": lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": "可用"}}]}
    )}

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return state["handler"](request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(llm_service, "_llm_client", client)
    return requests, (lambda h: state.__setitem__("handler", h))


async def create_profile(client, headers, **overrides):
    payload = {
        "name": "我的 DeepSeek",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "api_key": FAKE_KEY,
    }
    payload.update(overrides)
    res = await client.post("/api/v1/llm/profiles", json=payload, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()


# ─── 供应商预设 ──────────────────────────────────────────────────


async def test_list_providers(client, auth_headers):
    res = await client.get("/api/v1/llm/providers", headers=auth_headers)
    assert res.status_code == 200
    by_id = {p["id"]: p for p in res.json()}
    assert by_id["deepseek"]["default_base_url"] == "https://api.deepseek.com/v1"
    assert by_id["deepseek"]["supports_prefill"] is True
    assert by_id["openai"]["supports_prefill"] is False
    assert by_id["custom"]["default_base_url"] == ""


async def test_providers_requires_auth(client):
    assert (await client.get("/api/v1/llm/providers")).status_code in (401, 403)


# ─── 创建与密钥安全 ──────────────────────────────────────────────


async def test_create_uses_provider_default_base_url(client, auth_headers):
    profile = await create_profile(client, auth_headers)
    assert profile["base_url"] == "https://api.deepseek.com/v1"
    assert profile["is_default"] is True        # 第一条自动成为默认
    assert profile["supports_tools"] is True
    assert profile["supports_prefill"] is True


async def test_response_never_contains_plaintext_key(client, auth_headers):
    """硬红线回归锁：创建 / 列表 / 更新的响应体全文都不得出现明文 Key。"""
    created = await client.post("/api/v1/llm/profiles", json={
        "name": "x", "provider": "openai", "model": "gpt-4o", "api_key": FAKE_KEY,
    }, headers=auth_headers)
    assert FAKE_KEY not in created.text
    assert created.json()["has_key"] is True
    assert created.json()["masked_key"] == "sk-…mnop"
    assert "api_key" not in created.json()

    listed = await client.get("/api/v1/llm/profiles", headers=auth_headers)
    assert FAKE_KEY not in listed.text


async def test_key_is_encrypted_at_rest(client, auth_headers):
    """库里存的必须是密文——直接读列，断言拿不到明文。"""
    profile = await create_profile(client, auth_headers)
    async with AsyncSessionLocal() as session:
        row = await session.get(LlmProfile, uuid.UUID(profile["id"]))
        assert row.api_key_encrypted
        assert row.api_key_encrypted != FAKE_KEY
        assert FAKE_KEY not in row.api_key_encrypted


async def test_profile_repr_has_no_key(client, auth_headers):
    profile = await create_profile(client, auth_headers)
    async with AsyncSessionLocal() as session:
        row = await session.get(LlmProfile, uuid.UUID(profile["id"]))
        assert "api_key" not in repr(row)


# ─── base_url 校验落在写入路径上 ─────────────────────────────────


@pytest.mark.parametrize("bad_url", [
    "https://169.254.169.254/v1",
    "https://10.1.2.3/v1",
    "http://api.example.com/v1",
    "https://user:pw@api.example.com/v1",
])
async def test_create_rejects_unsafe_base_url(client, auth_headers, bad_url):
    res = await client.post("/api/v1/llm/profiles", json={
        "name": "bad", "provider": "custom", "model": "m",
        "api_key": FAKE_KEY, "base_url": bad_url,
    }, headers=auth_headers)
    assert res.status_code == 400, res.text


async def test_custom_provider_requires_base_url(client, auth_headers):
    res = await client.post("/api/v1/llm/profiles", json={
        "name": "bad", "provider": "custom", "model": "m", "api_key": FAKE_KEY,
    }, headers=auth_headers)
    assert res.status_code == 400
    assert "Base URL" in res.json()["detail"]


async def test_unknown_provider_falls_back_to_custom(client, auth_headers):
    # 用 example.com：DNS 复查会真去解析，得挑一个稳定可解析的公网域名。
    res = await client.post("/api/v1/llm/profiles", json={
        "name": "x", "provider": "not-a-real-vendor", "model": "m",
        "api_key": FAKE_KEY, "base_url": "https://example.com/v1",
    }, headers=auth_headers)
    assert res.status_code == 201
    assert res.json()["provider"] == "custom"


async def test_create_rejects_unresolvable_host(client, auth_headers):
    """域名解析不了就别让存——存下来只会在聊天时才炸，那时更难查。"""
    res = await client.post("/api/v1/llm/profiles", json={
        "name": "x", "provider": "custom", "model": "m", "api_key": FAKE_KEY,
        "base_url": "https://no-such-host.invalid/v1",
    }, headers=auth_headers)
    assert res.status_code == 400
    assert "解析" in res.json()["detail"]


# ─── 更新语义 ────────────────────────────────────────────────────


async def test_update_without_api_key_keeps_existing(client, auth_headers):
    """改模型名不该逼用户重输 Key。"""
    profile = await create_profile(client, auth_headers)
    res = await client.patch(
        f"/api/v1/llm/profiles/{profile['id']}",
        json={"model": "deepseek-reasoner"}, headers=auth_headers,
    )
    assert res.status_code == 200
    assert res.json()["model"] == "deepseek-reasoner"
    assert res.json()["has_key"] is True
    assert res.json()["masked_key"] == "sk-…mnop"


async def test_update_with_empty_api_key_clears_it(client, auth_headers):
    profile = await create_profile(client, auth_headers)
    res = await client.patch(
        f"/api/v1/llm/profiles/{profile['id']}",
        json={"api_key": ""}, headers=auth_headers,
    )
    assert res.json()["has_key"] is False
    assert res.json()["masked_key"] == ""


async def test_update_with_new_api_key_replaces(client, auth_headers):
    profile = await create_profile(client, auth_headers)
    res = await client.patch(
        f"/api/v1/llm/profiles/{profile['id']}",
        json={"api_key": OTHER_KEY}, headers=auth_headers,
    )
    assert res.json()["masked_key"] == "sk-…nmlk"
    assert OTHER_KEY not in res.text


async def test_switching_provider_switches_preset_base_url(client, auth_headers):
    """换供应商但没显式改地址时，base_url 要跟着换，否则会继续打到旧家。"""
    profile = await create_profile(client, auth_headers)
    res = await client.patch(
        f"/api/v1/llm/profiles/{profile['id']}",
        json={"provider": "openai", "model": "gpt-4o"}, headers=auth_headers,
    )
    assert res.json()["base_url"] == "https://api.openai.com/v1"
    assert res.json()["supports_prefill"] is False


async def test_timeout_is_clamped(client, auth_headers):
    profile = await create_profile(client, auth_headers, timeout_seconds=99999)
    assert profile["timeout_seconds"] == 300.0
    res = await client.patch(
        f"/api/v1/llm/profiles/{profile['id']}",
        json={"timeout_seconds": 0.1}, headers=auth_headers,
    )
    assert res.json()["timeout_seconds"] == 5.0


async def test_supports_tools_override(client, auth_headers):
    profile = await create_profile(
        client, auth_headers, provider="openai", model="gpt-4o",
        supports_tools_override=False,
    )
    assert profile["supports_tools"] is False
    assert profile["supports_tools_override"] is False


# ─── 默认 profile 语义 ───────────────────────────────────────────


async def test_second_profile_is_not_default_until_set(client, auth_headers):
    first = await create_profile(client, auth_headers)
    second = await create_profile(
        client, auth_headers, name="我的 OpenAI", provider="openai", model="gpt-4o",
    )
    assert first["is_default"] is True
    assert second["is_default"] is False

    res = await client.post(
        f"/api/v1/llm/profiles/{second['id']}/default", headers=auth_headers
    )
    assert res.json()["is_default"] is True

    listed = {p["id"]: p for p in (
        await client.get("/api/v1/llm/profiles", headers=auth_headers)
    ).json()}
    assert listed[first["id"]]["is_default"] is False
    assert listed[second["id"]]["is_default"] is True


async def test_deleting_default_promotes_another(client, auth_headers):
    first = await create_profile(client, auth_headers)
    second = await create_profile(
        client, auth_headers, name="备用", provider="openai", model="gpt-4o",
    )
    res = await client.delete(
        f"/api/v1/llm/profiles/{first['id']}", headers=auth_headers
    )
    assert res.status_code == 204

    listed = (await client.get("/api/v1/llm/profiles", headers=auth_headers)).json()
    assert len(listed) == 1
    assert listed[0]["id"] == second["id"]
    assert listed[0]["is_default"] is True


# ─── 越权隔离 ────────────────────────────────────────────────────


async def test_cannot_touch_other_users_profile(client, auth_headers, test_user):
    """别人的 profile 一律当不存在（404，不泄漏「这个 id 存在」）。"""
    other_id = uuid.uuid4()
    async with AsyncSessionLocal() as session:
        from app.models.user import User
        from app.utils.security import hash_password
        other = User(
            id=other_id, email=f"other-{other_id.hex[:8]}@t.com",
            nickname="他人", password_hash=hash_password("x"),
        )
        session.add(other)
        await session.flush()
        foreign = LlmProfile(
            id=uuid.uuid4(), user_id=other_id, name="他人的",
            provider="openai", base_url="https://api.openai.com/v1",
            api_key_encrypted="", model="gpt-4o",
        )
        session.add(foreign)
        await session.commit()
        foreign_id = foreign.id

    assert (await client.patch(
        f"/api/v1/llm/profiles/{foreign_id}", json={"model": "hacked"},
        headers=auth_headers,
    )).status_code == 404
    assert (await client.delete(
        f"/api/v1/llm/profiles/{foreign_id}", headers=auth_headers
    )).status_code == 404
    assert (await client.post(
        f"/api/v1/llm/profiles/{foreign_id}/default", headers=auth_headers
    )).status_code == 404


# ─── 连通性测试端点 ──────────────────────────────────────────────


async def test_connection_test_success(client, auth_headers, mock_http):
    requests, _ = mock_http
    profile = await create_profile(client, auth_headers)

    res = await client.post("/api/v1/llm/test", json={
        "profile_id": profile["id"]
    }, headers=auth_headers)

    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["sample"] == "可用"
    assert body["model"] == "deepseek-chat"
    assert body["latency_ms"] is not None
    # 用的是库里存的 Key（前端没回传）
    assert requests[0].headers["authorization"] == f"Bearer {FAKE_KEY}"


async def test_connection_test_reports_auth_failure(client, auth_headers, mock_http):
    _, set_response = mock_http
    profile = await create_profile(client, auth_headers)
    set_response(lambda req: httpx.Response(401, json={"error": "invalid key"}))

    res = await client.post("/api/v1/llm/test", json={
        "profile_id": profile["id"]
    }, headers=auth_headers)

    # 测试端点永远回 200，成败在 ok 字段里
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False
    assert body["error_kind"] == "auth"
    assert "API Key" in body["error"]


async def test_connection_test_reports_network_failure(client, auth_headers, mock_http):
    _, set_response = mock_http
    profile = await create_profile(client, auth_headers)

    def _boom(req):
        raise httpx.ConnectError("unreachable", request=req)

    set_response(_boom)
    body = (await client.post("/api/v1/llm/test", json={
        "profile_id": profile["id"]
    }, headers=auth_headers)).json()
    assert body["ok"] is False
    assert body["error_kind"] == "connect"


async def test_connection_test_on_unsaved_draft(client, auth_headers, mock_http):
    """还没保存的草稿也能测。"""
    requests, _ = mock_http
    res = await client.post("/api/v1/llm/test", json={
        "provider": "openai", "model": "gpt-4o", "api_key": OTHER_KEY,
    }, headers=auth_headers)
    assert res.json()["ok"] is True
    assert requests[0].headers["authorization"] == f"Bearer {OTHER_KEY}"
    assert str(requests[0].url).startswith("https://api.openai.com/v1")


async def test_connection_test_rejects_unsafe_base_url(client, auth_headers):
    res = await client.post("/api/v1/llm/test", json={
        "provider": "custom", "model": "m", "api_key": FAKE_KEY,
        "base_url": "https://192.168.0.1/v1",
    }, headers=auth_headers)
    assert res.status_code == 400


async def test_connection_test_without_key_is_readable(client, auth_headers):
    res = await client.post("/api/v1/llm/test", json={
        "provider": "openai", "model": "gpt-4o",
    }, headers=auth_headers)
    assert res.status_code == 400
    assert "API Key" in res.json()["detail"]


# ─── 解析链 ──────────────────────────────────────────────────────


async def test_resolve_falls_back_to_env_without_profile(test_user):
    async with AsyncSessionLocal() as session:
        cfg = await resolve_llm_config(session, test_user.id)
    assert cfg.source == "env"


async def test_resolve_uses_account_default(client, auth_headers, test_user):
    await create_profile(client, auth_headers, model="deepseek-chat")
    async with AsyncSessionLocal() as session:
        cfg = await resolve_llm_config(session, test_user.id)
    assert cfg.source == "profile"
    assert cfg.model == "deepseek-chat"
    assert cfg.api_key == FAKE_KEY


async def test_conversation_override_beats_account_default(
    client, auth_headers, test_user
):
    await create_profile(client, auth_headers, model="deepseek-chat")
    other = await create_profile(
        client, auth_headers, name="OpenAI", provider="openai", model="gpt-4o",
    )
    async with AsyncSessionLocal() as session:
        cfg = await resolve_llm_config(
            session, test_user.id, {"llm_profile_id": other["id"]}
        )
    assert cfg.model == "gpt-4o"
    assert cfg.profile_name == "OpenAI"


async def test_dangling_override_falls_back_to_default(client, auth_headers, test_user):
    """profile 被删了但对话还指着它 → 回退账户默认，不炸。"""
    await create_profile(client, auth_headers, model="deepseek-chat")
    async with AsyncSessionLocal() as session:
        cfg = await resolve_llm_config(
            session, test_user.id, {"llm_profile_id": str(uuid.uuid4())}
        )
    assert cfg.model == "deepseek-chat"


async def test_profile_without_key_falls_back_to_env(client, auth_headers, test_user):
    profile = await create_profile(client, auth_headers)
    await client.patch(
        f"/api/v1/llm/profiles/{profile['id']}", json={"api_key": ""},
        headers=auth_headers,
    )
    async with AsyncSessionLocal() as session:
        cfg = await resolve_llm_config(session, test_user.id)
    assert cfg.source == "env"


# ─── 会话级覆盖的落库校验 ────────────────────────────────────────


async def test_conversation_config_accepts_own_profile(
    client, auth_headers, test_conversation
):
    profile = await create_profile(client, auth_headers)
    res = await client.put(
        f"/api/v1/conversations/{test_conversation.id}/config",
        json={"chat_config": {"llm_profile_id": profile["id"]}},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["chat_config"]["llm_profile_id"] == profile["id"]


async def test_conversation_config_rejects_foreign_profile(
    client, auth_headers, test_conversation
):
    """选了个不属于自己的配置必须**硬报错**，不能静默丢弃。"""
    res = await client.put(
        f"/api/v1/conversations/{test_conversation.id}/config",
        json={"chat_config": {"llm_profile_id": str(uuid.uuid4())}},
        headers=auth_headers,
    )
    assert res.status_code == 400
    assert "不存在" in res.json()["detail"]


async def test_conversation_config_rejects_garbage_profile_id(
    client, auth_headers, test_conversation
):
    res = await client.put(
        f"/api/v1/conversations/{test_conversation.id}/config",
        json={"chat_config": {"llm_profile_id": "not-a-uuid"}},
        headers=auth_headers,
    )
    assert res.status_code == 400


async def test_conversation_config_clears_override(
    client, auth_headers, test_conversation
):
    profile = await create_profile(client, auth_headers)
    await client.put(
        f"/api/v1/conversations/{test_conversation.id}/config",
        json={"chat_config": {"llm_profile_id": profile["id"]}},
        headers=auth_headers,
    )
    res = await client.put(
        f"/api/v1/conversations/{test_conversation.id}/config",
        json={"chat_config": {"llm_profile_id": None}},
        headers=auth_headers,
    )
    assert res.status_code == 200
    assert res.json()["chat_config"]["llm_profile_id"] is None


# ─── ContextVar 真的传到了调用点 ─────────────────────────────────


async def test_dependency_binds_config_for_endpoint(client, auth_headers, test_user):
    """`bind_account_llm_config` 依赖里 set 的 ContextVar，端点与后台 task 都要看得到。

    这是 `app/api/deps.py` 那条可行性论证的回归锁：FastAPI 换实现导致依赖不再与端点
    同 task 时，本测试会红。
    """
    import asyncio

    from fastapi import Depends, FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api.deps import bind_account_llm_config

    await create_profile(client, auth_headers, model="deepseek-chat")

    probe = FastAPI()

    @probe.get("/probe")
    async def _probe(_=Depends(bind_account_llm_config)):
        async def _in_task():
            return current_llm_config().model
        return {
            "endpoint": current_llm_config().model,
            "task": await asyncio.create_task(_in_task()),
        }

    async with AsyncClient(
        transport=ASGITransport(app=probe), base_url="http://probe"
    ) as ac:
        body = (await ac.get("/probe", headers=auth_headers)).json()

    assert body["endpoint"] == "deepseek-chat"
    assert body["task"] == "deepseek-chat"


async def test_chat_uses_conversation_profile(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """端到端：会话选了哪条 profile，`llm_service` 里读到的就得是哪条。"""
    await create_profile(client, auth_headers, model="deepseek-chat")
    chosen = await create_profile(
        client, auth_headers, name="会话专用", provider="openai", model="gpt-4o",
    )
    await client.put(
        f"/api/v1/conversations/{test_conversation.id}/config",
        json={"chat_config": {"llm_profile_id": chosen["id"]}},
        headers=auth_headers,
    )

    seen: dict = {}

    async def _capture(*args, **kwargs):
        cfg = current_llm_config()
        seen["model"] = cfg.model
        seen["provider"] = cfg.provider
        seen["profile_name"] = cfg.profile_name
        yield LlmStreamChunk(content="ok")

    monkeypatch.setattr("app.services.chat_service.call_deepseek_stream_chunks", _capture)

    res = await client.post(
        f"/api/v1/conversations/{test_conversation.id}/chat",
        json={"content": "你好", "reply_length": "short"},
        headers=auth_headers,
    )
    assert res.status_code == 200

    assert seen["model"] == "gpt-4o"
    assert seen["provider"] == "openai"
    assert seen["profile_name"] == "会话专用"


async def test_chat_falls_back_to_env_without_profile(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """没配 profile 的用户走全局 env 配置 —— 存量部署行为不变的回归锁。"""
    seen: dict = {}

    async def _capture(*args, **kwargs):
        seen["source"] = current_llm_config().source
        yield LlmStreamChunk(content="ok")

    monkeypatch.setattr("app.services.chat_service.call_deepseek_stream_chunks", _capture)
    res = await client.post(
        f"/api/v1/conversations/{test_conversation.id}/chat",
        json={"content": "你好", "reply_length": "short"},
        headers=auth_headers,
    )
    assert res.status_code == 200
    assert seen["source"] == "env"


async def test_profile_sampling_defaults_apply_to_chat(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """profile 的采样默认要落到主回复调用上（对话没显式设时）。"""
    await create_profile(client, auth_headers, temperature=0.15, top_p=0.55)

    seen: dict = {}

    async def _capture(*args, **kwargs):
        seen.update(kwargs)
        yield LlmStreamChunk(content="ok")

    monkeypatch.setattr("app.services.chat_service.call_deepseek_stream_chunks", _capture)
    await client.post(
        f"/api/v1/conversations/{test_conversation.id}/chat",
        json={"content": "你好", "reply_length": "short"},
        headers=auth_headers,
    )
    assert seen["temperature"] == 0.15
    assert seen["top_p"] == 0.55


async def test_conversation_sampling_beats_profile(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    await create_profile(client, auth_headers, temperature=0.15)
    await client.put(
        f"/api/v1/conversations/{test_conversation.id}/config",
        json={"chat_config": {"temperature": 1.3}},
        headers=auth_headers,
    )

    seen: dict = {}

    async def _capture(*args, **kwargs):
        seen.update(kwargs)
        yield LlmStreamChunk(content="ok")

    monkeypatch.setattr("app.services.chat_service.call_deepseek_stream_chunks", _capture)
    await client.post(
        f"/api/v1/conversations/{test_conversation.id}/chat",
        json={"content": "你好", "reply_length": "short"},
        headers=auth_headers,
    )
    assert seen["temperature"] == 1.3


# ─── 日志不含明文 Key ────────────────────────────────────────────


async def test_logs_never_contain_plaintext_key(
    client, auth_headers, test_conversation, mock_deepseek_normal, caplog
):
    """整条聊天链路（含「本轮 LLM 配置」那条 INFO）都不得把 Key 打进日志。"""
    await create_profile(client, auth_headers)
    with caplog.at_level("DEBUG"):
        await client.post(
            f"/api/v1/conversations/{test_conversation.id}/chat",
            json={"content": "你好", "reply_length": "short"},
            headers=auth_headers,
        )
    blob = "\n".join(r.getMessage() for r in caplog.records)
    assert FAKE_KEY not in blob
    assert json.dumps(blob).count(FAKE_KEY) == 0
