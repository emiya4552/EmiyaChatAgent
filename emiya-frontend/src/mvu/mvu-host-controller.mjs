// 卡运行时的**父窗口控制器**（ADR-0008b/c + ADR-5/6）——管理沙箱 iframe 生命周期 + postMessage
// 协议：载卡脚本、每回合喂 mvu_browser_sync 拿回结算 stat_data、把消息级卡 HTML 推进去渲染。
//
// 完整卡运行时与只读视图运行时**共用本控制器**（只差载哪个 bundle）——父窗口侧因此也只有一份
// plumbing，不存在"两条路各写一遍"的漂移。
//
// 与 iframe/DOM 解耦：`MvuHostController` 只依赖注入的 `send`；父窗口收到运行时消息时调
// `onMessage(data)`。correlation-by-id 逻辑 Node 可测。浏览器工厂 `createCardRuntime` 负责建 iframe。

export const MVU_MSG = 1

/** 运行时模式：`host` = 完整卡运行时（vendored stack + 卡脚本 + MVU 结算）；
 * `view` = 只读视图运行时（jQuery + 状态快照，用于每条消息的状态栏）。*/
export const RUNTIME_HOST = 'host'
export const RUNTIME_VIEW = 'view'

/** 运行时资产的绝对 URL 前缀（见 vite.config 的 mvuRuntimePlugin）。
 * 必须是**绝对**的：沙箱 iframe 是不透明源，相对路径不可靠。*/
export function runtimeAssetBase() {
  const base = (typeof import.meta.env !== 'undefined' && import.meta.env.BASE_URL) || '/'
  const href = (typeof location !== 'undefined' && location.href) || 'http://localhost/'
  return new URL(base + 'mvu-runtime/', href).href
}

export class MvuHostController {
  constructor({ send, capabilityHandler } = {}) {
    this._send = send
    this._pending = new Map() // apply id -> {resolve, reject}
    this._nextId = 1
    this._loadWaiters = []
    this._ready = new Promise((res, rej) => { this._readyResolve = res; this._readyReject = rej })
    this._ready.catch(() => {}) // 避免未处理 rejection 噪声（真正的错误由 ready() 的调用方处理）
    // 处理运行时主动发起的能力请求（cap）。async (cap, args) => result；throw = 拒绝。
    // 缺省 handler 拒绝一切（安全默认）。上层应注入按 resolveCapability + 后端端点的实现。
    this._capabilityHandler = capabilityHandler || (async (cap) => { throw new Error(`capability denied: ${cap}`) })
  }

  /** 等运行时 boot 完成（收到 'ready'）。*/
  ready() { return this._ready }

  /** 运行时装配彻底失败（bundle 加载出错 / boot 抛错）：拒掉 ready + 所有挂起，避免上层永远等。*/
  fail(err) {
    const e = err instanceof Error ? err : new Error(String(err))
    this._readyReject(e)
    for (const p of this._pending.values()) p.reject(e)
    this._pending.clear()
    this._loadWaiters.forEach((w) => w.reject(e))
    this._loadWaiters = []
  }

  /** 父窗口 message 事件转发进来。*/
  onMessage(data) {
    if (!data || data.__mvu !== MVU_MSG) return
    switch (data.type) {
      case 'ready':
        this._readyResolve()
        break
      case 'boot-failed':
        this.fail(new Error(data.error || 'runtime boot failed'))
        break
      case 'loaded': {
        const w = this._loadWaiters.shift()
        if (w) (data.ok ? w.resolve(true) : w.reject(new Error(data.error || 'load failed')))
        break
      }
      case 'settled': {
        const p = this._pending.get(data.id)
        if (p) { this._pending.delete(data.id); p.resolve({ stat_data: data.stat_data, diag: data.diag }) }
        break
      }
      case 'error': {
        const p = this._pending.get(data.id)
        if (p) { this._pending.delete(data.id); p.reject(new Error(data.error || 'apply failed')) }
        break
      }
      case 'cap': {
        // 运行时发起能力请求：交给 handler 裁决，回 cap-result。
        Promise.resolve()
          .then(() => this._capabilityHandler(data.cap, data.args))
          .then((result) => this._send({ __mvu: MVU_MSG, type: 'cap-result', id: data.id, ok: true, result }))
          .catch((e) => this._send({ __mvu: MVU_MSG, type: 'cap-result', id: data.id, ok: false, error: String((e && e.message) || e) }))
        break
      }
    }
  }

  /** 装配卡环境（+ 完整运行时下注入卡脚本）。resolve 于运行时回 'loaded'。
   * `dangerous`：该对话是否开启危险能力——决定运行时是否装假 ST 发送 DOM（卡驱动写入对话）。
   * 视图运行时传空 scripts 即可（它只用 dangerous 装环境）。*/
  async loadCard(scripts, { dangerous = false, storage = {} } = {}) {
    await this._ready
    const p = new Promise((resolve, reject) => this._loadWaiters.push({ resolve, reject }))
    this._send({ __mvu: MVU_MSG, type: 'load', scripts: scripts || [], dangerous, storage })
    return p
  }

  /** 喂一回合原料（来自 message_done.mvu_browser_sync）→ resolve 结算后的 {stat_data, diag}。*/
  applyTurn({ base_stat, raw_reply = '', tool_calls = [], double_ai_ops = [], constraints = {} } = {}) {
    const id = String(this._nextId++)
    const p = new Promise((resolve, reject) => this._pending.set(id, { resolve, reject }))
    // double_ai_ops 必须一起传：double_ai 策略下正文无 <UpdateVariable>、tool_calls 空，
    // 变量更新全在 double_ai_ops 里，丢了运行时就空跑（ADR-0008b/c 断点修复）。
    this._send({ __mvu: MVU_MSG, id, type: 'apply', base_stat, raw_reply, tool_calls, double_ai_ops, constraints })
    return p
  }

  /** postMessage 走结构化克隆，而 **Vue 的 reactive() 返回 Proxy，克隆会抛 DataCloneError**
   * （stat_data / 楼层快照常直接来自 pinia store）。跨桥前统一转成纯数据。*/
  _plain(v) {
    try { return structuredClone(v) } catch { /* Proxy / 不可克隆值 → 退回 JSON 归一 */ }
    try { return JSON.parse(JSON.stringify(v)) } catch { return null }
  }

  /** 把会话楼层快照推给运行时，供卡**同步读** getChatMessages（ST 语义）。fire-and-forget，无 ack。
   * 卡把 getChatMessages/getVariables 当同步本地读用；异步过桥读会破坏其控制流并刷爆桥，故父窗口
   * 建会话时 + 每回合把楼层快照推入运行时，运行时本地同步切片。*/
  setReads(chatMessages, globalVars) {
    this._send({
      __mvu: MVU_MSG, type: 'reads',
      chat_messages: this._plain(chatMessages) || [], global_vars: this._plain(globalVars) || {},
    })
  }

  /** 把当前结算态 stat_data 推给运行时（视图运行时的变量源；每回合刷新使状态栏跟着变）。*/
  setStat(statData) {
    this._send({ __mvu: MVU_MSG, type: 'stat', stat_data: this._plain(statData) || {} })
  }

  /** 把消息级卡 HTML（状态栏 / 开场角色创建面板）推给运行时渲进其文档。fire-and-forget。
   * **须在 loadCard resolve（'loaded'）后调** —— 面板的 detectEnvironment 一次性跑，卡模块必须先就绪。*/
  renderUiHtml(html) {
    this._send({ __mvu: MVU_MSG, type: 'render-ui-html', html: String(html || '') })
  }

  /** 拒掉所有挂起（iframe 销毁时调）。*/
  dispose() {
    for (const p of this._pending.values()) p.reject(new Error('MVU 卡运行时已销毁'))
    this._pending.clear()
    this._loadWaiters.forEach((w) => w.reject(new Error('MVU 卡运行时已销毁')))
    this._loadWaiters = []
  }
}

/** 运行时 iframe 的 srcdoc —— 只有几百字节：一条资产基址 + 一个 classic `<script src>`。
 * bundle 本体走 HTTP（浏览器缓存，N 个 iframe 只下载/编译一次），不再内联进每张 srcdoc。 */
export function buildRuntimeDoc(mode, assetBase) {
  const src = JSON.stringify(assetBase + (mode === RUNTIME_VIEW ? 'view.js' : 'host.js'))
  const base = JSON.stringify(assetBase)
  return '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>MVU 卡运行时</title>'
    // 覆盖式布局：html/body 透明 + 无边距，让 iframe 铺满聊天区时能看穿到底下的聊天；
    // 卡 UI 的 position:fixed 浮层照常显示，空白处透明。
    + '<style>html,body{margin:0;padding:0;background:transparent!important}'
    + '*,*::before,*::after{box-sizing:border-box}'
    + "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Noto Sans SC',sans-serif;"
    + 'max-width:100%;overflow-x:hidden}</style>'
    + `<script>window.__mvuAssetBase=${base}</script>`
    + `<script src=${src}></script></head><body></body></html>`
}

/**
 * 浏览器：建一个不透明源沙箱 iframe 装卡运行时，返回接好线的 controller。
 *
 * 不透明源（`sandbox="allow-scripts"` 无 allow-same-origin）保证卡代码碰不到 EMIYA 的
 * localStorage(JWT)/cookie/DOM。运行时代码经 classic `<script src>` 从自身 origin 载入——
 * classic 脚本不走 CORS，故不透明源也能加载（已 MCP 实测）。
 *
 * @param mode     'host'（完整卡运行时）| 'view'（只读视图运行时）
 * @param sandbox  缺省 'allow-scripts'。交互面板另加 allow-modals（卡大量用 confirm/prompt 做交互，
 *                 缺它则被浏览器忽略、返回 undefined → 按钮"点了没反应"）与 allow-popups（开外链教程）。
 * @param visible  停靠栏渲染卡 UI：iframe 填满容器、透明、默认 pointer-events:none。
 * @param inline   摆进消息气泡：宽 100%，高度随运行时上报的 ui-height 自适应。
 * @param parent   挂载点。**iframe 一旦创建不可移动**（移动会重载），故须先备好容器再建。
 */
export function createCardRuntime({
  mode = RUNTIME_HOST, sandbox = 'allow-scripts', parent = document.body,
  capabilityHandler, visible = false, inline = false,
} = {}) {
  const iframe = document.createElement('iframe')
  iframe.setAttribute('sandbox', sandbox)
  iframe.style.border = '0'
  iframe.style.background = 'transparent'
  iframe.setAttribute('allowtransparency', 'true')
  if (inline) {
    iframe.style.width = '100%'
    iframe.style.height = '400px' // 骨架高度，收到 ui-height 后覆盖
    iframe.style.display = 'block'
    iframe.style.borderRadius = '8px'
  } else if (visible) {
    // 覆盖式布局：填满容器、默认 pointer-events:none（空白处穿透给聊天）；MvuHostDock 按运行时
    // 上报的卡 UI 矩形动态切成 auto 让卡 UI 可点/可拖。
    iframe.style.width = '100%'
    iframe.style.height = '100%'
    iframe.style.display = 'block'
    iframe.style.pointerEvents = 'none'
  } else {
    iframe.style.display = 'none' // 无头（只做状态结算）
  }

  const controller = new MvuHostController({
    send: (m) => iframe.contentWindow && iframe.contentWindow.postMessage(m, '*'),
    capabilityHandler,
  })

  const onMsg = (ev) => {
    if (!ev.source || ev.source !== iframe.contentWindow) return
    const d = ev.data
    if (inline && d && d.__mvu === MVU_MSG && d.type === 'ui-height') {
      const h = Number(d.height) || 0
      if (h > 0) iframe.style.height = `${h + 4}px` // +4 避免轻微滚动条
      return
    }
    controller.onMessage(d)
  }
  window.addEventListener('message', onMsg)

  const origDispose = controller.dispose.bind(controller)
  controller.dispose = () => {
    window.removeEventListener('message', onMsg)
    iframe.remove()
    origDispose()
  }

  parent.appendChild(iframe)
  iframe.srcdoc = buildRuntimeDoc(mode, runtimeAssetBase())

  return { controller, iframe }
}
