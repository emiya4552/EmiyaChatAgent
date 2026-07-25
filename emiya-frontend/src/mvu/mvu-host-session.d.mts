import type { MvuScript } from './card-scripts.mjs'
import type { CapabilityHandler, MvuTurnInput, MvuTurnResult, createCardRuntime } from './mvu-host-controller.mjs'

export declare class MvuHostSession {
  constructor(opts?: {
    runtimeFactory?: typeof createCardRuntime
    includeUi?: boolean
    capabilityHandler?: CapabilityHandler
    visible?: boolean
    hostContainer?: HTMLElement | null
    dangerous?: boolean
    storage?: Record<string, string>
  })
  readonly loaded: boolean
  readonly iframe: HTMLIFrameElement | null
  readonly scripts: MvuScript[]
  init(cardData: unknown): Promise<{
    ok: boolean
    reason?: string
    scripts?: Array<{ name: string; kind: string }>
    skipped?: Array<{ name: string; reason: string }>
  }>
  applyTurn(sync: MvuTurnInput): Promise<MvuTurnResult>
  setReads(chatMessages: unknown[], globalVars: Record<string, unknown>): void
  dispose(): void
}
