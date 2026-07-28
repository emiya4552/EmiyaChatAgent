# -*- coding: utf-8 -*-
"""消息级变更服务：正文编辑与独立 reasoning 增删改。"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.message import Message
from app.schemas.message import MessageUpdateRequest
from app.services.message_pipeline import process_assistant_message_text
from app.services.reasoning import SOURCE_MANUAL, SOURCE_PARSED, split_reasoning
from app.services.reasoning_context import resolve_conversation_reasoning_config
from app.utils.exceptions import AppException


_REASONING_KEYS = (
    "reasoning",
    "reasoning_source",
    "reasoning_duration_ms",
    "reasoning_hidden",
)


def _set_reasoning(data: dict, text: str, source: str) -> None:
    data["reasoning"] = text
    data["reasoning_source"] = source
    # 编辑后的文字不再对应原始生成耗时。
    data.pop("reasoning_duration_ms", None)
    data.pop("reasoning_hidden", None)


def _clear_reasoning(data: dict) -> None:
    for key in _REASONING_KEYS:
        data.pop(key, None)


async def update_assistant_message(
    db: AsyncSession,
    *,
    conv,
    message_id: UUID,
    update: MessageUpdateRequest,
    account_config: dict | None,
) -> Message | None:
    """更新属于 ``conv`` 的 assistant 消息；找不到或角色不符返回 ``None``。

    正文编辑默认执行 Run on edit：按当前会话/卡标签切出 reasoning，再复用现有 assistant
    双管线重新派生 content/display_content。这里明确关闭 MVU 写回，避免编辑历史消息时再次结算。
    ``reasoning`` 字段若显式提供，最后覆盖自动解析结果；空串/null 表示删除。
    """
    result = await db.execute(
        select(Message).where(
            Message.id == message_id,
            Message.conversation_id == conv.id,
            Message.role == "assistant",
        )
    )
    message = result.scalar_one_or_none()
    if message is None:
        return None

    fields = update.model_fields_set
    if not ({"content", "reasoning"} & fields):
        raise AppException("至少提供 content 或 reasoning", status_code=400)

    data = dict(message.data or {})

    if "content" in fields:
        if update.content is None:
            raise AppException("content 不能为 null", status_code=400)
        precursor = update.content
        if update.run_reasoning_parse:
            cfg = await resolve_conversation_reasoning_config(db, conv, account_config)
            if cfg.parse_active:
                visible, parsed = split_reasoning(
                    precursor, cfg.parse_prefix, cfg.parse_suffix
                )
                # 文本发生变化说明确实命中过标签；空块也应清掉旧 reasoning。
                if visible != precursor:
                    precursor = visible
                    if parsed:
                        _set_reasoning(data, parsed, SOURCE_PARSED)
                    else:
                        _clear_reasoning(data)

        content, display_content, _ = await process_assistant_message_text(
            precursor,
            db=db,
            conv=conv,
            run_macro=False,
            apply_update_variable=False,
        )
        message.content = content
        message.display_content = display_content

    if "reasoning" in fields:
        reasoning = update.reasoning or ""
        if reasoning:
            _set_reasoning(data, reasoning, SOURCE_MANUAL)
        else:
            _clear_reasoning(data)

    message.data = data or None
    db.add(message)
    await db.commit()
    await db.refresh(message)
    return message
