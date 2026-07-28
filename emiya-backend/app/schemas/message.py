# -*- coding: utf-8 -*-
"""消息相关的 Pydantic 请求/响应模型。"""
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, model_validator


class MessageUpdateRequest(BaseModel):
    """更新 assistant 消息正文和/或独立 reasoning。未提供的字段保持不变。"""

    content: str | None = None
    reasoning: str | None = None
    run_reasoning_parse: bool = True


class MessageResponse(BaseModel):
    """消息响应。"""
    id: UUID
    conversation_id: UUID
    role: str
    content: str
    # 显示版（ADR-0003 双管线）；NULL 时前端回退 content
    display_content: str | None = None
    created_at: datetime
    # ── 思维链（ADR-8）──
    # 从 `Message.data` 的子键摊平出来，让前端读历史消息时也能渲染折叠块。
    # `data` 整包**不**外泄：那里还有卡 UI 自己塞的东西（TavernHelper data，ADR-0008d），
    # 与消息展示无关，没必要推给所有消息列表请求。
    reasoning: str | None = None
    # placement=6 + display 视图的即时派生值；原始 reasoning 仍用于编辑与持久化。
    reasoning_display: str | None = None
    reasoning_hidden: bool | None = None
    reasoning_source: str | None = None
    reasoning_duration_ms: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _lift_reasoning(cls, value):
        """ORM → 响应时把 `data.reasoning*` 摊平到顶层（dict 输入原样放过）。"""
        data = getattr(value, "data", None)
        if not isinstance(data, dict):
            return value
        lifted = {
            "id": value.id,
            "conversation_id": value.conversation_id,
            "role": value.role,
            "content": value.content,
            "display_content": value.display_content,
            "created_at": value.created_at,
        }
        for key in (
            "reasoning",
            "reasoning_source",
            "reasoning_duration_ms",
            "reasoning_hidden",
        ):
            if key in data:
                lifted[key] = data[key]
        return lifted

    class Config:
        from_attributes = True
