# -*- coding: utf-8 -*-
"""`llm_profiles` 的读写与连通性测试（ADR-7）。

所有写入路径都强制过三道：

1. `validate_base_url` 结构校验 + `assert_host_resolves_public` DNS 复查（防 SSRF）。
2. `timeout_seconds` 钳到 `[LLM_TIMEOUT_MIN, LLM_TIMEOUT_MAX]`（防用户填 0 或填爆）。
3. `api_key` 经 Fernet 加密后才落库（`crypto.encrypt_api_key`）。

对外表示一律走 `to_response()` —— 那里没有任何能回显 Key 的字段。
"""
from __future__ import annotations

import logging
import time
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.llm_profile import LlmProfile
from app.schemas.llm_profile import (
    LlmConnectionTestResponse,
    LlmProfileCreateRequest,
    LlmProfileResponse,
    LlmProfileUpdateRequest,
    LlmProviderOption,
)
from app.services.llm.crypto import decrypt_api_key, encrypt_api_key
from app.services.llm.errors import LlmConfigError, LlmError
from app.services.llm.providers import (
    CUSTOM_PROVIDER_ID,
    PROVIDER_SPECS,
    get_provider_spec,
    is_known_provider,
)
from app.services.llm.resolver import get_profile
from app.services.llm.types import LlmConfig, mask_key
from app.services.llm.urls import assert_host_resolves_public, validate_base_url
from app.services.llm_service import call_deepseek_non_stream
from app.utils.exceptions import AppException, NotFoundException

logger = logging.getLogger(__name__)

# 连通性测试用的最小 prompt：既要便宜，又要能证明「模型真的回了话」。
_TEST_MESSAGES = [{"role": "user", "content": "回复两个字：可用"}]
_TEST_MAX_TOKENS = 16


def provider_options() -> list[LlmProviderOption]:
    return [
        LlmProviderOption(
            id=spec.id,
            label=spec.label,
            default_base_url=spec.default_base_url,
            supports_tools=spec.supports_tools,
            supports_prefill=spec.supports_prefill,
            supports_reasoning=spec.supports_reasoning,
            supports_reasoning_effort=spec.supports_reasoning_effort,
            example_models=list(spec.example_models),
        )
        for spec in PROVIDER_SPECS
    ]


def to_response(profile: LlmProfile) -> LlmProfileResponse:
    """ORM → 响应模型。Key 只以 `has_key` + 掩码形式出现。

    掩码需要解密；密文坏了不该让整个列表 500，退化成「没配 Key」并记 warning，
    用户在 UI 上会看到提示，重填即可。
    """
    spec = get_provider_spec(profile.provider)
    try:
        plaintext = decrypt_api_key(profile.api_key_encrypted)
    except LlmConfigError:
        logger.warning(
            "[核心] LLM 配置 %s（%s）的 API Key 密文无法解密，列表按未配置显示",
            profile.id, profile.name,
        )
        plaintext = ""
    supports_tools = (
        spec.supports_tools
        if profile.supports_tools_override is None
        else bool(profile.supports_tools_override)
    )
    return LlmProfileResponse(
        id=profile.id,
        name=profile.name,
        provider=profile.provider,
        base_url=profile.base_url,
        model=profile.model,
        timeout_seconds=profile.timeout_seconds,
        is_default=profile.is_default,
        has_key=bool(plaintext),
        masked_key=mask_key(plaintext),
        supports_tools=supports_tools,
        supports_prefill=spec.supports_prefill,
        supports_reasoning=spec.supports_reasoning,
        supports_reasoning_effort=spec.supports_reasoning_effort,
        supports_tools_override=profile.supports_tools_override,
        temperature=profile.temperature,
        top_p=profile.top_p,
        frequency_penalty=profile.frequency_penalty,
        presence_penalty=profile.presence_penalty,
        max_tokens=profile.max_tokens,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
    )


def _clamp_timeout(value: float | None) -> float:
    if value is None:
        return float(settings.DEEPSEEK_TIMEOUT)
    return max(settings.LLM_TIMEOUT_MIN, min(settings.LLM_TIMEOUT_MAX, float(value)))


def _normalize_provider(provider: str) -> str:
    pid = (provider or "").strip().lower()
    if not is_known_provider(pid):
        # 未知 provider 一律收敛成 custom：能力位保守，base_url 必须用户自己填。
        logger.info("[核心] 未知 provider %r，按 custom 处理", provider)
        return CUSTOM_PROVIDER_ID
    return pid


async def _resolve_base_url(provider: str, raw: str | None) -> str:
    """空 base_url 用 provider 预设；再过 SSRF 两道校验。"""
    candidate = (raw or "").strip() or get_provider_spec(provider).default_base_url
    if not candidate:
        raise LlmConfigError("该供应商没有预设地址，请填写 Base URL")
    normalized = validate_base_url(candidate)
    await assert_host_resolves_public(normalized)
    return normalized


async def _clear_other_defaults(db: AsyncSession, user_id: UUID, keep_id: UUID | None) -> None:
    """把该用户其余 profile 的 is_default 置 False（表上有唯一部分索引兜底）。"""
    stmt = update(LlmProfile).where(
        LlmProfile.user_id == user_id, LlmProfile.is_default.is_(True)
    )
    if keep_id is not None:
        stmt = stmt.where(LlmProfile.id != keep_id)
    await db.execute(stmt.values(is_default=False))


async def list_profiles(db: AsyncSession, user_id: UUID) -> list[LlmProfile]:
    result = await db.execute(
        select(LlmProfile)
        .where(LlmProfile.user_id == user_id)
        .order_by(LlmProfile.is_default.desc(), LlmProfile.created_at.asc())
    )
    return list(result.scalars().all())


async def create_profile(
    db: AsyncSession, user_id: UUID, data: LlmProfileCreateRequest
) -> LlmProfile:
    count = len(await list_profiles(db, user_id))
    if count >= settings.LLM_MAX_PROFILES_PER_USER:
        raise AppException(
            f"最多只能保存 {settings.LLM_MAX_PROFILES_PER_USER} 条模型配置", status_code=400
        )

    provider = _normalize_provider(data.provider)
    base_url = await _resolve_base_url(provider, data.base_url)

    profile = LlmProfile(
        user_id=user_id,
        name=data.name.strip(),
        provider=provider,
        base_url=base_url,
        api_key_encrypted=encrypt_api_key(data.api_key or ""),
        model=data.model.strip(),
        timeout_seconds=_clamp_timeout(data.timeout_seconds),
        supports_tools_override=data.supports_tools_override,
        temperature=data.temperature,
        top_p=data.top_p,
        frequency_penalty=data.frequency_penalty,
        presence_penalty=data.presence_penalty,
        max_tokens=data.max_tokens,
        # 第一条自动成为默认，省得用户配完却发现没生效。
        is_default=bool(data.is_default) or count == 0,
    )
    if profile.is_default:
        await _clear_other_defaults(db, user_id, keep_id=None)
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    logger.info(
        "[核心] 新建 LLM 配置 %s（%s）provider=%s model=%s default=%s",
        profile.id, profile.name, profile.provider, profile.model, profile.is_default,
    )
    return profile


async def update_profile(
    db: AsyncSession, user_id: UUID, profile_id: UUID, data: LlmProfileUpdateRequest
) -> LlmProfile:
    profile = await get_profile(db, user_id, profile_id)
    if profile is None:
        raise NotFoundException("模型配置不存在")

    fields = data.model_dump(exclude_unset=True)

    if "provider" in fields:
        profile.provider = _normalize_provider(fields["provider"])
    # provider 变了但 base_url 没显式给 → 换成新 provider 的预设，否则会继续指着旧家的地址。
    if "base_url" in fields or "provider" in fields:
        raw = fields.get("base_url")
        if raw is None and "provider" in fields:
            raw = get_provider_spec(profile.provider).default_base_url
        elif raw is None:
            raw = profile.base_url
        profile.base_url = await _resolve_base_url(profile.provider, raw)

    if "api_key" in fields:
        # 三态见 LlmProfileUpdateRequest 的 docstring：不传=不动，空串=清空，有值=换。
        profile.api_key_encrypted = encrypt_api_key(fields["api_key"] or "")
    if "name" in fields and fields["name"]:
        profile.name = fields["name"].strip()
    if "model" in fields and fields["model"]:
        profile.model = fields["model"].strip()
    if "timeout_seconds" in fields:
        profile.timeout_seconds = _clamp_timeout(fields["timeout_seconds"])
    for key in (
        "supports_tools_override", "temperature", "top_p",
        "frequency_penalty", "presence_penalty", "max_tokens",
    ):
        if key in fields:
            setattr(profile, key, fields[key])

    if fields.get("is_default") is True:
        await _clear_other_defaults(db, user_id, keep_id=profile.id)
        profile.is_default = True

    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    logger.info("[核心] 更新 LLM 配置 %s（%s）", profile.id, profile.name)
    return profile


async def delete_profile(db: AsyncSession, user_id: UUID, profile_id: UUID) -> None:
    """删除一条配置；删掉的若是默认，把最早的一条顶上去。

    不主动清理别的对话里 `chat_config.llm_profile_id` 的悬空引用——`resolve_llm_config`
    查不到就回退账户默认，行为已定义。反过来做「全库扫 chat_config」代价大且易漏。
    """
    profile = await get_profile(db, user_id, profile_id)
    if profile is None:
        raise NotFoundException("模型配置不存在")

    was_default = profile.is_default
    await db.delete(profile)
    await db.flush()

    if was_default:
        remaining = await db.scalar(
            select(LlmProfile)
            .where(LlmProfile.user_id == user_id)
            .order_by(LlmProfile.created_at.asc())
            .limit(1)
        )
        if remaining is not None:
            remaining.is_default = True
            db.add(remaining)
    await db.commit()
    logger.info("[核心] 删除 LLM 配置 %s（原默认=%s）", profile_id, was_default)


async def set_default_profile(db: AsyncSession, user_id: UUID, profile_id: UUID) -> LlmProfile:
    profile = await get_profile(db, user_id, profile_id)
    if profile is None:
        raise NotFoundException("模型配置不存在")
    await _clear_other_defaults(db, user_id, keep_id=profile.id)
    profile.is_default = True
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    return profile


async def build_test_config(
    db: AsyncSession, user_id: UUID, data
) -> LlmConfig:
    """把连通性测试请求拼成一份 `LlmConfig`（草稿或已存 profile）。"""
    stored: LlmProfile | None = None
    if data.profile_id is not None:
        stored = await get_profile(db, user_id, data.profile_id)
        if stored is None:
            raise NotFoundException("模型配置不存在")

    provider = _normalize_provider(
        data.provider or (stored.provider if stored else CUSTOM_PROVIDER_ID)
    )
    raw_base = data.base_url if data.base_url is not None else (stored.base_url if stored else None)
    base_url = await _resolve_base_url(provider, raw_base)

    api_key = (data.api_key or "").strip()
    if not api_key and stored is not None:
        # 用户只改了 base_url / 模型，没重输 Key —— 沿用已存的那把。
        api_key = decrypt_api_key(stored.api_key_encrypted)
    if not api_key:
        raise LlmConfigError("请先填写 API Key 再测试连接")

    model = (data.model or (stored.model if stored else "") or "").strip()
    if not model:
        raise LlmConfigError("请先填写模型名再测试连接")

    override = (
        data.supports_tools_override
        if data.supports_tools_override is not None
        else (stored.supports_tools_override if stored else None)
    )
    spec = get_provider_spec(provider)
    return LlmConfig(
        provider=provider,
        base_url=base_url,
        api_key=api_key,
        model=model,
        # 测试要「快速给结论」，不跟着业务超时一起干等。
        timeout=min(_clamp_timeout(data.timeout_seconds), settings.LLM_TEST_TIMEOUT),
        supports_tools=spec.supports_tools if override is None else bool(override),
        prefill_style=spec.prefill_style,
        reasoning_style=spec.reasoning_style,
    )


async def test_connection(cfg: LlmConfig) -> LlmConnectionTestResponse:
    """用给定配置发一次最小请求，返回成功/失败与可读原因。"""
    started = time.monotonic()
    try:
        sample = await call_deepseek_non_stream(
            _TEST_MESSAGES, temperature=0.0, max_tokens=_TEST_MAX_TOKENS, cfg=cfg
        )
    except LlmError as exc:
        logger.info("[核心] 连通性测试失败 %s kind=%s", cfg.describe(), exc.kind)
        return LlmConnectionTestResponse(
            ok=False, error=exc.message, error_kind=exc.kind,
            provider=cfg.provider, model=cfg.model,
        )
    except AppException as exc:
        logger.info("[核心] 连通性测试配置不可用 %s: %s", cfg.describe(), exc.message)
        return LlmConnectionTestResponse(
            ok=False, error=exc.message, error_kind="config",
            provider=cfg.provider, model=cfg.model,
        )
    except Exception as exc:  # noqa: BLE001
        # 「测试连接」正是用户排查环境问题的地方，任何意外都要变成可读结论而非裸 500。
        # 例如机器设了 all_proxy 但没装 httpx[socks] 时，httpx 会抛 ImportError——
        # 那不是 httpx.RequestError，不会被 errors.py 的翻译层接住。
        logger.exception("[核心] 连通性测试出现未预期异常 %s", cfg.describe())
        return LlmConnectionTestResponse(
            ok=False,
            error=f"测试请求未能发出（{type(exc).__name__}）。请检查服务端网络 / 代理配置",
            error_kind="connect",
            provider=cfg.provider, model=cfg.model,
        )

    latency = int((time.monotonic() - started) * 1000)
    logger.info("[核心] 连通性测试成功 %s latency=%sms", cfg.describe(), latency)
    return LlmConnectionTestResponse(
        ok=True,
        sample=(sample or "").strip()[:200],
        latency_ms=latency,
        provider=cfg.provider,
        model=cfg.model,
    )
