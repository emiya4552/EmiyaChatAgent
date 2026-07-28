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
from app.services.regex_processor import RegexProcessor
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
    assert cfg.show_hidden is False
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


def test_card_tags_sit_between_chat_and_account_layers():
    """层级固定为：会话覆盖 > persona/卡 > 账户默认 > 全局默认。"""
    account = {
        "reasoning_parse_prefix": "<account>",
        "reasoning_parse_suffix": "</account>",
    }

    inherited = R.resolve_reasoning_config(
        account,
        {"reasoning_parse_prefix": None, "reasoning_parse_suffix": None},
        persona_tags=(DRAFT_OPEN, DRAFT_CLOSE),
    )
    assert (inherited.parse_prefix, inherited.parse_suffix) == (DRAFT_OPEN, DRAFT_CLOSE)

    explicit = R.resolve_reasoning_config(
        account,
        {"reasoning_parse_prefix": "<session>", "reasoning_parse_suffix": "</session>"},
        persona_tags=(DRAFT_OPEN, DRAFT_CLOSE),
    )
    assert (explicit.parse_prefix, explicit.parse_suffix) == ("<session>", "</session>")

    no_card = R.resolve_reasoning_config(account, {}, persona_tags=None)
    assert (no_card.parse_prefix, no_card.parse_suffix) == ("<account>", "</account>")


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
        {"reasoning_auto_expand": True, "reasoning_show_hidden": True},
        {"reasoning_auto_expand": False, "reasoning_show_hidden": False},
    )
    assert cfg.auto_expand is True
    assert cfg.show_hidden is True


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


def test_infer_card_reasoning_tags_by_running_real_strip_regex():
    """卡级标签从真实 AI_OUTPUT 剥离脚本推断，不解析正则结构或硬编码标签名。"""
    scripts = [{
        "scriptName": "- 不发送思维链 -",
        "findRegex": r"/<draft_notes>[\s\S]*?<\/draft_notes>/gsi",
        "replaceString": "",
        "placement": [2],
        "disabled": False,
        "markdownOnly": True,
        "promptOnly": True,
    }]

    assert R.infer_reasoning_tags(scripts) == (DRAFT_OPEN, DRAFT_CLOSE)


@pytest.mark.parametrize("patch", [
    {"disabled": True},
    {"placement": [0]},
    {"replaceString": "[已隐藏]"},
    {"findRegex": r"/<draft_notes>[\s\S]*$/gsi"},
])
def test_infer_card_reasoning_tags_rejects_non_strip_scripts(patch):
    """只有真实删除 SECRET 且保留 PRE/POST 的 AI_OUTPUT 空替换脚本才可成为卡标签。"""
    script = {
        "findRegex": r"/<draft_notes>[\s\S]*?<\/draft_notes>/gsi",
        "replaceString": "",
        "placement": [2],
        "disabled": False,
        "markdownOnly": True,
        "promptOnly": True,
        **patch,
    }

    assert R.infer_reasoning_tags([script]) is None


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


def test_reasoning_regex_uses_st_placement_and_separate_views():
    """P4：placement=6 只处理 reasoning，display/prompt 两个视图互不串线。"""
    scripts = [
        {
            "scriptName": "仅展示",
            "findRegex": "/秘密/g",
            "replaceString": "[展示隐藏]",
            "placement": [6],
            "disabled": False,
            "markdownOnly": True,
            "promptOnly": False,
        },
        {
            "scriptName": "仅出站",
            "findRegex": "/计划/g",
            "replaceString": "[出站隐藏]",
            "placement": [6],
            "disabled": False,
            "markdownOnly": False,
            "promptOnly": True,
        },
        {
            "scriptName": "正文脚本不能碰 reasoning",
            "findRegex": "/原文/g",
            "replaceString": "错误",
            "placement": [2],
            "disabled": False,
            "markdownOnly": False,
            "promptOnly": False,
        },
    ]
    raw = "原文秘密计划"

    assert RegexProcessor.apply_reasoning_to_text(raw, scripts, view="display") == (
        "原文[展示隐藏]计划"
    )
    assert RegexProcessor.apply_reasoning_to_text(raw, scripts, view="prompt") == (
        "原文秘密[出站隐藏]"
    )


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


async def _attach_card_cot_regex(client, headers, conv_id):
    """模拟导入卡后自动挂载的「不发送思维链」RegexPreset，全程走公开 API。"""
    created = await client.post(
        "/api/v1/regex-presets",
        json={
            "name": "教堂拆除计划 - 内嵌正则",
            "scripts": [{
                "scriptName": "- 不发送思维链 -",
                "findRegex": r"/<draft_notes>[\s\S]*?<\/draft_notes>/gsi",
                "replaceString": "",
                "placement": [2],
                "disabled": False,
                "markdownOnly": True,
                "promptOnly": True,
            }],
        },
        headers=headers,
    )
    assert created.status_code in (200, 201), created.text
    rp_id = created.json()["id"]
    switched = await client.put(
        f"/api/v1/conversations/{conv_id}/regex-preset",
        json={"regex_preset_id": rp_id},
        headers=headers,
    )
    assert switched.status_code == 200, switched.text
    return rp_id


async def _attach_reasoning_scope_regex(
    client,
    headers,
    conv_id,
    *,
    prompt_only: bool,
    markdown_only: bool,
):
    """挂载一条 ST placement=6 脚本，供 P4 的 display/prompt 端到端测试复用。"""
    created = await client.post(
        "/api/v1/regex-presets",
        json={
            "name": f"Reasoning scope {prompt_only}-{markdown_only}",
            "scripts": [{
                "scriptName": "清洗 reasoning",
                "findRegex": "/机密/g",
                "replaceString": "[已清洗]",
                "placement": [6],
                "disabled": False,
                "markdownOnly": markdown_only,
                "promptOnly": prompt_only,
            }],
        },
        headers=headers,
    )
    assert created.status_code in (200, 201), created.text
    rp_id = created.json()["id"]
    switched = await client.put(
        f"/api/v1/conversations/{conv_id}/regex-preset",
        json={"regex_preset_id": rp_id},
        headers=headers,
    )
    assert switched.status_code == 200, switched.text
    return rp_id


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


async def test_card_regex_infers_reasoning_tag_without_manual_config(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """P1 核心验收：卡带 `<draft_notes>` 剥离正则时，默认 `<think>` 配置也能开箱即用。"""
    await _attach_card_cot_regex(client, auth_headers, test_conversation.id)
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks(
            "<draft_no", "tes>", "卡级秘密思考", "</draft_", "notes>", "纯净正文",
        ),
    )

    events = await _chat(client, auth_headers, test_conversation.id)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["final_content"] == "纯净正文"
    assert done["reasoning"] == "卡级秘密思考"

    row = await _assistant_row(test_conversation.id)
    assert row.content == "纯净正文"
    assert row.display_content == "纯净正文"
    assert row.data["reasoning"] == "卡级秘密思考"


async def test_card_data_regex_is_fallback_for_existing_imported_cards(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """RegexPreset 绑定缺失时回读原始 card_data，让已导入存量卡无需迁移也立即生效。"""
    from app.models.conversation import Conversation
    from app.models.persona import Persona

    async with AsyncSessionLocal() as session:
        conv = await session.get(Conversation, test_conversation.id)
        persona = await session.get(Persona, conv.persona_id)
        conv.regex_preset_id = None
        persona.card_data = {
            "spec": "chara_card_v2",
            "data": {
                "extensions": {
                    "regex_scripts": [{
                        "findRegex": r"/<draft_notes>[\s\S]*?<\/draft_notes>/gsi",
                        "replaceString": "",
                        "placement": [2],
                        "disabled": False,
                        "markdownOnly": True,
                        "promptOnly": True,
                    }],
                },
            },
        }
        session.add_all([conv, persona])
        await session.commit()

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks(f"{DRAFT_OPEN}存量卡思考{DRAFT_CLOSE}存量卡正文"),
    )
    events = await _chat(client, auth_headers, test_conversation.id)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["reasoning"] == "存量卡思考"
    assert done["final_content"] == "存量卡正文"


async def test_reasoning_never_reaches_downstream_consumers(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """**硬红线**：契约 / MVU / 记忆 / 摘要 / 情绪拿到的文本里没有思考内容。

    做法是把这些下游真正的入口全部探针化，断言它们收到的字符串里不含思考特征串。
    """
    from app.services import message_pipeline
    from app.services import context_service
    from app.services.memory import extraction as memory_extraction
    from app.services.output_contracts import executor as oc_executor

    # 不设置会话标签，只挂卡自带 `<draft_notes>` 剥离正则；红线必须覆盖导入后的默认态。
    await _attach_card_cot_regex(client, auth_headers, test_conversation.id)
    # 情绪分析是会话开关，且短消息会被服务刻意跳过；显式打开并使用足够长的输入，
    # 才能保证下面的探针覆盖真实 `assess_turn` 入口。
    toggles = await client.patch(
        f"/api/v1/conversations/{test_conversation.id}/toggles",
        json={"analyze_emotion": True},
        headers=auth_headers,
    )
    assert toggles.status_code == 200, toggles.text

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

    # 下游 4/5：记忆抽取与摘要。两者平常由背景任务触发，不能只靠“恰好赶上”的
    # 调度时机断言；这里用同一条已落库的 assistant Message 直接调用真实服务入口，
    # 捕获它们实际会送往 LLM 的 prompt。
    async def _spy_summary_llm(messages, *a, **kw):
        _record("summary", json.dumps(messages, ensure_ascii=False))
        return ""

    async def _spy_memory_llm(*a, **kw):
        messages = kw.get("messages") or (a[0] if a else [])
        _record("memory", json.dumps(messages, ensure_ascii=False))
        return "[]"

    monkeypatch.setattr(
        context_service, "call_deepseek_non_stream", _spy_summary_llm
    )
    monkeypatch.setattr(
        memory_extraction, "call_deepseek_non_stream", _spy_memory_llm
    )

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks(f"{DRAFT_OPEN}{SECRET}{DRAFT_CLOSE}", "干净的正文"),
    )

    await _chat(
        client,
        auth_headers,
        test_conversation.id,
        "我今天遇到了一件很困扰的事，想认真听听你的建议。",
    )

    row = await _assistant_row(test_conversation.id)
    await context_service.update_summary([row])
    await memory_extraction.extract_memories_from_dialogues([
        {"role": row.role, "content": row.content}
    ])

    required_downstreams = {"pipeline", "contract", "emotion", "memory", "summary"}
    assert required_downstreams <= seen.keys(), (
        f"探针未覆盖所有硬红线下游：缺 {required_downstreams - seen.keys()}"
    )
    for name, texts in seen.items():
        for t in texts:
            assert SECRET not in t, f"思考内容漏进了下游 {name}：{t[:120]}"
            # 单独再钉一遍最危险的两个特征：MVU 变量指令与 JSON Patch 载荷。
            assert "UpdateVariable" not in t, f"MVU 变量指令漏进了 {name}"
            assert "999" not in t, f"JSON Patch 载荷漏进了 {name}"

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


async def test_show_hidden_persists_latency_without_fabricating_reasoning(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """P5：显式开启后，无思考文本也显示首 token 等待时长；默认路径仍不造 reasoning。"""
    import asyncio

    updated = await client.patch(
        "/api/v1/users/me",
        json={"account_config": {"reasoning_show_hidden": True}},
        headers=auth_headers,
    )
    assert updated.status_code == 200, updated.text

    async def _delayed_visible_reply(*args, **kwargs):
        await asyncio.sleep(0.02)
        yield LlmStreamChunk(content="没有可见思考的正文")

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        _delayed_visible_reply,
    )
    events = await _chat(client, auth_headers, test_conversation.id)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["reasoning_hidden"] is True
    assert done["reasoning_duration_ms"] >= 10
    assert "reasoning" not in done

    row = await _assistant_row(test_conversation.id)
    assert row.data["reasoning_hidden"] is True
    assert row.data["reasoning_duration_ms"] >= 10
    assert "reasoning" not in row.data

    res = await client.get(
        f"/api/v1/conversations/{test_conversation.id}/messages", headers=auth_headers
    )
    assistant = [m for m in res.json() if m["role"] == "assistant"][0]
    assert assistant["reasoning_hidden"] is True
    assert assistant["reasoning_duration_ms"] >= 10
    assert assistant["reasoning"] is None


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


async def test_reasoning_display_regex_is_derived_without_mutating_raw(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """P4 display 档：SSE/API 返回派生展示版，数据库与可编辑原文保持不变。"""
    await _attach_reasoning_scope_regex(
        client,
        auth_headers,
        test_conversation.id,
        prompt_only=False,
        markdown_only=True,
    )
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("正文", reasoning=["机密推理"]),
    )

    events = await _chat(client, auth_headers, test_conversation.id)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["final_content"] == "正文"
    assert done["reasoning"] == "机密推理"
    assert done["reasoning_display"] == "[已清洗]推理"

    row = await _assistant_row(test_conversation.id)
    assert row.data["reasoning"] == "机密推理"
    assert "reasoning_display" not in row.data

    res = await client.get(
        f"/api/v1/conversations/{test_conversation.id}/messages", headers=auth_headers
    )
    assistant = [m for m in res.json() if m["role"] == "assistant"][0]
    assert assistant["reasoning"] == "机密推理"
    assert assistant["reasoning_display"] == "[已清洗]推理"


async def test_reasoning_prompt_regex_is_applied_just_in_time(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """P4 prompt 档：只改下一轮出站上下文，不改 SSE、UI 展示或数据库原文。"""
    await _attach_reasoning_scope_regex(
        client,
        auth_headers,
        test_conversation.id,
        prompt_only=True,
        markdown_only=False,
    )
    await _set_chat_config(client, auth_headers, test_conversation.id, {
        "reasoning_add_to_prompts": True,
        "reasoning_max_additions": 1,
    })
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("第一轮正文", reasoning=["机密推理"]),
    )
    first = await _chat(client, auth_headers, test_conversation.id, "第一轮")
    first_done = [e for e in first if e["event"] == "message_done"][0]["data"]
    assert first_done["reasoning"] == "机密推理"
    assert first_done["reasoning_display"] == "机密推理"
    first_row = await _assistant_row(test_conversation.id)

    sent: dict = {}

    def _capture(*args, **kwargs):
        sent["messages"] = kwargs.get("messages") or []
        return as_chunks("第二轮正文")(*args, **kwargs)

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks", _capture
    )
    await _chat(client, auth_headers, test_conversation.id, "第二轮")

    prompt = json.dumps(sent["messages"], ensure_ascii=False)
    assert "[已清洗]推理" in prompt
    assert "机密推理" not in prompt
    async with AsyncSessionLocal() as session:
        persisted = await session.get(Message, first_row.id)
        assert persisted.data["reasoning"] == "机密推理"
        assert "reasoning_display" not in persisted.data


async def test_message_api_can_add_edit_and_delete_manual_reasoning(
    client, auth_headers, test_conversation, mock_deepseek_normal
):
    """P2：一个公开端点覆盖 reasoning 的新增、编辑与删除。"""
    await _chat(client, auth_headers, test_conversation.id)
    row = await _assistant_row(test_conversation.id)

    added = await client.patch(
        f"/api/v1/conversations/{test_conversation.id}/messages/{row.id}",
        json={"reasoning": "手动补写的思考"},
        headers=auth_headers,
    )
    assert added.status_code == 200, added.text
    assert added.json()["reasoning"] == "手动补写的思考"
    assert added.json()["reasoning_source"] == "manual"

    edited = await client.patch(
        f"/api/v1/conversations/{test_conversation.id}/messages/{row.id}",
        json={"reasoning": "编辑后的思考"},
        headers=auth_headers,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["reasoning"] == "编辑后的思考"

    deleted = await client.patch(
        f"/api/v1/conversations/{test_conversation.id}/messages/{row.id}",
        json={"reasoning": None},
        headers=auth_headers,
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["reasoning"] is None
    assert deleted.json()["reasoning_source"] is None


async def test_message_edit_run_on_edit_reparses_current_card_tag(
    client, auth_headers, test_conversation, mock_deepseek_normal
):
    """P2 Run on edit：编辑正文时按当前卡标签重切 reasoning，并重新派生双管线。"""
    await _attach_card_cot_regex(client, auth_headers, test_conversation.id)
    await _chat(client, auth_headers, test_conversation.id)
    row = await _assistant_row(test_conversation.id)

    updated = await client.patch(
        f"/api/v1/conversations/{test_conversation.id}/messages/{row.id}",
        json={
            "content": f"{DRAFT_OPEN}编辑时解析的思考{DRAFT_CLOSE}编辑后的正文",
            "run_reasoning_parse": True,
        },
        headers=auth_headers,
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["content"] == "编辑后的正文"
    assert body["display_content"] == "编辑后的正文"
    assert body["reasoning"] == "编辑时解析的思考"
    assert body["reasoning_source"] == "parsed"


async def test_message_update_rejects_message_from_another_conversation(
    client, auth_headers, test_conversation, mock_deepseek_normal
):
    """更新端点同时校验 conversation 与 message 归属，不能只按 message_id 修改。"""
    import uuid

    await _chat(client, auth_headers, test_conversation.id)
    row = await _assistant_row(test_conversation.id)
    res = await client.patch(
        f"/api/v1/conversations/{uuid.uuid4()}/messages/{row.id}",
        json={"reasoning": "越权写入"},
        headers=auth_headers,
    )
    assert res.status_code == 404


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
    assert done["message_id"]
    assert done["final_content"] == ""
    row = await _assistant_row(test_conversation.id)
    assert row.content == ""
    assert row.data["reasoning"] == "想了很久但没写正文"


async def test_continue_appends_to_last_assistant_without_new_message_rows(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """P3 通用 Continue：只更新最后一条 assistant，不伪造用户消息或新增 assistant 楼层。"""
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("第一段。"),
    )
    await _chat(client, auth_headers, test_conversation.id, "开始")
    target = await _assistant_row(test_conversation.id)

    sent: dict = {}

    def _capture(*args, **kwargs):
        sent["messages"] = kwargs.get("messages") or []
        return as_chunks("第二段。")(*args, **kwargs)

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks", _capture
    )
    res = await client.post(
        f"/api/v1/conversations/{test_conversation.id}/continue",
        json={"reply_length": "short"},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    events = _parse_sse(res.text)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["message_id"] == str(target.id)
    assert done["final_content"] == "第一段。第二段。"
    assert "继续" in json.dumps(sent["messages"], ensure_ascii=False)

    from sqlalchemy import func, select
    async with AsyncSessionLocal() as session:
        counts = dict((await session.execute(
            select(Message.role, func.count())
            .where(Message.conversation_id == test_conversation.id)
            .group_by(Message.role)
        )).all())
    assert counts == {"assistant": 1, "user": 1}


async def test_continue_reasoning_only_keeps_existing_visible_reply(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """Continue 新一段只有 reasoning 时，SSE 与数据库都必须保留已有正文。"""
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("已有正文。"),
    )
    await _chat(client, auth_headers, test_conversation.id, "开始")
    target = await _assistant_row(test_conversation.id)

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks(reasoning=("继续时新增的思考",)),
    )
    res = await client.post(
        f"/api/v1/conversations/{test_conversation.id}/continue",
        json={},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    events = _parse_sse(res.text)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["message_id"] == str(target.id)
    assert done["final_content"] == "已有正文。"
    assert done["final_display_content"] == "已有正文。"
    assert "继续时新增的思考" in done["reasoning"]

    row = await _assistant_row(test_conversation.id)
    assert row.content == done["final_content"]
    assert row.display_content == done["final_display_content"]
    assert "继续时新增的思考" in row.data["reasoning"]


async def test_continue_from_reasoning_forces_thought_into_prompt_when_injection_off(
    client, auth_headers, test_conversation, mock_deepseek_normal, monkeypatch
):
    """P3 特例：只有思考没正文时，无视 add_to_prompts=off，把半截思考送回继续完成。"""
    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks",
        as_chunks("临时正文"),
    )
    await _chat(client, auth_headers, test_conversation.id, "开始")
    target = await _assistant_row(test_conversation.id)
    prepared = await client.patch(
        f"/api/v1/conversations/{test_conversation.id}/messages/{target.id}",
        json={"content": "", "reasoning": "尚未完成的关键推理"},
        headers=auth_headers,
    )
    assert prepared.status_code == 200, prepared.text

    sent: dict = {}

    def _capture(*args, **kwargs):
        sent["messages"] = kwargs.get("messages") or []
        return as_chunks("最终正文。")(*args, **kwargs)

    monkeypatch.setattr(
        "app.services.chat_service.call_deepseek_stream_chunks", _capture
    )
    res = await client.post(
        f"/api/v1/conversations/{test_conversation.id}/continue",
        json={},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    prompt = json.dumps(sent["messages"], ensure_ascii=False)
    assert "尚未完成的关键推理" in prompt

    events = _parse_sse(res.text)
    done = [e for e in events if e["event"] == "message_done"][0]["data"]
    assert done["message_id"] == str(target.id)
    assert done["final_content"] == "最终正文。"
    assert done["reasoning"] == "尚未完成的关键推理"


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
