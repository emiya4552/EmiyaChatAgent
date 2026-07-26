# -*- coding: utf-8 -*-
"""多 LLM 供应商接入层（详见 `docs/feat-adr/adr7-multi-llm-provider.md`）。

分层：

- `providers.py` 供应商注册表：base_url 预设 + 能力位（tools / prefill）。
- `types.py`     `LlmConfig` —— 一次调用真正生效的配置快照（含密钥，`repr` 已脱敏）。
- `context.py`   `ContextVar` 传播 + 环境变量兜底配置。
- `crypto.py`    API Key 应用层对称加密（Fernet）。
- `urls.py`      base_url 校验（协议 / 私网 / 元数据地址，防 SSRF）。
- `resolver.py`  DB（`llm_profiles` + `chat_config.llm_profile_id`）→ `LlmConfig`。
- `errors.py`    `LlmError` —— 把上游 HTTP / 网络失败翻译成用户可读中文。

调用方一律只用 `app.services.llm_service` 的 4 个入口函数，不直接碰本包的 transport 细节。
"""
from app.services.llm.context import (
    bind_llm_config,
    current_llm_config,
    env_llm_config,
    llm_config_scope,
)
from app.services.llm.errors import LlmError
from app.services.llm.providers import (
    PROVIDER_SPECS,
    ProviderSpec,
    get_provider_spec,
    provider_ids,
)
from app.services.llm.types import LlmConfig

__all__ = [
    "LlmConfig",
    "LlmError",
    "PROVIDER_SPECS",
    "ProviderSpec",
    "bind_llm_config",
    "current_llm_config",
    "env_llm_config",
    "get_provider_spec",
    "llm_config_scope",
    "provider_ids",
]
