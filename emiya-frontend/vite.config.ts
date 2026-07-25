import { fileURLToPath } from 'node:url'
import { readFile } from 'node:fs/promises'
import { defineConfig, type Plugin, type ViteDevServer } from 'vite'
import vue from '@vitejs/plugin-vue'

// ── MVU 卡运行时资产 ───────────────────────────────────────────────────────────
// 卡运行时跑在 `sandbox="allow-scripts"`（无 allow-same-origin）的**不透明源** iframe 里。
// 这类文档按 CORS 模式 fetch 同源 module 脚本会被拦，但 **classic `<script src>` 不走 CORS**——
// 于是运行时代码可以从 EMIYA 自身 origin 以普通脚本载入（已 MCP 实测：iframe 内 `location.origin`
// 为 `"null"`，脚本照样执行）。收益是**浏览器 HTTP 缓存**：dock 一份 + 每条交互消息一份 iframe
// 只下载/编译一次，而不是把整个 bundle 内联进每张 srcdoc。
//
// 一并自托 jQuery-UI 与 Font Awesome（含 webfonts）——全链路无第三方 CDN。
const RUNTIME_BASE = 'mvu-runtime/'
const ENTRIES: Record<string, string> = {
  'host.js': './src/mvu/mvu-host-entry.mjs', // 完整卡运行时：vendored stack + 卡脚本 + MVU 结算
  'view.js': './src/mvu/mvu-view-entry.mjs', // 只读视图运行时：jQuery + 状态快照
}
const FA_DIR = './node_modules/@fortawesome/fontawesome-free'
const JQUERY_UI = './node_modules/jquery-ui-dist/jquery-ui.min.js'

function mvuRuntimePlugin(): Plugin {
  let server: ViteDevServer | undefined
  const cache = new Map<string, string>()

  async function buildEntry(name: string): Promise<string> {
    const cached = cache.get(name)
    if (cached != null) return cached
    const { build } = await import('esbuild')
    const result = await build({
      entryPoints: [fileURLToPath(new URL(ENTRIES[name], import.meta.url))],
      bundle: true,
      format: 'iife', // classic 脚本：不透明源 iframe 可直接 <script src> 载入
      platform: 'browser',
      target: 'es2020',
      charset: 'utf8',
      write: false,
      // lodash/jQuery/zod 内联进 bundle。未压缩的完整运行时 ~4.6MB；压缩后 host.js ~471KB、
      // view.js ~100KB（后者只带 jQuery + 卡环境，故每条状态栏消息挂一份也不重）。
      minify: true,
    })
    const src = result.outputFiles[0].text
    cache.set(name, src)
    return src
  }

  const readVendor = (p: string) => readFile(fileURLToPath(new URL(p, import.meta.url)))

  // Font Awesome 的 CSS 里是 `url(../webfonts/…)`。字体请求**恒走 CORS**（不同于 classic 脚本与
  // 样式表），而运行时 iframe 是不透明源（`Origin: null`）→ 除非部署方给字体配
  // `Access-Control-Allow-Origin`，否则图标一律加载失败。把 woff2 内联成 data: URI 就不再有字体
  // 请求，**任何部署环境都不用配**。只留 woff2（现代浏览器全支持），丢掉体积翻倍的 ttf 回退。
  //
  // 用 core + 各 style 的分文件拼，而不是 all.min.css：后者为 v4/v5 兼容把同一个 woff2 引用了
  // 3 次，内联后体积直接 ×3（1.29MB vs 476KB）。
  const FA_PARTS = ['fontawesome.min.css', 'solid.min.css', 'regular.min.css', 'brands.min.css']
  let faCss: string | null = null
  async function fontAwesomeCss(): Promise<string> {
    if (faCss != null) return faCss
    const parts: string[] = []
    for (const p of FA_PARTS) parts.push((await readVendor(`${FA_DIR}/css/${p}`)).toString('utf8'))
    const raw = parts.join('\n')
    const fonts = new Map<string, string>()
    for (const m of raw.matchAll(/\.\.\/webfonts\/([\w-]+)\.woff2/g)) {
      if (!fonts.has(m[1])) {
        fonts.set(m[1], (await readVendor(`${FA_DIR}/webfonts/${m[1]}.woff2`)).toString('base64'))
      }
    }
    faCss = raw
      .replace(/,\s*url\(\.\.\/webfonts\/[\w-]+\.ttf\)\s*format\("truetype"\)/g, '')
      .replace(/\.\.\/webfonts\/([\w-]+)\.woff2/g,
        (_m, n: string) => `data:font/woff2;base64,${fonts.get(n) || ''}`)
    return faCss
  }

  return {
    name: 'mvu-runtime',
    configureServer(s) {
      server = s
      s.middlewares.use(async (req, res, next) => {
        const path = (req.url || '').split('?')[0]
        if (!path.startsWith('/' + RUNTIME_BASE)) return next()
        const rel = path.slice(RUNTIME_BASE.length + 1)
        // 运行时源码在 dev 会随 src/mvu/* 变动重打包，故禁缓存；vendored 资产不变，可长缓存。
        const send = (body: string | Buffer, type: string, immutable: boolean) => {
          res.setHeader('Content-Type', type)
          res.setHeader('Cache-Control', immutable ? 'public, max-age=31536000, immutable' : 'no-store')
          res.end(body)
        }
        try {
          if (ENTRIES[rel]) return send(await buildEntry(rel), 'text/javascript; charset=utf-8', false)
          if (rel === 'jquery-ui.js') return send(await readVendor(JQUERY_UI), 'text/javascript; charset=utf-8', true)
          if (rel === 'fontawesome.css') return send(await fontAwesomeCss(), 'text/css; charset=utf-8', true)
        } catch (e) {
          res.statusCode = 500
          res.end(`/* MVU runtime asset 失败: ${String(e)} */`)
          return
        }
        return next()
      })
    },
    async generateBundle() {
      for (const name of Object.keys(ENTRIES)) {
        this.emitFile({ type: 'asset', fileName: RUNTIME_BASE + name, source: await buildEntry(name) })
      }
      this.emitFile({ type: 'asset', fileName: RUNTIME_BASE + 'jquery-ui.js', source: await readVendor(JQUERY_UI) })
      this.emitFile({ type: 'asset', fileName: RUNTIME_BASE + 'fontawesome.css', source: await fontAwesomeCss() })
    },
    // 运行时 bundle 经 <script src> 进沙箱 iframe，模块级 HMR 换不掉已建的 iframe。故源码改动 →
    // 丢缓存（下次请求重跑 esbuild）+ 整页重载重建运行时。
    handleHotUpdate(ctx) {
      const file = ctx.file.replace(/\\/g, '/')
      if (!file.includes('/src/mvu/') || file.includes('.test.')) return
      cache.clear()
      server?.ws.send({ type: 'full-reload' })
      return []
    },
  }
}

export default defineConfig({
  plugins: [vue(), mvuRuntimePlugin()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      '/static': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: false,
  },
})
