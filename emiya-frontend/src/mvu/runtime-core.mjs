// 卡运行时的**公共骨架** —— 能力桥 + 父窗口消息协议 + 卡环境装配。
// 完整卡运行时（mvu-host-bootstrap）与只读视图运行时（mvu-view-entry）都从这里起步，
// 二者只在「vendored 库多少」「跑不跑卡脚本」上分叉。

import { installCardEnv } from './card-env.mjs'
import { renderCardHtml } from './card-code.mjs'
import { mvuLog } from './mvu-log.mjs'

export const MVU_MSG = 1

/** 能力桥通道：运行时 →父 发起 `cap` 请求，父回 `cap-result` 时按 id 配对 resolve/reject。 */
export function createCapChannel(post, log = mvuLog) {
  const pending = new Map()
  let nextId = 1
  return {
    requestCap(cap, args) {
      const id = 'c' + (nextId++)
      const p = new Promise((resolve, reject) => pending.set(id, { resolve, reject }))
      post({ __mvu: MVU_MSG, type: 'cap', id, cap, args })
      return p
    },
    /** 处理 cap-result；命中返回 true。 */
    handleMessage(d) {
      if (!d || d.__mvu !== MVU_MSG || d.type !== 'cap-result') return false
      const p = pending.get(d.id)
      if (!p) return true
      pending.delete(d.id)
      log.debug('能力结果 ←', d.id, d.ok ? 'allow' : 'deny/err:' + (d.error || ''))
      d.ok ? p.resolve(d.result) : p.reject(new Error(d.error || 'cap denied'))
      return true
    },
  }
}

/**
 * 装起一个卡运行时的公共部分，返回 `{ requestCap, handleMessage, reads, post }`。
 *
 * 协议（父 ↔ 运行时）——两套运行时**完全一致**：
 *   运行时→父：`ready` / `loaded` / `cap` / `ui-height`（+ 完整运行时的 `settled`/`error`/`ui-rects`/`host-pointer`）
 *   父→运行时：`load`（带 dangerous，两套都用它触发卡环境装配）/ `reads` / `stat` /
 *              `render-ui-html` / `cap-result`（+ 完整运行时的 `apply`）
 *
 * @param onLoad 完整运行时用来注入卡脚本；视图运行时不传。抛错 → 回 `loaded{ok:false}`。
 */
export function createRuntimeCore(win, { mvu, onLoad, log = mvuLog } = {}) {
  const post = (m) => win.parent.postMessage(m, '*')
  const cap = createCapChannel(post, log)
  const readsState = { chat: [], globalVars: {} }
  let envInstalled = false

  const handleMessage = async (d) => {
    if (!d || d.__mvu !== MVU_MSG) return
    if (cap.handleMessage(d)) return
    switch (d.type) {
      case 'load':
        try {
          // 卡环境在 load 时装（而非 boot）：`dangerous` 随 load 到达，决定是否装假 ST 发送 DOM。
          if (!envInstalled) {
            installCardEnv(win, {
              requestCap: cap.requestCap,
              mvu,
              getReads: () => readsState,
              dangerous: !!d.dangerous,
              storage: d.storage || {},
              onWarn: (...a) => log.warn(...a),
            })
            envInstalled = true
          }
          if (onLoad) await onLoad(d.scripts || [])
          post({ __mvu: MVU_MSG, type: 'loaded', ok: true })
        } catch (e) {
          log.error('卡运行时装配失败:', e)
          post({ __mvu: MVU_MSG, type: 'loaded', ok: false, error: String((e && e.message) || e) })
        }
        return
      case 'reads':
        // 父窗口推的楼层/全局变量快照 → 卡的**同步**读源（ST 语义，见 card-env.getChatMessages）。
        if (Array.isArray(d.chat_messages)) readsState.chat = d.chat_messages
        if (d.global_vars && typeof d.global_vars === 'object') readsState.globalVars = d.global_vars
        return
      case 'stat':
        // 父窗口推的结算后 stat_data（视图运行时的变量源；完整运行时由 applyTurn 自己算）。
        if (d.stat_data && typeof d.stat_data === 'object') mvu.setStatData(d.stat_data)
        return
      case 'render-ui-html':
        try {
          renderCardHtml(win, d.html || '', (h) => post({ __mvu: MVU_MSG, type: 'ui-height', height: h }))
        } catch (e) { log.warn('render-ui-html 失败:', e) }
        return
    }
  }

  win.addEventListener('message', (ev) => { void handleMessage(ev.data) })
  // 兜底：卡 UI 的未捕获错误统一挂 [MVU] 前缀，便于在 Console 里归因到卡运行时。
  win.addEventListener('error', (e) => log.warn('运行时未捕获错误:', e.message, '@', e.filename + ':' + e.lineno))

  return { requestCap: cap.requestCap, handleMessage, reads: readsState, post }
}

/** 只读视图运行时的变量源：父窗口推来的 stat_data 快照，接口与薄 Mvu 一致（活绑定）。
 * 卡的状态栏 HTML 读 `getVariables().stat_data` / `Mvu.getMvuData().stat_data` 画当前态；
 * 父窗口每回合推新快照，状态栏随之更新。写入不回传（只读语义）。 */
export function createSnapshotMvu(initial = {}) {
  let statData = initial && typeof initial === 'object' ? initial : {}
  return {
    events: { VARIABLE_UPDATE_STARTED: 'mvu:variable_update_started', VARIABLE_UPDATE_ENDED: 'mvu:variable_update_ended' },
    getStatData: () => statData,
    setStatData: (s) => { statData = s || {} },
    getMvuData: () => ({
      get stat_data() { return statData },
      set stat_data(v) { if (v) statData = v },
    }),
    replaceMvuData: (d) => { if (d && d.stat_data) statData = d.stat_data; return d },
    getSchema: () => null,
  }
}
