// **只读视图运行时**的入口 —— 每条消息的状态栏 / 卡 UI HTML 跑在这里。
//
// 与完整卡运行时（mvu-host-entry）的差别只有两条：
//   1. 只带 jQuery，不带 lodash/zod/jQuery-UI（状态栏画当前态用不到，省下每条消息的解析成本）；
//   2. 不跑卡脚本，变量源是父窗口推来的 stat_data 快照（`createSnapshotMvu`）。
// 卡看到的 **API 表面完全相同**——两边都只经 `installCardEnv` 装配（见 card-env.mjs 顶注）。

import $ from 'jquery'
import { createRuntimeCore, createSnapshotMvu, MVU_MSG } from './runtime-core.mjs'
import { mvuLog } from './mvu-log.mjs'

const log = mvuLog.scope('View')
const win = window

win.$ = win.jQuery = $
const mvu = createSnapshotMvu({})
win.Mvu = mvu
// 变量结构注册属于**结算引擎**（只完整运行时有）。视图运行时不结算，故收下即忽略——
// 只为让偶尔调它的卡 HTML 不炸，不做任何超额实现。
win.registerMvuSchema = (schema) => schema

const core = createRuntimeCore(win, { mvu, log })
core.post({ __mvu: MVU_MSG, type: 'ready' })
log.debug('视图运行时 ready')
