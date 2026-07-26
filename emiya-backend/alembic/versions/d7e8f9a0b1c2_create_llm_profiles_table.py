"""create llm_profiles table

Revision ID: d7e8f9a0b1c2
Revises: a4b5c6d7e8f9
Create Date: 2026-07-25

用户自定义 LLM 供应商接入（ADR-7）。每用户可存多条 profile，其中至多一条 is_default。

`api_key_encrypted` 存 Fernet 密文（见 app/services/llm/crypto.py），不是明文。

「每用户至多一条默认」用**唯一部分索引**在数据库层兜底：并发改默认时，
应用层的「先清空其余再置位」若被交叉执行，仍不会出现两条 True。

对话级覆盖存在 conversations.chat_config 的 `llm_profile_id` 键里（JSONB，无需迁移）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "d7e8f9a0b1c2"
down_revision: Union[str, None] = "a4b5c6d7e8f9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "llm_profiles",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("base_url", sa.String(length=2048), nullable=False),
        sa.Column("api_key_encrypted", sa.Text(), nullable=False, server_default=""),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("timeout_seconds", sa.Float(), nullable=False, server_default="60"),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("supports_tools_override", sa.Boolean(), nullable=True),
        sa.Column("temperature", sa.Float(), nullable=True),
        sa.Column("top_p", sa.Float(), nullable=True),
        sa.Column("frequency_penalty", sa.Float(), nullable=True),
        sa.Column("presence_penalty", sa.Float(), nullable=True),
        sa.Column("max_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_llm_profiles_user_id", "llm_profiles", ["user_id"])
    op.create_index(
        "ix_llm_profiles_user_default",
        "llm_profiles",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_default"),
    )


def downgrade() -> None:
    op.drop_index("ix_llm_profiles_user_default", table_name="llm_profiles")
    op.drop_index("ix_llm_profiles_user_id", table_name="llm_profiles")
    op.drop_table("llm_profiles")
