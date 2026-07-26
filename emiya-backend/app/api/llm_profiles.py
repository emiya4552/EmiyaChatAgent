# -*- coding: utf-8 -*-
"""LLM 供应商配置 API（ADR-7）。

`/api/v1/llm/providers`   —— 供应商预设（base_url + 能力位 + 模型名示例），供 UI 下拉。
`/api/v1/llm/profiles`    —— 当前用户的配置 CRUD + 设默认。
`/api/v1/llm/test`        —— 连通性测试：拿一份配置（已存的或草稿）真发一次最小请求。

**权限**：所有 profile 操作都经 `get_profile(db, current_user.id, ...)` 取行，
别人的 id 一律当「不存在」处理（404 而非 403，不泄漏「这个 id 存在」这一事实）。

**密钥**：请求可以带明文 `api_key`（加密后落库），响应模型里没有任何字段能把它带回去。
"""
import logging
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user
from app.database import get_db
from app.models.user import User
from app.schemas.llm_profile import (
    LlmConnectionTestRequest,
    LlmConnectionTestResponse,
    LlmProfileCreateRequest,
    LlmProfileResponse,
    LlmProfileUpdateRequest,
    LlmProviderOption,
)
from app.services import llm_profile_service as svc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/llm", tags=["LLM 接入"])


@router.get("/providers", response_model=list[LlmProviderOption])
async def list_providers(_: User = Depends(get_current_user)):
    """已知供应商预设。base_url 只是默认值，用户可以改成任意兼容端点。"""
    return svc.provider_options()


@router.get("/profiles", response_model=list[LlmProfileResponse])
async def list_my_profiles(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    profiles = await svc.list_profiles(db, current_user.id)
    return [svc.to_response(p) for p in profiles]


@router.post("/profiles", response_model=LlmProfileResponse, status_code=201)
async def create_my_profile(
    data: LlmProfileCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    profile = await svc.create_profile(db, current_user.id, data)
    return svc.to_response(profile)


@router.patch("/profiles/{profile_id}", response_model=LlmProfileResponse)
async def update_my_profile(
    profile_id: UUID,
    data: LlmProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    profile = await svc.update_profile(db, current_user.id, profile_id, data)
    return svc.to_response(profile)


@router.delete("/profiles/{profile_id}", status_code=204)
async def delete_my_profile(
    profile_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await svc.delete_profile(db, current_user.id, profile_id)


@router.post("/profiles/{profile_id}/default", response_model=LlmProfileResponse)
async def set_my_default_profile(
    profile_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    profile = await svc.set_default_profile(db, current_user.id, profile_id)
    return svc.to_response(profile)


@router.post("/test", response_model=LlmConnectionTestResponse)
async def test_llm_connection(
    data: LlmConnectionTestRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """连通性测试。

    **总是回 200**，成败放在 `ok` 字段里：这是给用户看的诊断结果，不是接口本身出错。
    前端据 `ok` / `error` 直接展示，不用去解析 HTTP 状态码。
    """
    cfg = await svc.build_test_config(db, current_user.id, data)
    return await svc.test_connection(cfg)
