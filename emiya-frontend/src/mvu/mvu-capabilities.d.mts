import type { CapabilityHandler } from './mvu-host-controller.mjs'

export type CapabilityTier = 'local' | 'read' | 'dangerous' | 'unknown'
export interface CapabilityPolicy { read?: boolean; dangerous?: boolean; allowUnknown?: boolean }

export declare function classifyCapability(cap: string, args?: unknown): CapabilityTier
export declare const defaultCapabilityPolicy: Required<CapabilityPolicy>
export declare function resolveCapability(
  cap: string, policy?: CapabilityPolicy, args?: unknown,
): { allow: boolean; tier: CapabilityTier; reason?: string }
export declare function makeCapabilityHandler(opts?: {
  policy?: CapabilityPolicy
  providers?: Record<string, (args: any) => unknown>
}): CapabilityHandler
