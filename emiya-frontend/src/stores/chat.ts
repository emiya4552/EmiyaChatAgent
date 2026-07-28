import { defineStore } from 'pinia'
import { ref } from 'vue'
import type { Message, TokenBudgetReport } from '../types'
import * as chatApi from '../api/chat'
import { useConversationStore } from './conversation'
import { useAuthStore } from './auth'
import { fetchPersonaDetail } from '../api/persona'
import {
  updateMvuState,
  updateMessage as updateMessageApi,
  mvuGetWorldbook, mvuGetChatMessages, mvuGenerateRaw,
  mvuCreateChatMessages, mvuSetChatMessages, mvuDeleteChatMessages,
} from '../api/conversation'
import {
  setMvuStatData, setMvuCapabilityHandler, setMvuCardScripts, setMvuCardStorage,
  failMvuCardScripts, setMvuReads, disposeMvuMessageRuntimes,
} from '../composables/useHtmlIframeRender'
// ADR-0008c 阶段2：浏览器 MVU 卡运行时（仅当后端开 MVU_BROWSER_RUNTIME、message_done 带
// mvu_browser_sync 时才懒创建 iframe；flag 关时零开销）。类型声明见同名 .d.mts。
import { MvuHostSession } from '../mvu/mvu-host-session.mjs'
import { extractMvuScripts } from '../mvu/card-scripts.mjs'
import { makeCapabilityHandler } from '../mvu/mvu-capabilities.mjs'

export const useChatStore = defineStore('chat', () => {
  const messages = ref<Message[]>([])
  const isStreaming = ref(false)
  const streamingContent = ref('')
  // ADR-8 思维链：本轮思考的累积缓冲，与 streamingContent **完全分开**。
  const streamingReasoning = ref('')
  // ADR-1g strict：草稿不流式，只显示阶段状态（drafting/structuring/…）。空串=非 strict。
  const contractStage = ref<string>('')
  const error = ref<string | null>(null)
  // MVU 诊断运行时视图（ADR-0003 §3）：每轮 message_done 派生，仅当前对话
  const mvuRuntimeView = ref<import('../types').MvuRuntimeView | null>(null)
  const tokenBudgetReport = ref<TokenBudgetReport | null>(null)
  const hasMoreMessages = ref(false)

  let abortController: AbortController | null = null
  let liveAbortController: AbortController | null = null
  let liveAiMsgId: string | null = null
  let _currentPage = 0
  const _pageSize = 200

  // ── 浏览器 MVU 卡运行时会话（懒创建 + 预热 + 卡 UI 覆盖层）。
  //    拓扑与不变量见 docs/CODE-MAP.md §8「前端卡运行时拓扑」──
  let mvuSession: any = null
  let mvuSessionConvId: string | null = null
  let mvuInitPromise: Promise<any> | null = null // 建运行时的在途 promise：并发/重复触发共享同一次构建，避免竞态重建
  let mvuLastTurnKey: string | null = null        // 已处理的 message_done 去重键（两个 onDone 路径会各触发一次同一回合）
  // 构建代际号：每次开始构建 / dispose 都 +1。异步构建（拉 persona + 起 iframe）只在自己这一代仍是最新时才提交
  // mvuSession/mvuHostActive，否则丢弃并销毁自身 iframe。防止「慢构建的卡在用户切走后才完成，把旧卡的
  // Host UI 串台到新对话」（如 WuWa）。见 disposeMvuSession / ensureMvuSession。
  let mvuBuildSeq = 0
  // ADR-0008d：卡 UI 停靠栏。容器由 MvuHostDock.vue 注册；mvuHostActive 决定停靠栏是否显示。
  const mvuHostContainer = ref<HTMLElement | null>(null)
  const mvuHostActive = ref(false) // 当前卡有可渲染 UI（logic/ui 脚本）且容器就绪时为真 → 显示停靠栏
  // ADR-6：卡驱动"注入输入框"（开启旅程等把开场提示词填进 EMIYA 真输入框、由用户手动发送）的中转 ref。
  // 卡填假 #send_textarea → input → setChatInput 能力 → 这里；ChatInput.vue watch 它写进本地输入框。
  const chatInputDraft = ref('')
  // ADR-6：卡的 toastr 反馈 → notify 能力 → 这里；ChatMain.vue watch 它用 naive-ui message 显示。
  const pendingToast = ref<{ level: string; message: string } | null>(null)
  let _mvuContainerWaiters: Array<(el: HTMLElement | null) => void> = []
  function registerMvuHostContainer(el: HTMLElement | null) {
    mvuHostContainer.value = el
    if (el) { _mvuContainerWaiters.forEach((w) => w(el)); _mvuContainerWaiters = [] }
  }
  // 等停靠栏容器就绪（iframe 建成后不可移动，故须建 Host 前备好容器）。超时 → null（无头兜底）。
  function _waitForMvuContainer(timeoutMs = 4000): Promise<HTMLElement | null> {
    if (mvuHostContainer.value) return Promise.resolve(mvuHostContainer.value)
    return new Promise((resolve) => {
      const w = (el: HTMLElement | null) => resolve(el)
      _mvuContainerWaiters.push(w)
      setTimeout(() => {
        const i = _mvuContainerWaiters.indexOf(w)
        if (i >= 0) { _mvuContainerWaiters.splice(i, 1); resolve(mvuHostContainer.value) }
      }, timeoutMs)
    })
  }
  function disposeMvuSession() {
    mvuBuildSeq++ // 作废任何在途构建：它们完成时会发现代际不符而自我销毁，不会串台
    if (mvuSession) { try { mvuSession.dispose() } catch { /* ignore */ } mvuSession = null }
    mvuSessionConvId = null
    mvuInitPromise = null
    mvuHostActive.value = false
    disposeMvuMessageRuntimes() // ADR-6：拆掉消息级卡运行时（开场面板 / 状态栏）
  }

  // 卡偏好持久化（协议已接受 / 悬浮窗位置 / 面板折叠态）。卡把这些存 localStorage，而卡运行时在
  // 不透明源沙箱里没有真 localStorage —— 纯内存 shim 会让用户每开一次会话就重过一遍协议门。
  // 按**卡**（persona）隔离命名空间：同一张卡的多个会话共享偏好，且卡碰不到 EMIYA 自己的键（JWT）。
  const _cardStorageKey = (personaId: string) => `mvu-card-storage:${personaId}`
  function _readCardStorage(personaId: string | null | undefined): Record<string, string> {
    if (!personaId) return {}
    try { return JSON.parse(localStorage.getItem(_cardStorageKey(personaId)) || '{}') || {} } catch { return {} }
  }

  // ADR-0008d：给某会话构建能力处理器。read（getWorldbook/getChatMessages）默认放行走后端只读端点；
  // dangerous（generateRaw 卡调 LLM / set/create/deleteChatMessages 卡改会话）仅在该会话 opt-in 时放行。
  function _buildMvuCapabilityHandler(conversationId: string, dangerous: boolean, personaId?: string | null) {
    const cid = conversationId
    const providers = {
      // read
      getWorldbook: (a: any) => mvuGetWorldbook(cid, a?.book),
      getChatMessages: (a: any) => mvuGetChatMessages(cid, String(a?.range ?? '-1')),
      getVariables: async () => ({}), // 全局会话变量：EMIYA 无 → 空对象（卡兜底）
      // dangerous
      generateRaw: (cfg: any) => mvuGenerateRaw(cid, {
        user_input: cfg?.user_input, prompt: cfg?.prompt,
        ordered_prompts: cfg?.ordered_prompts,
        temperature: cfg?.temperature, max_tokens: cfg?.max_tokens,
      }).then((r: any) => r?.text ?? ''),
      setChatMessages: (a: any) => mvuSetChatMessages(cid, (a?.msgs || []).map((m: any) => ({
        message_id: m?.message_id, message: m?.message, data: m?.data,
      }))),
      createChatMessages: (a: any) => {
        const ib = a?.opts?.insert_before
        return mvuCreateChatMessages(cid, (a?.msgs || []).map((m: any) => ({
          role: m?.role, message: m?.message, data: m?.data,
        })), typeof ib === 'number' ? ib : null)
      },
      deleteChatMessages: (a: any) => mvuDeleteChatMessages(cid, (a?.ids || []).map((x: any) => Number(x))).then((r: any) => r?.deleted ?? 0),
      // 卡驱动"写入对话"（ADR-0008d 第 4 类）：卡替用户发一条消息 + 触发生成（角色创建自动开场、
      // 选项式推进）。走 EMIYA 与用户手动发送**完全同一路径**——推临时消息→SSE→onDone（含新一轮
      // mvu_browser_sync 回灌本 Host），故卡发的消息也会正常结算 MVU 状态。isStreaming 时拒绝防串流。
      sendMessage: (a: any) => {
        const text = typeof a === 'string' ? a : String(a?.text ?? '')
        if (!text.trim()) return Promise.resolve(false)
        if (isStreaming.value) return Promise.reject(new Error('正在生成，无法发送'))
        sendMessage(cid, text, typeof a?.replyLength === 'string' ? a.replyLength : 'medium')
        return Promise.resolve(true)
      },
      // ADR-6：卡填 #send_textarea（开启旅程等"填入+手动发送"流）→ 桥到 EMIYA 真输入框（ChatInput.vue
      // 消费 chatInputDraft）。仅填入、不发送，忠于卡"请手动发送"的设计。
      setChatInput: (a: any) => {
        chatInputDraft.value = typeof a === 'string' ? a : String(a?.text ?? '')
        return Promise.resolve(true)
      },
      // 卡偏好回写（其 localStorage shim 的 setItem/removeItem/clear 触发）。
      saveCardStorage: (a: any) => {
        if (!personaId) return Promise.resolve(false)
        try { localStorage.setItem(_cardStorageKey(personaId), JSON.stringify(a?.data ?? {})) } catch { /* 配额满等，忽略 */ }
        return Promise.resolve(true)
      },
      // ADR-6：卡 toastr → EMIYA 通知（ChatMain.vue 用 naive-ui message 显示 pendingToast）。
      notify: (a: any) => {
        const lvl = String(a?.level ?? 'info')
        pendingToast.value = {
          level: ['success', 'error', 'info', 'warning'].includes(lvl) ? lvl : 'info',
          message: String(a?.message ?? ''),
        }
        return Promise.resolve(true)
      },
    }
    return makeCapabilityHandler({ policy: { read: true, dangerous }, providers })
  }

  // C：把会话楼层快照推进 Host —— 卡把 getChatMessages/getVariables 当**同步本地读**（ST 语义），
  // 我们的桥读是异步的，会破坏卡的同步控制流（拿到 Promise → 循环终止条件全失效 → 扫满全程刷爆桥）。
  // 改为父窗口在建会话时 + 每回合把楼层快照推给 Host（Host 本地同步切片，零 postMessage/后端）。
  // range='0-{{lastMessageId}}' 取全部楼层（后端把宏换成 n-1）。best-effort，失败不影响聊天。
  async function _pushMvuReads(conversationId: string, sess: any) {
    try {
      const chat = await mvuGetChatMessages(conversationId, '0-{{lastMessageId}}')
      sess.setReads(chat || [], {})
      setMvuReads(chat || []) // ADR-6：同一份楼层快照喂给交互面板运行时（卡的同步 getChatMessages）
    } catch { /* best-effort */ }
  }

  // 确保当前对话的卡运行时会话就绪。并发/重复调用共享同一 in-flight 构建（去掉双 onDone 造成的
  // 双份建 iframe 竞态）。非 MVU 卡（无可跑脚本）返回 null 且不建 iframe。
  // ADR-0008d：卡有 UI（logic/ui 脚本）时载 UI 脚本 + 把 iframe 挂进覆盖层可见渲染 + 接能力处理器。
  function ensureMvuSession(conversationId: string): Promise<any> {
    // CARD-0002：账户级 MVU 兼容开关 off → 把 MVU 卡当普通卡，不建 Host 会话、不亮卡 UI 停靠栏。
    if (useAuthStore().user?.mvu_compat_enabled === false) {
      mvuHostActive.value = false
      setMvuCardScripts([]) // 明确"本会话无卡脚本"，让消息级 HTML 别再挂起等待
      return Promise.resolve(null)
    }
    if (mvuSession && mvuSessionConvId === conversationId) return Promise.resolve(mvuSession)
    if (mvuInitPromise && mvuSessionConvId === conversationId) return mvuInitPromise
    if (mvuSessionConvId && mvuSessionConvId !== conversationId) disposeMvuSession()
    mvuSessionConvId = conversationId
    const buildSeq = ++mvuBuildSeq // 本次构建的代际；提交前校验它仍是最新
    const p: Promise<any> = (async () => {
      const conv = useConversationStore().list.find((c) => c.id === conversationId) as any
      const personaId = conv?.persona_id
      if (!personaId) { setMvuCardScripts([]); return null }
      const detail = await fetchPersonaDetail(personaId) as any
      // 卡有没有可渲染 UI（schema-only 如伶伶 → 无 UI，不亮停靠栏）
      const extracted = extractMvuScripts(detail?.card_data, { includeUi: true })
      const hasUi = (extracted?.scripts || []).some((s: any) => s.kind === 'ui' || s.kind === 'logic')
      const container = hasUi ? await _waitForMvuContainer() : null
      // 拉 persona / 等容器期间用户可能已切走：本次构建已过期 → 别再建 iframe。
      if (buildSeq !== mvuBuildSeq) return null
      const dangerous = !!(conv?.mvu_capabilities?.dangerous)
      const cardStorage = _readCardStorage(personaId)
      setMvuCardStorage(cardStorage) // 消息级运行时用同一份偏好
      const sess = new MvuHostSession({
        includeUi: true,
        visible: !!container,
        hostContainer: container || undefined,
        capabilityHandler: _buildMvuCapabilityHandler(conversationId, dangerous, personaId),
        dangerous, // 透给运行时：仅 dangerous 开时装假 ST 发送 DOM（卡驱动写入对话）
        storage: cardStorage,
      })
      const r = await sess.init(detail?.card_data)
      // init（起 iframe + 注入卡脚本）期间用户可能已切走：本次构建已过期 → 销毁自身 iframe，绝不提交/点亮，
      // 避免旧卡 Host UI 串台到新对话（WuWa 串台根因）。
      if (buildSeq !== mvuBuildSeq) { try { sess.dispose() } catch { /* ignore */ } return null }
      if (!r?.ok) { sess.dispose(); setMvuCardScripts([]); return null } // 非 MVU 卡
      mvuSession = sess
      mvuHostActive.value = !!container // 有可见 UI 才亮停靠栏
      // ADR-6：把卡脚本喂给消息级完整运行时（开场角色创建面板会与卡模块 co-located 起一份）。
      // 同时冲刷此前因脚本未就绪而挂起的面板。
      setMvuCardScripts(extracted?.scripts || [])
      void _pushMvuReads(conversationId, sess) // C：建会话即推楼层快照，供卡首帧同步读
      return sess
    })().catch((e) => {
      console.error('[MVU] 卡会话构建失败:', e)
      failMvuCardScripts(e) // 挂起的面板落成可见错误，不静默降级成弱环境
      return null
    })
    mvuInitPromise = p
    // 失败（resolve null）时，若仍是当前 in-flight，清掉以允许下一回合重试（成功则 mvuSession 已 set）
    void p.then((s) => { if (!s && mvuInitPromise === p) mvuInitPromise = null })
    return p
  }

  // 收到 message_done.mvu_browser_sync：确保 Host 就绪 → applyTurn → 用浏览器结算的
  // stat_data 覆盖对话状态变量展示（替代后端 data.variables）。全程 try/catch，失败不影响聊天。
  // turnKey（message_id）去重：主 SSE 路径与 live 广播路径会各触发一次同一回合，只处理一次。
  async function handleMvuBrowserSync(conversationId: string, sync: any, turnKey?: string) {
    if (turnKey) {
      if (turnKey === mvuLastTurnKey) return // 同一回合已处理（去重发生在任何 await 之前，天然原子）
      mvuLastTurnKey = turnKey
    }
    const convStore = useConversationStore()
    try {
      const sess = await ensureMvuSession(conversationId)
      if (!sess) return
      const { stat_data } = await sess.applyTurn(sync)
      const idx = convStore.list.findIndex((c) => c.id === conversationId)
      if (idx !== -1) {
        const prev = (convStore.list[idx] as any).variables || {}
        convStore.list[idx] = { ...convStore.list[idx], variables: { ...prev, stat_data } }
      }
      // ADR-0008d：把浏览器结算的（含派生的）stat_data 喂给状态栏 HTML 显示环境
      setMvuStatData(stat_data)
      void _pushMvuReads(conversationId, sess) // C：新回合楼层已落库 → 刷新 Host 的同步读快照
      // ADR-0008c UP 通道：把浏览器结算的 stat_data 回传后端持久化（含派生字段，比后端版更全）。
      // fire-and-forget，失败不影响聊天；下一轮后端仍会用持久化后的这份作基线。
      updateMvuState(conversationId, stat_data).catch((e) => console.warn('[MVU] UP 回传失败:', e))
    } catch (e) {
      console.warn('[MVU] browser-sync 处理失败:', e)
    }
  }

  async function fetchMessages(conversationId: string) {
    _currentPage = 0
    // 切换对话：清掉上一对话的 MVU 诊断视图（它只随 message_done 派生，无法从历史反推）
    mvuRuntimeView.value = null
    tokenBudgetReport.value = null
    // 切换对话：卸掉上一对话的 MVU Host iframe（下条 mvu_browser_sync 会按需重建）
    disposeMvuSession()
    mvuLastTurnKey = null // 换对话：清回合去重键
    // 开会话：把当前对话已持久化的 stat_data 喂给状态栏 HTML 环境（老消息/开场白也能显示）
    {
      const conv = useConversationStore().list.find((c) => c.id === conversationId) as any
      setMvuStatData(conv?.variables?.stat_data || {})
      // ADR-5：给消息显示 iframe 装能力桥（与 Host 同一个 capabilityHandler）——让开场角色创建/选项式
      // 推进等消息内交互 UI 能真发消息/触发生成。dangerous 决定是否装假 #send_textarea 发送 DOM。
      const dangerous = !!conv?.mvu_capabilities?.dangerous
      setMvuCapabilityHandler(_buildMvuCapabilityHandler(conversationId, dangerous, conv?.persona_id), dangerous)
      setMvuCardStorage(_readCardStorage(conv?.persona_id)) // 卡偏好（协议已接受等）随会话就位
    }
    // 预热：开会话时就后台构建运行时（起 iframe + 注入卡脚本），把首回合的构建成本挪到"读历史/打字"
    // 阶段，等用户发消息拿到 mvu_browser_sync 时 applyTurn 已可瞬时结算。非 MVU 卡不建 iframe（init 返回
    // ok:false）。best-effort，失败不影响聊天。
    void ensureMvuSession(conversationId)
    const msgs = await chatApi.fetchMessages(conversationId, _pageSize, 0)
    // 后端按时间倒序，前端需要正序展示
    messages.value = msgs.reverse()
    hasMoreMessages.value = msgs.length >= _pageSize
  }

  async function loadEarlierMessages(conversationId: string) {
    _currentPage++
    const offset = _currentPage * _pageSize
    const older = await chatApi.fetchMessages(conversationId, _pageSize, offset)
    if (older.length === 0) {
      hasMoreMessages.value = false
      return
    }
    // 旧消息插入到列表开头（保持正序）
    messages.value = [...older.reverse(), ...messages.value]
    hasMoreMessages.value = older.length >= _pageSize
  }

  async function updateMessage(
    conversationId: string,
    messageId: string,
    update: import('../api/conversation').MessageUpdate,
  ): Promise<Message> {
    const updated = await updateMessageApi(conversationId, messageId, update)
    const idx = messages.value.findIndex((message) => message.id === messageId)
    if (idx >= 0) messages.value.splice(idx, 1, updated)
    return updated
  }

  function sendMessage(conversationId: string, content: string, replyLength: string = 'medium') {
    error.value = null
    isStreaming.value = true
    streamingContent.value = ''

    const tempId = 'temp-' + Date.now()
    messages.value.push({
      id: tempId,
      conversation_id: conversationId,
      role: 'user',
      content,
      created_at: new Date().toISOString(),
    })

    const aiTempId = 'ai-temp-' + Date.now()
    messages.value.push({
      id: aiTempId,
      conversation_id: conversationId,
      role: 'assistant',
      content: '',
      created_at: new Date().toISOString(),
    })

    const convStore = useConversationStore()

    abortController = chatApi.sendMessage(conversationId, content, replyLength, {
      onToken(token) {
        streamingContent.value += token
        const aiMsg = messages.value.find((m) => m.id === aiTempId)
        if (aiMsg) {
          aiMsg.content = streamingContent.value
        }
      },
      // ADR-8：思考累进**思考字段**，绝不碰 content —— 正文气泡里不会出现思考。
      onReasoning(delta) {
        streamingReasoning.value += delta
        const aiMsg = messages.value.find((m) => m.id === aiTempId)
        if (aiMsg) {
          aiMsg.reasoning = streamingReasoning.value
          aiMsg.reasoning_streaming = true
        }
      },
      onContractStage(stage) {
        // strict：草稿不流式，用阶段状态提示用户；done 时清空，等 message_done 替换正文。
        contractStage.value = stage === 'done' ? '' : stage
      },
      onDone(data) {
        isStreaming.value = false
        streamingContent.value = ''
        streamingReasoning.value = ''
        contractStage.value = ''
        abortController = null
        // 用后端返回的真 Message.id 替换 aiTempId；用 final_content 覆盖流式累积版
        // （content=prompt 真相版）；final_display_content 是显示版（ADR-0003 双管线），
        // MessageBubble 优先渲染它，实现流式期间未清洗版 → message_done 后美化版的静默替换。
        const aiMsg = messages.value.find((m) => m.id === aiTempId)
        if (aiMsg) {
          if (data?.message_id) aiMsg.id = data.message_id
          if (typeof data?.final_content === 'string') {
            aiMsg.content = data.final_content
          }
          if (typeof data?.final_display_content === 'string') {
            aiMsg.display_content = data.final_display_content
          }
          if (data?.output_contract) {
            aiMsg.output_contract = data.output_contract
          }
          // ADR-8：以后端剥离后的权威版覆盖流式累积版；无思考时字段不存在 → 不动。
          aiMsg.reasoning_streaming = false
          if (typeof data?.reasoning === 'string') {
            aiMsg.reasoning = data.reasoning
            aiMsg.reasoning_display = data.reasoning_display ?? data.reasoning
            aiMsg.reasoning_source = (data.reasoning_source as Message['reasoning_source']) ?? null
            aiMsg.reasoning_duration_ms = data.reasoning_duration_ms ?? null
            aiMsg.reasoning_auto_expand = !!data.reasoning_auto_expand
          }
          if (data?.reasoning_hidden === true) {
            aiMsg.reasoning_hidden = true
            aiMsg.reasoning_duration_ms = data.reasoning_duration_ms ?? 0
            aiMsg.reasoning_auto_expand = !!data.reasoning_auto_expand
          }
        }
        if (data?.mvu_runtime_view) {
          mvuRuntimeView.value = data.mvu_runtime_view as import('../types').MvuRuntimeView
        }
        if (data?.token_budget) {
          tokenBudgetReport.value = data.token_budget
        }
        // ADR-0019：情绪随 message_done 到达（emoji 在回合结束时更新，替代旧的回复前 emotion SSE）
        if (data?.emotion) {
          convStore.setMood(data.emotion, data.emotion_intensity ?? 5)
        }
        if (data?.new_memories) {
          convStore.setNewMemoriesCount(data.new_memories)
        }
        // 好感度更新（message_done 中携带）
        if (data?.affinity_score !== undefined && convStore.currentRelationship) {
          convStore.currentRelationship.affinity_score = data.affinity_score
        }
        // MVU v0：把后端写回后的最新 variables 同步到 store，
        // 让 ConfigPanel「对话状态变量」实时刷新（详见 ADR-0010）
        if (data?.variables !== undefined) {
          const idx = convStore.list.findIndex(c => c.id === conversationId)
          if (idx !== -1) {
            convStore.list[idx] = { ...convStore.list[idx], variables: data.variables || {} }
          }
          // ADR-0008d：后端版 stat_data 先喂给状态栏 HTML（浏览器 Host 结算后会再覆盖成含派生的版本）
          setMvuStatData((data.variables as any)?.stat_data || {})
        }
        // ADR-0008c 阶段2：后端开了 MVU_BROWSER_RUNTIME 时，用浏览器 MVU Host 结算状态（覆盖上面的 variables）
        if (data?.mvu_browser_sync) {
          void handleMvuBrowserSync(conversationId, data.mvu_browser_sync, data.message_id)
        }
      },
      onError(err, partialMessageId) {
        error.value = err
        isStreaming.value = false
        streamingReasoning.value = ''
        contractStage.value = ''
        abortController = null
        // 中断时如有 partial_message_id（已落库的不完整消息），替换 aiTempId 并补 [流式中断]
        if (partialMessageId) {
          const aiMsg = messages.value.find((m) => m.id === aiTempId)
          if (aiMsg) {
            aiMsg.id = partialMessageId
            aiMsg.content = (aiMsg.content || '') + '[流式中断]'
          }
        }
      },
      onMemoryRecall(memories) {
        convStore.setRecalledMemories(memories)
      },
      onRelationshipChange(data) {
        convStore.setRelationshipChange(data)
      },
      onMilestone(data) {
        convStore.setMilestone(data)
      },
      onAffinityUpdate(data) {
        convStore.setAffinityUpdate(data)
      },
      onWorldInfoActivated(data) {
        convStore.setActivatedWorldInfo(data.entries)
      },
    })
  }

  function continueMessage(conversationId: string, replyLength: string = 'medium') {
    const target = [...messages.value].reverse().find((message) => message.role === 'assistant')
    if (!target || isStreaming.value) return

    error.value = null
    isStreaming.value = true
    streamingContent.value = ''
    streamingReasoning.value = ''
    const baseContent = target.content || ''
    const baseReasoning = target.reasoning || ''
    const convStore = useConversationStore()

    abortController = chatApi.continueMessage(conversationId, replyLength, {
      onToken(token) {
        streamingContent.value += token
        target.content = baseContent + streamingContent.value
        target.display_content = null
      },
      onReasoning(delta) {
        streamingReasoning.value += delta
        target.reasoning = baseReasoning
          ? `${baseReasoning}\n\n${streamingReasoning.value}`
          : streamingReasoning.value
        target.reasoning_streaming = true
      },
      onContractStage(stage) {
        contractStage.value = stage === 'done' ? '' : stage
      },
      onDone(data) {
        isStreaming.value = false
        streamingContent.value = ''
        streamingReasoning.value = ''
        contractStage.value = ''
        abortController = null
        if (typeof data?.final_content === 'string') target.content = data.final_content
        if (typeof data?.final_display_content === 'string') {
          target.display_content = data.final_display_content
        }
        target.reasoning_streaming = false
        if (typeof data?.reasoning === 'string') {
          target.reasoning = data.reasoning
          target.reasoning_display = data.reasoning_display ?? data.reasoning
          target.reasoning_source = (data.reasoning_source as Message['reasoning_source']) ?? null
          target.reasoning_duration_ms = data.reasoning_duration_ms ?? null
          target.reasoning_auto_expand = !!data.reasoning_auto_expand
        }
        if (data?.reasoning_hidden === true) {
          target.reasoning_hidden = true
          target.reasoning_duration_ms = data.reasoning_duration_ms ?? 0
          target.reasoning_auto_expand = !!data.reasoning_auto_expand
        }
        if (data?.output_contract) target.output_contract = data.output_contract
        if (data?.variables !== undefined) {
          const idx = convStore.list.findIndex((conversation) => conversation.id === conversationId)
          if (idx !== -1) {
            convStore.list[idx] = {
              ...convStore.list[idx],
              variables: data.variables || {},
            }
          }
          setMvuStatData((data.variables as any)?.stat_data || {})
        }
        if (data?.mvu_browser_sync) {
          void handleMvuBrowserSync(conversationId, data.mvu_browser_sync, data.message_id)
        }
        if (data?.token_budget) tokenBudgetReport.value = data.token_budget
      },
      onError(err) {
        error.value = err
        isStreaming.value = false
        streamingReasoning.value = ''
        contractStage.value = ''
        abortController = null
      },
      onMemoryRecall(memories) { convStore.setRecalledMemories(memories) },
      onRelationshipChange(data) { convStore.setRelationshipChange(data) },
      onMilestone(data) { convStore.setMilestone(data) },
      onAffinityUpdate(data) { convStore.setAffinityUpdate(data) },
      onWorldInfoActivated(data) { convStore.setActivatedWorldInfo(data.entries) },
    })
  }

  function stopGeneration() {
    if (abortController) {
      abortController.abort()
      abortController = null
    }
    isStreaming.value = false
  }

  function clearMessages() {
    messages.value = []
    streamingContent.value = ''
    streamingReasoning.value = ''
    isStreaming.value = false
  }

  function startLiveWatch(conversationId: string) {
    stopLiveWatch()
    const convStore = useConversationStore()
    liveAbortController = new AbortController()

    chatApi.watchLive(conversationId, liveAbortController.signal, {
      onToken(token) {
        // 如果用户自己正在发消息，sendMessage 已在处理流式输出，此处的 live
        // 事件来自 Redis PubSub 广播的同一回复——跳过，避免创建重复消息。
        if (abortController) return

        if (!liveAiMsgId) {
          liveAiMsgId = 'live-' + Date.now()
          messages.value.push({
            id: liveAiMsgId,
            conversation_id: conversationId,
            role: 'assistant',
            content: '',
            created_at: new Date().toISOString(),
          })
        }
        isStreaming.value = true
        streamingContent.value += token
        const aiMsg = messages.value.find((m) => m.id === liveAiMsgId)
        if (aiMsg) aiMsg.content = streamingContent.value
      },
      // ADR-8：旁观流的思考同样只进思考字段。
      onReasoning(delta) {
        if (abortController) return
        if (!liveAiMsgId) return
        streamingReasoning.value += delta
        const aiMsg = messages.value.find((m) => m.id === liveAiMsgId)
        if (aiMsg) {
          aiMsg.reasoning = streamingReasoning.value
          aiMsg.reasoning_streaming = true
        }
      },
      onContractStage(stage) {
        if (abortController) return
        contractStage.value = stage === 'done' ? '' : stage
      },
      onDone(data) {
        // 如果用户自己正在发消息，不覆盖 state
        if (abortController) return
        isStreaming.value = false
        streamingContent.value = ''
        streamingReasoning.value = ''
        contractStage.value = ''
        // 用真 id 替换 liveAiMsgId 消息；final_content=prompt 真相版，
        // final_display_content=显示版（ADR-0003 双管线，MessageBubble 优先渲染）
        if (liveAiMsgId) {
          const aiMsg = messages.value.find((m) => m.id === liveAiMsgId)
          if (aiMsg) {
            if (data?.message_id) aiMsg.id = data.message_id
            if (typeof data?.final_content === 'string' && data.final_content.length > 0) {
              aiMsg.content = data.final_content
            }
            if (typeof data?.final_display_content === 'string') {
              aiMsg.display_content = data.final_display_content
            }
            if (data?.output_contract) {
              aiMsg.output_contract = data.output_contract
            }
            aiMsg.reasoning_streaming = false
            if (typeof data?.reasoning === 'string') {
              aiMsg.reasoning = data.reasoning
              aiMsg.reasoning_display = data.reasoning_display ?? data.reasoning
              aiMsg.reasoning_source = (data.reasoning_source as Message['reasoning_source']) ?? null
              aiMsg.reasoning_duration_ms = data.reasoning_duration_ms ?? null
              aiMsg.reasoning_auto_expand = !!data.reasoning_auto_expand
            }
            if (data?.reasoning_hidden === true) {
              aiMsg.reasoning_hidden = true
              aiMsg.reasoning_duration_ms = data.reasoning_duration_ms ?? 0
              aiMsg.reasoning_auto_expand = !!data.reasoning_auto_expand
            }
          }
        }
        if (data?.mvu_runtime_view) {
          mvuRuntimeView.value = data.mvu_runtime_view as import('../types').MvuRuntimeView
        }
        if (data?.token_budget) {
          tokenBudgetReport.value = data.token_budget
        }
        // ADR-0008c 阶段2：浏览器 MVU Host 结算（同 sendMessage 路径）
        if (data?.mvu_browser_sync) {
          void handleMvuBrowserSync(conversationId, data.mvu_browser_sync, data.message_id)
        }
        // ADR-0019：情绪随 message_done 到达
        if (data?.emotion) {
          convStore.setMood(data.emotion, data.emotion_intensity ?? 5)
        }
        liveAiMsgId = null
      },
      onMemoryRecall(memories) {
        convStore.setRecalledMemories(memories)
      },
      onError() {
        if (abortController) return
        isStreaming.value = false
        liveAiMsgId = null
      },
    })
  }

  function stopLiveWatch() {
    liveAiMsgId = null
    isStreaming.value = false
    streamingContent.value = ''
    streamingReasoning.value = ''
    if (liveAbortController) {
      liveAbortController.abort()
      liveAbortController = null
    }
  }

  return {
    messages,
    isStreaming,
    streamingContent,
    streamingReasoning,
    contractStage,
    error,
    mvuRuntimeView,
    tokenBudgetReport,
    hasMoreMessages,
    // ADR-0008d：卡 UI 停靠栏（MvuHostDock.vue 注册容器 / 据 mvuHostActive 显示）
    mvuHostActive,
    registerMvuHostContainer,
    // ADR-6：卡"注入输入框"中转（ChatInput.vue 消费）
    chatInputDraft,
    // ADR-6：卡 toastr 反馈中转（ChatMain.vue 用 naive-ui message 显示）
    pendingToast,
    fetchMessages,
    loadEarlierMessages,
    updateMessage,
    sendMessage,
    continueMessage,
    stopGeneration,
    clearMessages,
    startLiveWatch,
    stopLiveWatch,
  }
})
