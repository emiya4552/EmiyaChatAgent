export declare function stripModuleSyntax(code: string): string
export declare function rewriteParentToWindow(code: string): string
export declare function prepareCardCode(sc: { code?: string; kind?: string } | null | undefined): string
export declare function needsCardRuntime(html: string): boolean
export declare function needsCardEnv(html: string): boolean
export declare function renderCardHtml(win: Window, html: string, onHeight: (height: number) => void): void
