import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import LlmProviderSettings from '../LlmProviderSettings.vue'
import type { LlmProfile, LlmProviderOption } from '../../../types'

// naive-ui 的 useMessage / useDialog 需要 provider 包裹，测试里替身掉。
const messageStub = { success: vi.fn(), error: vi.fn(), warning: vi.fn() }
const dialogStub = { warning: vi.fn() }
vi.mock('naive-ui', async () => {
  const actual = await vi.importActual<typeof import('naive-ui')>('naive-ui')
  return { ...actual, useMessage: () => messageStub, useDialog: () => dialogStub }
})

const api = vi.hoisted(() => ({
  fetchLlmProfiles: vi.fn(),
  fetchLlmProviders: vi.fn(),
  createLlmProfile: vi.fn(),
  updateLlmProfile: vi.fn(),
  deleteLlmProfile: vi.fn(),
  setDefaultLlmProfile: vi.fn(),
  testLlmConnection: vi.fn(),
}))
vi.mock('../../../api/llm', () => api)

const PROVIDERS: LlmProviderOption[] = [
  {
    id: 'deepseek',
    label: 'DeepSeek',
    default_base_url: 'https://api.deepseek.com/v1',
    supports_tools: true,
    supports_prefill: true,
    supports_reasoning: true,
    supports_reasoning_effort: true,
    example_models: ['deepseek-chat'],
  },
  {
    id: 'openai',
    label: 'OpenAI',
    default_base_url: 'https://api.openai.com/v1',
    supports_tools: true,
    supports_prefill: false,
    supports_reasoning: true,
    supports_reasoning_effort: true,
    example_models: ['gpt-4o'],
  },
]

function makeProfile(overrides: Partial<LlmProfile> = {}): LlmProfile {
  return {
    id: 'p1',
    name: '我的 DeepSeek',
    provider: 'deepseek',
    base_url: 'https://api.deepseek.com/v1',
    model: 'deepseek-chat',
    timeout_seconds: 60,
    is_default: true,
    has_key: true,
    masked_key: 'sk-…7f3a',
    supports_tools: true,
    supports_prefill: true,
    supports_tools_override: null,
    temperature: null,
    top_p: null,
    frequency_penalty: null,
    presence_penalty: null,
    max_tokens: null,
    created_at: '2026-07-25T00:00:00Z',
    updated_at: '2026-07-25T00:00:00Z',
    ...overrides,
  }
}

async function mountPanel() {
  const wrapper = mount(LlmProviderSettings)
  await vi.waitFor(() => expect(api.fetchLlmProfiles).toHaveBeenCalled())
  await new Promise(r => setTimeout(r, 0))
  await wrapper.vm.$nextTick()
  return wrapper
}

// 首次 mount 要初始化 naive-ui 的主题 / ResizeObserver 等，在 jsdom 里一次要几十秒；
// 后续用例只需几百毫秒。给整个 suite 放宽超时，避免第一个用例被默认 5s 判超时。
describe('LlmProviderSettings', { timeout: 120_000 }, () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.fetchLlmProviders.mockResolvedValue(PROVIDERS)
    api.fetchLlmProfiles.mockResolvedValue([])
  })

  it('shows an empty state when nothing is configured', async () => {
    const wrapper = await mountPanel()
    expect(wrapper.text()).toContain('还没有配置任何模型接口')
  })

  it('lists profiles with masked key and capability hints', async () => {
    api.fetchLlmProfiles.mockResolvedValue([makeProfile()])
    const wrapper = await mountPanel()

    const text = wrapper.text()
    expect(text).toContain('我的 DeepSeek')
    expect(text).toContain('账户默认')
    expect(text).toContain('sk-…7f3a')
    expect(text).toContain('deepseek-chat')
    expect(text).toContain('工具调用 支持')
    expect(text).toContain('前缀续写 原生')
  })

  it('flags a profile that has no key yet', async () => {
    api.fetchLlmProfiles.mockResolvedValue([
      makeProfile({ has_key: false, masked_key: '' }),
    ])
    const wrapper = await mountPanel()
    expect(wrapper.text()).toContain('未填 Key')
    expect(wrapper.text()).toContain('未配置')
  })

  it('marks a non-prefill provider as degraded', async () => {
    api.fetchLlmProfiles.mockResolvedValue([
      makeProfile({ provider: 'openai', model: 'gpt-4o', supports_prefill: false }),
    ])
    const wrapper = await mountPanel()
    expect(wrapper.text()).toContain('前缀续写 降级')
  })

  it('prefills the provider base_url when creating', async () => {
    const wrapper = await mountPanel()
    ;(wrapper.vm as any).openCreate()
    await wrapper.vm.$nextTick()
    expect((wrapper.vm as any).form.base_url).toBe('https://api.deepseek.com/v1')
  })

  it('swaps the preset base_url when switching provider', async () => {
    const wrapper = await mountPanel()
    const vm = wrapper.vm as any
    vm.openCreate()
    await wrapper.vm.$nextTick()

    vm.form.provider = 'openai'
    vm.onProviderChange('openai')
    expect(vm.form.base_url).toBe('https://api.openai.com/v1')
  })

  it('keeps a hand-written base_url when switching provider', async () => {
    const wrapper = await mountPanel()
    const vm = wrapper.vm as any
    vm.openCreate()
    await wrapper.vm.$nextTick()

    vm.form.base_url = 'https://my-proxy.example.com/v1'
    vm.onProviderChange('openai')
    expect(vm.form.base_url).toBe('https://my-proxy.example.com/v1')
  })

  it('never prefills the api key when editing', async () => {
    api.fetchLlmProfiles.mockResolvedValue([makeProfile()])
    const wrapper = await mountPanel()
    ;(wrapper.vm as any).openEdit(makeProfile())
    await wrapper.vm.$nextTick()

    // 后端不回显 Key，编辑框必须是空的（留空 = 不修改）
    expect((wrapper.vm as any).form.api_key).toBe('')
    expect(wrapper.html()).not.toContain('sk-…7f3a"')
  })

  it('omits api_key from the payload when editing and left blank', async () => {
    api.fetchLlmProfiles.mockResolvedValue([makeProfile()])
    api.updateLlmProfile.mockResolvedValue(makeProfile())
    const wrapper = await mountPanel()
    const vm = wrapper.vm as any

    vm.openEdit(makeProfile())
    await wrapper.vm.$nextTick()
    vm.form.model = 'deepseek-reasoner'
    await vm.save()

    const payload = api.updateLlmProfile.mock.calls[0][1]
    expect(payload).not.toHaveProperty('api_key')
    expect(payload.model).toBe('deepseek-reasoner')
  })

  it('sends api_key when the user types a new one', async () => {
    api.fetchLlmProfiles.mockResolvedValue([makeProfile()])
    api.updateLlmProfile.mockResolvedValue(makeProfile())
    const wrapper = await mountPanel()
    const vm = wrapper.vm as any

    vm.openEdit(makeProfile())
    await wrapper.vm.$nextTick()
    vm.form.api_key = 'sk-brand-new-key'
    await vm.save()

    expect(api.updateLlmProfile.mock.calls[0][1].api_key).toBe('sk-brand-new-key')
  })

  it('requires an api key when creating', async () => {
    const wrapper = await mountPanel()
    const vm = wrapper.vm as any
    vm.openCreate()
    await wrapper.vm.$nextTick()
    vm.form.name = 'x'
    vm.form.model = 'm'

    await vm.save()

    expect(api.createLlmProfile).not.toHaveBeenCalled()
    expect(messageStub.warning).toHaveBeenCalledWith('请填写 API Key')
  })

  it('renders a successful connection test', async () => {
    api.fetchLlmProfiles.mockResolvedValue([makeProfile()])
    api.testLlmConnection.mockResolvedValue({
      ok: true, error: null, error_kind: null,
      sample: '可用', latency_ms: 412, provider: 'deepseek', model: 'deepseek-chat',
    })
    const wrapper = await mountPanel()

    await (wrapper.vm as any).testSaved(makeProfile())
    await wrapper.vm.$nextTick()

    expect(api.testLlmConnection).toHaveBeenCalledWith({ profile_id: 'p1' })
    expect(wrapper.text()).toContain('连接成功')
    expect(wrapper.text()).toContain('412 ms')
  })

  it('renders a readable failure from the connection test', async () => {
    api.fetchLlmProfiles.mockResolvedValue([makeProfile()])
    api.testLlmConnection.mockResolvedValue({
      ok: false, error: 'API Key 无效或无权访问该模型（HTTP 401）',
      error_kind: 'auth', sample: null, latency_ms: null,
      provider: 'deepseek', model: 'deepseek-chat',
    })
    const wrapper = await mountPanel()

    await (wrapper.vm as any).testSaved(makeProfile())
    await wrapper.vm.$nextTick()

    expect(wrapper.text()).toContain('API Key 无效或无权访问该模型')
  })

  it('reuses the stored key when testing a draft edit', async () => {
    api.fetchLlmProfiles.mockResolvedValue([makeProfile()])
    api.testLlmConnection.mockResolvedValue({
      ok: true, error: null, error_kind: null,
      sample: '可用', latency_ms: 10, provider: 'deepseek', model: 'deepseek-chat',
    })
    const wrapper = await mountPanel()
    const vm = wrapper.vm as any

    vm.openEdit(makeProfile())
    await wrapper.vm.$nextTick()
    await vm.testDraft()

    const sent = api.testLlmConnection.mock.calls[0][0]
    // 没重输 Key → 带 profile_id 让后端沿用已存的那把，api_key 不传
    expect(sent.profile_id).toBe('p1')
    expect(sent.api_key).toBeUndefined()
  })

  it('surfaces the backend detail message on save failure', async () => {
    const wrapper = await mountPanel()
    const vm = wrapper.vm as any
    api.createLlmProfile.mockRejectedValue({
      response: { data: { detail: 'Base URL 不能指向内网 / 环回 / 链路本地地址（防止服务端请求伪造）' } },
    })

    vm.openCreate()
    await wrapper.vm.$nextTick()
    vm.form.name = 'x'
    vm.form.model = 'm'
    vm.form.api_key = 'sk-x'
    vm.form.base_url = 'https://10.0.0.1/v1'
    await vm.save()

    expect(messageStub.error).toHaveBeenCalledWith(
      'Base URL 不能指向内网 / 环回 / 链路本地地址（防止服务端请求伪造）',
    )
  })
})
