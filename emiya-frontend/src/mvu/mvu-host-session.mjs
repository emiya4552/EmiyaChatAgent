// MVU 卡运行时会话编排（ADR-0008c 阶段2b）：把 iframe 宿主 + 卡脚本抽取 + 控制器串起来。
// 上层（chat store / 组件）用法：
//   const sess = new MvuHostSession({ ... })
//   await sess.init(persona.card_data)                            // 建沙箱 iframe + 载卡脚本
//   const { stat_data } = await sess.applyTurn(mvu_browser_sync)   // 每回合喂原料拿结算态
//   sess.dispose()                                                // 切会话/卸载时
//
// 取 persona.card_data 交给调用方（decoupled + 可测）。runtimeFactory 可注入以便 Node 测编排。

import { createCardRuntime, RUNTIME_HOST } from './mvu-host-controller.mjs'
import { extractMvuScripts } from './card-scripts.mjs'

export class MvuHostSession {
  constructor({ runtimeFactory = createCardRuntime, includeUi = false, capabilityHandler, visible = false, hostContainer = null, dangerous = false, storage = {} } = {}) {
    this._runtimeFactory = runtimeFactory
    this._includeUi = includeUi // true 时也载 UI 脚本（浮动面板/手机终端）
    this._capabilityHandler = capabilityHandler // 卡能力请求裁决（缺省全拒）
    this._visible = visible // true 时 iframe 可见（停靠栏渲染卡 UI）
    this._hostContainer = hostContainer || undefined // 可见时的挂载容器（停靠栏）
    this._dangerous = dangerous // 对话是否开危险能力 → 决定运行时是否装假 ST 发送 DOM
    this._storage = storage || {} // 本卡已持久化的偏好 → 运行时 localStorage 初值
    this._host = null // { controller, iframe }
    this._loaded = false
  }

  get loaded() { return this._loaded }
  get iframe() { return this._host ? this._host.iframe : null }
  /** 卡脚本（含 kind）——交互面板运行时要用同一份把卡模块 co-locate 进来。init 成功后才有值。*/
  get scripts() { return this._scripts || [] }

  /** 建 iframe + 载卡脚本。cardData = persona.card_data（原始卡）。
   * 状态阶段只载 schema/logic/data；`includeUi` 时也载 UI 脚本。
   * 卡没有可跑脚本时返回 {ok:false}，不建 iframe。 */
  async init(cardData) {
    const { scripts, skipped } = extractMvuScripts(cardData, { includeUi: this._includeUi })
    if (!scripts.length) return { ok: false, reason: 'no MVU scripts', skipped }
    this._scripts = scripts
    this._host = this._runtimeFactory({
      mode: RUNTIME_HOST,
      capabilityHandler: this._capabilityHandler,
      visible: this._visible,
      ...(this._hostContainer ? { parent: this._hostContainer } : {}),
    })
    await this._host.controller.ready()
    await this._host.controller.loadCard(scripts, { dangerous: this._dangerous, storage: this._storage })
    this._loaded = true
    return { ok: true, scripts: scripts.map((s) => ({ name: s.name, kind: s.kind })), skipped }
  }

  /** 喂一回合原料（message_done.mvu_browser_sync）→ 结算后的 {stat_data, diag}。 */
  async applyTurn(sync) {
    if (!this._loaded) throw new Error('MVU 卡运行时未载入（先 init）')
    return this._host.controller.applyTurn(sync || {})
  }

  /** 把会话楼层快照推进运行时（供卡把 getChatMessages 当同步本地读，ST 语义）。建会话后 / 每回合调。 */
  setReads(chatMessages, globalVars) {
    if (this._host) this._host.controller.setReads(chatMessages, globalVars)
  }

  dispose() {
    if (this._host) { this._host.controller.dispose(); this._host = null }
    this._loaded = false
    this._scripts = []
  }
}
