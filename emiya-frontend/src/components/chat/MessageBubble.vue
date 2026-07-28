<template>
  <div>
    <div v-if="showTimestamp" class="timestamp-divider">
      <span>{{ formattedDate }}</span>
    </div>
    <div :class="['message-bubble', message.role, { 'message-enter': isLast, 'has-rich-html': hasRichHtml }]">
      <img v-if="message.role === 'assistant' && personaAvatarUrl" class="avatar" :src="personaAvatarUrl" :alt="personaName" />
      <div v-else-if="message.role === 'assistant'" class="avatar" :style="{ background: avatarBg }">
        {{ avatarInitial }}
      </div>
      <div class="bubble-content">
        <div class="bubble-meta">
          <strong>{{ authorName }}</strong>
          <span>·</span>
          <time :datetime="message.created_at">{{ formattedTime }}</time>
          <div v-if="message.role === 'assistant' && !isStreamingMsg" class="message-actions">
            <button
              v-if="isLast"
              class="continue-trigger"
              type="button"
              @click="chatStore.continueMessage(message.conversation_id)"
            >继续</button>
            <button class="content-edit-trigger" type="button" @click="beginContentEdit">
              编辑正文
            </button>
            <button
              v-if="!message.reasoning && !reasoningEditorOpen"
              class="reasoning-add-trigger"
              type="button"
              @click="reasoningEditorOpen = true"
            >添加思考</button>
          </div>
        </div>
        <!-- ADR-8 思维链：折叠块在正文**上方**，与正文完全分开的字段（message.reasoning）。
             思考从不进 content/display_content，所以这里不影响下方任何渲染链路。 -->
        <ReasoningBlock
          v-if="message.role === 'assistant' && (message.reasoning || message.reasoning_hidden || reasoningEditorOpen)"
          :message="message"
          editable
          :start-editing="reasoningEditorOpen"
          @save="handleReasoningSave"
          @cancel="reasoningEditorOpen = false"
        />
        <div v-if="contentEditing" class="content-edit-panel">
          <textarea
            v-model="contentDraft"
            class="content-editor"
            rows="8"
            aria-label="编辑消息正文"
          />
          <div class="content-edit-actions">
            <button class="content-save" type="button" :disabled="saving" @click="saveContent">
              保存
            </button>
            <button class="content-cancel" type="button" :disabled="saving" @click="contentEditing = false">
              取消
            </button>
          </div>
        </div>
        <template v-else>
          <template v-if="message.role === 'assistant' && isStreamingMsg">
            <StreamingText :text="displayContent" :is-streaming="true" />
          </template>
          <template v-else>
            <StreamingText :text="displayContent" :is-streaming="false" />
          </template>
        </template>
        <!-- 开场白左右切换器（ADR-0017）：仅在 ChatMain 判定可切时传 prop，
             否则整块不渲染。点击 < / > 调后端 switchGreeting 替换本条 content -->
        <div v-if="greetingNav && greetingNav.total > 1" class="greeting-nav">
          <button
            class="greeting-nav-btn"
            :disabled="greetingNav.busy || greetingNav.idx <= 0"
            :title="'上一个开场白'"
            @click="onGreetingPrev"
          >‹</button>
          <span class="greeting-nav-count">
            {{ greetingNav.idx + 1 }} / {{ greetingNav.total }}
          </span>
          <button
            class="greeting-nav-btn"
            :disabled="greetingNav.busy || greetingNav.idx >= greetingNav.total - 1"
            :title="'下一个开场白'"
            @click="onGreetingNext"
          >›</button>
        </div>
        <div
          v-if="contractBadge"
          class="oc-badge"
          :class="contractBadge.cls"
          :title="contractBadge.tip"
        >
          {{ contractBadge.label }}
        </div>
      </div>
      <img
        v-if="message.role === 'user' && authStore.user?.avatar_url"
        class="avatar user-avatar"
        :src="authStore.user.avatar_url"
        :alt="authStore.user.nickname || '用户'"
      />
      <div v-else-if="message.role === 'user'" class="avatar user-avatar" :style="{ background: userAvatarColor(authStore.user?.nickname || '我') }">
        {{ authStore.user?.nickname?.charAt(0) || '我' }}
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { Message } from '../../types'
import StreamingText from './StreamingText.vue'
import ReasoningBlock from './ReasoningBlock.vue'
import { useChatStore } from '../../stores/chat'
import { useAuthStore } from '../../stores/auth'
import { avatarColor } from '../../utils/avatar'

interface GreetingNav {
  idx: number          // 当前激活的开场白索引 (0 = first_message, >=1 = alt[idx-1])
  total: number        // 1 + alternate_greetings.length
  busy: boolean        // 切换 API 正在请求中（防双击）
  onChange: (newIdx: number) => void  // 父组件传入；MessageBubble 不直接调 API
}

const props = defineProps<{
  message: Message
  isLast: boolean
  showTimestamp: boolean
  personaName: string
  personaAvatarUrl: string | null
  /** 开场白切换器配置；ADR-0017：仅在"首条 assistant + 该 persona 有 alt
   * + 用户还没回复"时由父组件传入，否则不渲染按钮组 */
  greetingNav?: GreetingNav
}>()

function onGreetingPrev() {
  if (!props.greetingNav || props.greetingNav.busy) return
  if (props.greetingNav.idx <= 0) return
  props.greetingNav.onChange(props.greetingNav.idx - 1)
}

function onGreetingNext() {
  if (!props.greetingNav || props.greetingNav.busy) return
  if (props.greetingNav.idx >= props.greetingNav.total - 1) return
  props.greetingNav.onChange(props.greetingNav.idx + 1)
}

const chatStore = useChatStore()
const authStore = useAuthStore()
const reasoningEditorOpen = ref(false)
const contentEditing = ref(false)
const contentDraft = ref('')
const saving = ref(false)

const isStreamingMsg = computed(
  () => chatStore.isStreaming && props.isLast && props.message.role === 'assistant'
)

async function handleReasoningSave(value: string | null) {
  saving.value = true
  try {
    await chatStore.updateMessage(
      props.message.conversation_id,
      props.message.id,
      { reasoning: value },
    )
    reasoningEditorOpen.value = false
  } finally {
    saving.value = false
  }
}

function beginContentEdit() {
  contentDraft.value = props.message.content
  contentEditing.value = true
}

async function saveContent() {
  saving.value = true
  try {
    await chatStore.updateMessage(
      props.message.conversation_id,
      props.message.id,
      { content: contentDraft.value, run_reasoning_parse: true },
    )
    contentEditing.value = false
  } finally {
    saving.value = false
  }
}

// ADR-0003 双管线：优先渲染后端派生的 display_content（markdownOnly 美化后，含
// 状态栏 HTML / UpdateVariable 折叠等）；流式期间和老消息 display_content 为空时
// 回退 content。前端仍不做"渲染时正则替换"，正则由后端分 prompt/显示两批跑。
const displayContent = computed(() =>
  props.message.display_content != null
    ? props.message.display_content
    : props.message.content,
)

// 卡自带 UI（状态栏 / 开场 / 创建面板）等"富 HTML"消息：含 <style> / 表格 / 整页 HTML
// 结构，或整页 HTML 代码块（→ iframe）。这类内容需要一个**确定宽度**的容器，否则卡里的
// width:100% 在 fit-content 气泡里会塌成 min-content（约 300px）。命中即给气泡 has-rich-html
// 拉宽 + bubble-content: width:100%，让卡自然撑开。
const hasRichHtml = computed(() => {
  const s = displayContent.value || ''
  return /<\s*style[\s>]/i.test(s)
    || /<\s*(table|html|body)[\s>]/i.test(s)
    || /```\s*html/i.test(s)
    || /class\s*=\s*["'][^"']*(status|stat[-_]|mvu|panel)/i.test(s)
})

const avatarBg = computed(() => avatarColor(props.personaName || 'AI'))
const avatarInitial = computed(() => (props.personaName || 'AI')[0])
const authorName = computed(() =>
  props.message.role === 'assistant'
    ? (props.personaName || 'AI')
    : (authStore.user?.nickname || '我'),
)

function userAvatarColor(name: string): string {
  return avatarColor(name)
}

const formattedTime = computed(() => {
  const d = new Date(props.message.created_at)
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
})
const formattedDate = computed(() => {
  const d = new Date(props.message.created_at)
  return d.toLocaleDateString([], { month: 'long', day: 'numeric' })
})

// 可见输出契约徽章（ADR-1f 稳定诊断结构）：仅 assistant 消息、本轮有激活契约时显示。
const contractBadge = computed(() => {
  const oc = props.message.output_contract
  if (!oc || !oc.contract_mode || oc.contract_mode === 'none') return null
  if (oc.outcome === 'disabled') return null // off / 无契约不打扰
  const outcome = oc.outcome
  const method = oc.method ?? 'initial'
  const repaired = method !== 'initial'
  let label = '格式契约'
  let cls = 'ok'
  if (outcome === 'conflict') {
    label = '格式契约冲突'
    cls = 'fail'
  } else if (outcome === 'passed' && oc.coverage === 'partial') {
    label = repaired ? '格式已修复（部分保证）' : '格式 ✓（部分保证）'
    cls = repaired ? 'fixed' : 'ok'
  } else if (outcome === 'passed' && repaired) {
    label = '格式已修复'
    cls = 'fixed'
  } else if (outcome === 'passed') {
    label = '格式 ✓'
    cls = 'ok'
  } else if (outcome === 'failed') {
    label = '格式未满足'
    cls = 'fail'
  }
  const bits: string[] = []
  if (oc.coverage) bits.push(`覆盖:${oc.coverage}`)
  if (method) bits.push(`方式:${method}`)
  // strict 降级等：请求模式与实际生效模式不一致时提示（ADR-1f）。
  if (oc.requested_mode && oc.effective_mode && oc.requested_mode !== oc.effective_mode) {
    bits.push(`模式:${oc.requested_mode}→${oc.effective_mode}`)
  }
  const conflicts = Array.isArray(oc.conflicts) ? oc.conflicts.length : 0
  if (conflicts) bits.push(`冲突:${conflicts}`)
  if (oc.extra_calls) bits.push(`额外调用:${oc.extra_calls}`)
  const guaranteed = Array.isArray(oc.guaranteed_rules) ? oc.guaranteed_rules.length : 0
  const soft = Array.isArray(oc.soft_rules) ? oc.soft_rules.length : 0
  if (guaranteed || soft) bits.push(`程序保证:${guaranteed} 软:${soft}`)
  return { label, cls, tip: bits.join(' · ') || '本轮可见输出契约' }
})
</script>

<style scoped>
.oc-badge {
  display: inline-block;
  margin-top: 6px;
  padding: 1px 8px;
  font-size: 11px;
  line-height: 1.6;
  border-radius: 10px;
  cursor: default;
  user-select: none;
}
.oc-badge.ok {
  color: #16a34a;
  background: rgba(22, 163, 74, 0.12);
}
.oc-badge.fixed {
  color: #2563eb;
  background: rgba(37, 99, 235, 0.12);
}
.oc-badge.fail {
  color: #d97706;
  background: rgba(217, 119, 6, 0.14);
}
.timestamp-divider {
  display: flex;
  justify-content: center;
  padding: 12px 0;
}
.timestamp-divider span {
  font-size: 12px;
  color: var(--color-text-tertiary);
  background: var(--color-bg-page);
  padding: 2px 12px;
  border-radius: 10px;
}
.message-bubble {
  display: flex;
  gap: 10px;
  width: fit-content;
  max-width: min(68%, 720px);
  margin-bottom: 16px;
}
.message-bubble.user {
  margin-left: auto;
  flex-direction: row-reverse;
}
.message-bubble.assistant {
  margin-right: auto;
  max-width: min(76%, 820px);
}
/* 富 HTML（卡自带 UI）：气泡默认 width:fit-content 会让卡里的 width:100%/iframe 塌成固有
   宽度（约 300px）。这里显式给 width:100% 覆盖 fit-content，气泡才有确定宽度，卡的响应式
   布局（各自的 max-width）就能在里面自然撑开。上限 1040px 避免超宽屏被拉过头。
   通用规则——不含任何单卡的宽度值。 */
.message-bubble.assistant.has-rich-html {
  width: 100%;
  max-width: min(95%, 1040px);
}
.message-bubble.assistant.has-rich-html .bubble-content {
  width: 100%;
}
/* 注：含 iframe HTML 渲染时进一步拓宽的规则在文件底部的非-scoped 块里，
   因为 .th-html-render 是 markdown → v-html 注入的节点，没有 data-v 属性，
   scoped 选择器匹配不到。 */
.avatar {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 15px;
  font-weight: 600;
  color: #fff;
  flex-shrink: 0;
  object-fit: cover;
}
.user-avatar {
  font-size: 14px;
  object-fit: cover;
}
.bubble-content {
  min-width: 0;
  padding: 10px 14px;
  border-radius: var(--radius-md);
  background: var(--color-bg-surface);
  box-shadow: var(--shadow-sm);
  line-height: 1.6;
}
.bubble-meta {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-bottom: 5px;
  color: var(--color-text-tertiary);
  font-size: 11px;
}
.bubble-meta strong { color: var(--color-text-secondary); font-weight: 500; }
.message-actions { display: flex; gap: 6px; margin-left: auto; }
.message-actions button {
  padding: 0;
  border: 0;
  background: none;
  color: var(--color-text-tertiary);
  cursor: pointer;
  font: inherit;
  font-size: 11px;
}
.message-actions button:hover { color: var(--color-primary); }
.content-edit-panel { display: grid; gap: 8px; }
.content-editor {
  box-sizing: border-box;
  width: min(620px, 70vw);
  resize: vertical;
  padding: 8px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  background: var(--color-bg-surface);
  color: var(--color-text);
  font: inherit;
  line-height: 1.6;
}
.content-edit-actions { display: flex; gap: 6px; }
.content-edit-actions button {
  padding: 3px 10px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  background: var(--color-bg-surface);
  color: var(--color-text-secondary);
  cursor: pointer;
}
.assistant .bubble-content {
  border-left: 2px solid var(--color-primary);
}
.user .bubble-content {
  background: var(--color-primary-bg);
  color: var(--color-text);
}

.greeting-nav {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px dashed var(--color-border-light, rgba(0, 0, 0, 0.08));
}
.greeting-nav-btn {
  width: 30px;
  height: 30px;
  border: 1px solid var(--color-border, #d9d9d9);
  background: var(--color-bg-surface, #fff);
  border-radius: 50%;
  cursor: pointer;
  font-size: 18px;
  line-height: 1;
  color: var(--color-text-secondary, #555);
  transition: all var(--transition-fast, 0.15s);
}
.greeting-nav-btn:not(:disabled):hover {
  background: var(--color-primary-bg, #f0eaff);
  color: var(--color-primary, #7c5cfc);
  border-color: var(--color-primary, #7c5cfc);
}
.greeting-nav-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.greeting-nav-count {
  font-size: 12px;
  color: var(--color-text-tertiary, #888);
  min-width: 36px;
  text-align: center;
  font-variant-numeric: tabular-nums;
}

.message-enter {
  animation: message-in 0.2s ease-out;
}

@keyframes message-in {
  from { opacity: 0; transform: translateY(8px); }
  to { opacity: 1; transform: translateY(0); }
}

@media (max-width: 720px) {
  .message-bubble,
  .message-bubble.assistant { max-width: calc(100vw - 42px); }
  .avatar { width: 30px; height: 30px; }
}
</style>

<!-- 非 scoped：用 :has 选择 v-html 注入的 .th-html-render 时，
     scoped 会给子选择器加 [data-v-xxx]，导致永远匹配不到。
     单独开一个全局块来绕过。.message-bubble.assistant 是本组件独有的复合
     class，不会污染其他组件。 -->
<style>
.message-bubble.assistant:has(.th-html-render) {
  /* width:100% 覆盖基础 fit-content，否则 iframe 的 width:100% 会塌成 300px 固有宽度 */
  width: 100%;
  max-width: 95%;
}
/* 同步让内部气泡填满，避免 bubble-content 自己 width:auto 时仍按内容收缩 */
.message-bubble.assistant:has(.th-html-render) .bubble-content {
  width: 100%;
}
</style>
