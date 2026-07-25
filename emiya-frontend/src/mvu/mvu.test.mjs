// 前端 MVU 卡运行时单元测试（Vitest，jsdom 环境）。锁定各模块核心逻辑。
import { describe, it, expect } from 'vitest'
import {
  parseUpdateOps, toolCallsToOps, validateOps, applyOps, createThinMvu,
} from './mvu-runtime.mjs'
import { classifyMvuScript, extractMvuScripts, cardHasMvuStateScripts } from './card-scripts.mjs'
import {
  stripModuleSyntax, rewriteParentToWindow, prepareCardCode,
  needsCardRuntime, needsCardEnv, renderCardHtml,
} from './card-code.mjs'
import { installCardEnv, resolveChatRange } from './card-env.mjs'
import { createRuntimeCore, createSnapshotMvu, createCapChannel, MVU_MSG } from './runtime-core.mjs'
import { createTurnHandler } from './mvu-host-bootstrap.mjs'
import { MvuHostController, buildRuntimeDoc, RUNTIME_HOST, RUNTIME_VIEW } from './mvu-host-controller.mjs'
import { MvuHostSession } from './mvu-host-session.mjs'
import { classifyCapability, resolveCapability, makeCapabilityHandler } from './mvu-capabilities.mjs'
import { installTavernHelperApi } from './th-api.mjs'

const tick = () => new Promise((r) => setTimeout(r))

function mvuWithDerive() {
  const bus = new Map()
  const eventEmit = async (n, ...a) => { for (const cb of (bus.get(n) || [])) await cb(...a) }
  const { Mvu, events } = createThinMvu({ eventEmit })
  bus.set(events.VARIABLE_UPDATE_ENDED, [(vars) => {
    const d = vars.stat_data
    for (const k of Object.keys(d.角色 || {})) {
      d.角色[k]._态度 = (d.角色[k].好感 >= 80) ? '亲近' : '普通'
    }
  }])
  return { Mvu, events }
}

describe('mvu-runtime: 解析/校验/应用', () => {
  it('parseUpdateOps: <JSONPatch> + 裸数组剥 Analysis', () => {
    expect(parseUpdateOps('<UpdateVariable><JSONPatch>[{"op":"set","path":"/a","value":1}]</JSONPatch></UpdateVariable>'))
      .toEqual([{ op: 'set', path: '/a', value: 1 }])
    expect(parseUpdateOps('<UpdateVariable><Analysis>[无关]</Analysis>[{"op":"set","path":"/b","value":2}]</UpdateVariable>'))
      .toEqual([{ op: 'set', path: '/b', value: 2 }])
  })

  it('toolCallsToOps: 抽 update_variables.patch', () => {
    expect(toolCallsToOps([
      { function: { name: 'update_variables', arguments: JSON.stringify({ patch: [{ op: 'set', path: '/a', value: 1 }] }) } },
      { function: { name: 'other', arguments: '{}' } },
    ])).toEqual([{ op: 'set', path: '/a', value: 1 }])
  })

  it('validateOps: _ 只读丢弃 / coerce / clamp / enum-drop', () => {
    const r1 = validateOps({}, [{ op: 'replace', path: '/x/_ro', value: 1 }, { op: 'replace', path: '/x/y', value: 1 }])
    expect(r1.accepted.length).toBe(1)
    expect(r1.diag.dropped.length).toBe(1)
    expect(validateOps({ 好感: 40 }, [{ op: 'replace', path: '/好感', value: '88' }]).accepted[0].value).toBe(88)
    const clamp = validateOps({ 好感: 40 }, [{ op: 'replace', path: '/好感', value: 150 }], { 好感: { min: 0, max: 100 } })
    expect(clamp.accepted[0].value).toBe(100)
    const en = validateOps({ e: 'a' }, [{ op: 'replace', path: '/e', value: 'z' }], { e: { enum: ['a', 'b'] } })
    expect(en.accepted.length).toBe(0)
  })

  it('applyOps: 嵌套 set/delta/remove', () => {
    const s = {}
    applyOps(s, [{ op: 'set', path: '/a/b', value: 5 }])
    applyOps(s, [{ op: 'delta', path: '/a/b', value: 3 }])
    expect(s.a.b).toBe(8)
    applyOps(s, [{ op: 'remove', path: '/a/b' }])
    expect(s.a.b).toBeUndefined()
  })

  it('processTurn: inline + tool 合并 → 应用 → 派生', async () => {
    const { Mvu } = mvuWithDerive()
    Mvu.setStatData({ 角色: { 甲: { 好感: 40 } }, 物品: 0 })
    const r = await Mvu.processTurn({
      raw_reply: '<UpdateVariable>[{"op":"replace","path":"/角色/甲/好感","value":88}]</UpdateVariable>',
      tool_calls: [{ function: { name: 'update_variables', arguments: JSON.stringify({ patch: [{ op: 'replace', path: '/物品', value: 5 }] }) } }],
    })
    expect(r.stat_data.角色.甲.好感).toBe(88)
    expect(r.stat_data.物品).toBe(5)
    expect(r.stat_data.角色.甲._态度).toBe('亲近') // 派生
  })

  it('processTurn: AI 篡改 _ 字段被丢，派生仍算真值', async () => {
    const { Mvu } = mvuWithDerive()
    Mvu.setStatData({ 角色: { 甲: { 好感: 40 } } })
    const r = await Mvu.processTurn({
      raw_reply: '<UpdateVariable>[{"op":"replace","path":"/角色/甲/好感","value":88},{"op":"replace","path":"/角色/甲/_态度","value":"伪造"}]</UpdateVariable>',
    })
    expect(r.diag.dropped.length).toBe(1)
    expect(r.stat_data.角色.甲._态度).toBe('亲近')
  })
})

const FIXTURE_CARD = {
  data: {
    extensions: {
      tavern_helper: {
        scripts: [
          { name: 'MVU', enabled: true, content: "import 'https://x/MagVarUpdate/bundle.js'" },
          { name: '变量结构', enabled: true, content: 'const S = z.object({}); registerMvuSchema(S)' },
          { name: '剧情数据库', enabled: true, content: 'globalThis.WuWaShared = { STORY_MAP: [] }' },
          { name: '剧情逻辑', enabled: true, content: 'function calculateStoryLogic(d){return d} eventOn(Mvu.events.VARIABLE_UPDATE_ENDED, ()=>{})' },
          { name: '飞讯', enabled: true, content: 'generateRaw(); setChatMessages([])' },
          { name: '禁用的', enabled: false, content: 'registerMvuSchema(x)' },
        ],
      },
    },
  },
}

describe('card-scripts: 从 card_data 抽取+分类', () => {
  it('classifyMvuScript', () => {
    expect(classifyMvuScript("import 'https://x/MagVarUpdate/bundle.js'")).toBe('bundle')
    expect(classifyMvuScript('registerMvuSchema(S)')).toBe('schema')
    expect(classifyMvuScript('calculateStoryLogic(d)')).toBe('logic')
    expect(classifyMvuScript('generateRaw()')).toBe('ui')
    expect(classifyMvuScript('const x = 1')).toBe('data')
  })

  it('extractMvuScripts: 载 schema/logic/data，跳 bundle/ui/disabled', () => {
    const { scripts, skipped } = extractMvuScripts(FIXTURE_CARD)
    expect(scripts.map((s) => s.kind).sort()).toEqual(['data', 'logic', 'schema'])
    expect(skipped.some((s) => s.name === 'MVU')).toBe(true)
    expect(skipped.some((s) => s.name === '飞讯')).toBe(true)
    expect(skipped.some((s) => s.name === '禁用的')).toBe(true)
    expect(cardHasMvuStateScripts(FIXTURE_CARD)).toBe(true)
    expect(cardHasMvuStateScripts({})).toBe(false)
  })

  it('extractMvuScripts includeUi: 开关纳入 UI 脚本', () => {
    expect(extractMvuScripts(FIXTURE_CARD).scripts.some((s) => s.kind === 'ui')).toBe(false)
    const withUi = extractMvuScripts(FIXTURE_CARD, { includeUi: true })
    expect(withUi.scripts.some((s) => s.kind === 'ui')).toBe(true)
  })
})

describe('card-code: 卡源变换', () => {
  it('stripModuleSyntax: 通用 ESM→classic（覆盖伶伶/WuWa/魔法少女 schema 真实形态）', () => {
    // 真卡 schema 统一形态：mvu_zod 具名 import + `export const Schema` + $(ready) 注册
    const real = [
      "import { registerMvuSchema } from 'https://cdn.jsdelivr.net/gh/StageDog/tavern_resource/dist/util/mvu_zod.js';",
      '',
      'export const Schema = z.object({ 好感度: z.coerce.number().transform(v => _.clamp(v, 0, 100)) });',
      '',
      '$(() => { registerMvuSchema(Schema); });',
    ].join('\n')
    const out = stripModuleSyntax(real)
    expect(out).not.toMatch(/^\s*import\b/m) // 静态 import 全剥
    expect(out).not.toMatch(/\bexport\b/)    // export 关键字剥掉
    expect(out).toMatch(/const Schema = z\.object/) // 声明保留
    expect(out).toMatch(/registerMvuSchema\(Schema\)/) // 注册调用保留（走全局 shim）
    expect(() => new Function(`(function(){\n${out}\n});`)).not.toThrow() // 包成 IIFE 后可解析
  })

  it('stripModuleSyntax: 剥各种 import/export 形态但保留动态 import()', () => {
    const s = stripModuleSyntax([
      "import 'https://x/bundle.js';",
      "import def from 'a';",
      "import * as ns from 'b';",
      "import { a, b } from 'c';",
      'export default foo;',
      'export { a, b };',
      'export function calc() { return 1; }',
      "const later = () => import('https://x/jquery-ui/+esm');", // 动态 import 必须保留
    ].join('\n'))
    expect(s).not.toMatch(/^\s*import\s+[^(]/m)
    expect(s).not.toMatch(/^\s*export\b/m)
    expect(s).toMatch(/function calc\(\)/)
    expect(s).toMatch(/import\('https:\/\/x\/jquery-ui/)
  })

  it('rewriteParentToWindow: 宿主窗口 token 全落回本 window', () => {
    const out = rewriteParentToWindow(
      'const ST_WIN = window.parent || window || top; const j = parent.$; const d = top.document; const w = window.top;',
    )
    expect(out).not.toMatch(/window\s*\.\s*parent/)
    expect(out).not.toMatch(/window\s*\.\s*top/)
    expect(out).not.toMatch(/\bparent\s*\.\s*\$/)
    expect(out).not.toMatch(/\btop\s*\.\s*document/)
    expect(out).toMatch(/const ST_WIN = window \|\| window \|\| top;/)
    expect(out).toMatch(/window\.\$/)
    expect(out).toMatch(/window\.document/)
  })

  it('prepareCardCode: 所有 kind 都做 ESM 降级 + parent→window 重写', () => {
    const schema = prepareCardCode({ kind: 'schema', code: "import { registerMvuSchema } from 'x/mvu_zod.js';\nconst S=1" })
    expect(schema).not.toMatch(/import/)
    expect(schema).toMatch(/const S=1/)
    // 兄弟模块标记必须落到本 window，co-located 面板的 detectEnvironment 才检得到（ADR-6 立论点）
    const logic = prepareCardCode({ kind: 'logic', code: 'window.parent.__wuwa_varstruct_loaded__ = true;' })
    expect(logic).toBe('window.__wuwa_varstruct_loaded__ = true;')
    const ui = prepareCardCode({ kind: 'ui', code: 'const p$ = window.parent.$ || window.$;' })
    expect(ui).toMatch(/window\.\$ \|\| window\.\$/)
  })
})

describe('card-code: 渲染路径判定（全部为 ST 通用信号，不含单卡特征）', () => {
  it('needsCardRuntime: 够宿主窗口 / 驱动对话 → 完整运行时', () => {
    expect(needsCardRuntime('const ST_WIN = window.parent || window;')).toBe(true)
    expect(needsCardRuntime('var d = window.top.document')).toBe(true)
    expect(needsCardRuntime('parent.document.querySelector("#x")')).toBe(true)
    expect(needsCardRuntime('ST_WIN.document.getElementById("a")')).toBe(true)
    expect(needsCardRuntime('document.getElementById("send_textarea").value = p')).toBe(true)
    expect(needsCardRuntime('await SillyTavern.getContext().generateQuietPrompt({})')).toBe(true)
    expect(needsCardRuntime('await triggerSlash("/send hi")')).toBe(true)
    expect(needsCardRuntime('createChatMessages([{}])')).toBe(true)
  })

  it('needsCardRuntime: 只读状态栏不命中（不为每条消息拉一份卡栈）', () => {
    const statusBar = '<style>.bar{}</style><div id="bar"></div><script>const v = getVariables().stat_data; $("#bar").text(v.好感);</script>'
    expect(needsCardRuntime(statusBar)).toBe(false)
    expect(needsCardEnv(statusBar)).toBe(true)
  })

  it('needsCardEnv: 纯 HTML/CSS 的 LLM 美化代码块不注入任何卡环境', () => {
    const plain = '<div class="card"><h1>标题</h1><p>正文</p></div><style>.card{color:red}</style>'
    expect(needsCardEnv(plain)).toBe(false)
    expect(needsCardRuntime(plain)).toBe(false)
  })
})

// 注：jsdom 不执行插入的 <script>，故此处只锁"重建发生了 + 内容对"的结构契约；
// 真正的执行由浏览器端到端验证（见 docs/task-plan.md 的 MCP 证据）。
describe('card-code: renderCardHtml 注入', () => {
  /** 记录 renderCardHtml 期间新建了哪些标签，用来证明惰性 <script> 被**原地重建**过。 */
  function renderWithSpy(html, onHeight = () => {}) {
    const created = []
    const orig = document.createElement.bind(document)
    document.createElement = (tag, ...rest) => { created.push(tag); return orig(tag, ...rest) }
    try { renderCardHtml(window, html, onHeight) } finally { document.createElement = orig }
    return created
  }

  function cleanup() {
    document.getElementById('__mvu_ui_root')?.remove()
    document.getElementById('__mvu_inline_hide')?.remove()
  }

  it('重建 <script>（innerHTML 注入的是惰性的），保留 <style>，并上报高度', () => {
    const heights = []
    // jsdom 不排版，scrollHeight 恒 0；给个非零值才走得到高度上报分支。
    Object.defineProperty(document.documentElement, 'scrollHeight', { value: 512, configurable: true })
    const created = renderWithSpy(
      '<style id="s1">.x{color:red}</style><div id="d1">hi</div><script>var a=1;</script>',
      (h) => heights.push(h),
    )
    const root = document.getElementById('__mvu_ui_root')
    expect(root).toBeTruthy()
    expect(root.querySelector('#s1')).toBeTruthy() // <style> 保留
    expect(root.querySelector('#d1').textContent).toBe('hi')
    expect(created.filter((t) => t === 'script').length).toBe(1) // 惰性 script 被重建成新节点
    expect(root.querySelector('script').textContent).toBe('var a=1;')
    expect(heights.length).toBeGreaterThan(0)
    // 浮窗隐藏样式：卡脚本追加到 body 的浮层交给 dock，inline 面板只显示本体
    expect(document.getElementById('__mvu_inline_hide')).toBeTruthy()
    cleanup()
  })

  it('渲染前做 parent→window 重写（面板的 ST_WIN 落到本 window）', () => {
    renderCardHtml(window, '<script>var ST_WIN = window.parent || window;</script>', () => {})
    expect(document.querySelector('#__mvu_ui_root script').textContent)
      .toBe('var ST_WIN = window || window;')
    cleanup()
  })

  it('多个 <script> 保持文档序重建（卡面板依赖先后顺序）', () => {
    renderCardHtml(window, '<script>var a=1;</script><div>x</div><script>var b=2;</script>', () => {})
    const texts = [...document.querySelectorAll('#__mvu_ui_root script')].map((s) => s.textContent)
    expect(texts).toEqual(['var a=1;', 'var b=2;'])
    cleanup()
  })
})

describe('card-env: 卡宿主环境（全/轻两套运行时的唯一定义）', () => {
  const mkMvu = (stat = {}) => {
    let s = stat
    return { getStatData: () => s, setStatData: (v) => { s = v || {} }, getMvuData: () => ({ get stat_data() { return s } }) }
  }

  it('getChatMessages 必须**同步**返回切片（卡把它当本地读用）', () => {
    const win = {}
    const chat = [{ message: 'a' }, { message: 'b' }, { message: 'c' }]
    installCardEnv(win, { requestCap: () => Promise.resolve(), mvu: mkMvu(), getReads: () => ({ chat }) })
    const last = win.getChatMessages(-1)
    expect(Array.isArray(last)).toBe(true) // 不是 Promise —— 异步会让卡的 `[0]`/`.length` 全错
    expect(last[0].message).toBe('c')
    expect(win.getChatMessages('0-1').map((m) => m.message)).toEqual(['a', 'b'])
    expect(win.getLastMessageId()).toBe(2)
  })

  it('getVariables 同步；global 走父推快照，其余走本回合 stat_data', () => {
    const win = {}
    installCardEnv(win, {
      requestCap: () => Promise.resolve(),
      mvu: mkMvu({ 好感: 7 }),
      getReads: () => ({ chat: [], globalVars: { g: 1 } }),
    })
    expect(win.getVariables().stat_data.好感).toBe(7)
    expect(win.getVariables({ type: 'global' })).toEqual({ g: 1 })
  })

  it('toastr 转发到 notify 能力', () => {
    const calls = []
    const win = {}
    installCardEnv(win, { requestCap: (c, a) => { calls.push([c, a]); return Promise.resolve() }, mvu: mkMvu() })
    win.toastr.info('请手动发送')
    win.toastr.error('炸了')
    expect(calls).toEqual([
      ['notify', { level: 'info', message: '请手动发送' }],
      ['notify', { level: 'error', message: '炸了' }],
    ])
  })

  it('toastr 必须挡住卡自己的 toastr 桥接（否则卡把它接成无限递归 → 恒 undefined）', () => {
    const win = {}
    installCardEnv(win, { requestCap: () => Promise.resolve(), mvu: mkMvu() })
    const ours = win.toastr

    // 卡（如 WuWa 开场面板）的真实写法：以为自己在 iframe 里、去"父窗口"拿 toastr。
    // 卡代码经 rewriteParentToWindow 后 ST_WIN === window，这个 getter 会读到自己 → 栈溢出被
    // 它自己的 catch 吞掉 → toastr 恒 undefined → 后续 toastr.success(...) 崩掉整个 handler。
    const ST_WIN = win
    try {
      Object.defineProperty(win, 'toastr', {
        configurable: true,
        get() { try { return ST_WIN.toastr } catch { return undefined } },
        set() {},
      })
    } catch { /* 预期：configurable:false → 抛 TypeError，被卡自己的 try/catch 吞掉 */ }

    expect(win.toastr).toBe(ours) // 仍是我们的实现，没被接管
    expect(typeof win.toastr.success).toBe('function')

    // 赋值覆盖同样无效，且**不能抛**——卡在严格模式下写 window.toastr 不该被我们搞崩。
    expect(() => { win.toastr = undefined }).not.toThrow()
    expect(win.toastr).toBe(ours)
  })

  it('dangerous 关：不装假 ST 发送 DOM（保留卡自身的剪贴板降级）', () => {
    const doc = document.implementation.createHTMLDocument('t')
    const win = { document: doc, setTimeout: (f) => setTimeout(f) }
    installCardEnv(win, { requestCap: () => Promise.resolve(), mvu: mkMvu(), dangerous: false })
    expect(doc.getElementById('send_textarea')).toBeNull()
  })

  it('dangerous 开：装假发送 DOM；填值+input → setChatInput；点发送 → sendMessage', async () => {
    const doc = document.implementation.createHTMLDocument('t')
    const win = { document: doc, setTimeout: (f) => setTimeout(f) }
    const calls = []
    installCardEnv(win, {
      requestCap: (c, a) => { calls.push([c, a]); return Promise.resolve() },
      mvu: mkMvu(), dangerous: true,
    })
    const ta = doc.getElementById('send_textarea')
    expect(ta).toBeTruthy()
    expect(doc.getElementById('send_but')).toBeTruthy()
    // 卡「填入提示词 + 派发 input，等用户手动发」的流（如 WuWa 开启旅程）
    ta.value = '开场提示词'
    ta.dispatchEvent(new Event('input'))
    expect(calls.at(-1)).toEqual(['setChatInput', { text: '开场提示词' }])
    // 卡「填入 + 点发送」的流
    ta.value = '直接发送'
    doc.getElementById('send_but').dispatchEvent(new MouseEvent('click'))
    expect(calls.at(-1)).toEqual(['sendMessage', { text: '直接发送' }])
    expect(ta.value).toBe('') // 发出后清空，避免重复发
  })

  it('SillyTavern flat-context 的 generateQuietPrompt 走 generateRaw 能力（开场自动填写）', async () => {
    const calls = []
    const win = {}
    installCardEnv(win, { requestCap: (c, a) => { calls.push([c, a]); return Promise.resolve('回答') }, mvu: mkMvu() })
    const ctx = win.SillyTavern.getContext()
    await expect(ctx.generateQuietPrompt({ quietPrompt: '生成一个角色' })).resolves.toBe('回答')
    expect(calls).toEqual([['generateRaw', { prompt: '生成一个角色' }]])
  })

  it('TavernHelper 完整表面就位，且裸全局与命名空间指向同一实现（无漂移）', () => {
    const win = {}
    installCardEnv(win, { requestCap: () => Promise.resolve(), mvu: mkMvu() })
    for (const k of ['getVariables', 'getChatMessages', 'generateRaw', 'sendMessage', 'getWorldbook', 'substitudeMacros']) {
      expect(typeof win[k]).toBe('function')
      expect(win.TavernHelper[k]).toBe(win[k])
    }
    expect(typeof win.TavernHelper.getCharData).toBe('function') // @types 全表面兜底
    expect(win.TavernHelper.getContext()).toBe(win.SillyTavern)
  })

  it('EMIYA 无对应物的 API 一律由 th-api 按 @types 降级，card-env 不得再装一份盖掉形状', () => {
    const win = {}
    installCardEnv(win, { requestCap: () => Promise.resolve(), mvu: mkMvu() })
    // 回归：曾经 card-env 装了 `getCharWorldbookNames = () => []`，盖掉 th-api 里形状正确的版本，
    // 导致卡的 `api_getCharWorldbookNames('current').primary` 恒 undefined →「世界书绑定 未检测到」。
    expect(win.getCharWorldbookNames('current')).toEqual({ primary: null, additional: [] })
    expect(win.getCharWorldbookNames).toBe(win.TavernHelper.getCharWorldbookNames)
    // 卡 UI init 依赖的按钮类桩也须在 @types 表面里（缺了会让飞讯之类 init 中途 bail）
    expect(typeof win.getButtonEvent).toBe('function')
    expect(typeof win.appendInexistentScriptButtons).toBe('function')
    expect(win.getChatWorldbookName()).toBeNull()
    expect(win.getModelList()).toEqual([])
  })

  it('localStorage 用父窗口给的偏好初始化，写入经 saveCardStorage 回写（协议门不再每次重过）', () => {
    const calls = []
    const win = {}
    installCardEnv(win, {
      requestCap: (c, a) => { calls.push([c, a]); return Promise.resolve() },
      mvu: mkMvu(), storage: { ww_agreement_accepted_v1: '1' },
    })
    expect(win.localStorage.getItem('ww_agreement_accepted_v1')).toBe('1') // 上次已接受 → 直接放行
    expect(win.localStorage.getItem('缺的键')).toBeNull()

    win.localStorage.setItem('panel_pos', '12,34')
    expect(calls.at(-1)).toEqual(['saveCardStorage', { data: { ww_agreement_accepted_v1: '1', panel_pos: '12,34' } }])
    win.localStorage.removeItem('panel_pos')
    expect(calls.at(-1)).toEqual(['saveCardStorage', { data: { ww_agreement_accepted_v1: '1' } }])

    // sessionStorage 保持纯内存（符合其语义），不回写
    calls.length = 0
    win.sessionStorage.setItem('tmp', '1')
    expect(win.sessionStorage.getItem('tmp')).toBe('1')
    expect(calls).toEqual([])
  })

  it('resolveChatRange: 复刻后端 _resolve_range（-1/单条/闭区间/负数从末尾/宏/越界）', () => {
    const n = 5 // 楼层序号 0..4
    expect(resolveChatRange('-1', n)).toEqual([4])
    expect(resolveChatRange(-1, n)).toEqual([4])
    expect(resolveChatRange('3', n)).toEqual([3])
    expect(resolveChatRange('0-2', n)).toEqual([0, 1, 2])
    expect(resolveChatRange('0-{{lastMessageId}}', n)).toEqual([0, 1, 2, 3, 4])
    expect(resolveChatRange('-2', n)).toEqual([3])
    expect(resolveChatRange('10', n)).toEqual([])
    expect(resolveChatRange('-1', 0)).toEqual([])
    expect(resolveChatRange('3-1', n)).toEqual([1, 2, 3])
    expect(resolveChatRange('abc', n)).toEqual([])
  })
})

describe('runtime-core: 父↔运行时协议（两套运行时共用）', () => {
  /** 造一个够用的假 window：能收发 message、有 document。 */
  function fakeWin() {
    const listeners = []
    const posted = []
    const doc = document.implementation.createHTMLDocument('rt')
    // jsdom 不排版，scrollHeight 恒 0；给个非零值才走得到高度上报分支。
    Object.defineProperty(doc.documentElement, 'scrollHeight', { value: 320, configurable: true })
    return {
      win: {
        document: doc,
        parent: { postMessage: (m) => posted.push(m) },
        addEventListener: (n, cb) => { if (n === 'message') listeners.push(cb) },
        setTimeout: (f, t) => setTimeout(f, t),
        setInterval: () => 0,
        clearInterval: () => {},
      },
      posted,
      send: (d) => listeners.forEach((cb) => cb({ data: d })),
    }
  }

  it('load 装卡环境并回 loaded；stat/reads 喂同步读源；render-ui-html 渲染', async () => {
    const { win, posted, send } = fakeWin()
    const mvu = createSnapshotMvu({})
    const core = createRuntimeCore(win, { mvu })
    expect(typeof win.getVariables).toBe('undefined') // 环境在 load 时才装（dangerous 随 load 到达）

    send({ __mvu: MVU_MSG, type: 'load', scripts: [], dangerous: false })
    await tick()
    expect(posted.at(-1)).toMatchObject({ type: 'loaded', ok: true })
    expect(typeof win.getVariables).toBe('function')

    send({ __mvu: MVU_MSG, type: 'stat', stat_data: { 好感: 42 } })
    expect(win.getVariables().stat_data.好感).toBe(42)

    send({ __mvu: MVU_MSG, type: 'reads', chat_messages: [{ message: 'x' }] })
    expect(win.getChatMessages(-1)[0].message).toBe('x')

    send({ __mvu: MVU_MSG, type: 'render-ui-html', html: '<div id="panel">P</div>' })
    expect(win.document.getElementById('panel').textContent).toBe('P')
    expect(posted.some((m) => m.type === 'ui-height')).toBe(true)
    expect(core.reads.chat.length).toBe(1)
  })

  it('onLoad 抛错 → 回 loaded{ok:false}（父端据此显式报错，不静默降级）', async () => {
    const { win, posted, send } = fakeWin()
    createRuntimeCore(win, { mvu: createSnapshotMvu({}), onLoad: async () => { throw new Error('卡脚本炸了') } })
    send({ __mvu: MVU_MSG, type: 'load', scripts: [{ name: 'a', code: 'x', kind: 'logic' }] })
    await tick()
    expect(posted.at(-1)).toMatchObject({ type: 'loaded', ok: false, error: '卡脚本炸了' })
  })

  it('createCapChannel: 按 id 配对 resolve/reject', async () => {
    const posted = []
    const ch = createCapChannel((m) => posted.push(m))
    const p = ch.requestCap('getWorldbook', { book: 'b' })
    const id = posted.at(-1).id
    expect(posted.at(-1)).toMatchObject({ type: 'cap', cap: 'getWorldbook' })
    ch.handleMessage({ __mvu: MVU_MSG, type: 'cap-result', id, ok: true, result: [1] })
    await expect(p).resolves.toEqual([1])
    const p2 = ch.requestCap('generateRaw', {})
    ch.handleMessage({ __mvu: MVU_MSG, type: 'cap-result', id: posted.at(-1).id, ok: false, error: '拒了' })
    await expect(p2).rejects.toThrow(/拒了/)
  })

  it('createSnapshotMvu: getMvuData 返回**活绑定**（父推新快照后卡读到新值）', () => {
    const mvu = createSnapshotMvu({ a: 1 })
    const bound = mvu.getMvuData()
    expect(bound.stat_data.a).toBe(1)
    mvu.setStatData({ a: 2 })
    expect(bound.stat_data.a).toBe(2) // 一次性 {stat_data} 会停在旧值
  })
})

describe('完整运行时：一回合结算', () => {
  it('apply → settled（含派生）；抛错 → error', async () => {
    const { Mvu } = mvuWithDerive()
    const posted = []
    const handle = createTurnHandler(Mvu, (m) => posted.push(m))
    await handle({ id: 'x', base_stat: { 角色: { 甲: { 好感: 88 } } }, raw_reply: '' })
    expect(posted.at(-1)).toMatchObject({ id: 'x', type: 'settled' })
    expect(posted.at(-1).stat_data.角色.甲._态度).toBe('亲近')
  })

  it('apply 应用 double_ai_ops（double_ai 策略主路径：正文无 <UpdateVariable>、tool_calls 空）', async () => {
    const { Mvu } = mvuWithDerive()
    const posted = []
    const handle = createTurnHandler(Mvu, (m) => posted.push(m))
    await handle({
      id: 'd', base_stat: { 角色: { 甲: { 好感: 40 } } },
      raw_reply: '（纯叙事，无更新块）', tool_calls: [],
      double_ai_ops: [{ op: 'replace', path: '/角色/甲/好感', value: 88 }],
    })
    const s = posted.at(-1)
    expect(s.type).toBe('settled')
    expect(s.stat_data.角色.甲.好感).toBe(88)
    expect(s.stat_data.角色.甲._态度).toBe('亲近')
    expect(s.diag.applied).toBe(1)
  })
})

describe('MvuHostController', () => {
  it('ready/load/apply 按 id 对应，error/dispose 拒绝', async () => {
    const sent = []
    const c = new MvuHostController({ send: (m) => sent.push(m) })
    c.onMessage({ __mvu: MVU_MSG, type: 'ready' })
    await c.ready()
    const lp = c.loadCard([{ name: 's', code: 'x', kind: 'logic' }])
    await tick()
    c.onMessage({ __mvu: MVU_MSG, type: 'loaded', ok: true })
    expect(await lp).toBe(true)
    const ap = c.applyTurn({ base_stat: { a: 1 } })
    const id = sent.at(-1).id
    c.onMessage({ __mvu: MVU_MSG, id, type: 'settled', stat_data: { a: 2 }, diag: {} })
    expect((await ap).stat_data.a).toBe(2)
    const ep = c.applyTurn({})
    c.onMessage({ __mvu: MVU_MSG, id: sent.at(-1).id, type: 'error', error: 'boom' })
    await expect(ep).rejects.toThrow(/boom/)
  })

  it('applyTurn 把 double_ai_ops 放进 apply 消息，不丢（断点回归）', () => {
    const sent = []
    const c = new MvuHostController({ send: (m) => sent.push(m) })
    const ops = [{ op: 'replace', path: '/a', value: 1 }]
    c.applyTurn({ base_stat: {}, raw_reply: '', tool_calls: [], double_ai_ops: ops })
    expect(sent.at(-1).double_ai_ops).toEqual(ops)
  })

  it('loadCard 透传 dangerous（卡驱动写入对话门控）；缺省 false', async () => {
    const sent = []
    const c = new MvuHostController({ send: (m) => sent.push(m) })
    c.onMessage({ __mvu: MVU_MSG, type: 'ready' })
    await c.ready()
    void c.loadCard([{ name: 's', code: 'x', kind: 'logic' }], { dangerous: true })
    await tick()
    expect(sent.at(-1)).toMatchObject({ type: 'load', dangerous: true })
    void c.loadCard([])
    await tick()
    expect(sent.at(-1)).toMatchObject({ type: 'load', dangerous: false })
  })

  it('boot-failed → ready 被拒（父端不再无限等 ready）', async () => {
    const c = new MvuHostController({ send: () => {} })
    c.onMessage({ __mvu: MVU_MSG, type: 'boot-failed', error: 'bundle 挂了' })
    await expect(c.ready()).rejects.toThrow(/bundle 挂了/)
  })

  it('setStat / setReads / renderUiHtml 发对协议消息', () => {
    const sent = []
    const c = new MvuHostController({ send: (m) => sent.push(m) })
    c.setStat({ 好感: 1 })
    expect(sent.at(-1)).toMatchObject({ type: 'stat', stat_data: { 好感: 1 } })
    c.setReads([{ message: 'a' }], { g: 1 })
    expect(sent.at(-1)).toMatchObject({ type: 'reads', chat_messages: [{ message: 'a' }], global_vars: { g: 1 } })
    c.renderUiHtml('<b>x</b>')
    expect(sent.at(-1)).toMatchObject({ type: 'render-ui-html', html: '<b>x</b>' })
  })

  it('buildRuntimeDoc: 按 mode 选 bundle，且只内联一条 <script src>（不再内联整包）', () => {
    const base = 'http://localhost:5173/mvu-runtime/'
    const hostDoc = buildRuntimeDoc(RUNTIME_HOST, base)
    expect(hostDoc).toContain(`<script src="${base}host.js">`)
    expect(hostDoc).toContain(`window.__mvuAssetBase="${base}"`)
    expect(buildRuntimeDoc(RUNTIME_VIEW, base)).toContain(`<script src="${base}view.js">`)
    expect(hostDoc.length).toBeLessThan(1200) // srcdoc 保持在"几百字节"量级
  })
})

describe('MvuHostSession 编排', () => {
  const fakeController = () => ({
    ready: async () => {},
    loadCard: async () => {},
    applyTurn: async (sync) => ({ stat_data: { ...(sync.base_stat || {}), ok: true }, diag: {} }),
    setReads: () => {},
    dispose: () => {},
  })

  it('init 载脚本 + applyTurn + 空卡不建 iframe', async () => {
    const sess = new MvuHostSession({ runtimeFactory: () => ({ controller: fakeController(), iframe: {} }) })
    const r = await sess.init(FIXTURE_CARD)
    expect(r.ok).toBe(true)
    expect(r.scripts.length).toBe(3)
    expect(sess.scripts.length).toBe(3) // 交互面板运行时要用同一份脚本
    expect((await sess.applyTurn({ base_stat: { x: 1 } })).stat_data.ok).toBe(true)
    sess.dispose()
    expect(sess.loaded).toBe(false)

    const sess2 = new MvuHostSession({ runtimeFactory: () => { throw new Error('nope') } })
    expect((await sess2.init({})).ok).toBe(false) // 无 MVU 脚本 → 压根不调 factory
  })

  it('includeUi + capabilityHandler 透传，且请求的是完整卡运行时', async () => {
    let gotOpts = null
    const factory = (opts) => { gotOpts = opts; return { controller: fakeController(), iframe: {} } }
    const capH = async () => null
    const sess = new MvuHostSession({ runtimeFactory: factory, includeUi: true, capabilityHandler: capH })
    const r = await sess.init(FIXTURE_CARD)
    expect(r.scripts.some((s) => s.kind === 'ui')).toBe(true)
    expect(gotOpts.capabilityHandler).toBe(capH)
    expect(gotOpts.mode).toBe(RUNTIME_HOST)
  })
})

describe('能力限权（ADR-0008d）', () => {
  it('classifyCapability: local/read/dangerous', () => {
    expect(classifyCapability('generateRaw')).toBe('dangerous')
    expect(classifyCapability('setChatMessages')).toBe('dangerous')
    expect(classifyCapability('createChatMessages')).toBe('dangerous')
    expect(classifyCapability('deleteChatMessages')).toBe('dangerous')
    expect(classifyCapability('sendMessage')).toBe('dangerous') // 卡驱动写入对话
    expect(classifyCapability('setChatInput')).toBe('dangerous') // 卡填 EMIYA 真输入框
    expect(classifyCapability('notify')).toBe('read') // toastr → 通知，无副作用
    expect(classifyCapability('saveCardStorage')).toBe('read') // 卡偏好持久化，按卡隔离
    expect(classifyCapability('getWorldbook')).toBe('read')
    expect(classifyCapability('getChatMessages')).toBe('read')
    expect(classifyCapability('getVariables', { type: 'global' })).toBe('read')
    expect(classifyCapability('getVariables', { type: 'message' })).toBe('local')
    expect(classifyCapability('somethingWeird')).toBe('unknown')
  })

  it('resolveCapability: dangerous 默认拒，read 默认允，opt-in 放行', () => {
    expect(resolveCapability('generateRaw').allow).toBe(false)
    expect(resolveCapability('getWorldbook').allow).toBe(true)
    expect(resolveCapability('notify').allow).toBe(true) // 卡的 toast 反馈默认可见
    expect(resolveCapability('generateRaw', { dangerous: true }).allow).toBe(true)
    expect(resolveCapability('sendMessage').allow).toBe(false)
    expect(resolveCapability('sendMessage', { dangerous: true }).allow).toBe(true)
    expect(resolveCapability('setChatInput').allow).toBe(false)
    expect(resolveCapability('setChatInput', { dangerous: true }).allow).toBe(true)
    expect(resolveCapability('getWorldbook', { read: false }).allow).toBe(false)
    expect(resolveCapability('unknownCap').allow).toBe(false)
  })

  it('makeCapabilityHandler: read 放行取 provider / dangerous 默认拒 / opt-in 放行', async () => {
    const h = makeCapabilityHandler({ policy: { dangerous: false }, providers: { getWorldbook: async () => [{ x: 1 }] } })
    await expect(h('getWorldbook', {})).resolves.toEqual([{ x: 1 }])
    await expect(h('getWorldInfo', {})).resolves.toEqual([])
    await expect(h('generateRaw', {})).rejects.toThrow(/default-denied/)
    const h2 = makeCapabilityHandler({ policy: { dangerous: true }, providers: { generateRaw: async () => 'reply' } })
    await expect(h2('generateRaw', {})).resolves.toBe('reply')
  })

  it('能力桥 round-trip：运行时 requestCap ↔ 父 capabilityHandler（放行 + 拒绝）', async () => {
    const policy = { dangerous: false }
    let channel
    const controller = new MvuHostController({
      send: (m) => channel.handleMessage(m), // 父→运行时 直连
      capabilityHandler: async (cap, args) => {
        const r = resolveCapability(cap, policy, args)
        if (!r.allow) throw new Error(r.reason)
        return { ok: cap }
      },
    })
    channel = createCapChannel((m) => controller.onMessage(m))

    await expect(channel.requestCap('getWorldbook', { book: 'b' })).resolves.toEqual({ ok: 'getWorldbook' })
    await expect(channel.requestCap('generateRaw', {})).rejects.toThrow(/default-denied/)
    policy.dangerous = true
    await expect(channel.requestCap('generateRaw', {})).resolves.toEqual({ ok: 'generateRaw' })
  })
})

describe('th-api: 卡驱动"写入对话" triggerSlash /send → sendMessage 能力', () => {
  it('/send <文本> 路由到 sendMessage 能力；非 /send 与空 /send 不发', async () => {
    const calls = []
    const requestCap = (cap, args) => { calls.push([cap, args]); return Promise.resolve('') }
    const win = {}
    installTavernHelperApi(win, { requestCap })

    await win.triggerSlash('/send 你好世界')
    expect(calls).toEqual([['sendMessage', { text: '你好世界' }]])

    calls.length = 0
    await win.triggerSlash('/echo x') // 其余 slash：安全降级，不发消息
    await win.triggerSlash('/send   ') // 空 /send：不发
    expect(calls).toEqual([])
  })

  it('/send 被拒时传播 rejection（不静默假成功，让卡走降级）', async () => {
    const win = {}
    installTavernHelperApi(win, { requestCap: () => Promise.reject(new Error('dangerous default-denied')) })
    await expect(win.triggerSlash('/send hi')).rejects.toThrow(/default-denied/)
  })
})
