import type { MvuScript } from './card-scripts.mjs'

export declare const MVU_MSG: 1
export declare const RUNTIME_HOST: 'host'
export declare const RUNTIME_VIEW: 'view'
export type RuntimeMode = 'host' | 'view'

export type CapabilityHandler = (cap: string, args: unknown) => Promise<unknown>

export interface MvuTurnInput {
  base_stat?: Record<string, unknown>
  raw_reply?: string
  tool_calls?: unknown[]
  double_ai_ops?: unknown[]
  constraints?: Record<string, unknown>
}
export interface MvuTurnResult {
  stat_data: Record<string, unknown>
  diag: Record<string, unknown>
}

export declare function runtimeAssetBase(): string

export declare class MvuHostController {
  constructor(opts?: { send?: (msg: unknown) => void; capabilityHandler?: CapabilityHandler })
  ready(): Promise<void>
  fail(err: unknown): void
  onMessage(data: unknown): void
  loadCard(scripts: MvuScript[], opts?: { dangerous?: boolean; storage?: Record<string, string> }): Promise<boolean>
  applyTurn(input?: MvuTurnInput): Promise<MvuTurnResult>
  setReads(chatMessages: unknown[], globalVars: Record<string, unknown>): void
  setStat(statData: Record<string, unknown>): void
  renderUiHtml(html: string): void
  dispose(): void
}

export declare function buildRuntimeDoc(mode: RuntimeMode, assetBase: string): string

export declare function createCardRuntime(opts?: {
  mode?: RuntimeMode
  sandbox?: string
  parent?: HTMLElement
  capabilityHandler?: CapabilityHandler
  visible?: boolean
  inline?: boolean
}): { controller: MvuHostController; iframe: HTMLIFrameElement }
