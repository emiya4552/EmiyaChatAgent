<template>
  <div class="reasoning-block" :class="{ streaming: message.reasoning_streaming }">
    <button
      class="reasoning-toggle"
      :aria-expanded="expanded"
      type="button"
      @click="expanded = !expanded"
    >
      <span class="chevron" :class="{ open: expanded }">›</span>
      <span class="reasoning-label">{{ label }}</span>
      <span v-if="meta" class="reasoning-meta">{{ meta }}</span>
    </button>
    <div v-if="expanded" class="reasoning-body">
      <!-- 思考**只当纯文本渲染**：不过 markdown、不过 sanitize 管线、不进 iframe 分流。
           思考里常有半成品标签与代码片段，走渲染链路既没意义又可能触发 MVU 卡运行时误判。 -->
      <pre class="reasoning-text">{{ message.reasoning }}</pre>
      <button class="reasoning-copy" type="button" @click="copy">
        {{ copied ? '已复制' : '复制' }}
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { Message } from '../../types'

/**
 * 思维链折叠块（ADR-8）。挂在 assistant 气泡正文**上方**。
 *
 * 只读展示：思考文本由后端剥离后经 `message_done` / 历史接口带来，永远不在
 * `content` / `display_content` 里，所以这个组件不参与任何正文渲染链路。
 */
const props = defineProps<{ message: Message }>()

// 默认收起；账户级 reasoning_auto_expand 开时自动展开（对应 ST 的 Auto-Expand）。
const expanded = ref(!!props.message.reasoning_auto_expand)
const copied = ref(false)

// 流式期间自动展开更符合直觉（能看到模型在想什么）；用户手动收起后不再强行掀开。
watch(
  () => props.message.reasoning_auto_expand,
  (v) => { if (v) expanded.value = true },
)

const label = computed(() =>
  props.message.reasoning_streaming ? '正在思考…' : '思考过程',
)

const meta = computed(() => {
  const bits: string[] = []
  const chars = (props.message.reasoning || '').length
  if (chars) bits.push(`${chars} 字`)
  const ms = props.message.reasoning_duration_ms
  if (ms != null && ms > 0) bits.push(`${(ms / 1000).toFixed(1)}s`)
  // native = 供应商原生回传；parsed = 从正文里按标签切出来的
  if (props.message.reasoning_source === 'native') bits.push('原生')
  else if (props.message.reasoning_source === 'parsed') bits.push('标签解析')
  else if (props.message.reasoning_source === 'mixed') bits.push('混合')
  return bits.join(' · ')
})

async function copy() {
  try {
    await navigator.clipboard.writeText(props.message.reasoning || '')
    copied.value = true
    setTimeout(() => { copied.value = false }, 1500)
  } catch {
    // 无剪贴板权限（非 https / 旧浏览器）：静默失败，用户仍可手动选中复制
  }
}
</script>

<style scoped>
.reasoning-block {
  margin-bottom: 8px;
  border: 1px dashed var(--color-border, rgba(0, 0, 0, 0.12));
  border-radius: var(--radius-sm, 6px);
  background: var(--color-bg-subtle, rgba(0, 0, 0, 0.02));
}
.reasoning-toggle {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 5px 10px;
  border: none;
  background: none;
  cursor: pointer;
  font: inherit;
  font-size: 12px;
  color: var(--color-text-tertiary, #888);
  text-align: left;
}
.reasoning-toggle:hover { color: var(--color-text-secondary, #555); }
.chevron {
  display: inline-block;
  transition: transform var(--transition-fast, 0.15s);
  font-size: 14px;
  line-height: 1;
}
.chevron.open { transform: rotate(90deg); }
.reasoning-label { font-weight: 500; }
.reasoning-meta {
  margin-left: auto;
  font-variant-numeric: tabular-nums;
  opacity: 0.75;
}
.reasoning-body {
  padding: 0 10px 8px;
  border-top: 1px dashed var(--color-border, rgba(0, 0, 0, 0.08));
}
.reasoning-text {
  margin: 8px 0 6px;
  max-height: 320px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: inherit;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--color-text-secondary, #555);
}
.reasoning-copy {
  padding: 1px 8px;
  border: 1px solid var(--color-border, #d9d9d9);
  border-radius: 10px;
  background: var(--color-bg-surface, #fff);
  cursor: pointer;
  font-size: 11px;
  color: var(--color-text-tertiary, #888);
}
.reasoning-copy:hover { color: var(--color-primary, #7c5cfc); }
/* 流式期间给个呼吸感，提示"还在想" */
.reasoning-block.streaming .reasoning-label { animation: reasoning-pulse 1.4s ease-in-out infinite; }
@keyframes reasoning-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.5; }
}
</style>
