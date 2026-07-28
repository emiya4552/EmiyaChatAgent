import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

// Mock api/chat 必须在 import store 之前
vi.mock('../../api/chat', () => ({
  sendMessage: vi.fn(),
  continueMessage: vi.fn(),
  watchLive: vi.fn(),
  fetchMessages: vi.fn(),
}))

import { useChatStore } from '../chat'
import * as chatApi from '../../api/chat'

describe('useChatStore.sendMessage', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('B1: onDone 用真 message_id 替换 aiTempId', () => {
    const store = useChatStore()
    let capturedCallbacks: any = null
    ;(chatApi.sendMessage as any).mockImplementation(
      (_convId: string, _content: string, _replyLen: string, callbacks: any) => {
        capturedCallbacks = callbacks
        return new AbortController()
      }
    )

    store.sendMessage('conv-1', '你好', 'short')

    // 两条临时消息已 push
    expect(store.messages.length).toBe(2)
    const userMsg = store.messages[0]
    const aiMsg = store.messages[1]
    expect(userMsg.role).toBe('user')
    expect(aiMsg.role).toBe('assistant')
    expect(aiMsg.id.startsWith('ai-temp-')).toBe(true)
    const originalAiTempId = aiMsg.id

    // 模拟 token 流
    capturedCallbacks.onToken('你')
    capturedCallbacks.onToken('好')
    expect(store.messages[1].content).toBe('你好')

    // 模拟 onDone 带真 id
    capturedCallbacks.onDone({
      message_id: 'real-uuid-1',
      conversation_id: 'conv-1',
      new_memories: 0,
    })

    // ai 消息 id 应替换为真 id
    expect(store.messages[1].id).toBe('real-uuid-1')
    expect(store.messages[1].id).not.toBe(originalAiTempId)
    expect(store.isStreaming).toBe(false)
  })

  it('B2: onError 带 partial_message_id 时替换 id 并追加 [流式中断]', () => {
    const store = useChatStore()
    let capturedCallbacks: any = null
    ;(chatApi.sendMessage as any).mockImplementation(
      (_convId: string, _content: string, _replyLen: string, callbacks: any) => {
        capturedCallbacks = callbacks
        return new AbortController()
      }
    )

    store.sendMessage('conv-1', '你好', 'short')
    const originalAiTempId = store.messages[1].id

    // 流式中累积了部分 token
    capturedCallbacks.onToken('你')
    capturedCallbacks.onToken('好')
    expect(store.messages[1].content).toBe('你好')

    // 中断 — error 携带 partial_message_id
    capturedCallbacks.onError('生成中断，请稍后重试', 'partial-uuid-1')

    expect(store.messages[1].id).toBe('partial-uuid-1')
    expect(store.messages[1].id).not.toBe(originalAiTempId)
    expect(store.messages[1].content).toBe('你好[流式中断]')
    expect(store.isStreaming).toBe(false)
    expect(store.error).toBe('生成中断，请稍后重试')
  })

  it('B3: watchLive onDone 用真 message_id 替换 liveAiMsgId', () => {
    const store = useChatStore()
    let capturedCallbacks: any = null
    ;(chatApi.watchLive as any).mockImplementation(
      (_convId: string, _signal: any, callbacks: any) => {
        capturedCallbacks = callbacks
      }
    )

    store.startLiveWatch('conv-1')

    // 旁观流：第一个 token 时动态创建 liveAiMsgId 消息
    capturedCallbacks.onToken('你')
    expect(store.messages.length).toBe(1)
    const liveAiMsg = store.messages[0]
    expect(liveAiMsg.role).toBe('assistant')
    expect(liveAiMsg.id.startsWith('live-')).toBe(true)
    const originalLiveId = liveAiMsg.id

    capturedCallbacks.onToken('好')
    expect(store.messages[0].content).toBe('你好')

    // 旁观流的 onDone 也带真 id（Redis 转发的同一份 msg_done_data）
    capturedCallbacks.onDone({
      message_id: 'live-real-uuid-1',
      conversation_id: 'conv-1',
    })

    expect(store.messages[0].id).toBe('live-real-uuid-1')
    expect(store.messages[0].id).not.toBe(originalLiveId)
    expect(store.isStreaming).toBe(false)
  })

  it('B2-补: onError 无 partialMessageId 时不替换 id 也不补后缀', () => {
    const store = useChatStore()
    let capturedCallbacks: any = null
    ;(chatApi.sendMessage as any).mockImplementation(
      (_convId: string, _content: string, _replyLen: string, callbacks: any) => {
        capturedCallbacks = callbacks
        return new AbortController()
      }
    )

    store.sendMessage('conv-1', '你好', 'short')
    const originalAiTempId = store.messages[1].id

    // 流一个 token 都没出来就 error
    capturedCallbacks.onError('请求失败')

    expect(store.messages[1].id).toBe(originalAiTempId)
    expect(store.messages[1].content).toBe('')
    expect(store.error).toBe('请求失败')
  })
})

// ─── ADR-8 思维链：思考与正文分流 ───

describe('useChatStore 思维链承接（ADR-8）', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  function startSend() {
    const store = useChatStore()
    let cb: any = null
    ;(chatApi.sendMessage as any).mockImplementation(
      (_c: string, _t: string, _r: string, callbacks: any) => {
        cb = callbacks
        return new AbortController()
      }
    )
    store.sendMessage('conv-1', '你好', 'short')
    return { store, cb: () => cb }
  }

  it('onReasoning 只累进 reasoning，**绝不碰 content**（思考不流进正文气泡）', () => {
    const { store, cb } = startSend()
    cb().onReasoning('先')
    cb().onReasoning('想想')
    cb().onToken('正文')

    const ai = store.messages[1]
    expect(ai.reasoning).toBe('先想想')
    expect(ai.reasoning_streaming).toBe(true)
    expect(ai.content).toBe('正文')          // 思考没混进来
    expect(store.streamingContent).toBe('正文')
    expect(store.streamingReasoning).toBe('先想想')
  })

  it('onDone 用后端权威版覆盖流式累积版并带上元数据', () => {
    const { store, cb } = startSend()
    cb().onReasoning('流式半截')
    cb().onDone({
      message_id: 'real-1',
      conversation_id: 'conv-1',
      reasoning: '后端剥离后的完整思考',
      reasoning_source: 'parsed',
      reasoning_duration_ms: 1800,
      reasoning_auto_expand: true,
    })

    const ai = store.messages[1]
    expect(ai.reasoning).toBe('后端剥离后的完整思考')
    expect(ai.reasoning_source).toBe('parsed')
    expect(ai.reasoning_duration_ms).toBe(1800)
    expect(ai.reasoning_auto_expand).toBe(true)
    expect(ai.reasoning_streaming).toBe(false)
    expect(store.streamingReasoning).toBe('')   // 缓冲已清
  })

  it('无思考的普通回合不写任何 reasoning 字段', () => {
    const { store, cb } = startSend()
    cb().onToken('你好')
    cb().onDone({ message_id: 'real-2', conversation_id: 'conv-1' })

    const ai = store.messages[1]
    expect(ai.reasoning).toBeUndefined()
    expect(ai.reasoning_source).toBeUndefined()
  })

  it('切对话 / 出错时清掉思考缓冲，不串到下一轮', () => {
    const { store, cb } = startSend()
    cb().onReasoning('上一轮的思考')
    expect(store.streamingReasoning).toBe('上一轮的思考')

    cb().onError('网络失败')
    expect(store.streamingReasoning).toBe('')

    store.clearMessages()
    expect(store.streamingReasoning).toBe('')
  })

  it('旁观流（live）同样把思考单独接住', () => {
    const store = useChatStore()
    let cb: any = null
    ;(chatApi.watchLive as any).mockImplementation(
      (_c: string, _s: AbortSignal, callbacks: any) => { cb = callbacks }
    )
    store.startLiveWatch('conv-1')

    // live 的思考要等第一条 token 建出消息壳后才有落点
    cb.onToken('正')
    cb.onReasoning('旁观到的思考')

    const ai = store.messages[0]
    expect(ai.content).toBe('正')
    expect(ai.reasoning).toBe('旁观到的思考')
  })
})

describe('useChatStore.continueMessage（P3）', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('在原 assistant 上追加正文和 reasoning，不 push 新楼层', () => {
    const store = useChatStore()
    store.messages.push({
      id: 'assistant-1', conversation_id: 'conv-1', role: 'assistant',
      content: '第一段。', reasoning: '原思考', created_at: '2026-01-01T00:00:00Z',
    })
    let cb: any = null
    ;(chatApi.continueMessage as any).mockImplementation(
      (_c: string, _r: string, callbacks: any) => {
        cb = callbacks
        return new AbortController()
      },
    )

    store.continueMessage('conv-1', 'short')
    expect(store.messages).toHaveLength(1)
    cb.onReasoning('新思考')
    cb.onToken('第二段。')
    expect(store.messages[0].content).toBe('第一段。第二段。')
    expect(store.messages[0].reasoning).toBe('原思考\n\n新思考')

    cb.onDone({
      message_id: 'assistant-1', conversation_id: 'conv-1',
      final_content: '第一段。第二段。', final_display_content: '第一段。第二段。',
      reasoning: '原思考\n\n新思考', reasoning_source: 'mixed',
    })
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].id).toBe('assistant-1')
    expect(store.messages[0].reasoning_streaming).toBe(false)
  })
})
