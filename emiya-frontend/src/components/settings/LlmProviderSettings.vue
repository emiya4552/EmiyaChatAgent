<template>
  <div class="llm-settings">
    <div class="section">
      <h3 class="section-title">模型与接口</h3>
      <p class="hint">
        配置自己的 API Key 与模型，保存后全部 AI 功能（聊天、摘要、情绪、记忆抽取、
        MVU 变量更新、输出格式修复）都会走它。可以配多条并在单个对话里切换。
        <strong>没配任何一条时，走服务端的默认配置</strong>，行为与以前一致。
      </p>

      <n-spin :show="loading">
        <n-empty
          v-if="!loading && profiles.length === 0"
          description="还没有配置任何模型接口"
          class="empty"
        >
          <template #extra>
            <n-button type="primary" @click="openCreate">添加第一个配置</n-button>
          </template>
        </n-empty>

        <div v-else class="profile-list">
          <div
            v-for="p in profiles"
            :key="p.id"
            class="profile-card"
            :class="{ 'is-default': p.is_default }"
          >
            <div class="profile-head">
              <div class="profile-title">
                <span class="profile-name">{{ p.name }}</span>
                <n-tag v-if="p.is_default" size="small" type="success" round>账户默认</n-tag>
                <n-tag v-if="!p.has_key" size="small" type="warning" round>未填 Key</n-tag>
              </div>
              <div class="profile-actions">
                <n-button
                  v-if="!p.is_default"
                  size="tiny"
                  :loading="busyId === p.id"
                  @click="makeDefault(p)"
                >
                  设为默认
                </n-button>
                <n-button size="tiny" @click="openEdit(p)">编辑</n-button>
                <n-button size="tiny" :loading="testingId === p.id" @click="testSaved(p)">
                  测试连接
                </n-button>
                <n-button size="tiny" quaternary type="error" @click="confirmDelete(p)">
                  删除
                </n-button>
              </div>
            </div>

            <div class="profile-meta">
              <span>{{ providerLabel(p.provider) }}</span>
              <span class="sep">·</span>
              <span class="mono">{{ p.model }}</span>
              <span class="sep">·</span>
              <span class="mono dim">{{ p.base_url }}</span>
            </div>

            <div class="profile-meta">
              <span class="dim">API Key：</span>
              <span class="mono">{{ p.has_key ? p.masked_key : '未配置' }}</span>
              <span class="sep">·</span>
              <span class="dim">工具调用 {{ p.supports_tools ? '支持' : '不支持' }}</span>
              <span class="sep">·</span>
              <span class="dim">前缀续写 {{ p.supports_prefill ? '原生' : '降级' }}</span>
            </div>

            <n-alert
              v-if="testResults[p.id]"
              class="test-result"
              :type="testResults[p.id]!.ok ? 'success' : 'error'"
              :show-icon="false"
              closable
              @close="delete testResults[p.id]"
            >
              <template v-if="testResults[p.id]!.ok">
                连接成功（{{ testResults[p.id]!.latency_ms }} ms）。模型回复：{{ testResults[p.id]!.sample }}
              </template>
              <template v-else>
                {{ testResults[p.id]!.error }}
              </template>
            </n-alert>
          </div>

          <div class="actions">
            <n-button @click="openCreate">添加配置</n-button>
          </div>
        </div>
      </n-spin>
    </div>

    <n-modal
      v-model:show="editorOpen"
      preset="card"
      class="llm-editor-modal"
      :title="editingId ? '编辑模型配置' : '添加模型配置'"
      :mask-closable="false"
    >
      <n-form label-placement="top">
        <n-form-item label="名称">
          <n-input v-model:value="form.name" placeholder="例如：我的 DeepSeek" maxlength="64" />
        </n-form-item>

        <n-form-item label="供应商">
          <n-select
            v-model:value="form.provider"
            :options="providerOptions"
            @update:value="onProviderChange"
          />
        </n-form-item>

        <n-form-item label="Base URL">
          <n-input
            v-model:value="form.base_url"
            placeholder="https://api.example.com/v1"
          />
        </n-form-item>
        <p class="hint field-hint">
          必须是 https 公网地址（禁止内网 / 元数据地址）。通常以 <code>/v1</code> 之类的版本前缀结尾，
          后端会在其后拼 <code>/chat/completions</code>。
        </p>

        <n-form-item label="API Key">
          <n-input
            v-model:value="form.api_key"
            type="password"
            show-password-on="click"
            :placeholder="keyPlaceholder"
          />
        </n-form-item>
        <p class="hint field-hint">
          Key 加密后存储，<strong>永远不会回显</strong>。编辑时留空 = 保持原 Key 不变。
        </p>

        <n-form-item label="模型">
          <n-input
            v-model:value="form.model"
            :placeholder="exampleModels[0] ? `例如：${exampleModels[0]}` : '供应商文档里的模型名'"
            maxlength="128"
          />
        </n-form-item>
        <p v-if="exampleModels.length" class="hint field-hint">
          常见模型：
          <n-button
            v-for="m in exampleModels"
            :key="m"
            class="model-chip"
            size="tiny"
            quaternary
            @click="form.model = m"
          >
            {{ m }}
          </n-button>
        </p>

        <n-collapse class="advanced-collapse">
          <n-collapse-item title="高级设置" name="adv">
            <n-form-item label="超时（秒）">
              <n-input-number
                v-model:value="form.timeout_seconds"
                :min="5" :max="300" :step="5"
                placeholder="默认 60"
                clearable style="width: 180px"
              />
            </n-form-item>

            <n-form-item label="工具调用（function calling）">
              <n-select
                v-model:value="toolsOverride"
                :options="TOOLS_OVERRIDE_OPTIONS"
                style="width: 220px"
              />
            </n-form-item>
            <p class="hint field-hint">
              MVU 变量更新的 double_ai 模式依赖它。自建 / 代理端点是否支持只有你知道；
              选「不支持」会自动降级成 JSON 文本模式而不是静默出错。
            </p>

            <n-form-item
              v-for="knob in SAMPLING_KNOBS"
              :key="knob.key"
              :label="knob.label"
            >
              <n-input-number
                :value="form[knob.key] as number | null"
                :min="knob.min" :max="knob.max" :step="knob.step"
                placeholder="跟随对话 / 全局默认"
                clearable style="width: 200px"
                @update:value="(v: number | null) => (form[knob.key] = v)"
              />
            </n-form-item>
            <p class="hint field-hint">
              采样默认只作用于<strong>主回复</strong>，且对话里单独设了同名参数时以对话为准。
              摘要 / 情绪 / 记忆抽取等内部调用有各自的固定温度，不受这里影响。
            </p>
          </n-collapse-item>
        </n-collapse>

        <n-alert
          v-if="draftTestResult"
          class="test-result"
          :type="draftTestResult.ok ? 'success' : 'error'"
          :show-icon="false"
        >
          <template v-if="draftTestResult.ok">
            连接成功（{{ draftTestResult.latency_ms }} ms）。模型回复：{{ draftTestResult.sample }}
          </template>
          <template v-else>{{ draftTestResult.error }}</template>
        </n-alert>
      </n-form>

      <template #footer>
        <div class="modal-footer">
          <n-button :loading="testingDraft" @click="testDraft">测试连接</n-button>
          <div class="footer-right">
            <n-button @click="editorOpen = false">取消</n-button>
            <n-button type="primary" :loading="saving" @click="save">保存</n-button>
          </div>
        </div>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  NAlert, NButton, NCollapse, NCollapseItem, NEmpty, NForm, NFormItem, NInput,
  NInputNumber, NModal, NSelect, NSpin, NTag, useDialog, useMessage,
} from 'naive-ui'
import {
  createLlmProfile, deleteLlmProfile, fetchLlmProfiles, fetchLlmProviders,
  setDefaultLlmProfile, testLlmConnection, updateLlmProfile,
} from '../../api/llm'
import type {
  LlmConnectionTestResult, LlmProfile, LlmProfilePayload, LlmProviderOption,
} from '../../types'

const message = useMessage()
const dialog = useDialog()

const loading = ref(false)
const saving = ref(false)
const busyId = ref<string | null>(null)
const testingId = ref<string | null>(null)
const testingDraft = ref(false)

const profiles = ref<LlmProfile[]>([])
const providers = ref<LlmProviderOption[]>([])
// 每条 profile 最近一次「测试连接」的结果，展示在卡片下方。
const testResults = reactive<Record<string, LlmConnectionTestResult | undefined>>({})
const draftTestResult = ref<LlmConnectionTestResult | null>(null)

const editorOpen = ref(false)
const editingId = ref<string | null>(null)

/** profile 上的采样默认旋钮；范围与后端 schema 的 ge/le 一致。 */
const SAMPLING_KNOBS = [
  { key: 'temperature', label: '温度 temperature', min: 0, max: 2, step: 0.05 },
  { key: 'top_p', label: 'top_p', min: 0, max: 1, step: 0.05 },
  { key: 'frequency_penalty', label: 'frequency_penalty', min: -2, max: 2, step: 0.1 },
  { key: 'presence_penalty', label: 'presence_penalty', min: -2, max: 2, step: 0.1 },
  { key: 'max_tokens', label: '输出上限 max_tokens', min: 1, max: 1000000, step: 256 },
] as const

const TOOLS_OVERRIDE_OPTIONS = [
  { label: '跟随供应商默认', value: 'inherit' },
  { label: '支持', value: 'yes' },
  { label: '不支持', value: 'no' },
]

interface EditorForm extends Record<string, unknown> {
  name: string
  provider: string
  base_url: string
  api_key: string
  model: string
  timeout_seconds: number | null
  temperature: number | null
  top_p: number | null
  frequency_penalty: number | null
  presence_penalty: number | null
  max_tokens: number | null
}

function emptyForm(): EditorForm {
  return {
    name: '',
    provider: 'deepseek',
    base_url: '',
    api_key: '',
    model: '',
    timeout_seconds: null,
    temperature: null,
    top_p: null,
    frequency_penalty: null,
    presence_penalty: null,
    max_tokens: null,
  }
}

const form = reactive<EditorForm>(emptyForm())
const toolsOverride = ref<'inherit' | 'yes' | 'no'>('inherit')

const providerOptions = computed(() =>
  providers.value.map(p => ({ label: p.label, value: p.id })),
)

const exampleModels = computed(
  () => providers.value.find(p => p.id === form.provider)?.example_models ?? [],
)

const keyPlaceholder = computed(() =>
  editingId.value ? '留空 = 不修改已保存的 Key' : '粘贴供应商给的 API Key',
)

function providerLabel(id: string): string {
  return providers.value.find(p => p.id === id)?.label ?? id
}

function toolsOverrideValue(): boolean | null {
  return toolsOverride.value === 'inherit' ? null : toolsOverride.value === 'yes'
}

async function load() {
  loading.value = true
  try {
    const [ps, provs] = await Promise.all([fetchLlmProfiles(), fetchLlmProviders()])
    profiles.value = ps
    providers.value = provs
  } catch {
    message.error('加载模型配置失败')
  } finally {
    loading.value = false
  }
}

function resetForm() {
  Object.assign(form, emptyForm())
  toolsOverride.value = 'inherit'
  draftTestResult.value = null
}

function openCreate() {
  resetForm()
  editingId.value = null
  // 新建时预填所选供应商的 base_url，省得用户去翻文档。
  form.base_url = providers.value.find(p => p.id === form.provider)?.default_base_url ?? ''
  editorOpen.value = true
}

function openEdit(p: LlmProfile) {
  resetForm()
  editingId.value = p.id
  form.name = p.name
  form.provider = p.provider
  form.base_url = p.base_url
  form.model = p.model
  form.timeout_seconds = p.timeout_seconds
  form.temperature = p.temperature
  form.top_p = p.top_p
  form.frequency_penalty = p.frequency_penalty
  form.presence_penalty = p.presence_penalty
  form.max_tokens = p.max_tokens
  toolsOverride.value =
    p.supports_tools_override === null ? 'inherit' : p.supports_tools_override ? 'yes' : 'no'
  // api_key 有意不填：后端不回显，留空即「不修改」。
  editorOpen.value = true
}

function onProviderChange(id: string) {
  const preset = providers.value.find(p => p.id === id)?.default_base_url ?? ''
  // 只在用户没自定义过地址时才覆盖，避免把手填的地址冲掉。
  const isPreset = providers.value.some(p => p.default_base_url === form.base_url)
  if (!form.base_url || isPreset) form.base_url = preset
}

/** 组装写入 payload；空字符串的 Key 在编辑态表示「不改」，故整个字段不传。 */
function buildPayload(): LlmProfilePayload {
  const payload: LlmProfilePayload = {
    name: form.name.trim(),
    provider: form.provider,
    base_url: form.base_url.trim(),
    model: form.model.trim(),
    timeout_seconds: form.timeout_seconds,
    supports_tools_override: toolsOverrideValue(),
    temperature: form.temperature,
    top_p: form.top_p,
    frequency_penalty: form.frequency_penalty,
    presence_penalty: form.presence_penalty,
    max_tokens: form.max_tokens,
  }
  if (form.api_key.trim() || !editingId.value) payload.api_key = form.api_key.trim()
  return payload
}

function validate(): string | null {
  if (!form.name.trim()) return '请填写名称'
  if (!form.model.trim()) return '请填写模型名'
  if (!form.base_url.trim()) return '请填写 Base URL'
  if (!editingId.value && !form.api_key.trim()) return '请填写 API Key'
  return null
}

function errorText(e: unknown, fallback: string): string {
  const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
  return detail || fallback
}

async function save() {
  const problem = validate()
  if (problem) {
    message.warning(problem)
    return
  }
  saving.value = true
  try {
    if (editingId.value) {
      await updateLlmProfile(editingId.value, buildPayload())
      message.success('已保存')
    } else {
      await createLlmProfile(buildPayload())
      message.success('已添加')
    }
    editorOpen.value = false
    await load()
  } catch (e) {
    message.error(errorText(e, '保存失败'))
  } finally {
    saving.value = false
  }
}

async function testDraft() {
  if (!form.model.trim() || !form.base_url.trim()) {
    message.warning('请先填好 Base URL 与模型名')
    return
  }
  testingDraft.value = true
  draftTestResult.value = null
  try {
    draftTestResult.value = await testLlmConnection({
      // 带上 profile_id：编辑时没重输 Key 就沿用已存的那把。
      profile_id: editingId.value ?? undefined,
      provider: form.provider,
      base_url: form.base_url.trim(),
      api_key: form.api_key.trim() || undefined,
      model: form.model.trim(),
      timeout_seconds: form.timeout_seconds ?? undefined,
      supports_tools_override: toolsOverrideValue(),
    })
  } catch (e) {
    draftTestResult.value = {
      ok: false, error: errorText(e, '测试失败'), error_kind: 'config',
      sample: null, latency_ms: null, provider: null, model: null,
    }
  } finally {
    testingDraft.value = false
  }
}

async function testSaved(p: LlmProfile) {
  testingId.value = p.id
  try {
    testResults[p.id] = await testLlmConnection({ profile_id: p.id })
  } catch (e) {
    testResults[p.id] = {
      ok: false, error: errorText(e, '测试失败'), error_kind: 'config',
      sample: null, latency_ms: null, provider: null, model: null,
    }
  } finally {
    testingId.value = null
  }
}

async function makeDefault(p: LlmProfile) {
  busyId.value = p.id
  try {
    await setDefaultLlmProfile(p.id)
    await load()
    message.success(`已把「${p.name}」设为账户默认`)
  } catch (e) {
    message.error(errorText(e, '设置失败'))
  } finally {
    busyId.value = null
  }
}

function confirmDelete(p: LlmProfile) {
  dialog.warning({
    title: '删除模型配置',
    content: `确定删除「${p.name}」？指定用它的对话会回退到账户默认配置。`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await deleteLlmProfile(p.id)
        delete testResults[p.id]
        await load()
        message.success('已删除')
      } catch (e) {
        message.error(errorText(e, '删除失败'))
      }
    },
  })
}

onMounted(load)
</script>

<style scoped>
.section {
  margin-bottom: 8px;
}

.section-title {
  margin: 0 0 8px;
  font-size: 15px;
  font-weight: 600;
}

.hint {
  margin: 6px 0 0;
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-muted, #8a7f76);
}

.field-hint {
  margin: -8px 0 12px;
}

.empty {
  padding: 32px 0;
}

.profile-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-top: 12px;
}

.profile-card {
  padding: 14px 16px;
  border: 1px solid var(--border-soft, rgba(0, 0, 0, 0.08));
  border-radius: 12px;
  background: var(--surface-raised, rgba(255, 255, 255, 0.6));
}

.profile-card.is-default {
  border-color: var(--accent-soft, rgba(200, 140, 90, 0.5));
}

.profile-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.profile-title {
  display: flex;
  align-items: center;
  gap: 8px;
}

.profile-name {
  font-weight: 600;
}

.profile-actions {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.profile-meta {
  margin-top: 8px;
  font-size: 12px;
  color: var(--text-muted, #8a7f76);
  word-break: break-all;
}

.profile-meta .sep {
  margin: 0 6px;
  opacity: 0.5;
}

.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.dim {
  opacity: 0.85;
}

.test-result {
  margin-top: 10px;
}

.actions {
  display: flex;
  gap: 8px;
  margin-top: 4px;
}

.model-chip {
  margin-left: 4px;
}

.advanced-collapse {
  margin-top: 4px;
}

.modal-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.footer-right {
  display: flex;
  gap: 8px;
}
</style>
