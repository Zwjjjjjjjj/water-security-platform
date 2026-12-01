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

/** 仅取关联结果（关联模块专用，避免拉全量） */
export async function fetchAssociation(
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

/** 服务端 → 客户端消息 */
export type ServerMessage =
  | { type: 'snapshot'; dataset: string; time_ms: number; payload: ScenarioBundle }
  | { type: 'observation'; data: any }
  | { type: 'fused_track'; data: any }
  | { type: 'alert'; data: Event }
  | { type: 'quality'; data: Quality }
  | { type: 'pong' }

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

  constructor(
    private readonly onMessage: (msg: ServerMessage) => void,
    private readonly onStatus?: (status: 'connecting' | 'live' | 'offline') => void,
  ) {}

  connect(dataset: string, timeMs = 0): void {
    this.closed = false
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    const host = import.meta.env.VITE_API_WS || `${proto}://${location.host}${API_BASE}`
    const url = `${host}/stream?dataset=${encodeURIComponent(dataset)}&t=${timeMs}`

    this.onStatus?.('connecting')
    try {
      this.ws = new WebSocket(url)
    } catch (e: any) {
      this.scheduleRetry(dataset, timeMs)
      return
    }

    this.ws.onopen = () => {
      this.retry = 0
      this.onStatus?.('live')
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
    const delay = Math.min(15000, 1000 * 2 ** (this.retry - 1))
    if (this.timer) window.clearTimeout(this.timer)
    this.timer = window.setTimeout(() => this.connect(dataset, timeMs), delay)
  }

  send(msg: ClientMessage): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(msg))
    }
  }

  close(): void {
    this.closed = true
    if (this.timer) window.clearTimeout(this.timer)
    this.ws?.close()
    this.ws = null
  }
}
