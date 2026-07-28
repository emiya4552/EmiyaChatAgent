import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import ReasoningBlock from '../ReasoningBlock.vue'
import MessageBubble from '../MessageBubble.vue'
import type { Message } from '../../../types'
import { useChatStore } from '../../../stores/chat'

vi.mock('../StreamingText.vue', () => ({
  default: {
    name: 'StreamingText',
    props: ['text', 'isStreaming'],
    template: '<div class="streaming-text">{{ text }}</div>',
  },
}))

function msg(overrides: Partial<Message> = {}): Message {
  return {
    id: 'msg-1',
    conversation_id: 'conv-1',
    role: 'assistant',
    content: '正文',
    created_at: '2026-01-01T00:00:00Z',
    ...overrides,
  }
}

describe('ReasoningBlock（ADR-8 思维链折叠块）', () => {
  beforeEach(() => {
    localStorage.clear()
    setActivePinia(createPinia())
  })

  it('默认收起：思考文本不出现在 DOM 里', () => {
    const w = mount(ReasoningBlock, {
      props: { message: msg({ reasoning: '机密思考内容' }) },
    })
    expect(w.find('.reasoning-toggle').exists()).toBe(true)
    expect(w.find('.reasoning-body').exists()).toBe(false)
    expect(w.text()).not.toContain('机密思考内容')
  })

  it('点击展开后显示思考文本，再点收起', async () => {
    const w = mount(ReasoningBlock, {
      props: { message: msg({ reasoning: '机密思考内容' }) },
    })
    await w.find('.reasoning-toggle').trigger('click')
    expect(w.find('.reasoning-text').text()).toBe('机密思考内容')
    await w.find('.reasoning-toggle').trigger('click')
    expect(w.find('.reasoning-body').exists()).toBe(false)
  })

  it('auto_expand 为真时默认展开（对应 ST 的 Auto-Expand）', () => {
    const w = mount(ReasoningBlock, {
      props: { message: msg({ reasoning: '想法', reasoning_auto_expand: true }) },
    })
    expect(w.find('.reasoning-text').text()).toBe('想法')
  })

  it('meta 显示字数 / 耗时 / 来源', () => {
    const w = mount(ReasoningBlock, {
      props: {
        message: msg({
          reasoning: '12345',
          reasoning_duration_ms: 2400,
          reasoning_source: 'native',
        }),
      },
    })
    const meta = w.find('.reasoning-meta').text()
    expect(meta).toContain('5 字')
    expect(meta).toContain('2.4s')
    expect(meta).toContain('原生')
  })

  it('流式期间标题变成“正在思考…”', () => {
    const w = mount(ReasoningBlock, {
      props: { message: msg({ reasoning: '半截', reasoning_streaming: true }) },
    })
    expect(w.find('.reasoning-label').text()).toBe('正在思考…')
    expect(w.find('.reasoning-block').classes()).toContain('streaming')
  })

  it('Show Hidden 没有文本时仍显示折叠块与耗时', async () => {
    const w = mount(ReasoningBlock, {
      props: {
        message: msg({ reasoning_hidden: true, reasoning_duration_ms: 1250 }),
      },
    })
    expect(w.find('.reasoning-label').text()).toBe('思考过程（隐藏）')
    expect(w.find('.reasoning-meta').text()).toContain('1.3s')
    await w.find('.reasoning-toggle').trigger('click')
    expect(w.find('.reasoning-hidden-hint').text()).toContain('未返回可见思考内容')
  })

  it('思考按纯文本渲染，不走 markdown / HTML 注入', async () => {
    const w = mount(ReasoningBlock, {
      props: { message: msg({ reasoning: '<b>x</b> **粗**', reasoning_auto_expand: true }) },
    })
    // <pre> 里是文本节点，标签不会被解析成元素
    expect(w.find('.reasoning-text').text()).toBe('<b>x</b> **粗**')
    expect(w.find('.reasoning-text b').exists()).toBe(false)
  })

  it('展示 placement=6 派生版，但编辑器仍加载原始 reasoning', async () => {
    const w = mount(ReasoningBlock, {
      props: {
        message: msg({
          reasoning: '机密原文',
          reasoning_display: '[已清洗]原文',
          reasoning_auto_expand: true,
        }),
        editable: true,
      },
    })
    expect(w.find('.reasoning-text').text()).toBe('[已清洗]原文')
    await w.find('.reasoning-edit').trigger('click')
    expect((w.find('.reasoning-editor').element as HTMLTextAreaElement).value).toBe('机密原文')
  })

  it('可编辑并可删除 reasoning', async () => {
    const w = mount(ReasoningBlock, {
      props: { message: msg({ reasoning: '旧思考', reasoning_auto_expand: true }), editable: true },
    })
    await w.find('.reasoning-edit').trigger('click')
    await w.find('.reasoning-editor').setValue('新思考')
    await w.find('.reasoning-save').trigger('click')
    expect(w.emitted('save')?.[0]).toEqual(['新思考'])

    await w.find('.reasoning-edit').trigger('click')
    await w.find('.reasoning-delete').trigger('click')
    expect(w.emitted('save')?.[1]).toEqual([null])
  })

  it('无既有 reasoning 时可直接进入新增编辑态', () => {
    const w = mount(ReasoningBlock, {
      props: { message: msg({ reasoning: null }), editable: true, startEditing: true },
    })
    expect(w.find('.reasoning-editor').exists()).toBe(true)
  })
})

describe('MessageBubble 与思考的关系（硬红线的前端一侧）', () => {
  beforeEach(() => {
    localStorage.clear()
    setActivePinia(createPinia())
  })

  const bubbleProps = {
    isLast: false,
    showTimestamp: false,
    personaName: 'AI',
    personaAvatarUrl: null,
  }

  it('没有 reasoning 时不渲染折叠块（普通对话完全不变）', () => {
    const w = mount(MessageBubble, {
      props: { message: msg(), ...bubbleProps },
    })
    expect(w.find('.reasoning-block').exists()).toBe(false)
  })

  it('有 reasoning 时渲染折叠块，且思考**不进正文**', () => {
    const w = mount(MessageBubble, {
      props: { message: msg({ content: '干净正文', reasoning: '思考内容' }), ...bubbleProps },
    })
    expect(w.find('.reasoning-block').exists()).toBe(true)
    // 正文渲染组件只拿到 content，拿不到思考
    expect(w.find('.streaming-text').text()).toBe('干净正文')
    expect(w.find('.streaming-text').text()).not.toContain('思考内容')
  })

  it('user 消息即便带 reasoning 也不渲染折叠块', () => {
    const w = mount(MessageBubble, {
      props: { message: msg({ role: 'user', reasoning: 'x' }), ...bubbleProps },
    })
    expect(w.find('.reasoning-block').exists()).toBe(false)
  })

  it('Show Hidden 标记存在时即使没有 reasoning 也渲染折叠块', () => {
    const w = mount(MessageBubble, {
      props: { message: msg({ reasoning_hidden: true, reasoning_duration_ms: 500 }), ...bubbleProps },
    })
    expect(w.find('.reasoning-block').exists()).toBe(true)
  })

  it('无思考时可新增 reasoning，并通过 store 原位更新消息', async () => {
    const store = useChatStore()
    const update = vi.spyOn(store, 'updateMessage').mockResolvedValue(msg({ reasoning: '手动思考' }))
    const w = mount(MessageBubble, {
      props: { message: msg(), ...bubbleProps },
    })
    await w.find('.reasoning-add-trigger').trigger('click')
    await w.find('.reasoning-editor').setValue('手动思考')
    await w.find('.reasoning-save').trigger('click')
    expect(update).toHaveBeenCalledWith('conv-1', 'msg-1', { reasoning: '手动思考' })
  })

  it('编辑正文时请求 Run on edit', async () => {
    const store = useChatStore()
    const update = vi.spyOn(store, 'updateMessage').mockResolvedValue(msg({ content: '新正文' }))
    const w = mount(MessageBubble, {
      props: { message: msg(), ...bubbleProps },
    })
    await w.find('.content-edit-trigger').trigger('click')
    await w.find('.content-editor').setValue('<draft_notes>想法</draft_notes>新正文')
    await w.find('.content-save').trigger('click')
    expect(update).toHaveBeenCalledWith('conv-1', 'msg-1', {
      content: '<draft_notes>想法</draft_notes>新正文',
      run_reasoning_parse: true,
    })
  })

  it('最后一条 assistant 消息提供 Continue，且不新增临时楼层', async () => {
    const store = useChatStore()
    const continueSpy = vi.spyOn(store, 'continueMessage').mockImplementation(() => undefined)
    const w = mount(MessageBubble, {
      props: { message: msg(), ...bubbleProps, isLast: true },
    })
    await w.find('.continue-trigger').trigger('click')
    expect(continueSpy).toHaveBeenCalledWith('conv-1')
  })
})
