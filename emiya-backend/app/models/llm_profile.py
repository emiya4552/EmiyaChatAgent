# -*- coding: utf-8 -*-
"""用户自定义 LLM 供应商配置（详见 `docs/feat-adr/adr7-multi-llm-provider.md`）。

一个用户可以配多条 profile（DeepSeek 一条、Claude 一条……），其中 `is_default=True`
的那条是账户默认；对话可以用 `chat_config.llm_profile_id` 指定用别的一条。

**为什么单独建表而不是塞进 `User.account_config`**：`account_config` 会随 `UserResponse`
整包回显给前端，把加密后的 API Key 放进去等于把密文推到浏览器，泄露面白白变大；
而且「多条命名配置」本身就是行结构，塞 JSONB 要自己实现 id 生成与唯一性。

`api_key_encrypted` 存的是 Fernet 密文（见 `app/services/llm/crypto.py`），
**任何响应模型都不得直接暴露这一列**——对外只回 `has_key` + `masked_key`。
"""
import uuid

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class LlmProfile(Base, TimestampMixin):
    """一条 LLM 接入配置。"""

    __tablename__ = "llm_profiles"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # 用户自己起的名字，用于在对话里选（"我的 DeepSeek" / "公司 Claude"）。
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # 供应商 id，取值见 app/services/llm/providers.py。未知值按 custom 处理。
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    # 已通过 SSRF 校验并归一化（无尾部斜杠、无 userinfo）的接口根地址。
    base_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    # Fernet 密文。空串 = 该 profile 尚未填 Key（可存草稿，但调用时会被显式拒绝）。
    api_key_encrypted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    timeout_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=60.0)

    # 账户默认。同一 user 下应当只有一条为 True，由 llm_profile_service 在事务内维护
    # （唯一部分索引见下方 __table_args__，把这条不变量交给数据库兜底）。
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    # 能力覆盖：NULL = 用 provider 注册表的默认值。
    # 自建 / 代理 / 本地推理端点支不支持 function calling 只有用户知道，所以留一个显式开关；
    # prefill 不给覆盖——错开会导致请求打到不存在的 /beta 端点，且没有可靠的探测手段。
    supports_tools_override: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    # 主聊天调用的采样默认层（NULL = 不覆盖）。
    # 解析顺序：对话 chat_config > 本 profile > 全局 settings（ADR-7 决策 3）。
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    top_p: Mapped[float | None] = mapped_column(Float, nullable=True)
    frequency_penalty: Mapped[float | None] = mapped_column(Float, nullable=True)
    presence_penalty: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        # 「每个用户至多一条默认」由数据库保证，避免并发改默认时出现两条 True。
        Index(
            "ix_llm_profiles_user_default",
            "user_id",
            unique=True,
            postgresql_where=(is_default.is_(True)),
        ),
    )

    def __repr__(self) -> str:
        # 绝不出现 api_key_encrypted，避免 repr 进日志。
        return (
            f"<LlmProfile(id={self.id}, name={self.name!r}, "
            f"provider={self.provider}, model={self.model})>"
        )
