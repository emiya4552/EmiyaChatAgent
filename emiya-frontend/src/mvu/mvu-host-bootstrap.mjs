// **完整卡运行时** —— 跑在沙箱 iframe 里的引导代码（ADR-0008b/c + ADR-5/6）。
//
// 职责：装 Vendored Stack（lodash/jQuery/jQuery-UI/zod/Font Awesome）→ 装薄 Mvu 结算层
// （mvu-runtime.mjs）→ 经 runtime-core 装卡环境 + 接能力桥 → 注入卡脚本 → 与父窗口通信：
// 父发一回合原料（mvu_browser_sync），本运行时解析+应用+派生，回传结算后的 stat_data。
//
// 卡环境（getVariables/toastr/TavernHelper/…）**不在本文件定义** —— 那是 card-env.mjs 的唯一职责，
// 视图运行时装的是同一套。本文件只管「完整运行时独有」的部分：vendored 库、卡脚本注入、
// MVU 结算、卡 UI 矩形上报。
//
// 安全：iframe 用 `sandbox="allow-scripts"`（不加 allow-same-origin）→ 不透明源，碰不到
// EMIYA 的 session/DOM。卡里抓 window.parent 拿到的是受限对象（故有 parent→window 重写）。

import { createThinMvu } from './mvu-runtime.mjs'
import { mvuLog } from './mvu-log.mjs'
import { createRuntimeCore, MVU_MSG } from './runtime-core.mjs'
import { prepareCardCode } from './card-code.mjs'

const _hlog = mvuLog.scope('Host')

export { MVU_MSG }

// ── Vendored Stack ─────────────────────────────────────────────────────
// lodash/jQuery/zod 打进本 bundle；jQuery-UI（classic，接 $.ui.mouse）与 Font Awesome（CSS+字体）
// 由 EMIYA **自托**在 `__mvuAssetBase` 下（父窗口注入的绝对 URL）。全链路无第三方 CDN——国内网络下
// jsdelivr 超时会让卡 UI 整体不可用（悬浮球无图标 → 点不到 → 飞讯打不开）。
function _assetUrl(name) {
  const base = String((typeof window !== 'undefined' && window.__mvuAssetBase) || '')
  return base ? base + name : name
}

/** 在 iframe 内以 classic <script src> 装外部脚本并等其就绪；失败不阻断（降级）。 */
function _loadClassicScript(win, src, label) {
  return new Promise((resolve) => {
    const el = win.document.createElement('script')
    el.src = src
    el.onload = () => { _hlog.debug('classic 脚本已装:', label); resolve(true) }
    el.onerror = () => { _hlog.warn(`${label} 加载失败，相关 UI 降级:`, src); resolve(false) }
    ;(win.document.head || win.document.documentElement).appendChild(el)
  })
}

/** 在 iframe 内装外部样式表并等其就绪；失败不阻断（图标降级为不可见）。 */
function _loadStylesheet(win, href, label) {
  return new Promise((resolve) => {
    const el = win.document.createElement('link')
    el.rel = 'stylesheet'
    el.href = href
    el.onload = () => { _hlog.debug('样式表已装:', label); resolve(true) }
    el.onerror = () => { _hlog.warn(`${label} 加载失败，相关图标不可见:`, href); resolve(false) }
    ;(win.document.head || win.document.documentElement).appendChild(el)
  })
}

export async function installVendoredStack(win = window) {
  _hlog.info('装载 Vendored Stack…')
  win._ = (await import('lodash')).default
  const jq = (await import('jquery')).default
  win.$ = win.jQuery = jq
  // 全局 jQuery 就位后再装 classic jQuery UI —— 让 $.ui.mouse + $.fn.draggable 挂到本 jQuery，
  // 卡的动态 import(jquery-ui) 与 $(x).draggable() 即命中；装不上则 draggable 类 UI 优雅降级。
  const [uiOk, faOk] = await Promise.all([
    _loadClassicScript(win, _assetUrl('jquery-ui.js'), 'jQuery UI'),
    _loadStylesheet(win, _assetUrl('fontawesome.css'), 'Font Awesome'),
  ])
  // zod 必须 **v4**（卡 schema 用 `z.prefault()` 等 v4 API；v3 会报 "prefault is not a function"、
  // 导致 registerMvuSchema 失败 → 开场面板"变量结构未检测到"）。package.json 里 pin ^4。
  const zmod = await import('zod')
  win.z = zmod.z || zmod.default || zmod
  _hlog.info('Vendored Stack: lodash✓ jQuery✓ zod✓'
    + ' jQueryUI' + (uiOk ? '✓' : '✗（draggable 类 UI 降级）')
    + ' FontAwesome' + (faOk ? '✓' : '✗（图标不可见）'),
    '| $.fn.draggable=', typeof (jq.fn && jq.fn.draggable), '$.ui.mouse=', !!(jq.ui && jq.ui.mouse))
}

/** 浏览器：把卡脚本注入沙箱文档。schema/data/logic/ui 都作为 classic IIFE 注入（避免顶层词法互撞）。
 * schema 脚本里的 `registerMvuSchema` 由薄 Mvu 层捕获（win.registerMvuSchema）。*/
export function makeLoadCardScripts(win = window) {
  const log = _hlog.scope('script')
  return async function loadCardScripts(scripts) {
    log.info('载入卡脚本', scripts.length, '个:', scripts.map((s) => `${s.name || '?'}(${s.kind})`).join(', '))
    for (const sc of scripts) {
      const name = sc.name || sc.kind
      // 关键：逐条在注入**前**打点。卡脚本若有语法错（走 window.onerror，try/catch 抓不到），
      // 紧挨着这条 debug 的 SyntaxError 即指认是这个脚本 → 直接定位 prepareCardCode 改坏了谁。
      log.debug('→ 注入', name, 'kind=', sc.kind, 'len=', ((sc && sc.code) || '').length)
      const el = win.document.createElement('script')
      el.textContent = `(function(){\n${prepareCardCode(sc)}\n})();\n//# sourceURL=mvu-card-${name}`
      try {
        win.document.body.appendChild(el)
      } catch (e) {
        log.error('脚本注入同步抛错', name, e)
      }
      await new Promise((r) => setTimeout(r, 20))
    }
    log.info('卡脚本载入完成')
    await new Promise((r) => setTimeout(r, 60)) // 等 $(async()=>{ await waitGlobalInitialized }) 注册完
  }
}

/** 覆盖式布局（ADR-0008d）：运行时铺满聊天区（透明、默认 pointer-events:none），卡 UI 的
 * `position:fixed` 浮层（悬浮球/面板/终端）就能像在 ST 整窗一样铺开、拖曳。为让"卡 UI 上可点、
 * 空白处穿透给聊天"，把**卡 UI 元素的矩形**上报父窗口；父窗口据此在鼠标落到卡 UI 上时才把
 * iframe 切成可点（见 MvuHostDock.vue）。pe:auto 时鼠标事件进 iframe、父窗口收不到，故此处再把
 * 指针位置回传，父窗口才知道何时鼠标离开卡 UI、该切回穿透。 */
function startUiOverlayReporter(win, post) {
  const collectRects = () => {
    const out = []
    const body = win.document.body
    for (const el of (body ? body.children : [])) {
      let cs
      try { cs = win.getComputedStyle(el) } catch { continue }
      if (cs.position !== 'fixed' || cs.display === 'none' || cs.visibility === 'hidden') continue
      if (cs.pointerEvents === 'none' || Number(cs.opacity) === 0) continue
      const r = el.getBoundingClientRect()
      if (r.width < 2 || r.height < 2) continue
      out.push({ x: r.left, y: r.top, w: r.width, h: r.height })
    }
    return out
  }
  let last = ''
  const report = () => {
    const rects = collectRects()
    const sig = JSON.stringify(rects)
    if (sig !== last) { last = sig; post({ __mvu: MVU_MSG, type: 'ui-rects', rects }) }
  }
  let scheduled = false
  const schedule = () => {
    if (scheduled) return
    scheduled = true
    win.requestAnimationFrame(() => { scheduled = false; report() })
  }
  try {
    new win.MutationObserver(schedule).observe(win.document.documentElement, {
      childList: true, subtree: true, attributes: true,
      attributeFilter: ['style', 'class', 'hidden'],
    })
  } catch (e) { _hlog.warn('ui-rects observer 失败:', e) }
  win.setInterval(schedule, 400) // 兜底：拖拽 transform 变化 MutationObserver 常漏
  win.addEventListener('pointermove',
    (e) => post({ __mvu: MVU_MSG, type: 'host-pointer', x: e.clientX, y: e.clientY }), true)
  schedule()
}

/** 一回合结算（父发 `apply` → 回 `settled`/`error`）。纯逻辑，Node 可测。 */
export function createTurnHandler(Mvu, post) {
  const log = _hlog.scope('apply')
  return async function handleApply(data) {
    try {
      if (data.base_stat) Mvu.setStatData(structuredClone(data.base_stat))
      log.info('入: raw_reply=', (data.raw_reply || '').length, '字',
        'tool_calls=', (data.tool_calls || []).length, 'double_ai_ops=', (data.double_ai_ops || []).length)
      const r = await Mvu.processTurn({
        raw_reply: data.raw_reply || '',
        tool_calls: data.tool_calls || [],
        double_ai_ops: data.double_ai_ops || [], // double_ai 策略下变量更新的主来源
        constraints: data.constraints || {},
      })
      log.info('出: applied=', (r.diag && r.diag.applied),
        'stat_data 顶层键=', Object.keys((r.stat_data && r.stat_data.stat_data) || r.stat_data || {}))
      post({ __mvu: MVU_MSG, id: data.id, type: 'settled', stat_data: r.stat_data, diag: r.diag })
    } catch (e) {
      log.error('applyTurn 抛错:', e)
      post({ __mvu: MVU_MSG, id: data.id, type: 'error', error: String((e && e.stack) || e) })
    }
  }
}

/** 浏览器入口：在沙箱 iframe 文档里调用。装 Vendored Stack → 装薄 Mvu → 接 runtime-core → 通知父 ready。 */
export async function bootMvuHost(win = window) {
  _hlog.info('bootMvuHost 开始')
  try {
    await installVendoredStack(win)
    // eventEmit 走**延迟查找**：事件总线由 installCardEnv 在 `load` 时装，晚于本处的 boot。
    const { Mvu, registerMvuSchema } = createThinMvu({
      eventEmit: (...a) => (typeof win.eventEmit === 'function' ? win.eventEmit(...a) : undefined),
    })
    win.Mvu = Mvu
    win.registerMvuSchema = registerMvuSchema
    const core = createRuntimeCore(win, { mvu: Mvu, log: _hlog, onLoad: makeLoadCardScripts(win) })
    const handleApply = createTurnHandler(Mvu, core.post)
    win.addEventListener('message', (ev) => {
      const d = ev.data
      if (d && d.__mvu === MVU_MSG && d.type === 'apply') void handleApply(d)
    })
    startUiOverlayReporter(win, core.post) // 覆盖式布局:上报卡 UI 矩形 + 指针，供父窗口做穿透编排
    core.post({ __mvu: MVU_MSG, type: 'ready' })
    _hlog.info('Host ready，已通知父窗口')
  } catch (e) {
    _hlog.error('bootMvuHost 失败:', e)
    throw e
  }
}
