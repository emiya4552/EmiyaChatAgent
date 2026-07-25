// **完整卡运行时**的入口 —— 由 vite.config 的 mvuRuntimePlugin 用 esbuild 打成自包含 classic
// bundle，经 `<script src>` 从 EMIYA 自身 origin 载入沙箱 iframe（见 mvu-host-controller 的
// buildRuntimeDoc）。一跑就装 Vendored Stack + 薄 Mvu 层 + 卡环境 + 能力桥，然后 postMessage
// 'ready' 给父窗口。
import { bootMvuHost } from './mvu-host-bootstrap.mjs'

bootMvuHost().catch((e) => {
  // 装配失败也告知父窗口，避免父端一直等 ready
  try {
    window.parent.postMessage({ __mvu: 1, type: 'boot-failed', error: String((e && e.stack) || e) }, '*')
  } catch { /* ignore */ }
  console.error('[MVU] 完整卡运行时 boot 失败:', e)
})
