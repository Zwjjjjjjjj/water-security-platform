/**
 * 流式回放客户端 —— 把后端 WS 的消息接进前端 store。
 *
 * 【与既有 `api-client.ts` 的关系】
 * `api-client.ts` 里的 `RealtimeClient` 是**裸的传输层**（连、重连、发）。
 * 本模块是**语义层**：拆信封、查丢包、把观测写进 store。
 * 分开是为了让传输层可以被别的场景复用（比如未来的告警专用连接）。
 *
 * 【D1 决策的口径】
 * > 后端决定回放进度，前端保留 RAF 做画面插值。
 * > 现有离线回放继续用前端时钟。进入流式回放后，
 * > 后端会话负责播放进度，前端收到观测就更新状态。
 *
 * 所以这里的职责边界是：
 * - **tick** → 只用来**校准**前端播放头（消除累积漂移），不接管播放
 * - **observation** → 立即写进 store，前端按观测到达**更新状态**
 * - 前端 RAF 仍然跑，负责 60fps 的画面插值
 *
 * 【丢包处理 —— 这是本模块最重要的逻辑】
 * 流消息带 `seq`，客户端记住最大 seq。
 * 收到 `seq != last_seq + 1` 说明中间有消息丢了
 * （慢客户端队列溢出 / 网络抖动 / 服务重启）。
 * 此时**不能**拿残缺数据继续渲染 ——
 * 界面会画出「看起来正常但其实少了一条航迹」的画面。
 * 正确做法：**重新拉取当前状态**（`/api/snapshot` + `/api/alerts`）。
 */

import { reactive } from 'vue'
import { API_BASE, RealtimeClient, fetchSnapshot } from './api-client'
import type { AlertRecord, ServerMessage } from './api-client'

/** 后端流消息信封 —— 字段与 `services/api/stream/protocol.py` 一致 */
export interface StreamEnvelope {
  type: string
  stream_id: string
  seq: number
  ts_ms: number
  data: any
}

/** 一条观测 —— 与后端 `Observation.to_dict()` 一致 */
export interface StreamObservation {
  obs_id: string
  time_ms: number
  source_id: string
  target_id?: string
  east_m?: number
  north_m?: number
  lat?: number
  lon?: number
  depth_m?: number
  speed_mps?: number
  course_deg?: number
  source_track_id?: string
}

export type StreamStatus = 'idle' | 'connecting' | 'live' | 'offline' | 'recovering'

/**
 * 告警列表 —— 前端展示用。
 *
 * 【为什么告警要单独一份，不塞进 livePositions】
 * 告警是**事件**，不是**状态**：
 * - 位置是「现在在哪」，会一直变
 * - 告警是「发生过什么」，会累积、会被确认
 * 两者生命周期不同，混在一起会互相污染。
 */
export const alertList = reactive<AlertRecord[]>([])

/** 告警统计 —— 界面徽标用 */
export const alertStats = reactive({
  total: 0,
  unacked: 0,
  acked: 0,
})

/** 流会话状态 —— 供界面显示「实时回放」徽标与统计 */
export const streamState = reactive({
  status: 'idle' as StreamStatus,
  streamId: '',
  dataset: '',
  /** 已收到的观测条数 */
  observationCount: 0,
  /** 最近一次消息的 seq */
  lastSeq: -1,
  /** 检测到的序号缺口次数 */
  gapCount: 0,
  /** 最近一次消息到达延迟（毫秒，服务端 ts_ms → 本地） */
  lastLatencyMs: 0,
  /** 服务端权威回放时刻 */
  serverTimeMs: 0,
  /** 数据集时长 */
  durationMs: 0,
  /** 最近一次错误 */
  lastError: '' as string,
})

/**
 * 观测累积缓冲 —— 按 source_id 存最近位置。
 *
 * 【为什么按源存「最近一条」而不是全部历史】
 * 实时模式的画面只需要每个源的**当前**位置。
 * 保留全部历史会让内存随回放时长线性增长，
 * 且旧位置与新位置在同一个图层里会画出一堆拖影。
 * 历史航迹由 `GET /api/snapshot` 的完整 bundle 负责。
 */
export const livePositions = reactive<Record<string, StreamObservation>>({})

let client: RealtimeClient | null = null
let started = false

/** 丢包后重新拉取状态的回调 —— 由 useWaterDemo 注入 */
let onResync: (() => Promise<void>) | null = null

/**
 * 设置重同步回调。
 *
 * 【为什么用注入而不是直接 import】
 * `useWaterDemo.ts` 与本模块互相 import 会形成循环依赖，
 * 在 ESM 下初始化顺序不确定，容易拿到 `undefined`。
 */
export function setResyncHandler(fn: () => Promise<void>): void {
  onResync = fn
}

/**
 * 处理一条流消息。
 *
 * 导出以便测试直接喂数据，不必真的连 WS。
 */
export function handleStreamMessage(msg: ServerMessage): void {
  const env = msg as unknown as StreamEnvelope
  if (!env || typeof env.type !== 'string') return

  // -- 丢包检测 --
  //
  // 【判定口径：只看「观测」消息】
  //
  // seq 是**流内**递增的，不同类型共用同一个序列。
  // 但**不是每条消息都该期待 seq 连续**：
  //
  //   · observation —— 高频、密集，是流的主体
  //   · tick        —— 每秒 1 条
  //   · alert       —— 每次回放一轮才几条
  //
  // 之前对**所有**类型都检查 `seq == lastSeq + 1`，
  // 结果一条 alert 就触发一次 resync ——
  // 因为 alert 前面隔着成百上千条 observation，
  // 它的 seq 自然是 lastSeq + N，绝不等于 lastSeq + 1。
  //
  // 实测后果：每分钟上千次 /api/snapshot + /api/alerts 全量拉取，
  // 而这些 HTTP 响应与 WS 推送**互相竞态** ——
  // 拉回来的快照可能比刚推来的告警更旧，
  // 于是界面上的告警 ID 一直停在几轮之前，
  // 点「确认」会被服务端判为「已过期」（HTTP 409）。
  //
  // 现在只对 observation 做严格连续性检查：
  // 观测是密集流，中间真丢一条就说明数据有缺口，必须重拉；
  // 而稀疏消息的 seq 跳跃是**正常**的。
  if (env.type === 'observation') {
    if (streamState.lastSeq >= 0 && env.seq !== streamState.lastSeq + 1) {
      streamState.gapCount += 1
      void resync()
    }
  }
  if (env.seq > streamState.lastSeq) {
    streamState.lastSeq = env.seq
  }

  // -- 到达延迟 --
  if (env.ts_ms) {
    streamState.lastLatencyMs = Math.max(0, Date.now() - env.ts_ms)
  }

  switch (env.type) {
    case 'hello': {
      streamState.streamId = env.data?.stream_id ?? env.stream_id
      streamState.dataset = env.data?.dataset ?? ''
      streamState.durationMs = env.data?.duration_ms ?? 0
      streamState.serverTimeMs = env.data?.time_ms ?? 0
      break
    }
    case 'tick': {
      // 只用于校准播放头 —— 不接管播放
      streamState.serverTimeMs = env.data?.time_ms ?? streamState.serverTimeMs
      break
    }
    case 'observation': {
      const obs = env.data as StreamObservation
      if (!obs || !obs.source_id) break
      livePositions[obs.source_id] = obs
      streamState.observationCount += 1
      break
    }
    case 'alert': {
      // M7：服务端判定出的新告警 —— 追加到列表
      const rec = env.data as AlertRecord & { superseded_alert_ids?: string[] }
      if (!rec || !rec.alert_id) break
      // 【先移除被取代的旧告警】
      // 回放每 30 秒一轮，每轮同一目标都会产生一条新告警。
      // 服务端会把「这条新告警取代了哪些旧告警」一起推过来
      // —— 客户端照单移除即可，不必自己猜该删谁。
      //
      // 【为什么必须由服务端指定】
      // 客户端若按 (rule_id, target_id) 自己猜该删哪条，
      // 可能误删别处带来的、其实还有效的记录。
      const supersededIds = rec.superseded_alert_ids
      if (supersededIds && supersededIds.length > 0) {
        const gone = new Set(supersededIds)
        for (let i = alertList.length - 1; i >= 0; i -= 1) {
          if (gone.has(alertList[i].alert_id)) alertList.splice(i, 1)
        }
      }
      // 【按去重键清掉同键的旧告警】
      //
      // 【为什么不能只靠 superseded_alert_ids】
      // 服务端的 `supersede_others` **会跳过已确认的记录** ——
      // 已确认的是「用户处理过的历史」，不该被改写状态。
      // 于是当一条告警被确认过之后，后续轮次的新告警推过来时，
      // `superseded_alert_ids` 是空的（没有东西被取代）。
      //
      // 结果：客户端列表里会同时留着「已确认的旧那条」和「未确认的新那条」，
      // 同一个目标出现两条 —— 实测 18 条里 T003 出现 4 次。
      //
      // 【这里的取舍】
      // 服务端把「取代了谁」作为权威事实推过来，是为了防止客户端乱删。
      // 但**同一去重键**的告警本来就只应有一条「当前有效」——
      // 这是服务端 `AlertStore.find_by_key` 的既定语义。
      // 所以这里按 (rule_id, target_id) 清理是安全的：
      // 只删**同键**的，不碰别的目标的。
      //
      // 【为什么不清已确认的】
      // 已确认的告警是用户处理过的记录，保留它有价值
      // （「这个目标我确认过，但又在出问题」正是排查线索）。
      // 所以这里只删「未确认的同键旧告警」——
      // 它们才是「这条待办已经被新一轮取代了」的僵尸。
      const stale: number[] = []
      for (let i = 0; i < alertList.length; i += 1) {
        const old = alertList[i]
        if (old.alert_id === rec.alert_id) continue
        if (old.acked) continue
        if (old.rule_id === rec.rule_id && old.target_id === rec.target_id) {
          stale.push(i)
        }
      }
      for (let i = stale.length - 1; i >= 0; i -= 1) {
        alertList.splice(stale[i], 1)
      }
      // 去重 —— 同一 ID 只保留一条
      // （seq 缺口重同步时可能收到重复推送）
      const idx = alertList.findIndex((a) => a.alert_id === rec.alert_id)
      if (idx >= 0) {
        alertList[idx] = rec
      } else {
        alertList.unshift(rec)
      }
      refreshAlertStats()
      break
    }
    case 'alert_ack': {
      // M7：其他客户端确认了告警 —— 同步本地的确认状态
      const rec = env.data as AlertRecord
      if (!rec || !rec.alert_id) break
      const idx = alertList.findIndex((a) => a.alert_id === rec.alert_id)
      if (idx >= 0) {
        alertList[idx] = rec
      } else {
        alertList.unshift(rec)
      }
      refreshAlertStats()
      break
    }
    case 'error': {
      streamState.lastError = env.data?.message ?? '未知错误'
      break
    }
    default:
      break
  }
}

/**
 * 重新计算告警统计。
 */
export function refreshAlertStats(): void {
  alertStats.total = alertList.length
  alertStats.acked = alertList.filter((a) => a.acked).length
  alertStats.unacked = alertStats.total - alertStats.acked
}

/**
 * 拉取告警全量 —— 刷新页面 / WS 重连后用。
 *
 * 【为什么必须有这一步】
 * WS 只推**增量**（新产生的告警）。
 * 页面刷新后连接是新的，历史告警（包括已确认的）收不到。
 * 只有这个接口能恢复完整列表。
 *
 * 【为什么是「合并」而不是「整体替换」】
 * HTTP 响应与 WS 推送**互相竞态**：
 * 全量请求发出后、响应回来之前，WS 可能已经推来了更新的告警。
 * 若整体替换，那条更新的告警就被旧快照覆盖掉了 ——
 * 界面上的告警 ID 停在几轮之前，点「确认」会被判为已过期。
 *
 * 合并规则：
 * · 服务端有的 ID → 以**服务端**为准（服务端是权威口径）
 * · 本地有、服务端没有的 ID → 保留
 *   （可能是 WS 刚推来的、还没被这次快照包含的更新）
 */
export async function loadAlerts(dataset?: string): Promise<void> {
  try {
    const { fetchAlerts } = await import('./api-client')
    const res = await fetchAlerts(dataset)
    const server = res.alerts || []
    const serverIds = new Set(server.map((a: any) => a.alert_id))
    // 本地有、服务端快照里没有的 —— 保留（可能是更晚的 WS 推送）
    const localOnly = alertList.filter((a) => !serverIds.has(a.alert_id))
    alertList.splice(0, alertList.length, ...server, ...localOnly)
    refreshAlertStats()
  } catch (e: any) {
    streamState.lastError = `告警加载失败：${e?.message || e}`
  }
}

/**
 * 确认告警 —— 落盘成功后才更新本地状态。
 *
 * 【为什么不先改本地再发请求】
 * 若先改本地、后端写失败 → 界面显示「已确认」，但实际没确认，
 * 刷新页面又变回未确认 —— 界面在骗人。
 * 正确顺序：等后端返回成功，再更新本地。
 */
export async function confirmAlert(
  alertId: string,
  acked = true,
): Promise<boolean> {
  try {
    const { ackAlert } = await import('./api-client')
    const res = await ackAlert(alertId, acked)
    const idx = alertList.findIndex((a) => a.alert_id === alertId)
    if (idx >= 0 && res.alert) {
      alertList[idx] = res.alert
    }
    refreshAlertStats()
    return true
  } catch (e: any) {
    streamState.lastError = `确认失败：${e?.message || e}`
    return false
  }
}

/**
 * 重新拉取当前状态 —— 丢包或重连后调用。
 */
export async function resync(): Promise<void> {
  if (streamState.status === 'recovering') return
  streamState.status = 'recovering'
  try {
    if (onResync) {
      await onResync()
    } else {
      // 兜底：至少把 bundle 拉回来
      await fetchSnapshot(undefined, 0)
    }
  } catch (e: any) {
    streamState.lastError = `重同步失败：${e?.message || e}`
  } finally {
    streamState.status = 'live'
  }
}

/**
 * 建立流连接。
 *
 * @param dataset 数据集名
 */
export function connectStream(dataset: string): void {
  if (started) return
  started = true

  client = new RealtimeClient(
    handleStreamMessage,
    (status) => {
      streamState.status = status
      if (status === 'offline') {
        // 断线后重连时，序号会从服务端当前 seq 继续 ——
        // 中间那段是**丢了**的，所以重连后必须重新拉状态。
        void resync()
      }
    },
  )
  client.connect(dataset, 0)
}

/** 断开流连接（页面卸载时调用）。 */
export function disconnectStream(): void {
  client?.close()
  client = null
  started = false
  streamState.status = 'idle'
}

/**
 * 用 tick 校准前端播放头。
 *
 * 【D1：前端保留 RAF 做画面插值，后端只提供校准】
 * 前端本地 RAF 推进的 `time_ms` 会随运行时长累积微小误差。
 * 这个函数返回「后端时刻 - 前端时刻」的差值，
 * 供播放头循环做一次**小幅修正**（而不是直接跳到后端时刻 ——
 * 直接跳会让画面在每次校准时抖一下）。
 */
export function getClockDrift(localTimeMs: number): number {
  if (!streamState.serverTimeMs) return 0
  return streamState.serverTimeMs - localTimeMs
}
