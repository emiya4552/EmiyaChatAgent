<template>
  <div class="config-panel">
    <h3 class="config-title">对话设置</h3>

    <n-collapse default-expanded-names="bindings">
      <n-collapse-item title="预设 / 模板 / 正则 / 世界书" name="bindings">
        <div class="bindings-grid">
          <n-form-item label="预设" label-placement="left">
            <n-select
              v-model:value="bindingsLocal.preset_id"
              :options="presetOptions"
              :loading="loadingBindings"
              clearable
              placeholder="无预设"
              style="width: 100%"
            />
          </n-form-item>
          <n-form-item label="Prompt 模板" label-placement="left">
            <n-select
              v-model:value="bindingsLocal.template_id"
              :options="templateOptions"
              :loading="loadingBindings"
              clearable
              placeholder="系统默认（内置）"
              style="width: 100%"
            />
          </n-form-item>
          <n-form-item label="正则预设" label-placement="left">
            <n-select
              v-model:value="bindingsLocal.regex_preset_id"
              :options="regexPresetOptions"
              :loading="loadingBindings"
              clearable
              placeholder="无正则"
              style="width: 100%"
            />
          </n-form-item>
          <n-form-item label="世界书绑定" label-placement="top">
            <n-select
              v-model:value="boundIds"
              multiple
              :options="wbOptions"
              placeholder="选择激活的世界书（顺序敏感）"
              :loading="loadingWb"
            />
          </n-form-item>
          <p class="hint">
            预设、模板、正则、世界书都是对话级独立绑定；切预设不会自动改正则，
            如需联动请重建对话。
          </p>
        </div>
      </n-collapse-item>

      <n-collapse-item title="模型与接口" name="llm">
        <div class="params-grid">
          <n-form-item label="本对话使用" label-placement="left">
            <n-select
              v-model:value="llmProfileControl"
              :options="llmProfileOptions"
              :loading="loadingLlmProfiles"
              style="width: 100%"
            />
          </n-form-item>
          <p class="hint">
            默认继承账户设置（{{ accountDefaultLlmLabel }}）。
            改这里只影响本对话，其余对话不受影响。
            要新增 / 修改接口配置，去「账户设置 → 模型与接口」。
          </p>
        </div>
      </n-collapse-item>

      <n-collapse-item title="采样参数" name="sampling">
        <div class="params-grid">
          <n-form-item label="Temperature" label-placement="left">
            <n-input-number v-model:value="localConfig.temperature" :min="0" :max="2" :step="0.05" />
          </n-form-item>
          <n-collapse class="advanced-collapse">
            <n-collapse-item title="高级采样" name="adv">
              <n-form-item label="Top P" label-placement="left">
                <n-input-number v-model:value="localConfig.top_p" :min="0" :max="1" :step="0.01" />
              </n-form-item>
              <n-form-item label="Top K" label-placement="left">
                <n-input-number v-model:value="localConfig.top_k" :min="0" :max="200" :step="1" />
              </n-form-item>
              <n-form-item label="Min P" label-placement="left">
                <n-input-number v-model:value="localConfig.min_p" :min="0" :max="1" :step="0.01" />
              </n-form-item>
              <n-form-item label="Frequency Penalty" label-placement="left">
                <n-input-number v-model:value="localConfig.frequency_penalty" :min="-2" :max="2" :step="0.01" />
              </n-form-item>
              <n-form-item label="Presence Penalty" label-placement="left">
                <n-input-number v-model:value="localConfig.presence_penalty" :min="-2" :max="2" :step="0.01" />
              </n-form-item>
              <n-form-item label="Repetition Penalty" label-placement="left">
                <n-input-number v-model:value="localConfig.repetition_penalty" :min="1" :max="2" :step="0.01" />
              </n-form-item>
            </n-collapse-item>
          </n-collapse>
        </div>
      </n-collapse-item>

      <n-collapse-item title="Token 预算" name="context">
        <div class="budget-planner">
          <div class="budget-planner-head">
            <div>
              <strong>模块分配</strong>
              <span>总上下文 {{ formatTokens(plannedMaxContext) }}</span>
            </div>
            <span :class="['budget-state', plannedOverflowTokens > 0 ? 'is-danger' : 'is-ok']">
              {{ plannedOverflowTokens > 0 ? `超出 ${formatTokens(plannedOverflowTokens)}` : `空闲 ${formatTokens(plannedFreeTokens)}` }}
            </span>
          </div>

          <div class="budget-allocation" :title="`总上下文 ${formatTokens(plannedMaxContext)}`">
            <div
              v-for="segment in plannedBudgetSegments"
              :key="segment.key"
              class="budget-allocation-segment"
              :style="{ width: `${segment.percent}%`, backgroundColor: segment.color }"
              :title="`${segment.label}: ${formatTokens(segment.value)}`"
            />
          </div>

          <div class="budget-legend">
            <span v-for="segment in plannedBudgetSegments" :key="segment.key">
              <i :style="{ backgroundColor: segment.color }" />
              {{ segment.label }} {{ formatTokens(segment.value) }}
            </span>
          </div>

          <div class="budget-controls">
            <div class="budget-control">
              <div class="budget-control-meta">
                <strong>上下文总上限 (tokens)</strong>
                <span>单轮请求总 token 天花板（input + 输出共享）</span>
              </div>
              <n-slider v-model:value="contextBudgetControl" :min="1000" :max="2000000" :step="1000" />
              <n-input-number v-model:value="contextBudgetControl" :min="1000" :max="2000000" :step="1000" />
            </div>
            <div class="budget-control">
              <div class="budget-control-meta">
                <strong>回复输出</strong>
                <span>显式填写后覆盖短 / 中 / 长</span>
              </div>
              <n-slider v-model:value="outputBudgetControl" :min="256" :max="outputSliderMax" :step="256" />
              <n-input-number
                v-model:value="localConfig.openai_max_tokens"
                :min="256"
                :max="131072"
                :step="256"
                clearable
                placeholder="跟随短/中/长"
              />
            </div>
            <div class="budget-control">
              <div class="budget-control-meta">
                <strong>世界书</strong>
                <span>{{ plannedWorldbookPct }}% · 上限 {{ plannedWorldbookCap ? formatTokens(plannedWorldbookCap) : '不限制' }}</span>
              </div>
              <n-slider v-model:value="worldbookPctControl" :min="0" :max="100" :step="1" />
              <n-input-number v-model:value="worldbookPctControl" :min="0" :max="100" :step="1" />
            </div>
            <div class="budget-control">
              <div class="budget-control-meta">
                <strong>世界书上限</strong>
                <span>0 表示只按百分比分配</span>
              </div>
              <n-slider v-model:value="worldbookCapControl" :min="0" :max="plannedMaxContext" :step="1000" />
              <n-input-number v-model:value="worldbookCapControl" :min="0" :max="2000000" :step="1000" />
            </div>
            <div class="budget-control">
              <div class="budget-control-meta">
                <strong>安全余量</strong>
                <span>给 tokenizer 误差和临时注入留空间</span>
              </div>
              <n-slider v-model:value="safetyMarginControl" :min="0" :max="plannedMaxContext" :step="500" />
              <n-input-number v-model:value="safetyMarginControl" :min="0" :max="2000000" :step="500" />
            </div>
            <div class="budget-control">
              <div class="budget-control-meta">
                <strong>历史上限</strong>
                <span>0 表示历史自动吃掉剩余预算</span>
              </div>
              <n-slider v-model:value="historyCapControl" :min="0" :max="plannedMaxContext" :step="1000" />
              <n-input-number v-model:value="historyCapControl" :min="0" :max="2000000" :step="1000" />
            </div>
          </div>

          <div v-if="tokenBudgetReport" class="budget-last-run">
            上一轮实际：Prompt {{ formatTokens(tokenBudgetReport.final_prompt_tokens) }}，
            历史 {{ tokenBudgetReport.history_kept_messages }}/{{ tokenBudgetReport.history_candidate_messages }} 条，
            世界书 {{ formatTokens(tokenBudgetReport.worldbook.used) }}。
          </div>
        </div>
      </n-collapse-item>

      <n-collapse-item :title="`对话状态变量 (${variablesCount})`" name="variables">
        <p class="hint">
          这些变量由角色卡 / 世界书 / 预设里的
          <code v-pre>{{setvar}}</code> / <code v-pre>{{incvar}}</code>
          等宏在每轮对话中读写；只对当前对话有效。如发现变量被脚本写坏，可整体重置。
        </p>
        <div v-if="mvuState?.initialized || mvuState?.source_count" class="mvu-state">
          <div class="mvu-state-row">
            <span>初始化源 {{ mvuState.source_count }}</span>
            <span>字段 {{ mvuState.field_count }}</span>
            <span v-if="mvuState.last_reload_at">最近重载 {{ formatDateTime(mvuState.last_reload_at) }}</span>
          </div>
          <p v-if="mvuState.warnings?.length" class="mvu-warning">
            {{ mvuState.warnings[0] }}
          </p>
        </div>
        <div v-if="mvuRuntimeView?.is_mvu" class="mvu-runtime">
          <div class="mvu-runtime-head">
            MVU 运行时诊断（上一轮）
            <span class="mvu-runtime-counts">
              <span v-for="(n, role) in mvuRuntimeView.counts" :key="role">{{ role }}×{{ n }}</span>
            </span>
          </div>
          <ul class="mvu-runtime-list">
            <li v-for="(e, i) in mvuRuntimeView.entries" :key="i" :title="e.role_label">
              <span class="mvu-role">{{ e.role }}</span>
              <span class="mvu-comment" :title="e.comment">{{ e.comment }}</span>
              <span class="mvu-chars">{{ e.chars }}字</span>
            </li>
          </ul>
          <div v-if="mvuRuntimeView.update" class="mvu-update">
            <div class="mvu-update-head">
              <span>变量更新</span>
              <span :class="['mvu-update-channel', `is-${mvuRuntimeView.update.channel}`]">
                {{ mvuRuntimeView.update.channel }}
              </span>
              <span>applied×{{ mvuRuntimeView.update.applied }}</span>
              <span v-if="mvuRuntimeView.update.meta">
                tool calls×{{ mvuRuntimeView.update.meta.tool_calls_received ?? 0 }}
              </span>
            </div>
            <div v-if="mvuRuntimeView.update.meta" class="mvu-update-meta">
              <span>enabled={{ formatBool(mvuRuntimeView.update.meta.enabled_flag) }}</span>
              <span>uses_mvu={{ formatBool(mvuRuntimeView.update.meta.persona_uses_mvu) }}</span>
              <span>tools_sent={{ formatBool(mvuRuntimeView.update.meta.tools_sent) }}</span>
              <span>tools×{{ mvuRuntimeView.update.meta.tool_count ?? 0 }}</span>
              <span>[mvu_update]×{{ mvuRuntimeView.update.meta.mvu_update_entries ?? 0 }}</span>
            </div>
            <details
              v-if="hasUpdateDetails(mvuRuntimeView.update)"
              class="mvu-update-details"
            >
              <summary>更新细节</summary>
              <div v-if="mvuRuntimeView.update.coerced.length">
                <strong>coerced</strong>
                <p v-for="(item, i) in mvuRuntimeView.update.coerced" :key="`coerced-${i}`">
                  {{ item.path }}: {{ formatDiagValue(item.from) }} → {{ formatDiagValue(item.to) }}
                </p>
              </div>
              <div v-if="mvuRuntimeView.update.clamped.length">
                <strong>clamped</strong>
                <p v-for="(item, i) in mvuRuntimeView.update.clamped" :key="`clamped-${i}`">
                  {{ item.path }} → {{ formatDiagValue(item.to) }}
                </p>
              </div>
              <div v-if="mvuRuntimeView.update.dropped.length">
                <strong>dropped</strong>
                <p v-for="(item, i) in mvuRuntimeView.update.dropped" :key="`dropped-${i}`">
                  {{ item.path || '(unknown)' }}: {{ item.reason }}
                </p>
              </div>
              <div v-if="mvuRuntimeView.update.meta?.tool_call_names?.length">
                <strong>tool calls</strong>
                <p>{{ mvuRuntimeView.update.meta.tool_call_names.join(', ') }}</p>
              </div>
            </details>
          </div>
          <p v-for="(d, i) in mvuRuntimeView.diagnostics" :key="'d' + i" class="mvu-diag">{{ d }}</p>
        </div>
        <div v-if="variablesEntries.length === 0" class="empty-vars">
          当前对话尚未设置任何变量
        </div>
        <div v-else class="vars-table">
          <div class="vars-row vars-head">
            <span class="vars-key">key</span>
            <span class="vars-val">value</span>
          </div>
          <div v-for="[k, v] in variablesEntries" :key="k" class="vars-row">
            <span class="vars-key" :title="k">{{ k }}</span>
            <span class="vars-val" :title="formatVarValue(v)">{{ formatVarValue(v) }}</span>
          </div>
        </div>
        <div class="vars-actions">
          <n-button
            v-if="showMvuActions"
            size="small"
            :loading="reloadingVars"
            @click="reloadInitialState"
          >
            补全缺失初始变量
          </n-button>
          <n-button
            v-if="variablesEntries.length > 0"
            size="small"
            type="error"
            ghost
            :loading="resettingVars"
            @click="resetVariables"
          >
            重置所有变量
          </n-button>
        </div>
      </n-collapse-item>

      <n-collapse-item title="可见输出格式契约" name="output_contract">
        <div class="params-grid">
          <div v-if="isMvuCard" class="oc-mvu-notice">
            此卡为 MVU 卡，输出格式由卡自行接管（内联变量块 + 卡正则），以下契约配置对本对话不生效。
          </div>
          <n-form-item label="执行模式" label-placement="left">
            <n-select
              v-model:value="ocModeControl"
              :options="ocModeOptions"
              :disabled="isMvuCard"
              style="width: 220px"
            />
            <span class="switch-hint">
              本对话如何处理世界书要求的可见格式（ADR-1f）。“继承账户默认”时用设置页的默认模式；
              auto=状态栏自动补写、整篇只约束+诊断；repair=确定性修复+缺失槽位补写；
              strict=分阶段结构化生成（延迟/成本更高，草稿不流式）。只保证结构，不承诺剧情质量。
            </span>
          </n-form-item>
          <n-collapse v-if="ocModeControl !== 'off'" class="advanced-collapse">
            <n-collapse-item title="高级设置" name="adv">
              <n-form-item label="整篇 rewrite 兜底" label-placement="left">
                <n-select
                  v-model:value="ocRewriteControl"
                  :options="ocRewriteOptions"
                  :disabled="isMvuCard"
                  style="width: 160px"
                />
                <span class="switch-hint">独立许可，默认继承账户设置；开启后仅在局部修复不足时最多整篇重写一次。</span>
              </n-form-item>
              <n-form-item label="strict 降级" label-placement="left">
                <n-select
                  v-model:value="ocStrictFallbackControl"
                  :options="ocFallbackOptions"
                  :disabled="isMvuCard"
                  style="width: 160px"
                />
                <span class="switch-hint">strict 不可用或预算不足时的降级模式。</span>
              </n-form-item>
              <n-form-item label="严格声明模式" label-placement="left">
                <n-select
                  v-model:value="ocRequireConfirmedControl"
                  :options="ocRequireConfirmedOptions"
                  :disabled="isMvuCard"
                  style="width: 160px"
                />
                <span class="switch-hint">
                  ADR-2c：开启后本对话只执行已确认 / 声明的契约，未确认的自动识别草稿仅作
                  Prompt 引导（不做校验后修复 / 续写 / strict）。默认继承（账户默认，开箱即用）。
                </span>
              </n-form-item>
            </n-collapse-item>
          </n-collapse>
          <div v-if="lastContractDiag" class="oc-last-round">
            <strong>上轮结构结果：</strong>
            <span>{{ lastContractSummary }}</span>
          </div>
        </div>
      </n-collapse-item>

      <!-- ───── 思维链承接（ADR-8）───── -->
      <n-collapse-item title="思维链 (CoT)" name="reasoning">
        <div class="params-grid">
          <n-form-item label="承接思维链" label-placement="left">
            <n-select
              v-model:value="reasoningEnabledControl"
              :options="INHERIT_BOOL_OPTIONS"
              style="width: 160px"
            />
            <span class="switch-hint">
              接住模型的思考过程、折叠展示，且不让它污染正文（不进格式契约、MVU 解析、记忆与摘要）。
              默认继承账户设置。
            </span>
          </n-form-item>
          <n-form-item label="思考强度" label-placement="left">
            <n-select
              v-model:value="reasoningEffortControl"
              :options="reasoningEffortInheritOptions"
              style="width: 200px"
            />
            <span class="switch-hint">
              思考与正文共享输出 token 配额；调高后若回复变短，请同时调高「Token 预算 → 输出上限」。
              不支持指定强度的供应商会自动忽略。
            </span>
          </n-form-item>
          <n-collapse class="advanced-collapse">
            <n-collapse-item title="高级设置" name="adv">
              <n-form-item label="解析思考标签" label-placement="left">
                <n-select
                  v-model:value="reasoningAutoParseControl"
                  :options="INHERIT_BOOL_OPTIONS"
                  style="width: 160px"
                />
              </n-form-item>
              <n-form-item label="标签（起 / 止）" label-placement="left">
                <n-input
                  v-model:value="reasoningParsePrefixControl"
                  placeholder="继承（默认 <think>）"
                  style="width: 175px"
                />
                <n-input
                  v-model:value="reasoningParseSuffixControl"
                  placeholder="继承（默认 </think>）"
                  style="width: 175px; margin-left: 8px"
                />
              </n-form-item>
              <p class="switch-hint" style="margin: 0 0 10px">
                <strong>按卡设置</strong>：默认是 DeepSeek-R1 的 <code>&lt;think&gt;</code>，但很多卡
                自定义标签（如 <code>&lt;draft_notes&gt;</code>）。填错会让整段思考漏进正文气泡。
                两个都留空 = 继承账户默认。
              </p>
              <n-form-item label="回灌给模型" label-placement="left">
                <n-select
                  v-model:value="reasoningAddToPromptsControl"
                  :options="INHERIT_BOOL_OPTIONS"
                  style="width: 160px"
                />
                <span class="switch-hint">
                  默认关：多数供应商不建议在多轮对话里把思维链送回模型。
                </span>
              </n-form-item>
              <n-form-item label="最多回灌几块" label-placement="left">
                <n-input-number
                  v-model:value="localConfig.reasoning_max_additions"
                  :min="0"
                  :max="50"
                  :step="1"
                  placeholder="继承"
                  clearable
                  style="width: 160px"
                />
                <span class="switch-hint">从最近一条往前数；0 = 不限。</span>
              </n-form-item>
            </n-collapse-item>
          </n-collapse>
        </div>
      </n-collapse-item>

      <n-collapse-item title="Author's Note 作者笔记" name="an">
        <n-form-item label="内容" label-placement="top">
          <n-input
            v-model:value="anLocal.author_note"
            type="textarea"
            placeholder="一段对 AI 的飘浮指令，会插入到聊天历史末尾倒数第 N 条之前"
            :autosize="{ minRows: 3, maxRows: 8 }"
          />
        </n-form-item>
        <n-form-item label="深度 (倒数第 N 条)" label-placement="left">
          <n-input-number v-model:value="anLocal.an_depth" :min="0" :max="100" />
        </n-form-item>
        <n-form-item label="role" label-placement="left">
          <n-select
            v-model:value="anLocal.an_role"
            :options="AN_ROLE_OPTIONS"
            style="width: 200px"
          />
        </n-form-item>
        <n-form-item label="间隔 (每 N 轮插一次, 1=每次)" label-placement="left">
          <n-input-number v-model:value="anLocal.an_interval" :min="1" :max="100" />
        </n-form-item>
      </n-collapse-item>
    </n-collapse>

    <div class="config-actions">
      <n-button @click="$emit('close')">取消</n-button>
      <n-button type="primary" :loading="saving" @click="handleSave">保存</n-button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  NButton, NCollapse, NCollapseItem, NFormItem, NInput, NInputNumber, NSelect,
  NSlider, useMessage,
} from 'naive-ui'
import { useConversationStore } from '../../stores/conversation'
import { useChatStore } from '../../stores/chat'
import {
  updateConversationConfig, updateConversationToggles, clearConversationVariables,
  reloadMvuInitialState,
  applyPreset, switchTemplate, switchRegexPreset,
} from '../../api/conversation'
import {
  fetchWorldbooks, updateConversationWorldbooks, updateConversationAuthorNote,
} from '../../api/worldbook'
import { fetchLlmProfiles } from '../../api/llm'
import { fetchPresets } from '../../api/preset'
import { fetchTemplates } from '../../api/template'
import { fetchRegexPresets } from '../../api/regexPreset'
import type {
  ChatConfig, WorldbookListItem, PresetInfo, TemplateListItem, RegexPresetInfo,
  MvuUpdateInfo, TokenBudgetReport, OutputContractDiag, LlmProfile, ReasoningEffort,
} from '../../types'
import {
  enumFromInherit, enumToInherit, boolFromInherit, boolToInherit, INHERIT_BOOL_OPTIONS,
  REASONING_EFFORT_OPTIONS,
} from '../../config/configSchema'

const props = defineProps<{ visible: boolean }>()
const emit = defineEmits<{ close: [] }>()

const convStore = useConversationStore()
const chatStore = useChatStore()
const message = useMessage()
// MVU 诊断运行时视图（ADR-0003 §3）：随最近一轮 message_done 派生
const mvuRuntimeView = computed(() => chatStore.mvuRuntimeView)
const tokenBudgetReport = computed<TokenBudgetReport | null>(() => chatStore.tokenBudgetReport)
const saving = ref(false)

const currentConv = computed(() =>
  convStore.list.find(c => c.id === convStore.currentId) || null
)

const localConfig = ref<ChatConfig>({})

// ── 会话级 LLM 覆盖（ADR-7）──
// 'inherit' 是 UI 哨兵；存库时经 cleanConfig 抹成「键不存在」= 继承账户默认。
const llmProfiles = ref<LlmProfile[]>([])
const loadingLlmProfiles = ref(false)

const llmProfileControl = computed<string>({
  get: () => localConfig.value.llm_profile_id ?? 'inherit',
  set: (v: string) => {
    localConfig.value.llm_profile_id = v === 'inherit' ? null : v
  },
})

const accountDefaultLlmLabel = computed(() => {
  const def = llmProfiles.value.find(p => p.is_default)
  return def ? `${def.name} · ${def.model}` : '服务端默认配置'
})

const llmProfileOptions = computed(() => [
  { label: `继承账户默认（${accountDefaultLlmLabel.value}）`, value: 'inherit' },
  ...llmProfiles.value.map(p => ({
    label: `${p.name} · ${p.model}${p.has_key ? '' : '（未填 Key）'}`,
    value: p.id,
  })),
])
const boundIds = ref<string[]>([])
const wbList = ref<WorldbookListItem[]>([])
const loadingWb = ref(false)

interface BudgetSegment {
  key: string
  label: string
  value: number
  percent: number
  color: string
}

const DEFAULT_CONTEXT_TOKENS = 80000
const DEFAULT_OUTPUT_TOKENS = 2000
const DEFAULT_SAFETY_MARGIN = 2000
const DEFAULT_WORLDBOOK_PCT = 25

function clampNumber(value: unknown, min: number, max: number): number {
  const n = Number(value)
  if (!Number.isFinite(n)) return min
  return Math.max(min, Math.min(max, Math.round(n)))
}

const contextBudgetControl = computed<number>({
  get: () => clampNumber(localConfig.value.openai_max_context ?? tokenBudgetReport.value?.max_context ?? DEFAULT_CONTEXT_TOKENS, 1000, 2000000),
  set: (v) => { localConfig.value.openai_max_context = clampNumber(v, 1000, 2000000) },
})
const plannedMaxContext = computed(() => contextBudgetControl.value)

const outputBudgetControl = computed<number>({
  get: () => clampNumber(localConfig.value.openai_max_tokens ?? tokenBudgetReport.value?.reserved_output ?? DEFAULT_OUTPUT_TOKENS, 256, 131072),
  set: (v) => { localConfig.value.openai_max_tokens = clampNumber(v, 256, 131072) },
})
const outputSliderMax = computed(() => Math.max(256, Math.min(131072, plannedMaxContext.value)))

const worldbookPctControl = computed<number>({
  get: () => clampNumber(localConfig.value.worldbook_budget_pct ?? tokenBudgetReport.value?.worldbook.pct ?? DEFAULT_WORLDBOOK_PCT, 0, 100),
  set: (v) => { localConfig.value.worldbook_budget_pct = clampNumber(v, 0, 100) },
})
const plannedWorldbookPct = computed(() => worldbookPctControl.value)

const worldbookCapControl = computed<number>({
  get: () => clampNumber(localConfig.value.worldbook_budget_cap ?? tokenBudgetReport.value?.worldbook.cap ?? 0, 0, 2000000),
  set: (v) => { localConfig.value.worldbook_budget_cap = clampNumber(v, 0, 2000000) },
})
const plannedWorldbookCap = computed(() => worldbookCapControl.value)

const safetyMarginControl = computed<number>({
  get: () => clampNumber(localConfig.value.token_budget_safety_margin ?? tokenBudgetReport.value?.safety_margin ?? DEFAULT_SAFETY_MARGIN, 0, 2000000),
  set: (v) => { localConfig.value.token_budget_safety_margin = clampNumber(v, 0, 2000000) },
})

const historyCapControl = computed<number>({
  get: () => clampNumber(localConfig.value.history_budget_cap ?? tokenBudgetReport.value?.history_cap ?? 0, 0, 2000000),
  set: (v) => { localConfig.value.history_budget_cap = clampNumber(v, 0, 2000000) },
})

const plannedWorldbookBudget = computed(() => {
  const pctBudget = Math.round(plannedMaxContext.value * plannedWorldbookPct.value / 100)
  const cap = plannedWorldbookCap.value
  return cap > 0 ? Math.min(pctBudget, cap) : pctBudget
})
const plannedBasePromptTokens = computed(() => Math.max(
  0,
  (tokenBudgetReport.value?.prompt_prefix_tokens ?? 0) - (tokenBudgetReport.value?.worldbook.used ?? 0),
))
const plannedHistoryAvailable = computed(() => Math.max(
  0,
  plannedMaxContext.value
    - plannedBasePromptTokens.value
    - outputBudgetControl.value
    - plannedWorldbookBudget.value
    - safetyMarginControl.value,
))
const plannedHistoryBudget = computed(() => {
  const cap = historyCapControl.value
  return cap > 0 ? Math.min(plannedHistoryAvailable.value, cap) : plannedHistoryAvailable.value
})
const plannedFixedTokens = computed(() =>
  plannedBasePromptTokens.value
    + outputBudgetControl.value
    + plannedWorldbookBudget.value
    + safetyMarginControl.value
    + plannedHistoryBudget.value
)
const plannedOverflowTokens = computed(() => Math.max(0, plannedFixedTokens.value - plannedMaxContext.value))
const plannedFreeTokens = computed(() => Math.max(0, plannedMaxContext.value - plannedFixedTokens.value))
const plannedBudgetSegments = computed<BudgetSegment[]>(() => {
  const total = Math.max(plannedMaxContext.value, 1)
  const raw = [
    { key: 'base', label: '固定 Prompt', value: plannedBasePromptTokens.value, color: '#64748b' },
    { key: 'history', label: '历史', value: plannedHistoryBudget.value, color: '#2080f0' },
    { key: 'worldbook', label: '世界书', value: plannedWorldbookBudget.value, color: '#18a058' },
    { key: 'output', label: '输出', value: outputBudgetControl.value, color: '#f0a020' },
    { key: 'safety', label: '安全余量', value: safetyMarginControl.value, color: '#8a63d2' },
    { key: 'free', label: '空闲', value: plannedFreeTokens.value, color: '#d4d4d8' },
    { key: 'overflow', label: '超出', value: plannedOverflowTokens.value, color: '#d03050' },
  ]
  return raw
    .filter(segment => segment.value > 0)
    .map(segment => ({
      ...segment,
      percent: Math.max(1, Math.min(100, (segment.value / total) * 100)),
    }))
})

// 预设 / 模板 / 正则三件套：合并到一个"绑定"折叠区
const bindingsLocal = ref<{
  preset_id: string | null
  template_id: string | null
  regex_preset_id: string | null
}>({ preset_id: null, template_id: null, regex_preset_id: null })
const bindingsInitial = ref<{
  preset_id: string | null
  template_id: string | null
  regex_preset_id: string | null
}>({ preset_id: null, template_id: null, regex_preset_id: null })
const presetList = ref<PresetInfo[]>([])
const templateList = ref<TemplateListItem[]>([])
const regexPresetList = ref<RegexPresetInfo[]>([])
const loadingBindings = ref(false)
const anLocal = ref<{
  author_note: string
  an_depth: number
  an_role: string
  an_interval: number
}>({
  author_note: '',
  an_depth: 4,
  an_role: 'system',
  an_interval: 1,
})
const togglesLocal = ref<{ analyze_emotion: boolean }>({ analyze_emotion: true })

// ── MVU 对话级变量展示 ──
const variablesEntries = computed<[string, unknown][]>(() => {
  const v = currentConv.value?.variables || {}
  // MVU 卡形态：variables = {stat_data: {...嵌套树}, initialized_lorebooks: {...}, schema: "..."}
  // 优先展开 stat_data 子键，这是用户关心的"状态栏字段"（详见 ADR-0010）
  if (v && typeof v === 'object' && 'stat_data' in (v as any)) {
    const sd = (v as any).stat_data
    if (sd && typeof sd === 'object' && !Array.isArray(sd)) {
      return Object.entries(sd)
    }
  }
  return Object.entries(v)
})
const variablesCount = computed(() => variablesEntries.value.length)
const resettingVars = ref(false)
const reloadingVars = ref(false)
const mvuState = computed(() => currentConv.value?.mvu_state || null)
// MVU 卡：输出契约在后端被整体关闭（ADR-0022b：MVU 卡自带输出格式，契约与之冲突+冗余），
// 故面板里契约配置置灰。口径与 ChatNavigation.isMvuConversation 一致（mvu_state.initialized）。
const isMvuCard = computed(() => !!mvuState.value?.initialized)
const showMvuActions = computed(() => {
  const state = mvuState.value
  return Boolean(state?.initialized || state?.source_count || variablesCount.value > 0)
})

function formatVarValue(v: unknown): string {
  if (v === null) return 'null'
  if (typeof v === 'string') return v
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  try {
    return JSON.stringify(v)
  } catch {
    return String(v)
  }
}

function formatTokens(n: number | null | undefined): string {
  return `${Number(n || 0).toLocaleString()} tokens`
}

function formatDateTime(v: string): string {
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return v
  return d.toLocaleString()
}

function formatBool(v: unknown): string {
  return v ? 'true' : 'false'
}

function formatDiagValue(v: unknown): string {
  if (typeof v === 'string') return v
  try {
    return JSON.stringify(v)
  } catch {
    return String(v)
  }
}

function hasUpdateDetails(update: MvuUpdateInfo): boolean {
  return Boolean(
    update.coerced.length ||
    update.clamped.length ||
    update.dropped.length ||
    update.meta?.tool_call_names?.length
  )
}

async function resetVariables() {
  const convId = convStore.currentId
  if (!convId) return
  resettingVars.value = true
  try {
    const updated = await clearConversationVariables(convId)
    const idx = convStore.list.findIndex(c => c.id === convId)
    if (idx !== -1) {
      convStore.list[idx] = {
        ...convStore.list[idx],
        variables: updated.variables,
        mvu_state: updated.mvu_state,
      }
    }
    message.success('对话状态变量已重置')
  } catch (err: any) {
    message.error(err.response?.data?.detail || '重置失败')
  } finally {
    resettingVars.value = false
  }
}

async function reloadInitialState() {
  const convId = convStore.currentId
  if (!convId) return
  reloadingVars.value = true
  try {
    const updated = await reloadMvuInitialState(convId)
    const idx = convStore.list.findIndex(c => c.id === convId)
    if (idx !== -1) {
      convStore.list[idx] = { ...convStore.list[idx], ...updated }
    }
    message.success('已补全缺失的 MVU 初始变量')
  } catch (err: any) {
    message.error(err.response?.data?.detail || '补全失败')
  } finally {
    reloadingVars.value = false
  }
}

const wbOptions = computed(() =>
  wbList.value.map(w => ({
    label: `${w.name}${w.is_template ? ' (模板)' : ''}`,
    value: w.id,
  }))
)

const presetOptions = computed(() =>
  presetList.value
    .filter(p => p.name !== '默认')
    .map(p => ({ label: `${p.name} (${p.prompt_count}个Prompt)`, value: p.id }))
)

const templateOptions = computed(() =>
  templateList.value.map(t => ({
    label: t.is_default ? `${t.name}（首选）` : t.name,
    value: t.id,
  }))
)

const regexPresetOptions = computed(() =>
  regexPresetList.value.map(rp => ({
    label: `${rp.name} (${rp.script_count}条)`,
    value: rp.id,
  }))
)

const AN_ROLE_OPTIONS = [
  { label: 'system', value: 'system' },
  { label: 'user', value: 'user' },
  { label: 'assistant', value: 'assistant' },
]

// 可见输出契约执行覆盖（ADR-1f）；'inherit' → localConfig 存 null = 继承账户默认。
// n-select 的 value 只接受 string/number，因此用 'inherit' 哨兵 + computed 适配到
// ChatConfig 的 null / boolean 存储。
const ocModeOptions = [
  { label: '继承账户默认', value: 'inherit' },
  { label: 'off（关闭）', value: 'off' },
  { label: 'auto（按类型自动）', value: 'auto' },
  { label: 'guide（只约束+诊断）', value: 'guide' },
  { label: 'repair（修复+补写）', value: 'repair' },
  { label: 'strict（结构化生成）', value: 'strict' },
]
// rewrite 用「允许/禁止」措辞（语义即布尔三态）；require_confirmed 直接复用通用继承选项。
const ocRewriteOptions = [
  { label: '继承', value: 'inherit' },
  { label: '允许', value: 'yes' },
  { label: '禁止', value: 'no' },
]
const ocFallbackOptions = [
  { label: '继承', value: 'inherit' },
  { label: 'repair', value: 'repair' },
  { label: 'guide', value: 'guide' },
  { label: 'off', value: 'off' },
]
const ocRequireConfirmedOptions = INHERIT_BOOL_OPTIONS
// 全部可继承覆盖统一走 configSchema 的 fromInherit/toInherit（null=继承账户默认）。
const ocModeControl = computed<string>({
  get: () => enumFromInherit(localConfig.value.output_contract_mode),
  set: (s) => { localConfig.value.output_contract_mode = enumToInherit(s) },
})
const ocStrictFallbackControl = computed<string>({
  get: () => enumFromInherit(localConfig.value.output_contract_strict_fallback),
  set: (s) => { localConfig.value.output_contract_strict_fallback = enumToInherit(s) },
})
const ocRewriteControl = computed<string>({
  get: () => boolFromInherit(localConfig.value.output_contract_allow_full_rewrite),
  set: (s) => { localConfig.value.output_contract_allow_full_rewrite = boolToInherit(s) },
})
// ADR-2f（机制见 ADR-2c）：yes=只执行已确认/声明契约，no=草稿照旧生效，inherit=账户默认。
const ocRequireConfirmedControl = computed<string>({
  get: () => boolFromInherit(localConfig.value.output_contract_require_confirmed),
  set: (s) => { localConfig.value.output_contract_require_confirmed = boolToInherit(s) },
})

// ── 思维链承接的会话覆盖（ADR-8）。全部 null = 继承账户默认 ──
const reasoningEffortInheritOptions = [
  { label: '继承', value: 'inherit' },
  ...REASONING_EFFORT_OPTIONS,
]
const reasoningEnabledControl = computed<string>({
  get: () => boolFromInherit(localConfig.value.reasoning_enabled),
  set: (s) => { localConfig.value.reasoning_enabled = boolToInherit(s) },
})
const reasoningAutoParseControl = computed<string>({
  get: () => boolFromInherit(localConfig.value.reasoning_auto_parse),
  set: (s) => { localConfig.value.reasoning_auto_parse = boolToInherit(s) },
})
const reasoningAddToPromptsControl = computed<string>({
  get: () => boolFromInherit(localConfig.value.reasoning_add_to_prompts),
  set: (s) => { localConfig.value.reasoning_add_to_prompts = boolToInherit(s) },
})
const reasoningEffortControl = computed<string>({
  get: () => enumFromInherit(localConfig.value.reasoning_effort),
  set: (s) => {
    localConfig.value.reasoning_effort = enumToInherit(s) as ReasoningEffort | null
  },
})
// 标签是字符串覆盖：**空串视为「继承」**（不能存 ""，那会让解析静默失效）。
const reasoningParsePrefixControl = computed<string>({
  get: () => localConfig.value.reasoning_parse_prefix ?? '',
  set: (s) => { localConfig.value.reasoning_parse_prefix = s.length ? s : null },
})
const reasoningParseSuffixControl = computed<string>({
  get: () => localConfig.value.reasoning_parse_suffix ?? '',
  set: (s) => { localConfig.value.reasoning_parse_suffix = s.length ? s : null },
})

// 上一轮结构结果：取最近一条带 output_contract 的 assistant 消息诊断。
const lastContractDiag = computed(() => {
  const msgs = chatStore.messages as Array<{ role: string; output_contract?: OutputContractDiag | null }>
  for (let i = msgs.length - 1; i >= 0; i--) {
    const oc = msgs[i]?.output_contract
    if (msgs[i]?.role === 'assistant' && oc && oc.contract_mode && oc.contract_mode !== 'none') {
      return oc
    }
  }
  return null
})
const lastContractSummary = computed(() => {
  const oc = lastContractDiag.value
  if (!oc) return ''
  const parts = [`${oc.contract_mode} · ${oc.outcome}`]
  if (oc.coverage) parts.push(`覆盖 ${oc.coverage}`)
  if (oc.method) parts.push(`方式 ${oc.method}`)
  if (oc.requested_mode && oc.effective_mode && oc.requested_mode !== oc.effective_mode) {
    parts.push(`模式 ${oc.requested_mode}→${oc.effective_mode}`)
  }
  if (Array.isArray(oc.conflicts) && oc.conflicts.length) parts.push(`冲突 ${oc.conflicts.length}`)
  return parts.join(' · ')
})

watch(() => props.visible, async (v) => {
  if (!v) return
  const conv = currentConv.value
  const source = conv?.effective_chat_config ?? conv?.chat_config ?? {}
  localConfig.value = { ...source }
  boundIds.value = [...(conv?.worldbook_ids ?? [])]
  anLocal.value = {
    author_note: conv?.author_note ?? '',
    an_depth: conv?.an_depth ?? 4,
    an_role: conv?.an_role ?? 'system',
    an_interval: conv?.an_interval ?? 1,
  }
  togglesLocal.value = {
    analyze_emotion: conv?.analyze_emotion ?? true,
  }
  // 三件套绑定快照 — 保存时与 initial 对比，只发起改过的字段
  const snap = {
    preset_id: conv?.preset_id ?? null,
    template_id: conv?.template_id ?? null,
    regex_preset_id: conv?.regex_preset_id ?? null,
  }
  bindingsLocal.value = { ...snap }
  bindingsInitial.value = { ...snap }
  // 懒加载 LLM 配置列表（会话级覆盖的下拉项）
  if (!llmProfiles.value.length) {
    loadingLlmProfiles.value = true
    try {
      llmProfiles.value = await fetchLlmProfiles()
    } catch {
      message.error('加载模型配置列表失败')
    } finally {
      loadingLlmProfiles.value = false
    }
  }
  // 懒加载世界书列表
  if (!wbList.value.length) {
    loadingWb.value = true
    try {
      wbList.value = await fetchWorldbooks()
    } catch {
      message.error('加载世界书列表失败')
    } finally {
      loadingWb.value = false
    }
  }
  // 懒加载预设 / 模板 / 正则
  if (!presetList.value.length || !templateList.value.length || !regexPresetList.value.length) {
    loadingBindings.value = true
    try {
      const [p, t, rp] = await Promise.all([
        presetList.value.length ? Promise.resolve(presetList.value) : fetchPresets(),
        templateList.value.length ? Promise.resolve(templateList.value) : fetchTemplates(),
        regexPresetList.value.length ? Promise.resolve(regexPresetList.value) : fetchRegexPresets(),
      ])
      presetList.value = p
      templateList.value = t
      regexPresetList.value = rp
    } catch {
      message.error('加载预设/模板/正则列表失败')
    } finally {
      loadingBindings.value = false
    }
  }
}, { immediate: true })

function cleanConfig(config: ChatConfig): ChatConfig {
  const result: ChatConfig = {}
  for (const [k, v] of Object.entries(config)) {
    if (v !== null && v !== undefined && v !== '') {
      result[k as keyof ChatConfig] = v as any
    }
  }
  return result
}

async function handleSave() {
  saving.value = true
  try {
    const convId = convStore.currentId
    if (!convId) return

    // ── 1) 三件套绑定（按需 sequential，确保 preset 切换不被后面的 regex 切换 race） ──
    // preset 的 apply 会改 chat_config（合并 sampling/context），如果用户同时改了
    // 数值参数，这里要确保 preset 应用完成后再让 _config 覆盖（顺序：preset→regex→template→config）
    let lastConv = convStore.list.find(c => c.id === convId) || null

    if (bindingsLocal.value.preset_id !== bindingsInitial.value.preset_id) {
      lastConv = await applyPreset(convId, bindingsLocal.value.preset_id)
    }
    if (bindingsLocal.value.regex_preset_id !== bindingsInitial.value.regex_preset_id) {
      lastConv = await switchRegexPreset(convId, bindingsLocal.value.regex_preset_id)
    }
    if (bindingsLocal.value.template_id !== bindingsInitial.value.template_id) {
      lastConv = await switchTemplate(convId, bindingsLocal.value.template_id)
    }

    // ── 2) 剩下四块并发（无相互依赖） ──
    const [cfgResp, wbResp, anResp, togResp] = await Promise.all([
      updateConversationConfig(convId, cleanConfig(localConfig.value)),
      updateConversationWorldbooks(convId, boundIds.value),
      updateConversationAuthorNote(convId, {
        author_note: anLocal.value.author_note || null,
        an_depth: anLocal.value.an_depth,
        an_role: anLocal.value.an_role,
        an_interval: anLocal.value.an_interval,
      }),
      updateConversationToggles(convId, {
        analyze_emotion: togglesLocal.value.analyze_emotion,
      }),
    ])

    const idx = convStore.list.findIndex(c => c.id === convId)
    if (idx !== -1) {
      convStore.list[idx] = {
        ...convStore.list[idx],
        // 绑定三件套：用 lastConv（最后一次绑定切换的响应）拿到的 preset_id/template_id/
        // regex_preset_id/preset_name；以及 reply_length_enabled（switchTemplate 后会变）
        ...(lastConv ? {
          preset_id: lastConv.preset_id,
          preset_name: lastConv.preset_name,
          template_id: lastConv.template_id,
          regex_preset_id: lastConv.regex_preset_id,
          reply_length_enabled: lastConv.reply_length_enabled,
        } : {}),
        // chat_config / effective_chat_config 以 _config 响应为准
        chat_config: cfgResp.chat_config,
        effective_chat_config: cfgResp.effective_chat_config,
        // worldbook_ids 以 _worldbooks 响应为准
        worldbook_ids: wbResp.worldbook_ids,
        // author_note / an_* 以 _author-note 响应为准
        author_note: anResp.author_note,
        an_depth: anResp.an_depth,
        an_role: anResp.an_role,
        an_interval: anResp.an_interval,
        // analyze_emotion 以 _toggles 响应为准
        analyze_emotion: togResp.analyze_emotion,
        updated_at: togResp.updated_at,
      }
    }
    message.success('配置已保存')
    emit('close')
  } catch (err: any) {
    message.error(err.response?.data?.detail || '保存失败')
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.config-panel { padding: 4px 0; }
.config-title { margin: 0 0 16px; font-size: 18px; }
.params-grid { display: flex; flex-direction: column; gap: 4px; }
.advanced-collapse { margin: 2px 0 4px; }
.bindings-grid { display: flex; flex-direction: column; gap: 4px; }
.wb-bind { padding: 4px 0; }
.hint { color: var(--color-text-tertiary); font-size: 12px; margin: 6px 0 0; }
.switch-hint { color: var(--color-text-tertiary); font-size: 12px; margin-left: 8px; line-height: 1.5; }
.oc-mvu-notice {
  color: var(--color-text-secondary);
  font-size: 12px;
  line-height: 1.5;
  padding: 8px 10px;
  margin-bottom: 6px;
  border-radius: 6px;
  border: 1px solid var(--color-border, #eee);
  background: var(--color-bg-surface-elevated, #fafafa);
}
.budget-planner {
  border: 1px solid var(--color-border, #eee);
  border-radius: 6px;
  padding: 12px;
  margin-bottom: 12px;
  background: var(--color-bg-surface-elevated, #fafafa);
}
.budget-planner-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  margin-bottom: 10px;
}
.budget-planner-head > div {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.budget-planner-head strong {
  font-size: 13px;
  color: var(--color-text-primary);
}
.budget-planner-head span {
  font-size: 12px;
  color: var(--color-text-tertiary);
}
.budget-state {
  flex: none;
  font-size: 12px;
  font-weight: 600;
}
.budget-state.is-ok { color: #18a058; }
.budget-state.is-danger { color: #d03050; }
.budget-allocation {
  display: flex;
  height: 14px;
  border-radius: 999px;
  overflow: hidden;
  background: var(--color-border, #e5e7eb);
  margin-bottom: 10px;
}
.budget-allocation-segment {
  height: 100%;
  min-width: 2px;
}
.budget-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  margin-bottom: 12px;
  font-size: 12px;
  color: var(--color-text-secondary);
}
.budget-legend span {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.budget-legend i {
  width: 8px;
  height: 8px;
  border-radius: 2px;
}
.budget-controls {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.budget-control {
  display: grid;
  grid-template-columns: minmax(120px, 170px) minmax(120px, 1fr) 160px;
  gap: 12px;
  align-items: center;
}
.budget-control-meta {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.budget-control-meta strong {
  font-size: 13px;
  color: var(--color-text-primary);
}
.budget-control-meta span {
  font-size: 12px;
  color: var(--color-text-tertiary);
}
.budget-last-run {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--color-border, #eee);
  font-size: 12px;
  color: var(--color-text-secondary);
}
@media (max-width: 720px) {
  .budget-control {
    grid-template-columns: 1fr;
    gap: 6px;
  }
}
.config-actions { display: flex; justify-content: flex-end; gap: 12px; margin-top: 24px; }
.empty-vars { color: var(--color-text-tertiary); font-size: 13px; padding: 12px 0; }
.vars-table {
  display: flex; flex-direction: column;
  border: 1px solid var(--color-border, #eee);
  border-radius: 6px;
  margin-top: 8px;
  max-height: 280px;
  overflow-y: auto;
}
.vars-row {
  display: grid;
  grid-template-columns: 180px 1fr;
  gap: 12px;
  padding: 6px 10px;
  font-size: 13px;
  border-bottom: 1px solid var(--color-border, #f0f0f0);
}
.vars-row:last-child { border-bottom: 0; }
.vars-head { background: var(--color-bg-page, #fafafa); font-weight: 600; color: var(--color-text-tertiary); font-size: 12px; }
.vars-key, .vars-val {
  font-family: 'Fira Code', 'Cascadia Code', 'Consolas', monospace;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.vars-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 8px; }
.mvu-state {
  border: 1px solid var(--color-border, #eee);
  border-radius: 6px;
  padding: 8px 10px;
  margin-top: 8px;
  background: var(--color-bg-surface-elevated, #fafafa);
}
.mvu-state-row {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 12px;
  color: var(--color-text-secondary);
}
.mvu-warning {
  margin: 6px 0 0;
  color: #d03050;
  font-size: 12px;
}
.mvu-runtime {
  border: 1px solid var(--color-border, #eee);
  border-radius: 6px;
  padding: 8px 10px;
  margin-top: 8px;
  background: var(--color-bg-surface-elevated, #fafafa);
}
.mvu-runtime-head {
  display: flex; justify-content: space-between; align-items: center;
  font-size: 12px; font-weight: 600; color: var(--color-text-secondary);
}
.mvu-runtime-counts { display: flex; gap: 8px; font-weight: 400; }
.mvu-runtime-list { list-style: none; margin: 6px 0 0; padding: 0; }
.mvu-runtime-list li {
  display: flex; gap: 8px; align-items: baseline;
  font-size: 12px; padding: 2px 0;
}
.mvu-role {
  flex: none; min-width: 44px;
  color: #2080f0; font-family: monospace;
}
.mvu-comment {
  flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  color: var(--color-text-secondary);
}
.mvu-chars { flex: none; color: var(--color-text-tertiary); }
.mvu-update {
  border-top: 1px solid var(--color-border, #eee);
  margin-top: 8px;
  padding-top: 8px;
}
.mvu-update-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--color-text-secondary);
}
.mvu-update-channel {
  font-family: 'Fira Code', 'Cascadia Code', 'Consolas', monospace;
  border: 1px solid var(--color-border, #ddd);
  border-radius: 4px;
  padding: 1px 6px;
}
.mvu-update-channel.is-tool { color: #18a058; border-color: #18a058; }
.mvu-update-channel.is-text { color: #2080f0; border-color: #2080f0; }
.mvu-update-channel.is-none { color: #d03050; border-color: #d03050; }
.mvu-update-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 12px;
  margin-top: 6px;
  font-size: 11px;
  color: var(--color-text-tertiary);
  font-family: 'Fira Code', 'Cascadia Code', 'Consolas', monospace;
}
.mvu-update-details {
  margin-top: 6px;
  font-size: 11px;
  color: var(--color-text-secondary);
}
.mvu-update-details summary { cursor: pointer; }
.mvu-update-details p { margin: 3px 0; word-break: break-all; }
.mvu-diag {
  margin: 6px 0 0; font-size: 11px; line-height: 1.5;
  color: var(--color-text-tertiary);
}
</style>
