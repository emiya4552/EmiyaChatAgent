// 消息 HTML 的**渲染路径分流**测试。这条链路出过一类隐蔽 bug：判定入口不止一个，
// 挂起面板冲刷时绕过了路由，非 MVU 卡的普通 LLM HTML 被拉起一整套卡运行时。故这里直接锁住
// 「什么 HTML + 什么会话状态 → 挂哪种运行时」。
import { describe, it, expect, beforeEach, vi } from 'vitest'

// createCardRuntime 会真建 iframe 并拉 bundle；这里替换成记录调用的假实现。
const created: Array<{ mode: string; scripts: unknown[]; storage: unknown; dangerous: boolean }> = []
vi.mock('../mvu/mvu-host-controller.mjs', () => ({
  RUNTIME_HOST: 'host',
  RUNTIME_VIEW: 'view',
  createCardRuntime: ({ mode, parent }: { mode: string; parent: HTMLElement }) => {
    const iframe = document.createElement('iframe')
    parent.appendChild(iframe)
    const controller = {
      ready: async () => {},
      loadCard: async (scripts: unknown[], opts: { dangerous: boolean; storage: unknown }) => {
        created.push({ mode, scripts, storage: opts.storage, dangerous: opts.dangerous })
      },
      setReads: () => {},
      setStat: () => {},
      renderUiHtml: () => {},
      dispose: () => { iframe.remove() },
    }
    return { controller, iframe }
  },
}))

const {
  mountHtmlIframes, setMvuCardScripts, setMvuCardStorage, setMvuCapabilityHandler,
  failMvuCardScripts, disposeMvuMessageRuntimes,
} = await import('./useHtmlIframeRender')

const utf8ToBase64 = (s: string) => btoa(String.fromCharCode(...new TextEncoder().encode(s)))

function mountHtml(html: string): HTMLElement {
  const root = document.createElement('div')
  const ph = document.createElement('div')
  ph.className = 'th-html-render'
  ph.setAttribute('data-content', utf8ToBase64(html))
  root.appendChild(ph)
  document.body.appendChild(root)
  mountHtmlIframes(root)
  return root
}

const flush = () => new Promise((r) => setTimeout(r, 0))

// 三类代表性 HTML
const PANEL = '<div><script>const ST_WIN = window.parent || window; ST_WIN.document.querySelector("#send_textarea")</script></div>'
const STATUS_BAR = '<div id="bar"></div><script>$("#bar").text(getVariables().stat_data.好感)</script>'
const PLAIN = '<div class="card"><h1>标题</h1></div><style>.card{color:red}</style>'

describe('消息 HTML 渲染路径分流', () => {
  beforeEach(() => {
    created.length = 0
    document.body.replaceChildren()
    disposeMvuMessageRuntimes()
    setMvuCapabilityHandler(async () => null, true)
  })

  it('MVU 卡：交互面板 → 完整卡运行时（带卡脚本 + 偏好）', async () => {
    setMvuCardStorage({ ww_agreement_accepted_v1: '1' })
    setMvuCardScripts([{ name: 'logic', code: 'x', kind: 'logic' }])
    mountHtml(PANEL)
    await flush()
    expect(created).toHaveLength(1)
    expect(created[0].mode).toBe('host')
    expect(created[0].scripts).toHaveLength(1) // 卡模块与面板 co-located
    expect(created[0].storage).toEqual({ ww_agreement_accepted_v1: '1' })
    expect(created[0].dangerous).toBe(true)
  })

  it('MVU 卡：只读状态栏 → 视图运行时（不为每条消息拉一份卡栈）', async () => {
    setMvuCardScripts([{ name: 'logic', code: 'x', kind: 'logic' }])
    mountHtml(STATUS_BAR)
    await flush()
    expect(created).toHaveLength(1)
    expect(created[0].mode).toBe('view')
    expect(created[0].scripts).toEqual([])
  })

  it('纯 HTML/CSS → 普通沙箱 iframe，不建任何卡运行时', async () => {
    setMvuCardScripts([{ name: 'logic', code: 'x', kind: 'logic' }])
    const root = mountHtml(PLAIN)
    await flush()
    expect(created).toHaveLength(0)
    const f = root.querySelector('iframe')
    expect(f).toBeTruthy()
    expect(f!.srcdoc).toContain('.card{color:red}')
  })

  it('非 MVU 卡：够宿主窗口的 HTML **不得**被拉起完整卡运行时（回归）', async () => {
    setMvuCardScripts([]) // [] = 确定不是 MVU 卡
    mountHtml(PANEL)
    await flush()
    expect(created.map((c) => c.mode)).not.toContain('host')
  })

  it('卡脚本在途时挂起，冲刷时**重走路由**而非无条件挂完整运行时（回归）', async () => {
    // 这正是实测撞到的 bug：pjsk（非 MVU 卡）3 条普通 HTML 全被挂成完整卡运行时。
    // 时序：消息先渲染（_cardScripts 仍是 null）→ 稍后才定下"本会话没有卡脚本"。
    mountHtml(PANEL)
    await flush()
    expect(created).toHaveLength(0) // 挂起，什么都没建

    setMvuCardScripts([]) // 定下：非 MVU 卡
    await flush()
    expect(created.map((c) => c.mode)).not.toContain('host')
  })

  it('卡脚本在途时挂起，若确实是 MVU 卡 → 冲刷成完整卡运行时', async () => {
    mountHtml(PANEL)
    await flush()
    expect(created).toHaveLength(0)

    setMvuCardScripts([{ name: 'logic', code: 'x', kind: 'logic' }])
    await flush()
    expect(created).toHaveLength(1)
    expect(created[0].mode).toBe('host')
  })

  it('卡会话构建失败 → 挂起的面板落成可见错误框，**不静默降级**', async () => {
    const root = mountHtml(PANEL)
    await flush()
    failMvuCardScripts(new Error('拉卡失败'))
    await flush()
    expect(created).toHaveLength(0)
    const text = root.textContent || ''
    expect(text).toContain('卡运行时加载失败')
    expect(text).toContain('拉卡失败')
  })

  it('普通 iframe 也做 parent→window 重写（避免 LLM HTML 够父窗口时抛 SecurityError）', async () => {
    setMvuCardScripts([])
    const root = mountHtml('<div>x</div><style>a{}</style><script>var d = window.parent.document;</script>')
    await flush()
    const srcdoc = root.querySelector('iframe')!.srcdoc
    expect(srcdoc).toContain('var d = window.document;')
    // 我们自己的高度上报仍发给**真**父窗口
    expect(srcdoc).toContain('window.parent.postMessage')
  })
})
