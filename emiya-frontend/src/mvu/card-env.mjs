// 卡宿主环境 —— **唯一定义**（ADR-5 能力面统一 / ADR-6 co-location）。
//
// EMIYA 有两套卡运行时：
//   - **完整卡运行时**（mvu-host-entry）：vendored stack + 卡脚本 + MVU 结算引擎。跑 dock 卡 UI
//     与开场交互面板。
//   - **只读视图运行时**（mvu-view-entry）：只有 jQuery + 状态快照。跑每条消息的状态栏 HTML。
//
// 两者**唯一的差别**是「vendored 库多少」与「跑不跑卡脚本」。卡看到的 API 表面由本模块一次性装配，
// 差异只体现在注入的数据源（`mvu` 引擎 vs 只读快照）。历史上这套表面在 host bootstrap 与
// useHtmlIframeRender 的手搓 shim 里各写了一份，漂移出过「thin 路径 toastr undefined → 卡 catch
// 里二次抛错、整个 handler 崩」这类 bug；本模块存在的意义就是让那类漂移**结构上不可能**。

import { installTavernHelperApi } from './th-api.mjs'

/** 复刻后端 `_resolve_range`（mvu_host.py）：TavernHelper id/range → 0-based 序号数组。
 * `-1`=末条、`3`=单条、`0-5`=闭区间、负数从末尾算、`{{lastMessageId}}`→n-1。运行时本地切片用。 */
export function resolveChatRange(spec, n) {
  if (!(n > 0)) return []
  const toInt = (x) => (/^-?\d+$/.test(String(x).trim()) ? parseInt(x, 10) : NaN)
  const s = String(spec == null ? '-1' : spec).replace(/\{\{lastMessageId\}\}/g, String(n - 1)).trim()
  const norm = (i) => (i < 0 ? i + n : i)
  if (s.includes('-') && !s.startsWith('-')) { // 闭区间 a-b（partition on first '-'）
    const a = toInt(s.slice(0, s.indexOf('-'))), b = toInt(s.slice(s.indexOf('-') + 1))
    if (Number.isNaN(a) || Number.isNaN(b)) return []
    const lo0 = norm(a), hi0 = norm(b) // 同后端：clamp 用**原始** lo/hi（同时赋值，勿先改 lo 再算 hi）
    const lo = Math.max(0, Math.min(lo0, hi0)), hi = Math.min(n - 1, Math.max(lo0, hi0))
    const out = []; for (let i = lo; i <= hi; i++) out.push(i); return out
  }
  const i = toInt(s)
  if (Number.isNaN(i)) return []
  const j = norm(i)
  return (j >= 0 && j < n) ? [j] : []
}

/** 沙箱（allow-scripts 无 allow-same-origin）下 localStorage/sessionStorage 访问即抛 SecurityError。
 * 卡把它当**偏好存储**用：协议已接受、悬浮窗拖拽位置、面板折叠态…… ST 里这些是持久的，纯内存版
 * 会让用户每开一次会话就重过一遍协议门。故 localStorage 用父窗口回写做持久化（按卡隔离命名空间，
 * 见 chat store 的 saveCardStorage provider）；sessionStorage 保持纯内存（符合其语义）。 */
function installStorageShim(win, { initial = {}, onWrite } = {}) {
  const mk = (seed, persist) => {
    const m = new Map(Object.entries(seed || {}).map(([k, v]) => [String(k), String(v)]))
    const flush = () => { if (persist && onWrite) onWrite(Object.fromEntries(m)) }
    return {
      getItem: (k) => (m.has(String(k)) ? m.get(String(k)) : null),
      setItem: (k, v) => { m.set(String(k), String(v)); flush() },
      removeItem: (k) => { m.delete(String(k)); flush() },
      clear: () => { m.clear(); flush() },
      key: (i) => Array.from(m.keys())[i] ?? null,
      get length() { return m.size },
    }
  }
  for (const [name, persist] of [['localStorage', true], ['sessionStorage', false]]) {
    try {
      Object.defineProperty(win, name, { value: mk(persist ? initial : {}, persist), configurable: true })
    } catch { /* 抛了就用原生 */ }
  }
}

/** 卡驱动"写入对话"：有些卡（角色创建自动开场、选项式推进）靠**戳 ST 的发送 DOM**
 * （`#send_textarea` + `#send_but`/`#send_form`）把消息发出去。沙箱里没有 ST DOM → 卡报
 * "SillyTavern UI not found" → 退回剪贴板让用户手动粘贴。这里放一套**隐藏的等价发送 DOM**：
 *  - 设值 + 点发送 / 提交表单 / 回车 → `sendMessage` 能力 → EMIYA 真实聊天发送。
 *  - 只设值 + 派发 `input`（"填入提示词，请手动发送"流，如 WuWa 开启旅程）→ `setChatInput` 能力
 *    → 写进 EMIYA 真输入框（用户可见/可编辑/手动发），忠于卡的设计。
 * 元素 off-screen 且非 position:fixed，故不会被 ui-rects 上报当作卡 UI 矩形。
 * **仅在对话开启 dangerous 时装**：否则会遮蔽卡自身"UI not found → 剪贴板"降级，反而更糟。*/
function installChatSendDom(win, requestCap, onError) {
  const doc = win.document
  if (!doc || doc.getElementById('send_textarea')) return
  if (!doc.body) { win.setTimeout(() => installChatSendDom(win, requestCap, onError), 30); return }
  const fire = () => {
    const ta = doc.getElementById('send_textarea')
    const text = (ta && ta.value) || ''
    if (!String(text).trim()) return
    if (ta) ta.value = ''
    Promise.resolve(requestCap('sendMessage', { text })).catch(onError)
  }
  const form = doc.createElement('form')
  form.id = 'send_form'
  form.setAttribute('style', 'position:absolute;left:-9999px;top:0;width:1px;height:1px;overflow:hidden;opacity:0')
  const ta = doc.createElement('textarea')
  ta.id = 'send_textarea'
  const btn = doc.createElement('div') // ST 的 #send_but 是 <div>，不是 <button>
  btn.id = 'send_but'
  form.appendChild(ta)
  form.appendChild(btn)
  doc.body.appendChild(form)
  btn.addEventListener('click', (e) => { e.preventDefault(); fire() })
  form.addEventListener('submit', (e) => { e.preventDefault(); fire() })
  ta.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); fire() } })
  ta.addEventListener('input', () => {
    const v = ta.value
    if (String(v).trim()) Promise.resolve(requestCap('setChatInput', { text: v })).catch(onError)
  })
}

/**
 * 装配卡宿主环境。**两套运行时都只经这一个入口**。
 *
 * @param win           运行时 iframe 的 window
 * @param requestCap    (cap, args) => Promise —— 能力桥（父窗口按 mvu-capabilities 裁决）
 * @param mvu           变量源：{ getStatData(), setStatData(s), getMvuData() }
 * @param getReads      () => { chat, globalVars } —— 父窗口推的楼层/全局变量快照（同步读源）
 * @param dangerous     该对话是否开启危险能力 → 决定是否装假 ST 发送 DOM
 * @param storage       父窗口存的卡偏好快照（localStorage shim 的初值）
 * @param onWarn        非致命告警回收口（各运行时接自己的 logger）
 */
export function installCardEnv(win, {
  requestCap, mvu, getReads = () => ({}), dangerous = false, storage = {}, onWarn = () => {},
} = {}) {
  const cap = typeof requestCap === 'function' ? requestCap : () => Promise.reject(new Error('no bridge'))
  const reads = () => getReads() || {}

  installStorageShim(win, {
    initial: storage,
    onWrite: (data) => { Promise.resolve(cap('saveCardStorage', { data })).catch(() => {}) },
  })

  // ── 事件总线 + TavernHelper 事件 API ──
  const bus = new Map()
  win.__mvuBus = bus
  win.eventOn = (n, cb) => { (bus.get(n) || bus.set(n, []).get(n)).push(cb) }
  win.eventMakeLast = win.eventOn
  win.eventRemoveListener = (n, cb) => { const a = bus.get(n); if (a) { const i = a.indexOf(cb); if (i >= 0) a.splice(i, 1) } }
  win.eventEmit = async (n, ...a) => {
    for (const cb of (bus.get(n) || [])) { try { await cb(...a) } catch (e) { onWarn('事件监听抛错:', e) } }
  }

  // 载荷关键：真卡把整个 init（含 VARIABLE_UPDATE_ENDED 注册）gate 在 waitGlobalInitialized('Mvu') 后
  win.waitGlobalInitialized = (name, timeoutMs = 3000) => new Promise((resolve, reject) => {
    const t0 = Date.now()
    const check = () => {
      if (win[name] != null) return resolve(win[name])
      if (Date.now() - t0 > timeoutMs) return reject(new Error(name + ' not initialized'))
      win.setTimeout(check, 20)
    }
    check()
  })

  // ── SillyTavern flat-context ──
  const st = {
    chat: [{ mes: '', is_user: false, variables: { stat_data: {} } }],
    POPUP: { TYPE: {}, RESULT: {} },
    callGenericPopup: async () => null,
    saveChat: async () => {},
    getCurrentChatId: () => 'mvu-host',
    extensionSettings: {},
    saveSettingsDebounced: () => {},
    // 开场脚本常经 getContext() 调生成（角色创建的"自动填写"走 generateQuietPrompt）
    generateQuietPrompt: (p) => cap('generateRaw', { prompt: (p && p.quietPrompt) || p }),
    generate: (cfg) => cap('generate', cfg),
    sendSystemMessage: () => Promise.resolve(),
  }
  st.getContext = () => st
  win.SillyTavern = st
  win.getLastMessageId = () => Math.max(0, ((reads().chat || []).length || 1) - 1)
  if (typeof win.confirm !== 'function') win.confirm = () => false

  // ── 变量读（**同步**，ST 语义）──
  // 卡把 getVariables/getChatMessages 当同步本地读用（`getChatMessages(-1)[0]`、扫楼层循环）。
  // 异步过桥读会让卡拿到 Promise：`.length`/`?.[0]` 全错、循环终止条件失效 → 扫满全程且刷爆桥。
  win.getVariables = (args) => (args && args.type === 'global'
    ? (reads().globalVars || {})
    : { stat_data: mvu.getStatData() })
  win.getAllVariables = () => ({ stat_data: mvu.getStatData() })
  win.insertOrAssignVariables = (v) => { Object.assign(mvu.getStatData(), (v && v.stat_data) || v || {}); return Promise.resolve() }
  win.deleteVariable = (key) => {
    try { const sd = mvu.getStatData(); if (key != null && key in sd) delete sd[key] } catch { /* ignore */ }
    return Promise.resolve()
  }
  win.getChatMessages = (range) => {
    const chat = reads().chat || []
    return resolveChatRange(range, chat.length).map((i) => chat[i]).filter(Boolean)
  }

  // ── 经能力桥的宿主能力（父窗口按 local/read/dangerous 分层裁决）──
  win.getWorldbook = (book) => cap('getWorldbook', { book })
  win.generate = (cfg) => cap('generate', cfg)
  win.generateRaw = (cfg) => cap('generateRaw', cfg)
  win.setChatMessages = (msgs, opts) => cap('setChatMessages', { msgs, opts })
  win.createChatMessages = (msgs, opts) => cap('createChatMessages', { msgs, opts })
  win.deleteChatMessages = (ids, opts) => cap('deleteChatMessages', { ids, opts })
  win.sendMessage = (a) => cap('sendMessage', { text: typeof a === 'string' ? a : String((a && a.text) || '') })

  // 注：EMIYA 无对应物的宿主 API（世界书名/模型列表/注入提示词/音频/正则…）**不在这里装**，
  // 一律交给 th-api.mjs 按官方 @types 统一降级 —— 那是这类桩的唯一来源。曾经两边各装一份，
  // 漂移出过 `getCharWorldbookNames()` 在此返回 `[]`、却按 @types 应返回 `{primary, additional}`，
  // 且因本文件后装而**盖掉** th-api 里形状正确的版本 → 卡的 `charBooks.primary` 恒 undefined。

  // ── toastr → EMIYA 通知（naive-ui message）──
  // 卡所有反馈（"开场数据已就绪"/"请手动发送"/各种报错）都走 toastr。若吞掉，用户只会觉得"点了没反应"。
  //
  // 必须装成 **configurable:false**，否则会被卡自己的 toastr 桥接打死。卡（如 WuWa 开场面板）普遍写：
  //     const ST_WIN = window.parent || window || top;
  //     Object.defineProperty(window, "toastr", { configurable: true,
  //         get() { try { return ST_WIN.toastr } catch (e) { return undefined } }, set(v) {} });
  // 本意是"iframe 内没有 toastr，去父窗口（酒馆主界面）拿"。但卡代码经 rewriteParentToWindow 后
  // `ST_WIN === window`，这个 getter 读 `window.toastr` 就是读它自己 → 无限递归 → 栈溢出被它自己的
  // try/catch 吞掉 → toastr **恒为 undefined**，卡随后 `toastr.success(...)` 直接 TypeError，整个
  // click handler 崩在半路（开场"点了没反应"的真身）。
  // configurable:false 让卡那次 defineProperty 抛 TypeError、被它自己的 try/catch 吞掉，从而保留本实现；
  // 卡的桥接逻辑在 EMIYA 里本就是恒等的空操作，屏蔽掉正是对的。
  {
    const mk = (level) => (message) => {
      const text = String(message == null ? '' : message)
      if (text) Promise.resolve(cap('notify', { level, message: text })).catch(() => {})
    }
    const toastr = {
      success: mk('success'), error: mk('error'), info: mk('info'), warning: mk('warning'),
      clear: () => {}, remove: () => {}, options: {},
    }
    // 用 getter + 吞掉的 setter（而非 value+writable:false）：卡若在 **严格模式** 下写
    // `window.toastr = x`，只读数据属性会抛 TypeError 崩掉卡；而 setter 形态在两种模式下都静默忽略。
    try {
      Object.defineProperty(win, 'toastr', { get: () => toastr, set: () => {}, configurable: false })
    } catch { win.toastr = toastr }
  }

  // ── TavernHelper 完整表面（照官方 @types 的 137 个函数）──
  // 只填上面未装的空缺，让任何卡都不会撞"函数未定义"。**必须最后调**。
  win.TavernHelper = win.TavernHelper || {}
  installTavernHelperApi(win, { requestCap: cap })
  // 上面装的裸全局也镜像进 TavernHelper 命名空间（部分卡走命名空间调用）。
  for (const k of [
    'getVariables', 'getAllVariables', 'insertOrAssignVariables', 'deleteVariable', 'getChatMessages',
    'getWorldbook', 'generate', 'generateRaw', 'setChatMessages', 'createChatMessages', 'deleteChatMessages',
    'sendMessage', 'getLastMessageId',
  ]) {
    if (typeof win[k] === 'function') win.TavernHelper[k] = win[k]
  }
  win.TavernHelper.getContext = () => win.SillyTavern

  if (dangerous) installChatSendDom(win, cap, (e) => onWarn('卡发消息/注入输入框失败:', (e && e.message) || e))
}
