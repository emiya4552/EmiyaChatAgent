# -*- coding: utf-8 -*-
"""LLM 调用错误 → 用户可读中文。

动机（验收标准 + MVU 那轮的教训）：LLM 侧失败必须变成**用户看得懂的错误**，而不是裸 500
「服务器内部错误」——用户分不清是自己 Key 填错了、模型名写错了，还是服务挂了。

`LlmError` 继承 `AppException`，因此任何没被上层 catch 的 LLM 失败都会被全局异常处理器
渲染成 `{"detail": "<可读中文>"}` + 502，而不是落到兜底的 500 分支。
"""
from __future__ import annotations

import httpx

from app.utils.exceptions import AppException


class LlmError(AppException):
    """LLM 调用失败。`message` 已是可直接展示给用户的中文。"""

    def __init__(self, message: str, *, status_code: int = 502, kind: str = "unknown"):
        super().__init__(message, status_code=status_code)
        # kind 供调用方分支（connect / auth / not_found / rate_limit / upstream / timeout）。
        self.kind = kind


class LlmConfigError(AppException):
    """配置本身不可用（缺 Key、base_url 非法、密文解不开）。用户改配置即可修复 → 400。"""

    def __init__(self, message: str):
        super().__init__(message, status_code=400)


def scrub(text: str, *secrets: str | None) -> str:
    """从待外泄文本里抹掉密钥片段。

    上游报错体理论上可能回显请求头/Key（各家实现不一），落日志或回前端前先过一道。
    """
    out = text or ""
    for s in secrets:
        s = (s or "").strip()
        if len(s) >= 8:
            out = out.replace(s, "***")
    return out


def _body_hint(response: httpx.Response, api_key: str | None) -> str:
    """从上游响应体里取一小段作为提示（已脱敏 + 截断）。"""
    try:
        raw = response.text
    except Exception:
        return ""
    raw = scrub(raw, api_key).strip().replace("\n", " ")
    return f"：{raw[:200]}" if raw else ""


def translate_http_error(
    exc: httpx.HTTPStatusError, *, api_key: str | None = None
) -> LlmError:
    """HTTP 状态码 → 可读中文。"""
    code = exc.response.status_code
    hint = _body_hint(exc.response, api_key)
    if code in (401, 403):
        return LlmError(
            f"API Key 无效或无权访问该模型（HTTP {code}）{hint}", kind="auth"
        )
    if code == 404:
        return LlmError(
            f"接口地址或模型名不存在（HTTP 404）。请检查 Base URL 是否以 /v1 之类的版本前缀结尾、"
            f"模型名是否拼写正确{hint}",
            kind="not_found",
        )
    if code == 429:
        return LlmError(
            f"供应商限流，请稍后重试或降低并发（HTTP 429）{hint}", kind="rate_limit"
        )
    if code >= 500:
        return LlmError(
            f"供应商服务异常（HTTP {code}），请稍后重试{hint}", kind="upstream"
        )
    return LlmError(f"请求被供应商拒绝（HTTP {code}）{hint}", kind="upstream")


def translate_request_error(exc: httpx.RequestError) -> LlmError:
    """网络层异常 → 可读中文。"""
    if isinstance(exc, httpx.TimeoutException):
        return LlmError("请求超时，可尝试调大超时时间或换更快的模型", kind="timeout")
    return LlmError(
        f"无法连接到接口地址（{type(exc).__name__}）。请检查 Base URL 与网络是否可达",
        kind="connect",
    )
