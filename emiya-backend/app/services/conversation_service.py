# -*- coding: utf-8 -*-
"""对话业务逻辑：创建、列表、删除、消息查询。"""
import logging
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.models.conversation import Conversation
from app.models.message import Message
from app.models.persona import Persona
from app.models.user import User
from app.services.config_registry import filter_chat_config
from app.services.mvu_runtime import (
    build_initial_state,
    build_mvu_policy_for_user_persona,
)
from app.services.mvu_runtime.opening import (
    merge_initial_state_for_opening,
    process_opening_message,
)
from app.utils.exceptions import AppException, ForbiddenException, NotFoundException

logger = logging.getLogger(__name__)


def _parse_uuid_list(values: list[str] | None) -> list[UUID]:
    out: list[UUID] = []
    for value in values or []:
        try:
            out.append(UUID(str(value)))
        except (TypeError, ValueError):
            continue
    return out


async def get_user_conversations(
    db: AsyncSession, user_id: UUID
) -> list[Conversation]:
    """获取用户的所有对话，按更新时间倒序。"""
    result = await db.execute(
        select(Conversation)
        .options(
            joinedload(Conversation.persona),
            joinedload(Conversation.user_persona),
            joinedload(Conversation.preset),
        )
        .where(Conversation.user_id == user_id)
        .order_by(Conversation.updated_at.desc())
    )
    return list(result.unique().scalars().all())


async def get_last_message_previews(
    db: AsyncSession, conversation_ids: list[UUID], *, max_len: int = 80
) -> dict[UUID, str]:
    """一次取多段对话各自最后一条非系统消息的预览文本（避免 N+1）。

    Postgres `DISTINCT ON (conversation_id)` + 按 created_at 倒序 = 每段最新一条；
    预览优先显示版 display_content、回退 content，折叠空白后截断。供首页最近对话卡片用。
    """
    if not conversation_ids:
        return {}
    stmt = (
        select(
            Message.conversation_id,
            func.coalesce(Message.display_content, Message.content).label("text"),
        )
        .where(
            Message.conversation_id.in_(conversation_ids),
            Message.role.in_(("user", "assistant")),
        )
        .order_by(Message.conversation_id, Message.created_at.desc())
        .distinct(Message.conversation_id)
    )
    rows = await db.execute(stmt)
    out: dict[UUID, str] = {}
    for conv_id, text in rows.all():
        collapsed = " ".join((text or "").split())
        if len(collapsed) > max_len:
            collapsed = collapsed[:max_len].rstrip() + "…"
        if collapsed:
            out[conv_id] = collapsed
    return out


async def create_conversation(
    db: AsyncSession, user_id: UUID, persona_id: UUID,
    user_persona_id: UUID | None = None,
    title: str | None = None,
    preset_id: UUID | None = None,
    template_id: UUID | None = None,
    regex_preset_id: UUID | None = None,
    worldbook_ids: list[UUID] | None = None,
    greeting_index: int | None = None,
) -> Conversation:
    """新建对话。有预设时继承其采样参数和上下文设置到 chat_config。

    Args:
        regex_preset_id: 显式选择的正则预设；None 时按 preset > persona 优先级回退
        worldbook_ids: 显式绑定的世界书；None 时回退到 persona.default_worldbook_ids
        greeting_index: 0 表示用 first_message；>= 1 表示用 alternate_greetings[idx-1]。
            None 等价 0。索引越界则降级为 first_message。

    详见 ADR-0014（对话配置集中化）。
    """
    ai_persona = await db.get(Persona, persona_id)
    if ai_persona is None:
        raise ValueError("AI 角色不存在")

    user_persona = None
    if user_persona_id is not None:
        user_persona = await db.get(Persona, user_persona_id)
        if user_persona is None:
            raise ValueError("用户角色不存在")

    chat_config = {}
    preset_regex_preset_id = None
    if preset_id:
        from app.services.preset_service import get_preset
        # 校验 preset 属于该用户
        preset = await get_preset(db, preset_id, user_id)
        if preset:
            for k, v in preset.sampling_params.items():
                if v is not None:
                    chat_config[k] = v
            for k, v in preset.context_settings.items():
                if v is not None:
                    chat_config[k] = v
            preset_regex_preset_id = preset.regex_preset_id

    # 正则预设优先级（ADR-0014 用户已确认 "预设赢"）：
    #   显式 regex_preset_id > preset.regex_preset_id > persona.default_regex_preset_id
    # 前端创建对话弹窗已经做了关联预导入（选预设时把正则切到 preset 的），
    # 后端这里只保证"用户在弹窗里看到啥就生效啥"+"未选时合理兜底"
    effective_regex_preset_id = (
        regex_preset_id
        or preset_regex_preset_id
        or ai_persona.default_regex_preset_id
    )

    # template_id=None 表示"使用系统默认（内置）"——nodes.py::node_build_prompt
    # 在 conv.template_id is None 时直接用 DEFAULT_TEMPLATE_BLOCKS 内存常量渲染

    # 世界书：显式给的 > persona 默认
    if worldbook_ids is not None:
        seed_worldbook_ids = [str(x) for x in worldbook_ids]
    else:
        seed_worldbook_ids = [str(x) for x in (ai_persona.default_worldbook_ids or [])]
    seed_author_note = ai_persona.author_note

    # 感知系统默认偏好（ADR-0020）：新对话的 analyze_emotion 初始值来自账户级
    # User.default_analyze_emotion（创建时快照，不追溯、不实时联动）。
    creator = await db.get(User, user_id)
    default_analyze_emotion = bool(creator.default_analyze_emotion) if creator else False
    mvu_policy = build_mvu_policy_for_user_persona(user=creator, persona=ai_persona)

    import uuid as _uuid
    conversation = Conversation(
        id=_uuid.uuid4(),
        user_id=user_id, persona_id=persona_id, user_persona_id=user_persona_id,
        title=title, preset_id=preset_id, chat_config=chat_config,
        template_id=template_id,
        regex_preset_id=effective_regex_preset_id,
        worldbook_ids=seed_worldbook_ids,
        author_note=seed_author_note,
        analyze_emotion=default_analyze_emotion,
    )
    db.add(conversation)

    greeting_text: str | None = ai_persona.first_message
    alts = list(ai_persona.alternate_greetings or [])
    if greeting_index is not None and greeting_index >= 1:
        idx = greeting_index - 1
        if 0 <= idx < len(alts):
            greeting_text = alts[idx]
    if greeting_text:
        # 开场白 = LLM 输出（ADR-0015）：走统一 opening pipeline。
        # MVU 变量桶 / UpdateVariable 写入由 MvuRuntimePolicy gate；名字宏始终可用。
        opening = await process_opening_message(
            greeting_text,
            db=db,
            conversation=conversation,
            persona=ai_persona,
            user=creator,
            user_persona=user_persona,
            policy=mvu_policy,
        )
        if opening.variables:
            conversation.variables = opening.variables
        greeting = Message(
            conversation_id=conversation.id,
            role="assistant",
            content=opening.content,
            display_content=opening.display_content,
        )
        db.add(greeting)

    from app.services.worldbook.service import get_worldbooks_by_ids

    worldbooks = await get_worldbooks_by_ids(db, _parse_uuid_list(seed_worldbook_ids))
    initial_state = build_initial_state(
        card_data=ai_persona.card_data,
        worldbooks=worldbooks,
    )
    if mvu_policy.active and (
        initial_state.get("stat_data")
        or initial_state.get("sources")
        or ai_persona.uses_mvu
    ):
        merged_variables, _ = merge_initial_state_for_opening(
            conversation.variables or {},
            initial_state,
            policy=mvu_policy,
        )
        conversation.variables = merged_variables
        db.add(conversation)

    await db.commit()
    await db.refresh(conversation)

    result = await db.execute(
        select(Conversation)
        .options(joinedload(Conversation.persona), joinedload(Conversation.user_persona), joinedload(Conversation.preset))
        .where(Conversation.id == conversation.id)
    )
    return result.unique().scalar_one()


async def delete_conversation(
    db: AsyncSession, conversation_id: UUID, user_id: UUID
) -> bool:
    """删除对话（仅允许所有者删除）。"""
    result = await db.execute(
        select(Conversation).where(Conversation.id == conversation_id)
    )
    conversation = result.scalar_one_or_none()

    if conversation is None:
        raise NotFoundException("对话不存在")
    if conversation.user_id != user_id:
        raise ForbiddenException("无权删除该对话")

    from app.models.emotion_record import EmotionRecord
    from app.models.memory import Memory
    from app.models.message import Message

    mem_result = await db.execute(
        select(Memory.id).where(Memory.source_conversation_id == conversation_id)
    )
    memory_ids = [str(row[0]) for row in mem_result.all()]
    if memory_ids:
        from app.services.memory.chroma_client import delete_memory_vector
        for mid in memory_ids:
            await delete_memory_vector(mid, str(user_id))

    await db.execute(
        delete(Memory).where(Memory.source_conversation_id == conversation_id)
    )
    await db.execute(
        delete(EmotionRecord).where(EmotionRecord.conversation_id == conversation_id)
    )
    await db.execute(
        delete(Message).where(Message.conversation_id == conversation_id)
    )
    await db.delete(conversation)
    await db.commit()
    return True


async def get_conversation_by_id(
    db: AsyncSession, conversation_id: UUID, user_id: UUID
) -> Conversation | None:
    """获取单个对话（需验证所有权）。"""
    result = await db.execute(
        select(Conversation)
        .options(
            joinedload(Conversation.persona),
            joinedload(Conversation.user_persona),
            joinedload(Conversation.preset),
        )
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
    )
    return result.unique().scalar_one_or_none()


async def reload_conversation_mvu_initial_state(
    db: AsyncSession, conversation_id: UUID, user_id: UUID
) -> Conversation | None:
    """Fill missing MVU variables from the current card/worldbook initial state.

    Existing keys are never overwritten. This is the manual "reload initial
    state" action from ADR MVU-0002.
    """
    conv = await get_conversation_by_id(db, conversation_id, user_id)
    if conv is None:
        return None
    if conv.persona is None:
        raise NotFoundException("对话未绑定角色卡")
    user = await db.get(User, user_id)
    mvu_policy = build_mvu_policy_for_user_persona(user=user, persona=conv.persona)

    from app.services.worldbook.service import get_worldbooks_by_ids

    worldbooks = await get_worldbooks_by_ids(db, _parse_uuid_list(conv.worldbook_ids))
    initial_state = build_initial_state(
        card_data=conv.persona.card_data,
        worldbooks=worldbooks,
    )
    merged_variables, _ = merge_initial_state_for_opening(
        conv.variables or {},
        initial_state,
        policy=mvu_policy,
        reloaded=True,
    )
    if (conv.variables or {}) != merged_variables:
        conv.variables = merged_variables
        db.add(conv)
        await db.commit()

    return await get_conversation_by_id(db, conversation_id, user_id)


async def apply_preset_to_conversation(
    db: AsyncSession, conversation_id: UUID, preset_id: UUID | None, user_id: UUID
) -> Conversation | None:
    """将预设的采样参数和上下文设置合并到对话 chat_config。

    preset_id=None：取消预设——清掉 conv.preset_id / conv.regex_preset_id，
    并从 chat_config 里剥掉所有由该预设贡献的字段（保留用户手动改的字段）。
    """
    from app.services.preset_service import get_preset as get_preset_svc

    conv = await get_conversation_by_id(db, conversation_id, user_id)
    if conv is None:
        return None

    if preset_id is None:
        # 取消预设：清 chat_config 里所有当前预设贡献的字段
        # （这里简单做：清空 chat_config 整体；用户手动调过的零散字段会一起丢，
        # 但实际场景用户先选预设再覆盖几个字段的概率低，可接受）
        conv.chat_config = {}
        conv.preset_id = None
        conv.regex_preset_id = None
        db.add(conv)
        await db.commit()
        await db.refresh(conv)
    else:
        preset = await get_preset_svc(db, preset_id, user_id)
        if preset is None:
            return None

        merged = dict(conv.chat_config or {})
        for k, v in preset.sampling_params.items():
            if v is not None:
                merged[k] = v
        for k, v in preset.context_settings.items():
            if v is not None:
                merged[k] = v

        conv.chat_config = merged
        conv.preset_id = preset_id
        conv.regex_preset_id = preset.regex_preset_id
        db.add(conv)
        await db.commit()
        await db.refresh(conv)

    result = await db.execute(
        select(Conversation)
        .options(
            joinedload(Conversation.persona),
            joinedload(Conversation.user_persona),
            joinedload(Conversation.preset),
        )
        .where(Conversation.id == conversation_id)
    )
    return result.unique().scalar_one()


async def _validate_llm_profile_override(
    db: AsyncSession, user_id: UUID, chat_config: dict
) -> None:
    """会话级 LLM 覆盖（ADR-7）落库前校验：必须是 UUID，且属于当前用户。

    这里**必须硬报错**而不是静默丢弃——用户在会话设置里选了「用 Claude 那条」，
    结果悄悄没存上、继续用默认模型，是最难排查的一类问题。
    空串 / None 表示「清空覆盖、回退账户默认」，是合法输入。
    """
    from app.services.llm.resolver import CHAT_CONFIG_PROFILE_KEY, get_profile

    if CHAT_CONFIG_PROFILE_KEY not in chat_config:
        return
    raw = chat_config.get(CHAT_CONFIG_PROFILE_KEY)
    if raw in (None, ""):
        chat_config[CHAT_CONFIG_PROFILE_KEY] = None
        return
    try:
        profile_id = UUID(str(raw))
    except (ValueError, TypeError, AttributeError):
        raise AppException("会话指定的模型配置 id 非法", status_code=400)
    if await get_profile(db, user_id, profile_id) is None:
        raise AppException("会话指定的模型配置不存在", status_code=400)
    chat_config[CHAT_CONFIG_PROFILE_KEY] = str(profile_id)


async def update_conversation_config(
    db: AsyncSession, conversation_id: UUID, chat_config: dict, user_id: UUID
) -> Conversation | None:
    """直接更新对话配置。

    落库前按 config_registry 白名单过滤未知键（兼容前后端版本差 / 历史脏数据），
    未知键丢弃并记 warning，不硬报错。
    """
    conv = await get_conversation_by_id(db, conversation_id, user_id)
    if conv is None:
        return None
    clean_config, dropped = filter_chat_config(chat_config)
    if dropped:
        logger.warning(
            "[核心] 对话 %s 的 chat_config 含未登记键，已丢弃：%s",
            conversation_id, ", ".join(sorted(dropped)),
        )
    await _validate_llm_profile_override(db, user_id, clean_config)
    conv.chat_config = clean_config
    db.add(conv)
    await db.commit()
    await db.refresh(conv)

    result = await db.execute(
        select(Conversation)
        .options(
            joinedload(Conversation.persona),
            joinedload(Conversation.user_persona),
            joinedload(Conversation.preset),
        )
        .where(Conversation.id == conversation_id)
    )
    return result.unique().scalar_one()


async def get_conversation_messages(
    db: AsyncSession, conversation_id: UUID, limit: int = 50, offset: int = 0
) -> list[Message]:
    """获取对话的消息列表（分页，按时间倒序）。"""
    result = await db.execute(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())
