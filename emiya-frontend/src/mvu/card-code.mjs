// 卡代码 / 卡 HTML 的源变换与注入 —— 纯函数为主，无 vendored 依赖，故**全/轻两套运行时都能引**
// （轻运行时不能引 mvu-host-bootstrap，那会把 lodash/zod 拖进小 bundle）。

/** 把一段 ESM 卡脚本源规整成可作为 classic <script> 注入的等价源（纯函数，可测）。
 *
 * 卡脚本本是 ESM 模块（顶层 `import`/`export`），但运行时按 classic IIFE 注入（sloppy 模式更宽容、
 * 天然作用域隔离）。故须把模块语法降级为等价的普通语句：
 *  - 剥掉**所有静态** import 语句：引擎与库由运行时全局提供（`registerMvuSchema`/`z`/`_`/`$`/
 *    `Mvu`/`eventOn`…），无需真去拉（MagVarUpdate 引擎整脚本更是早在 classify='bundle' 就 skip）。
 *    **保留动态 `import()`**（UI 脚本按需拉 jquery-ui 等）。
 *  - 剥掉 export：`export const/let/var/function/class/async` 去前缀；`export default …`/`export {…}` 去整句。
 *    让模块顶层导出退化成 IIFE 内普通声明（同 IIFE 内的 `$(()=>registerMvuSchema(Schema))` 闭包照常捕获）。
 *
 * 依据（verify-against-cards，DB 内 MVU 卡全量实测：伶伶/WuWa/魔法少女）：静态 import 仅出现为
 * MagVarUpdate 引擎与 mvu_zod 的 `registerMvuSchema`；export 仅为 schema 的 `export const Schema`；
 * 无列 0 隐式全局。变换对 logic/data（无 import/export）为 no-op，故可安全套到所有 kind。 */
export function stripModuleSyntax(code) {
  let c = String(code || '')
  // 静态 import 语句（单行形态覆盖卡实况）：`import 'x'` / `import x from 'x'` / `import {…} from 'x'` /
  // `import * as ns from 'x'`。负向前瞻排除动态 `import(`（含 `import (` 空格形态）。
  c = c.replace(/^[ \t]*import\s+(?!\()(?:[^;\n(]*?\s+from\s+)?['"][^'"]+['"][ \t]*;?[ \t]*$/gm, '')
  // export：default / 具名导出整句 / 声明前缀
  c = c.replace(/^[ \t]*export\s+default\s+/gm, '')
  c = c.replace(/^[ \t]*export\s*\{[^}]*\}[ \t]*(?:from\s*['"][^'"]+['"])?[ \t]*;?[ \t]*$/gm, '')
  c = c.replace(/^[ \t]*export\s+(?=(?:const|let|var|function|class|async)\b)/gm, '')
  return c
}

/** 把卡代码里指向宿主窗口的 token 重写成本 iframe 的 `window`（纯函数，可测）。
 *
 * 卡按"自己跑在 ST 主窗口、兄弟脚本同 window"写成，惯用 `const ST_WIN = window.parent || window`
 * 去够宿主。EMIYA 把卡关进沙箱 iframe：`window.parent` 是跨源的 EMIYA 主窗口，读其属性抛
 * SecurityError；而卡的兄弟模块副作用（`__wuwa_varstruct_loaded__` 全局标记、`#fx-global-status`
 * DOM）都在**本 iframe**。故把这些 token 落回 `window`，co-located 的开场面板 `detectEnvironment`
 * 才检得到兄弟模块。只动这几个特定 token，对展示文本几乎无碰撞。 */
export function rewriteParentToWindow(code) {
  return String(code || '')
    .replace(/window\s*\.\s*parent/g, 'window')
    .replace(/window\s*\.\s*top/g, 'window')
    .replace(/\bparent\s*\.\s*(\$|window|document|jQuery)/g, 'window.$1')
    .replace(/\btop\s*\.\s*(\$|window|document|jQuery)/g, 'window.$1')
}

/** 载入前对卡脚本源做的有界变换（纯函数，可测）：ESM 降级 + parent→window 重写。
 * 两者对所有 kind 都做——卡脚本一律跑在本 iframe，宿主窗口 token 一律无效。*/
export function prepareCardCode(sc) {
  return rewriteParentToWindow(stripModuleSyntax((sc && sc.code) || ''))
}

/** 一段卡 HTML 是否需要**与卡模块同 window**（完整卡运行时），而非只读轻运行时。
 *
 * 信号全部取自 **SillyTavern 通用惯例**，不含任何单卡特征（早期版本按 `__wuwa_`/`detectEnvironment`
 * 之类逐卡加词，那正是"补丁修不完"的来源）：
 *  - 够宿主窗口（`window.parent`/`window.top`/`ST_WIN`）→ 卡在做兄弟模块副作用探测，必须 co-locate。
 *  - 戳 ST 发送 DOM（`#send_textarea`/`#send_but`/`#send_form`）→ 卡驱动写入对话。
 *  - 调生成 / 改楼层 API → 交互面板而非只读状态栏。
 * 只读状态栏（`getVariables()` + `$` 画当前态）不命中 → 走轻运行时，不为每条消息拉一份卡栈。*/
export function needsCardRuntime(html) {
  const s = String(html || '')
  return /window\s*\.\s*(?:parent|top)\b/.test(s)
    || /\b(?:parent|top)\s*\.\s*(?:document|window|\$|jQuery)\b/.test(s)
    || /\bST_WIN\b/.test(s)
    || /\bsend_(?:textarea|but|form)\b/.test(s)
    || /\bgenerateQuietPrompt\b|\bgenerateRaw\b|\btriggerSlash\b/.test(s)
    || /\b(?:create|set|delete)ChatMessages\b/.test(s)
}

/** 一段 HTML 是否用到卡宿主 API（jQuery / MVU 变量读 / TavernHelper）。
 * 不命中的（纯 CSS/HTML 的 LLM 美化代码块）走**无任何注入**的普通沙箱 iframe。*/
export function needsCardEnv(html) {
  return /getVariables|\bMvu\b|\$\(|jQuery|TavernHelper|toastr/.test(String(html || ''))
}

/** 把一段卡 HTML 渲进运行时文档，并持续上报高度（全/轻运行时共用）。
 *
 * 步骤：① parent→window 重写（面板里 `ST_WIN=window.parent||window` 才落到本 window）；
 * ② innerHTML 注入（`<style>` 生效、`<script>` 惰性）；③ 逐个把 `<script>` 原地重建为可执行脚本
 * （保序执行）；④ 持续把文档高度上报父窗口（inline 摆在消息气泡里，父窗口据此设 iframe 高度）。
 *
 * **调用时序**：完整卡运行时里须在卡脚本注入完成后才调，保证模块先于面板 `detectEnvironment` 就绪。*/
export function renderCardHtml(win, html, onHeight) {
  const doc = win.document
  let root = doc.getElementById('__mvu_ui_root')
  if (!root) {
    root = doc.createElement('div')
    root.id = '__mvu_ui_root'
    ;(doc.body || doc.documentElement).appendChild(root)
  }
  // 卡的浮动 UI（悬浮球/实时监控/剧情控制台/飞讯终端）会被卡脚本追加到 body 顶层。它们由**dock 覆盖层**
  // 负责"全聊天区自由拖动"，消息内 inline 运行时只展示面板本体 → 隐藏这些浮窗（display:none，但
  // querySelector 仍命中 → 飞讯 `#fx-global-status` 等 detectEnvironment 照过）。面板本体与其协议浮层
  // 都在 #__mvu_ui_root 内，不受影响；#send_form（假发送 DOM）保留以免影响发送。
  if (!doc.getElementById('__mvu_inline_hide')) {
    const st = doc.createElement('style')
    st.id = '__mvu_inline_hide'
    st.textContent = 'body>*:not(#__mvu_ui_root):not(#send_form):not(script):not(style):not(link){display:none!important}'
    ;(doc.head || doc.documentElement).appendChild(st)
  }
  root.innerHTML = rewriteParentToWindow(html)
  // innerHTML 注入的 <script> 不会执行 —— 逐个原地重建为可执行脚本（保持文档序）。
  for (const old of Array.from(root.querySelectorAll('script'))) {
    const s = doc.createElement('script')
    for (const a of Array.from(old.attributes)) s.setAttribute(a.name, a.value)
    if (!old.src) s.textContent = old.textContent
    old.replaceWith(s)
  }
  const report = () => {
    const h = doc.documentElement.scrollHeight || (doc.body && doc.body.scrollHeight) || 0
    if (h > 0) onHeight(h)
  }
  report()
  try { new win.ResizeObserver(report).observe(doc.documentElement) } catch { /* 降级靠下面兜底轮询 */ }
  // 兜底：外链字体/图标加载完后高度突变，ResizeObserver 对 transform 类变化常漏。
  let n = 0
  const iv = win.setInterval(() => { n++; report(); if (n >= 20) win.clearInterval(iv) }, 300)
}
