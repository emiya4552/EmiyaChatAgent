# -*- coding: utf-8 -*-
"""base_url 校验：让用户填地址，但不让服务器变成 SSRF 跳板。

背景：`app/api/mvu_host.py` 明确忽略卡自带的 `custom_api`（apiurl/key），理由就是 SSRF /
滥用风险。本模块让**用户**填 base_url，等于主动把那道风险请进来了，所以校验是必需项而非
锦上添花。

两道关卡：

1. `validate_base_url()` —— 纯结构校验（同步、无 DNS）：协议、userinfo、字面私网 IP、
   元数据主机名。落库前必过。
2. `assert_host_resolves_public()` —— 解析 DNS 后逐个 IP 复查（异步）。挡的是
   `evil.example.com → 169.254.169.254` 这种「域名看着人畜无害」的情况。
   在**保存 profile** 与**连通性测试**时跑。

⚠️ **残留风险（已知且有意接受）**：DNS rebinding。第 2 关是保存期检查，真正发请求时
域名可能已经指向内网。彻底堵住要在 socket 层做 per-connection 校验（自定义
`httpx.AsyncHTTPTransport`），成本远高于本模块的威胁模型（可信注册用户填自己的 API 地址）。
见 ADR-7「明确不做」。

开发场景：`LLM_ALLOW_LOCAL_BASE_URL=true` 时放行 http + 环回地址，方便接本地
Ollama / vLLM 之类的兼容端点。**默认关**。
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit, urlunsplit

from app.config import settings
from app.services.llm.errors import LlmConfigError

# 云厂商实例元数据地址：拿到就能横向拿凭证，任何情况都不放行（含 allow_local）。
_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
})
_METADATA_IPS = frozenset({
    "169.254.169.254",   # AWS / GCP / Azure / 阿里云 / 腾讯云 IMDS
    "100.100.100.200",   # 阿里云 ECS 元数据
    "fd00:ec2::254",     # AWS IMDSv6
})

MAX_BASE_URL_LENGTH = 2000


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_loopback_host(host: str) -> bool:
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _allow_local() -> bool:
    return bool(settings.LLM_ALLOW_LOCAL_BASE_URL)


def validate_base_url(raw: str) -> str:
    """结构校验 + 归一化，返回去掉尾部 `/` 的 base_url。不合法抛 `LlmConfigError`。"""
    url = (raw or "").strip()
    if not url:
        raise LlmConfigError("Base URL 不能为空")
    if len(url) > MAX_BASE_URL_LENGTH:
        raise LlmConfigError(f"Base URL 过长（上限 {MAX_BASE_URL_LENGTH} 字符）")

    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise LlmConfigError("Base URL 必须以 http:// 或 https:// 开头")
    if not parts.hostname:
        raise LlmConfigError("Base URL 缺少主机名")
    # URL 里内嵌账号密码会被原样发给上游，且会跟着 base_url 落库/回显 → 一律拒绝。
    if parts.username or parts.password:
        raise LlmConfigError("Base URL 不能包含用户名 / 密码")
    if parts.query or parts.fragment:
        raise LlmConfigError("Base URL 不能带查询参数或锚点")

    host = parts.hostname.lower().strip(".")
    if host in _METADATA_HOSTS:
        raise LlmConfigError("Base URL 指向云实例元数据服务，已拒绝")

    is_loopback = _is_loopback_host(host)
    if parts.scheme == "http" and not (is_loopback and _allow_local()):
        raise LlmConfigError("Base URL 必须使用 https（仅本地回环地址可在开发模式下用 http）")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if str(ip) in _METADATA_IPS:
            raise LlmConfigError("Base URL 指向云实例元数据服务，已拒绝")
        if not _is_public_ip(ip) and not (ip.is_loopback and _allow_local()):
            raise LlmConfigError(
                "Base URL 不能指向内网 / 环回 / 链路本地地址（防止服务端请求伪造）"
            )

    # 归一化：去掉尾部斜杠，丢弃 query/fragment（上面已拒绝，这里保证输出干净）。
    normalized = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    return normalized


async def assert_host_resolves_public(base_url: str) -> None:
    """解析主机名并逐个 IP 复查，挡「域名指向内网」。解析不了直接判失败。"""
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower().strip(".")
    if not host:
        raise LlmConfigError("Base URL 缺少主机名")

    try:
        ipaddress.ip_address(host)
        return  # 字面 IP 已在 validate_base_url 查过，无需再解析
    except ValueError:
        pass

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise LlmConfigError(f"无法解析 Base URL 的主机名 {host}（{exc.strerror or exc}）") from exc

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if str(ip) in _METADATA_IPS:
            raise LlmConfigError("Base URL 解析到云实例元数据地址，已拒绝")
        if not _is_public_ip(ip) and not (ip.is_loopback and _allow_local()):
            raise LlmConfigError(
                f"Base URL 的主机名解析到内网地址 {ip}，已拒绝（防止服务端请求伪造）"
            )
