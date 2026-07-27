# -*- coding: utf-8 -*-
"""思维链（Reasoning / CoT）**承接层**（ADR-8）。

本模块只做四件事，**一件都不产生思考**：

1. **接住**   —— 增量把标签式思考块从流式正文里切开（`ReasoningStreamSplitter`）。
2. **存放**   —— 把结果打包成 `Message.data["reasoning"]` 的载荷（`build_reasoning_payload`）。
3. **控回灌** —— 按配置决定要不要把历史思考送回模型（`apply_reasoning_to_history`）。
4. **解析配置** —— 账户默认 → 会话覆盖的三层解析（`resolve_reasoning_config`）。

思考本身来自两处，都不在本模块的职责里：
- **原生推理模型**（R1 / o 系列 / Claude thinking / GLM / Kimi）：走 `delta.reasoning_content`，
  由 `llm_service` 在协议层分流成 `LlmStreamChunk.reasoning`，从不进正文。
- **预设 / 卡要求模型先想再答**：思考裹在自定义标签里混在正文流中，由本模块切开。

⚠️ **标签绝不硬编码**。默认 `<think>`/`</think>`（R1 格式），但真实卡用的是
`<draft_notes>`（`G:\\ST_Plugins\\cards\\1.71.png` 教堂拆除计划）、`<thinking>`、
`<plot>` 等各式各样的标签，故 prefix/suffix 是**会话级可配**项。

**硬红线**：本模块的输出里，`visible` 与 `reasoning` 两条流永不混合。剥离发生在
`chat_service` 的流式消费循环里（管线最上游），因此输出契约校验、MVU 解析、display 正则、
记忆抽取、摘要、情绪分析**结构性地**看不到思考——不是靠它们各自再过滤一遍。
详见 `docs/feat-adr/adr8-reasoning-cot.md` 与 `docs/CODE-MAP.md` §2。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from app.services.config_registry import resolve_reasoning_settings

logger = logging.getLogger(__name__)

# reasoning 的来源，落在 `Message.data["reasoning_source"]`，供前端与诊断区分。
SOURCE_NATIVE = "native"    # 供应商回传的 reasoning_content / reasoning 字段
SOURCE_PARSED = "parsed"    # 从正文里按 prefix/suffix 切出来的
SOURCE_MIXED = "mixed"      # 两者都有（少见：原生模型又被预设要求写标签）

# 多个思考块之间的连接符（同一条回复里出现两段 `<think>…</think>` 时）。
BLOCK_JOINER = "\n\n"


@dataclass(frozen=True)
class ReasoningConfig:
    """一轮对话真正生效的 reasoning 配置（账户默认 → 会话覆盖，已解析完）。"""

    # 承接层总开关。关掉 = 完全恢复改造前行为（思考原样留在正文里）。
    enabled: bool
    # 是否向供应商**请求**思考（对应 ST 的 "Request model reasoning"）。
    request: bool
    # 思考强度档位：auto / minimum / low / medium / high / maximum。auto = 不下发该参数。
    effort: str
    # 是否从正文里切标签式思考（对应 ST 的 "Auto-Parse"）。
    auto_parse: bool
    parse_prefix: str
    parse_suffix: str
    # 前端折叠块是否默认展开。
    auto_expand: bool
    # 是否把历史思考回灌进 prompt。**默认关**——多数供应商不建议多轮带 CoT。
    add_to_prompts: bool
    # 回灌时从末尾算最多带几块（0 = 不限）。
    max_additions: int
    prompt_prefix: str
    prompt_suffix: str
    prompt_separator: str

    @property
    def parse_active(self) -> bool:
        """标签解析是否真的生效（空标签视为关闭，否则 splitter 会退化成死循环）。"""
        return bool(
            self.enabled and self.auto_parse and self.parse_prefix and self.parse_suffix
        )

    @property
    def inject_active(self) -> bool:
        return bool(self.enabled and self.add_to_prompts)


def resolve_reasoning_config(
    account_config: dict | None,
    chat_config: dict | None = None,
) -> ReasoningConfig:
    """解析生效配置：会话覆盖 > 账户默认 > 全局默认（复用 ADR-3/4 的解析器）。

    键与钳制的**唯一事实源**是 `config_registry`；本函数只负责把解析结果装成 dataclass。
    """
    values = resolve_reasoning_settings(account_config, chat_config)
    return ReasoningConfig(
        enabled=bool(values["reasoning_enabled"]),
        request=bool(values["reasoning_request"]),
        effort=str(values["reasoning_effort"]),
        auto_parse=bool(values["reasoning_auto_parse"]),
        parse_prefix=str(values["reasoning_parse_prefix"]),
        parse_suffix=str(values["reasoning_parse_suffix"]),
        auto_expand=bool(values["reasoning_auto_expand"]),
        add_to_prompts=bool(values["reasoning_add_to_prompts"]),
        max_additions=int(values["reasoning_max_additions"]),
        prompt_prefix=str(values["reasoning_prompt_prefix"]),
        prompt_suffix=str(values["reasoning_prompt_suffix"]),
        prompt_separator=str(values["reasoning_prompt_separator"]),
    )


# ── 标签式思考的增量切分器 ────────────────────────────────────────


def _partial_tail_len(haystack: str, needle: str) -> int:
    """`haystack` 末尾有多少个字符可能是 `needle` 的开头（须留在缓冲区里别急着吐）。

    流式分块是任意切的：`<draft_no` + `tes>` 会分两块到。若不回退这段尾巴就直接当正文
    吐出去，标签就永远匹配不上、思考会漏进正文气泡。

    返回 0 表示尾巴不可能是标签开头，整块都能安全吐出。
    """
    max_keep = min(len(haystack), len(needle) - 1)
    for size in range(max_keep, 0, -1):
        if needle.startswith(haystack[-size:]):
            return size
    return 0


class ReasoningStreamSplitter:
    """把 `prefix … suffix` 思考块从**流式**正文里增量切出来。

    用法：每收到一个 content 增量就 `feed()`，流结束时 `finish()` 冲刷缓冲区。
    两个返回值 `(visible_delta, reasoning_delta)` 任一可为空串。

    语义与真实卡的剥离正则（`/<draft_notes>[\\s\\S]*?<\\/draft_notes>/gsi`）对齐：

    - **非贪婪**：遇到的第一个 suffix 即闭合。嵌套同名标签时内层先闭合，剩下的外层
      闭合标签会留在正文里——这正是卡自己那条正则的行为，保持一致比"更聪明"重要。
    - **大小写不敏感**：模型对标签大小写很不讲究（`<Think>` / `<THINK>` 都见过）。
    - **可多块**：一条回复里多段思考按 `BLOCK_JOINER` 拼接。
    - **未闭合**：prefix 之后再没 suffix → 剩下的全算思考，`unterminated=True`。
      对应 ST "消息只有思考没正文" 的情形（`chat_service` 据此给用户可读提示）。
    """

    def __init__(self, prefix: str, suffix: str) -> None:
        if not prefix or not suffix:
            raise ValueError("ReasoningStreamSplitter 需要非空的 prefix / suffix")
        self._prefix = prefix
        self._suffix = suffix
        self._prefix_lower = prefix.lower()
        self._suffix_lower = suffix.lower()
        self._buf = ""
        self._inside = False
        self._blocks_seen = 0
        self._reasoning_chars = 0

    @property
    def unterminated(self) -> bool:
        """流已结束但仍停在思考块里（模型没写闭合标签）。"""
        return self._inside

    @property
    def blocks(self) -> int:
        return self._blocks_seen

    @property
    def had_reasoning(self) -> bool:
        return self._reasoning_chars > 0

    def feed(self, chunk: str) -> tuple[str, str]:
        """吃一个 content 增量，返回 `(可见增量, 思考增量)`。"""
        if not chunk:
            return "", ""
        self._buf += chunk
        return self._drain(flush=False)

    def finish(self) -> tuple[str, str]:
        """流结束：把回退的尾巴按当前状态归属，清空缓冲区。"""
        return self._drain(flush=True)

    def _drain(self, *, flush: bool) -> tuple[str, str]:
        visible: list[str] = []
        reasoning: list[str] = []

        while self._buf:
            target = self._suffix_lower if self._inside else self._prefix_lower
            sink = reasoning if self._inside else visible
            idx = self._buf.lower().find(target)

            if idx >= 0:
                sink.append(self._buf[:idx])
                self._buf = self._buf[idx + len(target):]
                if self._inside:
                    self._inside = False
                else:
                    # 进入新的思考块：非首块要补分隔符，避免多段思考粘成一坨。
                    if self._blocks_seen:
                        reasoning.append(BLOCK_JOINER)
                    self._blocks_seen += 1
                    self._inside = True
                continue

            # 没找到完整标签：回退可能是标签开头的尾巴，其余安全吐出。
            keep = 0 if flush else _partial_tail_len(self._buf, target)
            if keep:
                sink.append(self._buf[:-keep])
                self._buf = self._buf[-keep:]
            else:
                sink.append(self._buf)
                self._buf = ""
            break

        reasoning_text = "".join(reasoning)
        self._reasoning_chars += len(reasoning_text)
        return "".join(visible), reasoning_text


def split_reasoning(text: str, prefix: str, suffix: str) -> tuple[str, str]:
    """一次性版本的标签切分（非流式 / 测试 / 回填历史用）。

    返回 `(正文, 思考)`。语义与 `ReasoningStreamSplitter` 完全一致——它就是用后者实现的，
    避免出现"流式一套、非流式另一套"的漂移。
    """
    if not text or not prefix or not suffix:
        return text or "", ""
    splitter = ReasoningStreamSplitter(prefix, suffix)
    v1, r1 = splitter.feed(text)
    v2, r2 = splitter.finish()
    return v1 + v2, r1 + r2


# ── 存放 ─────────────────────────────────────────────────────────


def build_reasoning_payload(
    *,
    reasoning: str,
    source: str,
    duration_ms: int | None = None,
) -> dict:
    """打包成 `Message.data` 要合并的那几个键。

    只回**非空**载荷该有的键；调用方负责 `data.update(payload)`，这样卡 UI 自己往
    `data` 里塞的东西（TavernHelper `data`，ADR-0008d）不会被覆盖。
    """
    payload: dict = {"reasoning": reasoning, "reasoning_source": source}
    if duration_ms is not None:
        payload["reasoning_duration_ms"] = int(duration_ms)
    return payload


def resolve_source(*, has_native: bool, has_parsed: bool) -> str:
    if has_native and has_parsed:
        return SOURCE_MIXED
    return SOURCE_NATIVE if has_native else SOURCE_PARSED


def read_message_reasoning(data: dict | None) -> str:
    """从 `Message.data` 里安全读出思考文本（缺失 / 类型不对 → 空串）。"""
    if not isinstance(data, dict):
        return ""
    value = data.get("reasoning")
    return value if isinstance(value, str) else ""


# ── 控回灌 ───────────────────────────────────────────────────────


def apply_reasoning_to_history(
    history: list[dict],
    cfg: ReasoningConfig,
) -> list[dict]:
    """按配置把历史思考回灌进 assistant 历史消息（**默认不回灌**）。

    `history` 的元素形如 `{"role", "content", "reasoning"}`——`reasoning` 由
    `nodes._history_message_dict` 从 `Message.data` 带出来。本函数：

    - 关闭（默认）→ 只把 `reasoning` 键摘掉，`content` 一字不改。
    - 开启 → 从**末尾**往前数 `max_additions` 条带思考的 assistant 消息，把
      `prompt_prefix + 思考 + prompt_suffix + separator` 拼在 `content` 前面。

    从末尾算是 ST `Max Additions` 的语义：越近的思考越有参考价值。回灌后的 token 增量
    由 `node_build_prompt` 的既有预算计算自然吃掉（本函数在 `node_prepare_history`
    里调用，早于 `build_prompt_budget_plan`），无需另算一套预算。
    """
    if not history:
        return []

    if not cfg.inject_active:
        return [{k: v for k, v in m.items() if k != "reasoning"} for m in history]

    # 先挑出哪些下标要注入（从后往前数够 max_additions 就停）。
    eligible: list[int] = []
    for idx in range(len(history) - 1, -1, -1):
        item = history[idx]
        if item.get("role") != "assistant":
            continue
        if not read_message_reasoning({"reasoning": item.get("reasoning")}):
            continue
        eligible.append(idx)
        if cfg.max_additions > 0 and len(eligible) >= cfg.max_additions:
            break
    targets = set(eligible)

    out: list[dict] = []
    for idx, item in enumerate(history):
        clean = {k: v for k, v in item.items() if k != "reasoning"}
        if idx in targets:
            thought = str(item.get("reasoning") or "")
            clean["content"] = (
                f"{cfg.prompt_prefix}{thought}{cfg.prompt_suffix}"
                f"{cfg.prompt_separator}{clean.get('content') or ''}"
            )
        out.append(clean)

    if targets:
        logger.info(
            "[提示词注入] reasoning 回灌 %d 块（max_additions=%s）",
            len(targets), cfg.max_additions or "不限",
        )
    return out
