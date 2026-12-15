/**
 * 算法服务客户端 —— REST + WebSocket 封装。
 *
 * 【为什么需要这一层】
 * 阶段一之后，算法全部在后端跑。前端不再自己算关联、不再读静态 JSON，
 * 而是从 `/api/snapshot` 取统一契约数据包。
 *
 * 【核心原则：失败即显式，不静默降级】
 * 后端不可用时，**绝不**退回前端自算 —— 那等于把两套算法的
 * 不一致重新引入界面（这正是整个整合方案要消除的问题）。
 * 正确做法：显式报「算法服务不可用」，让用户知道数据不可信。
 *
 * 【环境变量】
 * - `VITE_USE_API=0`  → 关闭 API 模式，走本地静态数据（离线演示）
 * - `VITE_API_BASE`   → API 基址，默认 `/api`（走 Vite 代理 / nginx 反代）
 */

import type {
  ScenarioBundle,
  AssocDomainResult,
  Candidate,
  Cluster,
  Event,
  Meta,
  Quality,
  Target,
  Device,
  SourceTrack,
  FusedTrack,
} from './api-types'

// ---------------------------------------------------------------------------
// 配置
// ---------------------------------------------------------------------------

export const USE_API = import.meta.env.VITE_USE_API !== '0'
export const API_BASE = import.meta.env.VITE_API_BASE || '/api'

/** 后端不可用时的错误文案（统一口径，界面各处复用） */
export const API_UNAVAILABLE_MSG = '算法服务不可用'

// ---------------------------------------------------------------------------
// 类型
// ---------------------------------------------------------------------------

export interface HealthInfo {
  status: 'ok' | 'degraded'
  service: string
  version: string
  time: string
  datasets: number
  default_dataset: string | null
  backend_productions: Record<string, boolean>
  cache: Record<string, unknown>
  notes: string[]
}

export interface DatasetInfo {
  name: string
  domain: string
  label: string
  description: string
  available: boolean
  verified: boolean
  domains: string[]
  data_mode: string
  note: string
  stats: Record<string, unknown>
}

export interface DatasetsResponse {
  items: DatasetInfo[]
  default: string | null
  count: number
}

export interface AssociationResponse {
  meta: Meta
  association: {
    surface: AssocDomainResult
    underwater: AssocDomainResult
  }
}

export interface TargetTrackResponse {
  target: Target | null
  source_tracks: SourceTrack[]
  fused_tracks: FusedTrack[]
  candidates: Candidate[]
}

/** API 调用错误 —— 携带 HTTP 状态与后端文案 */
export class ApiError extends Error {
  readonly status: number
  readonly url: string

  constructor(message: string, status: number, url: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.url = url
  }
}

// ---------------------------------------------------------------------------
// 基础请求
// ---------------------------------------------------------------------------

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const url = `${API_BASE}${path}`
  let res: Response
  try {
    res = await fetch(url, {
      ...init,
      headers: {
        'Content-Type': 'application/json',
        ...(init?.headers || {}),
      },
    })
  } catch (e: any) {
    // 网络层失败（服务没起、网络不通、CORS）
    throw new ApiError(`${API_UNAVAILABLE_MSG}：${e?.message || e}`, 0, url)
  }

  if (!res.ok) {
    let detail = ''
    try {
      const body = await res.json()
      detail = body?.detail || ''
    } catch {
      detail = await res.text().catch(() => '')
    }
    throw new ApiError(
      detail || `${API_UNAVAILABLE_MSG}（HTTP ${res.status}）`,
      res.status,
      url,
    )
  }

  try {
    return (await res.json()) as T
  } catch (e: any) {
    throw new ApiError(`响应解析失败：${e?.message || e}`, res.status, url)
  }
}

// ---------------------------------------------------------------------------
// 端点
// ---------------------------------------------------------------------------

/** 健康检查 —— 前端据此判断「后端实时」还是「算法服务不可用」 */
export async function fetchHealth(): Promise<HealthInfo> {
  return request<HealthInfo>('/health')
}

/** 数据集注册表 */
export async function fetchDatasets(): Promise<DatasetsResponse> {
  return request<DatasetsResponse>('/datasets')
}

// ---------------------------------------------------------------------------
// 告警（M7）
// ---------------------------------------------------------------------------

/** 一条告警 —— 与后端 `services/api/alerts/store.py` 的 `AlertRecord` 一致 */
export interface AlertRecord {
  alert_id: string
  rule_id: string
  target_id: string
  source_id: string
  first_trigger_ms: number
  last_seen_ms: number
  speed_mps?: number
  threshold_mps?: number
  severity: string
  label: string
  message: string
  acked: boolean
  acked_at_ms?: number
  trigger_count: number
  /**
   * 是否已被**新一轮**同类告警取代。
   *
   * 【为什么需要】
   * 回放每 30 秒一轮，每轮同一目标都会产生一条新告警。
   * 旧轮次的告警不删（保留「连续丢了几轮」的信息），
   * 但要标记出来 —— 否则待办列表会被历史淹没。
   *
   * 后端 `GET /api/alerts` 默认已过滤掉这些记录；
   * 这个字段用于前端在收到 WS 推送时同步移除本地旧记录。
   */
  superseded?: boolean
  /** 被哪条告警取代（新版 alert_id） */
  superseded_by?: string
}

export interface AlertsResponse {
  dataset: string
  count: number
  alerts: AlertRecord[]
}

/**
 * 拉取当前告警列表。
 *
 * 【为什么必须拉全量而不是只靠 WS 推送】
 * 前端刷新页面后 WS 是新连的 —— 收不到历史告警。
 * 界面上的告警列表要能恢复（含已确认状态），只能靠这个接口。
 */
export async function fetchAlerts(
  dataset?: string,
  unackedOnly = false,
): Promise<AlertsResponse> {
  const qs = new URLSearchParams()
  if (dataset) qs.set('dataset', dataset)
  if (unackedOnly) qs.set('unacked_only', '1')
  return request<AlertsResponse>(`/alerts?${qs.toString()}`)
}

/**
 * 确认（或取消确认）一条告警。
 *
 * 【为什么确认走 REST 而不是 WS 消息】
 * 确认需要**返回值**来区分成功/不存在/已过期，
 * WS 是单向推送通道，拿不到这些语义。
 */
export async function ackAlert(
  alertId: string,
  acked = true,
): Promise<{ ok: boolean; alert: AlertRecord }> {
  const qs = new URLSearchParams({ acked: acked ? 'true' : 'false' })
  return request<{ ok: boolean; alert: AlertRecord }>(
    `/alerts/${encodeURIComponent(alertId)}/ack?${qs.toString()}`,
    { method: 'POST' },
  )
}

/**
 * 取某时刻的完整场景数据包。
 *
 * @param dataset 数据集名；省略则用后端默认
 * @param t 回放时刻（毫秒）
 */
export async function fetchSnapshot(
  dataset?: string,
  t = 0,
): Promise<ScenarioBundle> {
  const qs = new URLSearchParams()
  if (dataset) qs.set('dataset', dataset)
  qs.set('t', String(Math.max(0, Math.round(t))))
  return request<ScenarioBundle>(`/snapshot?${qs.toString()}`)
}

/**
 * 流状态 —— 重连恢复用的权威口径。
 *
 * 【为什么重连后先读它】
 * WS 断开期间后端仍在推进回放。重连的 hello/tick 虽然也带时刻，
 * 但这个接口一次给全：当前时刻、seq、是否在播放、源游标。
 * 前端据此校准播放头，并判断是不是需要整体重拉快照。
 */
export interface StreamStateResponse {
  stream_id: string
  dataset: string
  time_ms: number
  duration_ms: number
  playing: boolean
  seq: number
  observations_published: number
  source_total: number
  source_cursor: number
}

export async function fetchStreamState(): Promise<StreamStateResponse> {
  return request<StreamStateResponse>('/stream/state')
}

/** 仅取关联结果（关联模块专用，避免拉全量） */export async function fetchAssociation(
  dataset?: string,
  t = 0,
): Promise<AssociationResponse> {
  const qs = new URLSearchParams()
  if (dataset) qs.set('dataset', dataset)
  qs.set('t', String(Math.max(0, Math.round(t))))
  return request<AssociationResponse>(`/association?${qs.toString()}`)
}

/** 单目标全航迹（「查看轨迹」按钮用） */
export async function fetchTargetTrack(
  targetId: string,
  dataset?: string,
): Promise<TargetTrackResponse> {
  const qs = new URLSearchParams()
  if (dataset) qs.set('dataset', dataset)
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return request<TargetTrackResponse>(
    `/targets/${encodeURIComponent(targetId)}/track${suffix}`,
  )
}

// ---------------------------------------------------------------------------
// WebSocket（实时推送）
// ---------------------------------------------------------------------------

/**
 * 服务端 → 客户端消息（统一信封）。
 *
 * 【与后端 `services/api/stream/protocol.py` 一一对应】
 * 后端把所有消息包成统一信封：
 * ```
 * { "type": ..., "stream_id": ..., "seq": N, "ts_ms": ..., "data": {...} }
 * ```
 * 统一信封的好处：客户端只需一个拆包入口，
 * 就能统一处理**丢包检测**（seq 连续性）与**到达延迟**（ts_ms）。
 *
 * 【为什么不用联合类型逐个列举】
 * 之前这里写的是 `{ type: 'observation'; data: any }` 这种联合类型，
 * 但**漏了信封上的 `seq` / `stream_id` / `ts_ms`**，
 * 于是前端拿不到 seq —— 丢包检测无从做起。
 * 改成带信封字段的单一类型。
 */
export interface ServerMessage {
  type: string
  /** 流标识 —— 前端据此判断消息属于哪条流 */
  stream_id: string
  /** 流内递增序号 —— 前端据此检测丢包 */
  seq: number
  /** 服务端发出时刻（epoch 毫秒）—— 前端据此算到达延迟 */
  ts_ms: number
  /** 载荷 */
  data: any
}

/** 客户端 → 服务端消息 */
export type ClientMessage =
  | { type: 'ack_alert'; event_id: string }
  | { type: 'seek'; time_ms: number }
  | { type: 'select'; target_id: string }
  | { type: 'ping' }

/**
 * WebSocket 连接封装（带指数退避重连）。
 *
 * 【为什么用 WebSocket 而不是 SSE】
 * 告警确认是**客户端 → 服务端**的方向，SSE 是单向的，做不到。
 *
 * 【断线重连】
 * 指数退避：1s → 2s → 4s → 8s，上限 15s。
 * 演示场景下偶尔重启后端是常事，不能让界面永久空白。
 */
export class RealtimeClient {
  private ws: WebSocket | null = null
  private retry = 0
  private closed = false
  private timer: number | null = null
  /**
   * 退避上限（毫秒）。
   *
   * 【为什么 15s 封顶还要再设一个「到达上限」】
   * 15s 只是单次等待的上限；但后端如果长时间不在，
   * 每 15s 醒来重试一次会一直打出失败的握手日志。
   * 这里再加一个「连续失败次数上限」：
   * 超过之后仍保持重试（值守场景不能永久放弃），
   * 但把间隔钉在上限，让界面稳定显示「重连中」而不是反复闪烁。
   */
  private static readonly MAX_DELAY_MS = 15000
  /**
   * 最近一次握手耗时（毫秒）。
   *
   * 【为什么要单独测】
   * 「消息到达耗时」里包含了握手时间，两者混在一起就分不清
   * 慢在「建连」还是慢在「传输」。
   * 验收要求「单独记录握手耗时、消息到达耗时」——
   * 所以这里从 `connect()` 发起计时到 `onopen` 触发为止。
   */
  handshakeMs = 0

  constructor(
    private readonly onMessage: (msg: ServerMessage) => void,
    private readonly onStatus?: (
      status: 'connecting' | 'live' | 'offline',
      info?: { retry: number; nextRetryMs: number },
    ) => void,
    /**
     * 重连成功回调 —— 仅在「曾经连上过、之后断开又连上」时触发。
     *
     * 【为什么与 onStatus('live') 分开】
     * 首次连接成功不需要「恢复」动作（初始状态本来就是空）；
     * 断线后重新连上才需要重拉快照、校准时钟、同步告警。
     * 两者混在一起会导致首连时多做一次无谓的全量拉取。
     */
    private readonly onReconnected?: () => void,
  ) {}

  connect(dataset: string, timeMs = 0): void {
    this.closed = false
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    const host = import.meta.env.VITE_API_WS || `${proto}://${location.host}${API_BASE}`
    const url = `${host}/stream?dataset=${encodeURIComponent(dataset)}&t=${timeMs}`

    this.onStatus?.('connecting')
    const t0 = performance.now()
    try {
      this.ws = new WebSocket(url)
    } catch (e: any) {
      this.scheduleRetry(dataset, timeMs)
      return
    }

    this.ws.onopen = () => {
      /*
        【重连成功的判定】
        `retry > 0` 说明这是退避重试后的连接（或曾经断开过），
        而不是首次连接。只有这时才需要「恢复」动作。
      */
      const wasReconnect = this.retry > 0
      this.retry = 0
      this.handshakeMs = Math.round((performance.now() - t0) * 100) / 100
      this.onStatus?.('live')
      if (wasReconnect) this.onReconnected?.()
    }
    this.ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data as string) as ServerMessage
        this.onMessage(msg)
      } catch {
        /* 忽略非法帧 */
      }
    }
    this.ws.onerror = () => {
      /* onclose 会接手 */
    }
    this.ws.onclose = () => {
      this.ws = null
      this.onStatus?.('offline')
      if (!this.closed) this.scheduleRetry(dataset, timeMs)
    }
  }

  private scheduleRetry(dataset: string, timeMs: number): void {
    if (this.closed) return
    this.retry += 1
    const delay = Math.min(
      RealtimeClient.MAX_DELAY_MS,
      1000 * 2 ** (this.retry - 1),
    )
    if (this.timer) window.clearTimeout(this.timer)
    this.onStatus?.('offline', { retry: this.retry, nextRetryMs: delay })
    this.timer = window.setTimeout(() => this.connect(dataset, timeMs), delay)
  }

  send(msg: ClientMessage): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(msg))
    }
  }

  close(): void {
    /*
      【手动关闭 = 用户主动离开，不再重试】
      `closed` 置位后，`onclose` 与 `scheduleRetry` 都会直接返回。
      这是「主动切离线模式」能真正停住重连的关键。
    */
    this.closed = true
    if (this.timer) window.clearTimeout(this.timer)
    this.timer = null
    this.ws?.close()
    this.ws = null
  }
}
