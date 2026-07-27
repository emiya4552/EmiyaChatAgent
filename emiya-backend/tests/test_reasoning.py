# -*- coding: utf-8 -*-
"""思维链承接层（ADR-8）。

分三段：
1. **纯函数**：标签切分器（含自定义标签 / 分块边界 / 未闭合 / 嵌套 / 多块 / 大小写）。
2. **配置与能力矩阵**：三层解析、effort → 各供应商请求字段、回灌条数与顺序。
3. **端到端**：走真实 SSE 端点，验证「思考进 `Message.data`、正文纯净、下游全看不到」
   这条硬红线，以及原生 `reasoning_content` 不再被静默丢弃。
"""
import json

import pytest

from app.database import AsyncSessionLocal
from app.models.message import Message
from app.services import reasoning as R
from app.services.config_registry import resolve_reasoning_settings
from app.services.llm.providers import (
    REASONING_BUDGET_PERCENT,
    REASONING_EFFORT_KEYWORD,
    REASONING_ENABLE_THINKING,
    REASONING_NONE,
    REASONING_THINKING_TYPE,
    build_reasoning_params,
    get_provider_spec,
)
from app.services.llm_service import LlmStreamChunk
from app.services.token_budget import annotate_reasoning_usage
from conftest import as_chunks

# 真实卡用的标签（G:\ST_Plugins\cards\1.71.png 教堂拆除计划）——不是 <think>。
DRAFT_OPEN, DRAFT_CLOSE = "<draft_notes>", "</draft_notes>"


def _feed_all(splitter, chunks):
    """把若干分块喂进切分器，返回累积的 (正文, 思考)。"""
    visible, thought = [], []
    for c in chunks:
        v, r = splitter.feed(c)
        visible.append(v)
        thought.append(r)
    v, r = splitter.finish()
    visible.append(v)
    thought.append(r)
    return "".join(visible), "".join(thought)


# ═══════════════════════════════════════════════════════════════════
# 1. 标签切分器
# ═══════════════════════════════════════════════════════════════════


def test_default_think_tag_is_stripped():
    body, thought = R.split_reasoning(
        "开场。<think>先分析一下</think>正文来了。", "<think>", "</think>"
    )
    assert body == "开场。正文来了。"
    assert thought == "先分析一下"


def test_custom_tag_from_real_card():
    """真实卡用 `<draft_notes>`；硬编码 `<think>` 会漏一整段思考进正文。"""
    raw = f"{DRAFT_OPEN}重构现状 / 角色分析 / ooc 检查{DRAFT_CLOSE}教堂的钟声响起。"
    body, thought = R.split_reasoning(raw, DRAFT_OPEN, DRAFT_CLOSE)
    assert body == "教堂的钟声响起。"
    assert thought == "重构现状 / 角色分析 / ooc 检查"
    # 反证：拿默认标签去切同一段文本，思考会原样留在正文里。
    body_wrong, thought_wrong = R.split_reasoning(raw, "<think>", "</think>")
    assert thought_wrong == ""
    assert DRAFT_OPEN in body_wrong


def test_no_tag_content_passes_through_untouched():
    """无思考的普通对话必须一字不改（存量行为回归锁）。"""
    text = "普通回复，没有任何标签。里面还有 < 和 > 这种裸尖括号。"
    body, thought = R.split_reasoning(text, "<think>", "</think>")
    assert body == text
    assert thought == ""


def test_tag_split_across_stream_chunks():
    """标签被分块任意切开也要认出来——流式的核心难点。"""
    splitter = R.ReasoningStreamSplitter(DRAFT_OPEN, DRAFT_CLOSE)
    # `<draft_no` + `tes>` 分两块到；闭合标签同样被切断。
    chunks = ["前言", "<draft_no", "tes>", "想", "一想", "</draft_", "notes>", "正文"]
    body, thought = _feed_all(splitter, chunks)
    assert body == "前言正文"
    assert thought == "想一想"


def test_partial_tag_tail_is_held_back_not_leaked():
    """半截标签必须暂留缓冲区，绝不能当正文先吐出去。"""
    splitter = R.ReasoningStreamSplitter("<think>", "</think>")
    visible, thought = splitter.feed("正文<thi")
    assert visible == "正文"     # `<thi` 被扣住
    assert thought == ""
    visible, thought = splitter.feed("nk>秘密</think>后续")
    assert visible == "后续"
    assert thought == "秘密"


def test_lone_angle_bracket_is_flushed_at_finish():
    """扣住的尾巴最终证明不是标签 → finish 时按正文吐出，不能吞字。"""
    splitter = R.ReasoningStreamSplitter("<think>", "</think>")
    body, thought = _feed_all(splitter, ["结尾<thi"])
    assert body == "结尾<thi"
    assert thought == ""


def test_multiple_blocks_are_joined():
    body, thought = R.split_reasoning(
        "<think>甲</think>正文一<think>乙</think>正文二", "<think>", "</think>"
    )
    assert body == "正文一正文二"
    assert thought == f"甲{R.BLOCK_JOINER}乙"


def test_unterminated_block_becomes_all_reasoning():
    """开了标签没闭合 → 剩下全算思考、正文为空（ST「只有思考没正文」）。"""
    splitter = R.ReasoningStreamSplitter("<think>", "</think>")
    body, thought = _feed_all(splitter, ["正文", "<think>想到一半就断了"])
    assert body == "正文"
    assert thought == "想到一半就断了"
    assert splitter.unterminated is True


def test_nested_same_tag_closes_non_greedy():
    """嵌套同名标签按**非贪婪**闭合——与卡自己那条剥离正则的行为一致。

    卡用的是 `/<draft_notes>[\\s\\S]*?<\\/draft_notes>/gsi`（非贪婪），所以内层先闭合、
    多出来的外层闭合标签留在正文里。与卡对齐比「更聪明」重要：两边行为一致才可预测。
    """
    body, thought = R.split_reasoning(
        "<think>外<think>内</think>尾</think>正文", "<think>", "</think>"
    )
    assert thought == "外<think>内"
    assert body == "尾</think>正文"


def test_tag_matching_is_case_insensitive():
    body, thought = R.split_reasoning("a<THINK>x</Think>b", "<think>", "</think>")
    assert body == "ab"
    assert thought == "x"


def test_empty_tag_disables_parsing():
    """空标签不得让切分器死循环——配置层把它当「关闭解析」。"""
    with pytest.raises(ValueError):
        R.ReasoningStreamSplitter("", "</think>")
    body, thought = R.split_reasoning("原文", "", "")
    assert (body, thought) == ("原文", "")


# ═══════════════════════════════════════════════════════════════════
# 2. 配置解析 + 能力矩阵
# ═══════════════════════════════════════════════════════════════════


def test_defaults_are_safe():
    """默认：承接开、解析开、标签是 R1 的、**回灌关**。"""
    cfg = R.resolve_reasoning_config(None, None)
    assert cfg.enabled is True
    assert cfg.auto_parse is True
    assert (cfg.parse_prefix, cfg.parse_suffix) == ("<think>", "</think>")
    assert cfg.effort == "auto"
    assert cfg.add_to_prompts is False      # ← 硬要求：默认不回灌
    assert cfg.auto_expand is False
    assert cfg.parse_active is True
    assert cfg.inject_active is False


def test_chat_config_overrides_account_default():
    """会话覆盖 > 账户默认（每张卡的标签不同，必须能按会话改）。"""
    account = {"reasoning_parse_prefix": "<think>", "reasoning_parse_suffix": "</think>"}
    cfg = R.resolve_reasoning_config(
        account,
        {"reasoning_parse_prefix": DRAFT_OPEN, "reasoning_parse_suffix": DRAFT_CLOSE},
    )
    assert (cfg.parse_prefix, cfg.parse_suffix) == (DRAFT_OPEN, DRAFT_CLOSE)


def test_chat_config_null_means_inherit():
    """会话值为 null = 继承账户默认（维度 B 语义），不是「设成假」。"""
    account = {"reasoning_enabled": False, "reasoning_effort": "high"}
    cfg = R.resolve_reasoning_config(
        account, {"reasoning_enabled": None, "reasoning_effort": None}
    )
    assert cfg.enabled is False
    assert cfg.effort == "high"


def test_account_only_keys_ignore_chat_config():
    """只在账户层登记的键不认会话覆盖（没有 per-conversation 语义）。"""
    cfg = R.resolve_reasoning_config(
        {"reasoning_auto_expand": True}, {"reasoning_auto_expand": False}
    )
    assert cfg.auto_expand is True


def test_illegal_values_fall_back_to_default():
    values = resolve_reasoning_settings(
        {"reasoning_effort": "ludicrous", "reasoning_max_additions": -5}
    )
    assert values["reasoning_effort"] == "auto"
    assert values["reasoning_max_additions"] == 0     # clamp 到下界


def test_parse_active_false_when_prefix_blank():
    """标签被清空 → 解析静默关闭，不炸。"""
    cfg = R.resolve_reasoning_config({"reasoning_parse_prefix": ""})
    assert cfg.parse_active is False


@pytest.mark.parametrize(
    "style,effort,expected",
    [
        # OpenAI 风格关键字：ST 的 Minimum→minimal、Maximum 无对应→顶到 high
        (REASONING_EFFORT_KEYWORD, "minimum", {"reasoning_effort": "minimal"}),
        (REASONING_EFFORT_KEYWORD, "medium", {"reasoning_effort": "medium"}),
        (REASONING_EFFORT_KEYWORD, "maximum", {"reasoning_effort": "high"}),
        # auto = 什么都不发，完全交给供应商默认
        (REASONING_EFFORT_KEYWORD, "auto", {}),
        # 只能开关思考的（GLM / Kimi）：档位信息丢弃，但思考要开
        (REASONING_THINKING_TYPE, "high", {"thinking": {"type": "enabled"}}),
        (REASONING_THINKING_TYPE, "low", {"thinking": {"type": "enabled"}}),
        (REASONING_THINKING_TYPE, "auto", {}),
        # **不支持的供应商：一律空 dict = 不发参数、不报错**（验收标准）
        (REASONING_NONE, "high", {}),
        (REASONING_NONE, "auto", {}),
    ],
)
def test_effort_mapping(style, effort, expected):
    assert build_reasoning_params(style, effort, max_tokens=4000) == expected


def test_claude_budget_is_percentage_of_max_tokens():
    """Claude 风格按 max_tokens 百分比换算（ST 官方：15/25/50/95%）。"""
    got = build_reasoning_params(REASONING_BUDGET_PERCENT, "medium", max_tokens=8000)
    assert got == {"thinking": {"type": "enabled", "budget_tokens": 4000}}
    # 下限 1024：小 max_tokens 时不能算出个 API 会拒的值
    got = build_reasoning_params(REASONING_BUDGET_PERCENT, "minimum", max_tokens=500)
    assert got["thinking"]["budget_tokens"] == 1024
    # 思考预算必须真的小于输出上限，否则没额度写正文
    got = build_reasoning_params(REASONING_BUDGET_PERCENT, "maximum", max_tokens=2000)
    assert got["thinking"]["budget_tokens"] < 2000


def test_claude_budget_capped_when_not_streaming():
    got = build_reasoning_params(
        REASONING_BUDGET_PERCENT, "high", max_tokens=200000, stream=False
    )
    assert got["thinking"]["budget_tokens"] == 21333


def test_qwen_enable_thinking_style():
    got = build_reasoning_params(REASONING_ENABLE_THINKING, "low", max_tokens=4000)
    assert got["enable_thinking"] is True
    assert got["thinking_budget"] == 1000


@pytest.mark.parametrize(
    "provider,can_request,can_pick_level",
    [
        ("deepseek", True, True),
        ("openai", True, True),
        ("anthropic", True, True),
        ("gemini", True, True),
        ("openrouter", True, True),
        ("glm", True, False),        # 只能开关思考
        ("moonshot", True, False),
        ("custom", False, False),    # 保守：只收不发
    ],
)
def test_provider_capability_bits(provider, can_request, can_pick_level):
    spec = get_provider_spec(provider)
    assert spec.supports_reasoning is can_request
    assert spec.supports_reasoning_effort is can_pick_level


# ═══════════════════════════════════════════════════════════════════
# 3. 回灌控制
# ═══════════════════════════════════════════════════════════════════


def _history():
    return [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1", "reasoning": "想1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2", "reasoning": "想2"},
        {"role": "user", "content": "u3"},
    ]


def test_history_injection_off_by_default_strips_reasoning_key():
    """默认关：正文一字不改，且 reasoning 键被摘掉（不可能漏进 prompt）。"""
    cfg = R.resolve_reasoning_config(None, None)
    out = R.apply_reasoning_to_history(_history(), cfg)
    assert [m["content"] for m in out] == ["u1", "a1", "u2", "a2", "u3"]
    assert all("reasoning" not in m for m in out)


def test_history_injection_wraps_and_counts_from_the_end():
    """开启后从**末尾**往前数 max_additions 块——越近的思考越有参考价值。"""
    cfg = R.resolve_reasoning_config(
        {"reasoning_add_to_prompts": True, "reasoning_max_additions": 1}
    )
    out = R.apply_reasoning_to_history(_history(), cfg)
    assert out[1]["content"] == "a1"                       # 更早那条没被注入
    assert out[3]["content"] == "<think>想2</think>\na2"   # 只注入最后一条
    assert all("reasoning" not in m for m in out)


def test_history_injection_respects_larger_max_additions():
    cfg = R.resolve_reasoning_config(
        {"reasoning_add_to_prompts": True, "reasoning_max_additions": 5}
    )
    out = R.apply_reasoning_to_history(_history(), cfg)
    assert out[1]["content"].startswith("<think>想1</think>")
    assert out[3]["content"].startswith("<think>想2</think>")


def test_history_injection_zero_means_unlimited():
    cfg = R.resolve_reasoning_config(
        {"reasoning_add_to_prompts": True, "reasoning_max_additions": 0}
    )
    out = R.apply_reasoning_to_history(_history(), cfg)
    assert out[1]["content"].startswith("<think>")
    assert out[3]["content"].startswith("<think>")


def test_history_injection_uses_configured_wrappers():
    cfg = R.resolve_reasoning_config({
        "reasoning_add_to_prompts": True,
        "reasoning_max_additions": 1,
        "reasoning_prompt_prefix": "[思考]",
        "reasoning_prompt_suffix": "[/思考]",
        "reasoning_prompt_separator": " || ",
    })
    out = R.apply_reasoning_to_history(_history(), cfg)
    assert out[3]["content"] == "[思考]想2[/思考] || a2"


def test_history_injection_disabled_when_master_switch_off():
    """总开关关掉时，即便 add_to_prompts=True 也不回灌。"""
    cfg = R.resolve_reasoning_config(
        {"reasoning_enabled": False, "reasoning_add_to_prompts": True}
    )
    assert cfg.inject_active is False
    out = R.apply_reasoning_to_history(_history(), cfg)
    assert out[3]["content"] == "a2"


# ═══════════════════════════════════════════════════════════════════
# 4. token 预算
# ═══════════════════════════════════════════════════════════════════


def test_token_budget_reports_reasoning_usage():
    report = {"reserved_output": 500, "max_context": 8000}
    got = annotate_reasoning_usage(report, reasoning_text="想" * 400, reply_text="正文")
    assert got["reasoning"]["reasoning_tokens"] > 0
    assert got["reasoning"]["output_reserved"] == 500
    assert got["reasoning"]["exhausted"] is True     # 思考吃光了输出配额
    assert got["max_context"] == 8000                # 原字段不动


def test_token_budget_untouched_without_reasoning():
    report = {"reserved_output": 500}
    assert annotate_reasoning_usage(report, reasoning_text="", reply_text="x") == report


# ═══════════════════════════════════════════════════════════════════
# 5. 端到端（真实 SSE 端点）
# ═══════════════════════════════════════════════════════════════════


def _parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        name = data = None
        for line in block.split("\n"):
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if name and data:
            events.append({"event": name, "data": json.loads(data)})
    return events


async def _chat(client, headers, conv_id, content="你好"):
    res = await client.post(
        f"/api/v1/conversations/{conv_id}/chat",
        json={"content": content, "reply_length": "short"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    return _parse_sse(res.text)


async def _assistant_row(conv_id):
    from sqlalchemy import select
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(Message)
            .where(Message.conversation_id == conv_id, Message.role == "assistant")
            .order_by(Message.created_at.desc())
        )).scalars().all()
        return rows[0] if rows else None


async def _set_chat_config(client, headers, conv_id, cfg: dict):
    res = await client.put(
        f"/api/v1/conversations/{conv_id}/config",
        json={"chat_config": cfg},
        headers=headers,
    )
    assert res.status_code == 200, res.text


async def test_native_reasoning_is_captured_not_dropped(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """原生 `reasoning_content` 不再被静默丢弃（缺口 1）。"""
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("正", "文", reasoning=["让我想想…", "结论是打招呼"]),
    )

    events = await _chat(client, auth_headers, test_conversation.id)

    # 思考走独立事件，绝不出现在 message_delta 里
    thoughts = [e["data"]["content"] for e in events if e["event"] == "reasoning_delta"]
    assert thoughts == ["让我想想…", "结论是打招呼"]
    deltas = "".join(
        e["data"]["content"] for e in events if e["event"] == "message_delta"
    )
    assert deltas == "正文"

    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["reasoning"] == "让我想想…结论是打招呼"
    assert done["reasoning_source"] == "native"
    assert done["final_content"] == "正文"

    row = await _assistant_row(test_conversation.id)
    assert row.content == "正文"                       # 正文纯净
    assert row.data["reasoning"] == "让我想想…结论是打招呼"
    assert row.data["reasoning_source"] == "native"


async def test_tag_reasoning_stripped_with_custom_card_tag(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """真实卡的 `<draft_notes>`：思考剥离、正文纯净、落 `Message.data`。"""
    await _set_chat_config(client, auth_headers, test_conversation.id, {
        "reasoning_parse_prefix": DRAFT_OPEN,
        "reasoning_parse_suffix": DRAFT_CLOSE,
    })
    # 故意把标签切在分块边界上——流式最容易漏的地方。
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("<draft_no", "tes>", "ooc 检查", "通过", "</draft_", "notes>", "钟声响起。"),
    )

    events = await _chat(client, auth_headers, test_conversation.id)

    deltas = "".join(
        e["data"]["content"] for e in events if e["event"] == "message_delta"
    )
    assert deltas == "钟声响起。"
    assert DRAFT_OPEN not in deltas and "draft" not in deltas
    thoughts = "".join(
        e["data"]["content"] for e in events if e["event"] == "reasoning_delta"
    )
    assert thoughts == "ooc 检查通过"

    row = await _assistant_row(test_conversation.id)
    assert row.content == "钟声响起。"
    assert row.display_content == "钟声响起。"
    assert row.data["reasoning"] == "ooc 检查通过"
    assert row.data["reasoning_source"] == "parsed"


async def test_reasoning_never_reaches_downstream_consumers(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """**硬红线**：契约 / MVU / 记忆 / 摘要 / 情绪拿到的文本里没有思考内容。

    做法是把这些下游真正的入口全部探针化，断言它们收到的字符串里不含思考特征串。
    """
    from app.services import message_pipeline
    from app.services.output_contracts import executor as oc_executor

    # 思考里塞一个**真的 MVU 变量指令** + 契约会认的结构：这是最危险的情形——
    # 若思考漏进下游，MVU 会从思考里解析出变量写入，契约会把思考当正文判违约。
    SECRET = (
        "这段思考绝不能被下游看到"
        "<UpdateVariable><JSONPatch>[{\"op\":\"replace\",\"path\":\"/score\",\"value\":999}]"
        "</JSONPatch></UpdateVariable>"
    )
    seen: dict[str, list[str]] = {}

    def _record(name, text):
        seen.setdefault(name, []).append(text or "")

    # 下游 1：assistant 文本管道（display 正则 + MVU 内联 <UpdateVariable> 解析）
    orig_pipeline = message_pipeline.process_assistant_message_text

    async def _spy_pipeline(text, *a, **kw):
        _record("pipeline", text)
        return await orig_pipeline(text, *a, **kw)

    monkeypatch.setattr(
        "app.services.langgraph.nodes.process_assistant_message_text",
        _spy_pipeline, raising=False,
    )
    monkeypatch.setattr(message_pipeline, "process_assistant_message_text", _spy_pipeline)

    # 下游 2：输出契约执行器
    orig_enforce = oc_executor.enforce_visible_output_contract

    async def _spy_enforce(*a, **kw):
        _record("contract", kw.get("content"))
        return await orig_enforce(*a, **kw)

    monkeypatch.setattr(
        "app.services.chat_service.enforce_visible_output_contract", _spy_enforce
    )

    # 下游 3：情绪 / 好感度感知
    async def _spy_assess(*a, **kw):
        _record("emotion", kw.get("assistant_reply") or (a[1] if len(a) > 1 else ""))
        raise RuntimeError("stop here")  # 断言用，不需要真跑完

    monkeypatch.setattr("app.services.langgraph.nodes.assess_turn", _spy_assess)

    # 下游 4：记忆抽取
    async def _spy_extract(*a, **kw):
        _record("memory", json.dumps(a[0] if a else "", ensure_ascii=False))
        return []

    monkeypatch.setattr(
        "app.services.memory.extraction.extract_memories_from_dialogues",
        _spy_extract, raising=False,
    )

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks(f"<think>{SECRET}</think>", "干净的正文"),
    )

    await _chat(client, auth_headers, test_conversation.id)

    assert seen, "探针一个都没被调到，测试本身失效了"
    for name, texts in seen.items():
        for t in texts:
            assert SECRET not in t, f"思考内容漏进了下游 {name}：{t[:120]}"
            # 单独再钉一遍最危险的两个特征：MVU 变量指令与 JSON Patch 载荷。
            assert "UpdateVariable" not in t, f"MVU 变量指令漏进了 {name}"
            assert "999" not in t, f"JSON Patch 载荷漏进了 {name}"

    row = await _assistant_row(test_conversation.id)
    assert SECRET not in row.content
    assert SECRET not in (row.display_content or "")
    assert "UpdateVariable" not in row.content     # 落库的正文也不含变量指令
    assert row.data["reasoning"] == SECRET         # 思考本身完整保留在 data 里


async def test_plain_conversation_writes_no_reasoning_data(
    client, auth_headers, test_conversation, mock_deepseek_normal
):
    """无思考的普通对话：`Message.data` 保持 NULL，事件里没有 reasoning 键。"""
    events = await _chat(client, auth_headers, test_conversation.id)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert "reasoning" not in done
    assert not [e for e in events if e["event"] == "reasoning_delta"]
    row = await _assistant_row(test_conversation.id)
    assert row.data is None


async def test_reasoning_disabled_keeps_tags_in_content(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """承接层关掉 = 完全恢复改造前行为（标签原样留在正文里）。"""
    await _set_chat_config(
        client, auth_headers, test_conversation.id, {"reasoning_enabled": False}
    )
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("<think>旧行为</think>正文"),
    )
    events = await _chat(client, auth_headers, test_conversation.id)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert "reasoning" not in done
    row = await _assistant_row(test_conversation.id)
    assert "<think>旧行为</think>" in row.content
    assert row.data is None


async def test_history_default_does_not_send_reasoning_back(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """默认不回灌：下一轮的 prompt 里找不到上一轮的思考。"""
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("回复一", reasoning=["机密思考"]),
    )
    await _chat(client, auth_headers, test_conversation.id, "第一轮")

    sent: dict = {}

    def _capture(*args, **kwargs):
        sent["messages"] = kwargs.get("messages") or []
        return as_chunks("回复二")(*args, **kwargs)

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks", _capture
    )
    await _chat(client, auth_headers, test_conversation.id, "第二轮")

    prompt = json.dumps(sent["messages"], ensure_ascii=False)
    assert "回复一" in prompt          # 历史正文照常带
    assert "机密思考" not in prompt    # 思考不带


async def test_history_injection_sends_reasoning_back_when_enabled(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """开启 add_to_prompts 后，上一轮思考按配置包裹后回灌。"""
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("回复一", reasoning=["值得带回去的思考"]),
    )
    await _chat(client, auth_headers, test_conversation.id, "第一轮")

    await _set_chat_config(client, auth_headers, test_conversation.id, {
        "reasoning_add_to_prompts": True,
        "reasoning_max_additions": 1,
    })

    sent: dict = {}

    def _capture(*args, **kwargs):
        sent["messages"] = kwargs.get("messages") or []
        return as_chunks("回复二")(*args, **kwargs)

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks", _capture
    )
    await _chat(client, auth_headers, test_conversation.id, "第二轮")

    prompt = json.dumps(sent["messages"], ensure_ascii=False)
    assert "值得带回去的思考" in prompt
    assert "<think>" in prompt


async def test_messages_endpoint_exposes_reasoning(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """历史消息读取接口要把 `data.reasoning` 摊平出来，但不外泄整包 data。"""
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("正文", reasoning=["历史思考"]),
    )
    await _chat(client, auth_headers, test_conversation.id)

    res = await client.get(
        f"/api/v1/conversations/{test_conversation.id}/messages", headers=auth_headers
    )
    assert res.status_code == 200
    assistant = [m for m in res.json() if m["role"] == "assistant"][0]
    assert assistant["reasoning"] == "历史思考"
    assert assistant["reasoning_source"] == "native"
    assert assistant["content"] == "正文"
    assert "data" not in assistant


async def test_reasoning_only_reply_gives_readable_hint(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """思考吃光输出配额、正文为空时给可操作提示（ST 官方头号常见问题）。"""
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks(reasoning=["想了很久但没写正文"]),
    )
    events = await _chat(client, auth_headers, test_conversation.id)
    deltas = "".join(
        e["data"]["content"] for e in events if e["event"] == "message_delta"
    )
    assert "只输出了思考过程" in deltas
    assert "输出上限" in deltas
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["reasoning"] == "想了很久但没写正文"


async def test_effort_is_forwarded_to_llm_call(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """会话配的 effort 要真的透传到 LLM 调用；关掉请求时不透传。"""
    seen: dict = {}

    def _capture(*args, **kwargs):
        seen["effort"] = kwargs.get("reasoning_effort")
        return as_chunks("ok")(*args, **kwargs)

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks", _capture
    )

    await _set_chat_config(
        client, auth_headers, test_conversation.id, {"reasoning_effort": "high"}
    )
    await _chat(client, auth_headers, test_conversation.id)
    assert seen["effort"] == "high"

    await _set_chat_config(
        client, auth_headers, test_conversation.id, {"reasoning_enabled": False}
    )
    await _chat(client, auth_headers, test_conversation.id)
    assert seen["effort"] is None
