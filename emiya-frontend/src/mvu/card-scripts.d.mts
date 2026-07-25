export type MvuScriptKind = 'bundle' | 'schema' | 'logic' | 'ui' | 'data'
export interface MvuScript { name: string; code: string; kind: MvuScriptKind }

export declare function classifyMvuScript(content: string): MvuScriptKind
export declare function extractMvuScripts(
  cardData: unknown,
  opts?: { includeUi?: boolean },
): { scripts: MvuScript[]; skipped: Array<{ name: string; reason: string }> }
export declare function cardHasMvuStateScripts(cardData: unknown): boolean
