// 把 markdown 渲染输出里的 `<div class="th-html-render" data-content="base64">` 占位元素替换为
// iframe，让 LLM / 卡输出的整页 HTML 在隔离沙箱里跑（CSS 渐变、图标、外链字体等都能用）。
//
// 详见 ADR-0012「LLM 前端美化代码块的 iframe 渲染」、ADR-5（能力面统一）、ADR-6（卡脚本 co-location）。
//
// 流程：
//   markdown.ts::renderer.code  →  <div.th-html-render data-content="b64">
//   DOMPurify  →  保留（div + class + data-* 默认在白名单）
//   v-html  →  挂到 DOM
//   StreamingText（非流式期）→ nextTick → mountHtmlIframes(rootEl)
//
// 三条渲染路径（按 HTML 实际用到什么选，见 card-code.mjs 的两个判定函数）：
//   1. **完整卡运行时**：HTML 要够宿主窗口 / 驱动对话（开场角色创建、选项式推进面板）。卡的
//      schema/logic/飞讯脚本与面板 co-located 在同一 window，面板的 `detectEnvironment`
//      （`checkGlobal(ST_WIN[...])` / `checkDom(...)`）才检得到兄弟模块（ADR-6）。
//   2. **只读视图运行时**：HTML 只读变量画状态栏。同一套卡 API 表面（card-env.mjs），但只带 jQuery
//      + 状态快照，不跑卡脚本 —— 每条消息一份也不重。
//   3. **普通沙箱 iframe**：纯 HTML/CSS 的 LLM 美化代码块，不注入任何卡环境。

import {
  createCardRuntime, RUNTIME_HOST, RUNTIME_VIEW,
  type MvuHostController, type RuntimeMode,
} from '../mvu/mvu-host-controller.mjs'
import { needsCardRuntime, needsCardEnv, rewriteParentToWindow } from '../mvu/card-code.mjs'
import type { MvuScript } from '../mvu/card-scripts.mjs'

type CardScript = MvuScript
type CapabilityHandler = (cap: string, args: unknown) => Promise<unknown>

// ── 当前会话状态（chat store 推入）────────────────────────────────────────────
let _statData: Record<string, unknown> = {}
let _readsChat: unknown[] = []
let _capabilityHandler: CapabilityHandler | null = null
let _dangerous = false
// null = 卡脚本尚未确定（fetchPersonaDetail 在途）；[] = 确定不是 MVU 卡；[...] = 就绪。
// 需要完整运行时的 HTML 在 null 期间挂起，等 setMvuCardScripts 冲刷。
let _cardScripts: CardScript[] | null = null
let _cardStorage: Record<string, string> = {}

type MountedRuntime = { controller: MvuHostController; iframe: HTMLIFrameElement }
const _runtimes: MountedRuntime[] = []
const _pending: HTMLDivElement[] = []

/** chat store 在变量更新（后端 data.variables 或浏览器运行时结算）后调：喂给状态栏 HTML 显示。
 * 已挂载的运行时会即时收到新快照 → 状态栏跟着变，无需重渲染消息。*/
export function setMvuStatData(d: Record<string, unknown> | null | undefined): void {
  _statData = d || {}
  for (const r of _runtimes) { try { r.controller.setStat(_statData) } catch { /* iframe 可能正在销毁 */ } }
}

/** chat store 开会话时设置：消息内卡 UI 的发送/生成经**这个** handler（与 Host 会话同一个）。
 * dangerous 决定运行时是否装假 `#send_textarea` 发送 DOM（关时不装 → 保留卡的
 * "UI not found → 剪贴板" 降级）。*/
export function setMvuCapabilityHandler(handler: CapabilityHandler | null, dangerous = false): void {
  _capabilityHandler = handler
  _dangerous = !!dangerous
}

/** chat store 定下本会话的卡脚本后调：`[]` 表示非 MVU 卡。有挂起的面板则立即冲刷挂载。
 * 冲刷必须**重走一遍路由判定**（`_mountByRoute`）——曾经这里无条件挂完整卡运行时，
 * 于是非 MVU 卡里含 `window.parent` 的普通 LLM HTML 也被拉起一整套卡栈。*/
export function setMvuCardScripts(scripts: CardScript[] | null | undefined): void {
  _cardScripts = Array.isArray(scripts) ? scripts : []
  if (!_pending.length) return
  for (const ph of _pending.splice(0)) {
    const html = _base64ToUtf8(ph.getAttribute('data-content') || '')
    if (html) _mountByRoute(ph, html)
  }
}

/** chat store 开会话时调：本卡已持久化的偏好（协议已接受 / 浮窗位置…），作为运行时 localStorage 的初值。*/
export function setMvuCardStorage(storage: Record<string, string> | null | undefined): void {
  _cardStorage = storage || {}
}

/** chat store 建卡会话失败时调：把挂起的面板显式落成错误框。
 * 不静默降级成弱环境——那只会得到"看着在跑、能力却缺"的假象。*/
export function failMvuCardScripts(error: unknown): void {
  _cardScripts = []
  for (const ph of _pending.splice(0)) _showRuntimeError(ph, error)
}

/** chat store 推楼层快照（_pushMvuReads）：供运行时里卡的同步 getChatMessages 读。*/
export function setMvuReads(chat: unknown[] | null | undefined): void {
  _readsChat = Array.isArray(chat) ? chat : []
  for (const r of _runtimes) { try { r.controller.setReads(_readsChat, {}) } catch { /* ignore */ } }
}

/** 切会话 / 卸载：拆掉所有消息级运行时。chat store 在 disposeMvuSession 调。*/
export function disposeMvuMessageRuntimes(): void {
  for (const r of _runtimes.splice(0)) { try { r.controller.dispose() } catch { /* ignore */ } }
  _pending.splice(0)
  _cardScripts = null
  _cardStorage = {}
}

/** 回收已脱离文档的运行时 iframe（消息列表重渲染 / 加载更早消息会换掉占位元素）。
 * 不回收的话每次重渲染都留一份跑着卡脚本的 iframe → 内存与 postMessage 双泄漏。*/
function _pruneDetachedRuntimes(): void {
  for (let i = _runtimes.length - 1; i >= 0; i--) {
    if (!_runtimes[i].iframe.isConnected) {
      try { _runtimes[i].controller.dispose() } catch { /* ignore */ }
      _runtimes.splice(i, 1)
    }
  }
}

function _base64ToUtf8(b64: string): string {
  try {
    return new TextDecoder().decode(Uint8Array.from(atob(b64), (c) => c.charCodeAt(0)))
  } catch {
    try { return atob(b64) } catch { return '' }
  }
}

// ── 卡运行时挂载（完整 / 只读视图，共用同一条时序）─────────────────────────────
// ready → loadCard（装卡环境，完整运行时另注入卡脚本）→ setReads/setStat → renderUiHtml。
// 保证卡模块先于面板 detectEnvironment 就绪。
function _mountRuntime(ph: HTMLDivElement, html: string, mode: RuntimeMode, scripts: CardScript[]): void {
  ph.setAttribute('data-th-mounted', '1')
  ph.replaceChildren()
  const runtime = createCardRuntime({
    mode,
    parent: ph,
    inline: true,
    // allow-modals：卡面板大量用 confirm()/prompt()/alert() 做交互（自动填写 / 开启旅程的确认弹窗）。
    // 缺它则被浏览器忽略、返回 undefined → 面板逻辑中途断掉、按钮"点了没反应"。
    // allow-popups：面板开外链（使用教程等）。两者都不授予同源，不透明源隔离 / JWT 保护不变。
    sandbox: mode === RUNTIME_HOST ? 'allow-scripts allow-modals allow-popups' : 'allow-scripts allow-popups',
    capabilityHandler: _capabilityHandler
      ? (cap: string, args: unknown) => (_capabilityHandler as CapabilityHandler)(cap, args)
      : undefined,
  }) as MountedRuntime
  _runtimes.push(runtime)
  void (async () => {
    try {
      await runtime.controller.ready()
      await runtime.controller.loadCard(scripts, { dangerous: _dangerous, storage: _cardStorage })
      runtime.controller.setReads(_readsChat, {})
      runtime.controller.setStat(_statData)
      runtime.controller.renderUiHtml(html)
    } catch (e) {
      // **不降级**：这条消息的 HTML 依赖卡环境，换个更弱的环境跑只会得到"看着在跑、能力却缺"的
      // 假象（历史上正是这条降级路径产生了 toastr undefined 一类的隐性故障）。直接显示错误。
      console.error('[MVU] 卡运行时挂载失败:', e)
      const i = _runtimes.indexOf(runtime)
      if (i >= 0) _runtimes.splice(i, 1)
      try { runtime.controller.dispose() } catch { /* ignore */ }
      _showRuntimeError(ph, e)
    }
  })()
}

function _mountCardRuntime(ph: HTMLDivElement, html: string): void {
  _mountRuntime(ph, html, RUNTIME_HOST, _cardScripts || [])
}

function _showRuntimeError(ph: HTMLDivElement, e: unknown): void {
  ph.setAttribute('data-th-mounted', '1')
  const box = document.createElement('div')
  box.setAttribute('style', 'padding:12px 14px;border:1px solid #d9534f;border-radius:8px;'
    + 'background:rgba(217,83,79,.08);color:#a33;font-size:13px;line-height:1.6')
  const title = document.createElement('strong')
  title.textContent = '卡运行时加载失败，本条交互内容无法显示'
  const detail = document.createElement('div')
  detail.setAttribute('style', 'margin-top:6px;opacity:.8;word-break:break-all')
  detail.textContent = String((e as Error)?.message || e)
  box.append(title, detail)
  ph.replaceChildren(box)
}

// ── 普通沙箱 iframe（纯 HTML/CSS 的 LLM 美化代码块，不注入卡环境）───────────────
const HEIGHT_SCRIPT = `
<script>
(function () {
  function reportHeight() {
    var h = document.documentElement.scrollHeight || document.body.scrollHeight || 0;
    try {
      window.parent.postMessage({ __th_iframe: true, type: 'height', height: h }, '*');
    } catch (e) {}
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', reportHeight);
  } else {
    reportHeight();
  }
  window.addEventListener('load', reportHeight);
  if (typeof ResizeObserver !== 'undefined') {
    new ResizeObserver(reportHeight).observe(document.documentElement);
  }
  // 兜底：每 500ms 复测一次直到 5s，应对外链字体加载完后高度突变
  var n = 0;
  var iv = setInterval(function () {
    n++;
    reportHeight();
    if (n >= 10) clearInterval(iv);
  }, 500);
})();
</script>
`

const BASE_STYLE = `
<style>
*, *::before, *::after { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  max-width: 100%;
  overflow-x: hidden;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Noto Sans SC', sans-serif;
}
body { background: transparent; }
</style>
`

function _buildPlainSrcdoc(rawHtml: string): string {
  // 不透明源下 `window.parent.X` 读属性抛 SecurityError。LLM 写的 HTML 常顺手够父窗口
  // （多为自制高度上报），重写成本地 `window` 让它别崩。只动这几个 token，不注入任何卡环境。
  // 注：HEIGHT_SCRIPT 是我们自己拼进去的、不经此重写，其 postMessage 照常发给真父窗口。
  const userHtml = rewriteParentToWindow(rawHtml)
  const head = `${BASE_STYLE}${HEIGHT_SCRIPT}`
  const isFullDoc = /<html[\s>]/i.test(userHtml) || /<!DOCTYPE/i.test(userHtml)
  if (isFullDoc) {
    // 注意：正则须只匹配 <head> 标签本身（`<head\b[^>]*>`），不能用贪婪的 `<head[\s>][^>]*>` ——
    // 后者会吃到 `<head>\n<style>` 把脚本注进 <style> 里当 CSS。
    if (/<head\b[^>]*>/i.test(userHtml)) return userHtml.replace(/<head\b[^>]*>/i, (m) => `${m}${head}`)
    if (/<\/head>/i.test(userHtml)) return userHtml.replace(/<\/head>/i, `${head}</head>`)
    return userHtml.replace(/<html[^>]*>/i, (m) => `${m}<head>${head}</head>`) // 极端：有 <html> 没 <head>
  }
  return `<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
${head}
</head>
<body>${userHtml}</body>
</html>`
}

// 普通 iframe 的高度上报监听器单例 —— 多个 iframe 共享。
let _listenerInstalled = false
const _iframeRegistry = new WeakMap<MessageEventSource, HTMLIFrameElement>()

function _ensureHeightListener(): void {
  if (_listenerInstalled) return
  _listenerInstalled = true
  window.addEventListener('message', (ev: MessageEvent) => {
    const data = ev.data
    if (!data || typeof data !== 'object' || data.__th_iframe !== true || data.type !== 'height') return
    if (!ev.source) return
    const iframe = _iframeRegistry.get(ev.source)
    if (!iframe) return
    const h = Number(data.height) || 0
    if (h > 0) iframe.style.height = `${h + 4}px` // +4 避免轻微滚动条
  })
}

function _mountPlainIframe(ph: HTMLDivElement, userHtml: string): void {
  const iframe = document.createElement('iframe')
  // 不透明源沙箱（不加 allow-same-origin）——HTML/JS 碰不到 EMIYA 的 localStorage(JWT)/DOM。
  iframe.setAttribute('sandbox', 'allow-scripts allow-popups')
  iframe.setAttribute('loading', 'lazy')
  iframe.setAttribute('frameborder', '0')
  iframe.style.width = '100%'
  iframe.style.height = '400px' // 骨架高度，收到真实 scrollHeight 后覆盖
  iframe.style.border = '0'
  iframe.style.borderRadius = '8px'
  iframe.style.background = 'transparent'
  iframe.srcdoc = _buildPlainSrcdoc(userHtml)
  iframe.addEventListener('load', () => {
    if (iframe.contentWindow) _iframeRegistry.set(iframe.contentWindow, iframe)
  })
  ph.setAttribute('data-th-mounted', '1')
  ph.replaceChildren(iframe)
}

/** 一段消息 HTML 该走哪条渲染路径 —— **唯一的判定入口**（首次挂载与挂起冲刷都走它）。*/
function _mountByRoute(ph: HTMLDivElement, userHtml: string): void {
  if (needsCardRuntime(userHtml)) {
    if (_cardScripts === null) {
      // 卡脚本还没定（fetchPersonaDetail 在途）→ 挂起，等 setMvuCardScripts 冲刷。
      ph.setAttribute('data-th-mounted', '1')
      if (!_pending.includes(ph)) _pending.push(ph)
      return
    }
    if (_cardScripts.length) { _mountCardRuntime(ph, userHtml); return }
    // 非 MVU 卡却够了宿主窗口（LLM 写的 HTML 常有 `window.parent.postMessage` 之类）：
    // 没有卡模块可 co-locate，落到下面按"用没用到卡 API"决定即可。
  }
  if (needsCardEnv(userHtml)) { _mountRuntime(ph, userHtml, RUNTIME_VIEW, []); return }
  _mountPlainIframe(ph, userHtml)
}

export function mountHtmlIframes(root: HTMLElement | null | undefined): void {
  if (!root) return
  _ensureHeightListener()
  _pruneDetachedRuntimes()

  const placeholders = root.querySelectorAll<HTMLDivElement>('div.th-html-render:not([data-th-mounted])')
  placeholders.forEach((ph) => {
    const userHtml = _base64ToUtf8(ph.getAttribute('data-content') || '')
    if (userHtml) _mountByRoute(ph, userHtml)
  })
}

// 用户偏好：localStorage 控制开关，默认 true
const STORAGE_KEY = 'emiya_render_html_iframe'

export function isHtmlIframeRenderEnabled(): boolean {
  const v = localStorage.getItem(STORAGE_KEY)
  return v === null ? true : v === 'true'
}

export function setHtmlIframeRenderEnabled(enabled: boolean): void {
  localStorage.setItem(STORAGE_KEY, String(enabled))
}
