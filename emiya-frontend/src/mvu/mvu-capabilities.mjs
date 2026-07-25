// MVU 卡宿主能力分层 + 限权策略（ADR-0008d D2）。纯逻辑，Node/Vitest 可测。
//
// 三层：
//   local     —— 安全，Host 内本地做，不走父窗口（对本回合 stat_data 读写、DOM/toastr）
//   read      —— 只读，Bridge 中介，默认允许（世界书、全局变量读）
//   dangerous —— 写/花钱，Bridge 中介 + 后端端点，**默认拒绝**（卡调 LLM、卡改会话楼层）

const LOCAL = new Set([
  'insertOrAssignVariables', 'deleteVariable', 'getvar', 'setvar',
])
const READ = new Set([
  'getWorldbook', 'getWorldInfo', 'getLorebook', 'getCharLorebooks',
  'getChatMessages', // 读会话楼层（卡 UI 读历史，如飞讯终端）
  // ADR-6：卡 toastr → EMIYA 通知（显示一条 toast）。无副作用/不花钱/不改会话 → 归 read（默认允许）。
  'notify',
  // 卡的 localStorage 偏好持久化（协议已接受 / 悬浮窗位置 / 面板折叠态）。写的是浏览器本地、且被父窗口
  // 限制在按卡隔离的命名空间里，碰不到 JWT，也不花钱/不改会话 → 同 notify 归 read。
  'saveCardStorage',
])
const DANGEROUS = new Set([
  'generateRaw', 'generate', 'setChatMessages', 'createChatMessages', 'deleteChatMessages',
  // 卡驱动"写入对话"：卡替用户发一条消息并触发生成（角色创建自动开场、选项式推进等）。
  // 花 token + 推进 RP，故归 dangerous；但可见、用户点卡内按钮触发，是危险里最温和的一类。
  'sendMessage',
  // ADR-6：卡把开场提示词填进 #send_textarea + 派发 input（不点发送，等用户手动发，如 WuWa 开启旅程）。
  // 沙箱里那是隐藏假框，故把值桥回父窗口写进 EMIYA 真输入框。仅"填入"、不发送，是危险里最温和的；随
  // 假发送 DOM（dangerous 时才装）一起触发，归 dangerous 保持一致。
  'setChatInput',
])

/** 分类一个能力。`getVariables({type:'global'})` 归 read（读全局会话变量），否则归 local（本回合 stat_data）。 */
export function classifyCapability(cap, args) {
  if (cap === 'getVariables') {
    return args && args.type === 'global' ? 'read' : 'local'
  }
  if (LOCAL.has(cap)) return 'local'
  if (READ.has(cap)) return 'read'
  if (DANGEROUS.has(cap)) return 'dangerous'
  return 'unknown'
}

export const defaultCapabilityPolicy = {
  read: true, // 只读默认允许
  dangerous: false, // 危险默认拒绝（per-conversation 显式开启才放行）
  allowUnknown: false, // 未知能力默认拒绝（有界失败）
}

/** 决定放行与否。返回 {allow, tier, reason?}。dangerous/unknown 默认 deny。 */
export function resolveCapability(cap, policy = defaultCapabilityPolicy, args) {
  const tier = classifyCapability(cap, args)
  const p = { ...defaultCapabilityPolicy, ...(policy || {}) }
  switch (tier) {
    case 'local':
      return { allow: true, tier }
    case 'read':
      return { allow: p.read !== false, tier, reason: p.read !== false ? undefined : 'read disabled' }
    case 'dangerous':
      return { allow: p.dangerous === true, tier, reason: p.dangerous === true ? undefined : 'dangerous cap default-denied (需 per-conversation 开启)' }
    default:
      return { allow: p.allowUnknown === true, tier, reason: p.allowUnknown === true ? undefined : `unknown cap: ${cap}` }
  }
}

/**
 * 生成 MvuHostController 用的 capabilityHandler（ADR-0008d）。按 `resolveCapability` 裁决：
 *   - 拒绝 → throw（Bridge 回 cap-result ok:false）。
 *   - 放行 → 若给了 `providers[cap]` 就调它取真实数据（如后端 getWorldbook）；否则安全默认
 *     （getWorldbook→[]，其余→null）。
 * `providers` 里放接后端/EMIYA 数据的实现（read 类）；dangerous 类需 policy.dangerous=true
 * 且提供对应 provider（如 generateRaw/setChatMessages 接后端端点）才会真正执行。
 */
export function makeCapabilityHandler({ policy, providers = {} } = {}) {
  return async function capabilityHandler(cap, args) {
    const r = resolveCapability(cap, policy, args)
    if (!r.allow) throw new Error(r.reason || `capability denied: ${cap}`)
    if (typeof providers[cap] === 'function') return providers[cap](args)
    if (cap === 'getWorldbook' || cap === 'getWorldInfo' || cap === 'getLorebook') return []
    return null
  }
}
