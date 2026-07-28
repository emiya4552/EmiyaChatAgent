# -*- coding: utf-8 -*-
"""正则后处理：应用 ST 预设/正则预设中的 regex_scripts。

使用 `regex` 模块（PyPI）替代 stdlib `re`，原因：
  - 支持不定长 lookbehind（JS ES2018+ 等价）
  - 支持 `(?<name>...)` / `\\k<name>` JS 风格命名组
  - 支持 `\\p{...}` Unicode 属性
  - 编译失败抛 `regex.error`，与 Python re 行为一致

JS ↔ Python 正则兼容层（详见 ADR-0015 / 0016）：
  - findRegex / replaceString 里的 JS 语义会被改写成 Python regex 模块语义
  - parse_js_regex 默认开启 ASCII flag，对齐 JS \\d/\\w/\\s/\\b 仅 ASCII 行为
  - substituteRegex 字段决定是否在 findRegex / replaceString 里跑 ST 宏
"""
from __future__ import annotations

import logging

import regex

logger = logging.getLogger(__name__)

# JS regex flags → Python regex flags
_FLAG_MAP: dict[str, int] = {
    "i": regex.IGNORECASE,
    "m": regex.MULTILINE,
    "s": regex.DOTALL,
    # JS 的 g/u/y/d 在 Python 中均无直接对应：
    #   g  → sub/findall 默认全替；非 flag
    #   u  → Python 默认就开（再加无效）
    #   y  → sticky，无对应
    #   d  → match indices，无对应
}


# ─── substituteRegex 枚举（对齐 ST extensions/regex/engine.js:298-302） ───
SUBSTITUTE_NONE = 0       # 不跑宏
SUBSTITUTE_RAW = 1        # 跑宏，原值嵌入
SUBSTITUTE_ESCAPED = 2    # 跑宏，对结果做正则转义后嵌入

# SillyTavern regex placement（extensions/regex/engine.js）。这里只声明本仓实际消费的
# 两档：AI_OUTPUT 正文与 REASONING 独立思考。placement=6 是 ST 卡的公开格式，不造私有键。
AI_OUTPUT_PLACEMENT = 2
REASONING_PLACEMENT = 6


def script_affects_placement(script: dict, placement: int) -> bool:
    """脚本是否显式作用于一个 ST placement。畸形 placement 安全视为不匹配。"""
    values = script.get("placement") or []
    return isinstance(values, list) and placement in values


# ─── JS `$\`` / `$'`（前文 / 后文）：按字面处理，不做替换 ─────────────
# 真 ST 的 regex 用**替换函数(callback)**，返回串按字面插入，`$\``/`$'` 不会被
# JS 二次解释；ST 的 substituteRegexParams 也只认 $1/$&/{{match}} 这类，**不支持**
# prematch/postmatch。故卡里的 `$\`` 绝大多数是**字面**——嵌在 `new RegExp(\`…$\`)`
# 这类"正则结束锚 $ + 模板闭合反引号"里。早期这里把 `$\``/`$'` 实现成 prematch/
# postmatch，反把卡的字面 `$\`` 吃成空串（开场标记在开头时 prematch 为空）→ 模板
# 字符串未闭合 → 开场脚本 `SyntaxError: missing ) after argument list`。改回按字面
# 保留后与 ST 对齐（实测 WuWa Solaris-3 开场白脚本恢复正常）。


# ─── parse_js_regex ─────────────────────────────────────────────


def parse_js_regex(
    js_regex: str,
    *,
    ascii_word_char: bool = True,
) -> regex.Pattern | None:
    """将 JS 风格的正则字符串编译为 Python regex.Pattern。

    支持两种输入形式：
      - `/pattern/flags`  JS 包裹形式（带分隔符和可选标志）
      - 裸 pattern        无分隔符无标志

    Args:
        ascii_word_char:
            True 时给编译加 `regex.ASCII` flag，让 `\\d/\\w/\\s/\\b` 等元字符
            仅匹配 ASCII，与 JS 默认行为对齐（详见 ADR-0016）。
            False 时使用 Python regex 模块默认（Unicode-aware）。

    Returns:
        编译失败 / 输入无效时返回 None，调用方应跳过该脚本。
    """
    if not js_regex or not js_regex.strip():
        return None

    if js_regex.startswith("/"):
        last_slash = js_regex.rfind("/")
        if last_slash <= 0:
            return None
        pattern_str = js_regex[1:last_slash]
        flags_str = js_regex[last_slash + 1:]

        flags = 0
        for ch in flags_str:
            flags |= _FLAG_MAP.get(ch, 0)
    else:
        pattern_str = js_regex
        flags = 0

    if ascii_word_char:
        flags |= regex.ASCII

    try:
        return regex.compile(pattern_str, flags)
    except regex.error as e:
        logger.warning(f"无效的正则表达式: {js_regex!r} ({e})")
        return None


# ─── replacement 字符串：JS → Python ──────────────────────────────


def _convert_replacement(js_replacement: str) -> str:
    """把 JS 替换字符串改写成 Python regex.sub 接受的形式。

    JS 替换字符串语义 vs Python regex 模块差异（详见 ADR-0016）：

      JS                       Python regex
      ──────────────────────   ─────────────────────────
      $1 / $2 / ... / $99       \\g<1> / \\g<2> / ...
      $&  (whole match)         \\g<0>
      $$  (literal $)           $
      $<name> (named group)     \\g<name>
      $`  / $'  (pre/post)      按字面保留（ST 不支持 prematch/postmatch）
      字面 \\                    \\\\
      字面 $（不属于上面任一种） $

    实现是一遍状态机扫描，确保"先转义字面 \\、再处理 $-占位"。
    朴素的 `regex.sub(r'\\$(\\d+)', r'\\\\\\1', text)` 做不到——它无法
    区分 "字面 \\" 与 "Python 引用前缀 \\"，且不处理 $&/$<>/$$ 等。
    """
    if not js_replacement:
        return js_replacement

    out: list[str] = []
    i = 0
    n = len(js_replacement)
    while i < n:
        ch = js_replacement[i]

        # ── 字面反斜杠：JS 里 \\ 即字面 \；Python 替换字符串里 \\ 才是字面 \
        if ch == "\\":
            out.append("\\\\")
            i += 1
            continue

        # ── $ 开头的占位符 ──
        if ch == "$":
            if i + 1 >= n:
                out.append("$")
                i += 1
                continue

            nxt = js_replacement[i + 1]

            # $$ → 字面 $
            if nxt == "$":
                out.append("$")
                i += 2
                continue

            # $& → 全匹配
            if nxt == "&":
                out.append("\\g<0>")
                i += 2
                continue

            # $` / $' → ST 不支持 prematch/postmatch，且卡里多为**字面**（正则结束锚 $ +
            # 模板反引号，如 `new RegExp(`…$`)`）。按字面保留 $ + 反引号/单引号，别当占位符
            # （见模块顶部注释；曾误实现成 prematch → 吃掉开场脚本的 `$`` → SyntaxError）。
            if nxt == "`":
                out.append("$`")
                i += 2
                continue
            if nxt == "'":
                out.append("$'")
                i += 2
                continue

            # $<name> → 命名组
            if nxt == "<":
                end = js_replacement.find(">", i + 2)
                if end != -1:
                    name = js_replacement[i + 2:end]
                    # 校验 name 是合法标识符；非法时按字面 $ 处理
                    if name and (name.isidentifier() or name.isdigit()):
                        out.append("\\g<" + name + ">")
                        i = end + 1
                        continue
                # 不闭合或非法 → 字面 $
                out.append("$")
                i += 1
                continue

            # $N / $NN → 组引用（JS 最多 $99；ST 用例里几乎都是个位数）
            if nxt.isdigit():
                j = i + 1
                # 尽量贪婪取数字（max 2 位，JS 上限）
                while j < n and js_replacement[j].isdigit() and (j - i) <= 2:
                    j += 1
                digits = js_replacement[i + 1:j]
                # 用 \g<N> 而非 \N，避免 \12 这种"组 1 + 字面 2 还是组 12"的歧义
                out.append("\\g<" + digits + ">")
                i = j
                continue

            # $X 不识别 → 字面 $
            out.append("$")
            i += 1
            continue

        # ── 其它字符原样输出 ──
        out.append(ch)
        i += 1

    return "".join(out)


# ─── substituteRegex 跑宏 + 转义 ──────────────────────────────────


def _escape_for_regex(text: str) -> str:
    """ST sanitizeRegexMacro 的 Python 对应实现。

    把可能在正则中具有特殊含义的字符转义；这是 substituteRegex=ESCAPED 模式
    下，把宏值安全嵌入 findRegex 的关键步骤。
    """
    return regex.escape(text or "")


def _maybe_run_macro(
    template_str: str,
    macro_scope: dict | None,
    *,
    escape: bool,
) -> str:
    """跑 ST 宏（{{user}} 等），可选对结果做正则转义。

    依赖 MacroEngine.render；macro_scope 为 None 时直接返回原串。
    跑宏失败时降级保留原串（不阻断主流程）。
    """
    if macro_scope is None or not template_str:
        return template_str
    try:
        from app.services.macro_engine import MacroEngine
        rendered = MacroEngine.render(template_str, macro_scope)
    except Exception:
        logger.exception("MacroEngine.render 失败，保留原串")
        return template_str
    if escape:
        return _escape_for_regex(rendered)
    return rendered


def _resolve_find_regex_string(
    script: dict,
    macro_scope: dict | None,
) -> str:
    """根据 substituteRegex 字段决定 findRegex 是否跑宏。

      0 / NONE     → 原样
      1 / RAW      → 跑宏，原值嵌入
      2 / ESCAPED  → 跑宏，结果用 regex.escape 处理后嵌入
    """
    find_regex = script.get("findRegex", "") or ""
    if not find_regex:
        return find_regex

    mode = int(script.get("substituteRegex", SUBSTITUTE_NONE) or 0)
    if mode == SUBSTITUTE_NONE:
        return find_regex
    if mode == SUBSTITUTE_RAW:
        return _maybe_run_macro(find_regex, macro_scope, escape=False)
    if mode == SUBSTITUTE_ESCAPED:
        return _maybe_run_macro(find_regex, macro_scope, escape=True)

    logger.warning(
        "未知的 substituteRegex 值 %r，按 NONE 处理", mode,
    )
    return find_regex


def _do_sub(
    pattern: regex.Pattern,
    replacement: str,
    text: str,
) -> str:
    """统一的 sub 入口。replacement 已由 _convert_replacement 转成 Python 风格
    （`\\g<N>` + 字面），直接走 regex 模块的快路径。

    注：`$\`` / `$'` 现按字面保留（ST 不支持 prematch/postmatch，见模块顶部注释），
    故不再需要 callable 兜底路径。
    """
    return pattern.sub(replacement, text)


def _sanitize_invalid_group_refs(
    converted_replacement: str,
    pattern: regex.Pattern,
) -> str:
    """把 `\\g<N>` 中 N 超过 pattern.groups 的引用改回字面 `$N`。

    背景：`_convert_replacement` 不知道 findRegex 有几个 capture group——它对
    所有 `$N` 都生成 `\\g<N>`。JS 的 `String.replace` 遇到无效组引用会
    **保留字面 $N**；Python 的 `regex.sub` 会抛 `error: invalid group reference`。

    本函数在 sub 前 sanitize：N=0 (whole match) 永远合法；N>0 但超过
    pattern.groups 的，回滚为 `$N` 字面，对齐 JS 行为。
    """
    max_group = pattern.groups  # 不含 group 0

    def _fix(m: regex.Match) -> str:
        n = int(m.group(1))
        if n == 0 or n <= max_group:
            return m.group(0)
        # 超出 → 回滚字面
        return f"${n}"

    # 注意：这里要匹配的是 `\g<NUMBER>`——前面 _convert_replacement 已经
    # 把所有合法数字引用统一成 `\g<N>` 形式
    return regex.sub(r"\\g<(\d+)>", _fix, converted_replacement)


def _resolve_replace_string(
    script: dict,
    macro_scope: dict | None,
) -> str:
    """对 replaceString 跑宏（如果 substituteRegex != 0）。

    ST 行为：replaceString 同样会跑宏；ESCAPED 模式只影响 findRegex 的嵌入
    安全性，replaceString 不需要"转义为正则"，只需要把 {{user}} 等填回。
    """
    replace_string = script.get("replaceString", "") or ""
    if not replace_string:
        return replace_string

    mode = int(script.get("substituteRegex", SUBSTITUTE_NONE) or 0)
    if mode == SUBSTITUTE_NONE:
        return replace_string
    # RAW / ESCAPED 对 replaceString 一视同仁——只跑宏，不转义
    return _maybe_run_macro(replace_string, macro_scope, escape=False)


# ─── 公共类 ───────────────────────────────────────────────────────


class RegexProcessor:
    """对消息列表 / 单条文本应用 regex_scripts。"""

    @staticmethod
    def apply_prompt_only(
        messages: list[dict],
        scripts: list[dict],
        *,
        macro_scope: dict | None = None,
    ) -> list[dict]:
        """对 messages 应用所有 promptOnly=true 的脚本（prompt 阶段）。

        返回处理后的消息列表（不修改原列表）。
        """
        result = [dict(m) for m in messages]

        applicable = [
            s for s in scripts
            if not s.get("disabled", False) and s.get("promptOnly", False)
        ]
        if not applicable:
            return result

        for script in applicable:
            find_str = _resolve_find_regex_string(script, macro_scope)
            pattern = parse_js_regex(find_str)
            if pattern is None:
                continue
            replace_raw = _resolve_replace_string(script, macro_scope)
            replacement = _convert_replacement(replace_raw)
            # 把 replacement 里超出 pattern.groups 的 \g<N> 还原为字面 $N（JS 行为）
            replacement = _sanitize_invalid_group_refs(replacement, pattern)
            placement = script.get("placement", [])
            min_depth = script.get("minDepth")
            max_depth = script.get("maxDepth")

            for idx, msg in enumerate(result):
                if not _should_apply(idx, msg, len(result), placement, min_depth, max_depth):
                    continue
                try:
                    msg["content"] = _do_sub(pattern, replacement, msg["content"])
                except Exception:
                    logger.warning(
                        "apply_prompt_only: script '%s' failed on message #%d",
                        script.get("scriptName", "?"), idx,
                    )

        return result

    @staticmethod
    def apply_reply_to_text(
        text: str,
        scripts: list[dict],
        *,
        macro_scope: dict | None = None,
    ) -> str:
        """对单条 assistant 文本跑传入的 AI_OUTPUT 阶段脚本（reply 阶段）。

        与 apply_prompt_only 不同：输入是单串，对应 ST placement=2 (AI_OUTPUT)
        语义，由 message_pipeline 在 assistant 文本"持久化前"调用。

        ⚠️ 视图过滤（promptOnly / markdownOnly）由调用方完成：message_pipeline 会
        分别传入"prompt 真相版"（not markdownOnly）与"显示版"（not promptOnly）两个
        子集（详见 docs/mvu/adr/0003 双管线）。这里只剔除 disabled，忠实应用传入集合。

        depth / placement 限制此处不生效——单串没有"楼层"概念。
        """
        if not text:
            return text
        applicable = [
            s for s in scripts
            if not s.get("disabled", False)
        ]
        if not applicable:
            return text

        result = text
        for script in applicable:
            find_str = _resolve_find_regex_string(script, macro_scope)
            pattern = parse_js_regex(find_str)
            if pattern is None:
                continue
            replace_raw = _resolve_replace_string(script, macro_scope)
            replacement = _convert_replacement(replace_raw)
            # 把 replacement 里超出 pattern.groups 的 \g<N> 还原为字面 $N（JS 行为）
            replacement = _sanitize_invalid_group_refs(replacement, pattern)
            try:
                result = _do_sub(pattern, replacement, result)
            except Exception:
                logger.warning(
                    "apply_reply_to_text: script '%s' failed",
                    script.get("scriptName", "?"),
                )
        return result

    @staticmethod
    def apply_reasoning_to_text(
        text: str,
        scripts: list[dict],
        *,
        view: str,
        macro_scope: dict | None = None,
    ) -> str:
        """对独立 reasoning 派生 display 或 prompt 视图，原始文本由调用方保留。

        对齐正文双管线的 ST 标志语义：

        - ``view="display"``：运行 ``promptOnly=false`` 的 placement=6 脚本；
        - ``view="prompt"``：运行 ``markdownOnly=false`` 的 placement=6 脚本。

        因而 markdownOnly / promptOnly 可表达只展示、只出站；两者都 false 时两边运行，
        两者都 true 时两边都不运行。此函数不落库，保证切换正则后两种视图即时重算。
        """
        if view not in {"display", "prompt"}:
            raise ValueError("reasoning regex view 必须是 display 或 prompt")

        applicable = [
            script
            for script in scripts
            if script_affects_placement(script, REASONING_PLACEMENT)
            and (
                not script.get("promptOnly", False)
                if view == "display"
                else not script.get("markdownOnly", False)
            )
        ]
        return RegexProcessor.apply_reply_to_text(
            text,
            applicable,
            macro_scope=macro_scope,
        )


def _should_apply(
    idx: int,
    msg: dict,
    total: int,
    placement: list[int],
    min_depth: int | None,
    max_depth: int | None,
) -> bool:
    """判断脚本是否应该应用于第 idx 条消息。

    placement: 0=system区 / 1=末尾 / 2=聊天历史
    简单 heuristic: system role 视为 placement 0；其它消息 placement 2
    """
    role = msg.get("role", "")
    position = 0 if role == "system" else 2

    if position not in placement:
        return False

    # Depth check — 从末尾计数（depth 0 = 最后一条）
    if position == 2 and (min_depth is not None or max_depth is not None):
        depth_from_end = total - 1 - idx
        if min_depth is not None and depth_from_end < min_depth:
            return False
        if max_depth is not None and depth_from_end > max_depth:
            return False

    return True
