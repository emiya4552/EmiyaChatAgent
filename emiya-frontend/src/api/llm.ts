import api from './index'
import type {
  LlmConnectionTestRequest,
  LlmConnectionTestResult,
  LlmProfile,
  LlmProfilePayload,
  LlmProviderOption,
} from '../types'

// LLM 供应商接入配置（详见 docs/feat-adr/adr7-multi-llm-provider.md）。
// 注意：后端从不回显 API Key，所有响应里只有 has_key + masked_key。

// GET /api/v1/llm/providers — 已知供应商预设（base_url + 能力位 + 模型名示例）
export async function fetchLlmProviders(): Promise<LlmProviderOption[]> {
  const res = await api.get('/v1/llm/providers')
  return res.data
}

// GET /api/v1/llm/profiles — 当前用户的全部配置（默认那条排在最前）
export async function fetchLlmProfiles(): Promise<LlmProfile[]> {
  const res = await api.get('/v1/llm/profiles')
  return res.data
}

// POST /api/v1/llm/profiles — 新建；第一条自动成为账户默认
export async function createLlmProfile(data: LlmProfilePayload): Promise<LlmProfile> {
  const res = await api.post('/v1/llm/profiles', data)
  return res.data
}

// PATCH /api/v1/llm/profiles/{id} — 增量更新（api_key 不传即保持原值）
export async function updateLlmProfile(
  id: string,
  data: LlmProfilePayload,
): Promise<LlmProfile> {
  const res = await api.patch(`/v1/llm/profiles/${id}`, data)
  return res.data
}

// DELETE /api/v1/llm/profiles/{id} — 删除；删掉默认那条时后端会把最早的一条顶上
export async function deleteLlmProfile(id: string): Promise<void> {
  await api.delete(`/v1/llm/profiles/${id}`)
}

// POST /api/v1/llm/profiles/{id}/default — 设为账户默认
export async function setDefaultLlmProfile(id: string): Promise<LlmProfile> {
  const res = await api.post(`/v1/llm/profiles/${id}/default`)
  return res.data
}

// POST /api/v1/llm/test — 连通性测试。**总是 200**，成败看 ok 字段
export async function testLlmConnection(
  data: LlmConnectionTestRequest,
): Promise<LlmConnectionTestResult> {
  const res = await api.post('/v1/llm/test', data)
  return res.data
}
