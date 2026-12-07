/**
 * 统一场景数据包的 TypeScript 类型。
 *
 * 【不要手工修改本文件】
 *   由 `scripts/gen_ts_types.py` 从 `contracts/scenario_bundle.schema.json` 生成。
 *   改契约请改 JSON Schema，然后重新运行生成脚本。
 *
 * 【这份类型代表什么】
 *   算法全部在后端跑，前端只做展示 —— 所以前端**不应**再出现
 *   任何代价计算、门限判定、指派逻辑。
 *   关联状态一律读 `association.surface.candidates[].state`。
 */

export interface ScenarioBundle {
  meta: Meta
  scene: Scene
  /** 感知设备清单（水面：雷达/AIS/光电；水下：声纳） */
  devices: Device[]
  /** 全局目标。id 命名：水面 T00x / 水下 U00x */
  targets: Target[]
  /** 各感知源的原始航迹（源点迹） */
  tracks: SourceTrack[]
  /** 多源融合后的统一航迹 */
  fused: FusedTrack[]
  association: Association
  /** 事件与告警 */
  events: Event[]
  quality?: Quality
  sonar_frame?: SonarFrame
  /** 声纳图像帧序列（目标识别模块的原始输入）。当前仅水下演示数据提供。 */
  sonar_frames?: SonarFrame[]
  /** 目标识别结论（后端统一输出，前端不再自行汇总 detections） */
  recognition?: Recognition
  timeline?: Timeline
}

export interface AssocCounts {
  confirmed: number
  pending: number
  unlinked: number
}

export interface AssocDomainResult {
  has_data?: boolean
  candidates?: Candidate[]
  clusters?: Cluster[]
  counts: AssocCounts
  /** 未参与任何配对的源航迹 */
  unlinked?: Record<string, any>[]
  /** 后端实测门限（雷达-AIS 200m / 光电-AIS 300m / 雷达-光电 600m）与偏差修正常量 */
  gates?: Record<string, any>
}

export interface Association {
  surface: AssocDomainResult
  underwater: AssocDomainResult
}

export interface Candidate {
  a: CandidateSide
  b: CandidateSide
  /** 空间残差（米）。后端取重叠段中位值 */
  dist?: number | null
  /** 时间残差（毫秒）。重叠段内逐配对点「另一方经过基准位置的时刻 − 基准时刻」的中位数；正值表示另一方更晚观测到同一位置。以 track_a 为基准。不可信时为 null（样本 < 3 / 插值跨度 > 300s / 时间范围不相交） */
  dt?: number | null
  /** 综合代价，越小越像同一目标 */
  cost?: number | null
  state: 'confirmed' | 'pending' | 'unlinked'
  /** 归属的全局目标号 */
  global_id?: string | null
  domain: 'surface' | 'underwater'
  /** 未关联原因（后端原文，如 median 2408.8m > gate 200.0m） */
  reject_reason?: string | null
  confidence?: 'high' | 'low' | null
  /** 重叠段样本数 */
  overlap?: number | null
  course_diff_deg?: number | null
  speed_diff_mps?: number | null
}

export interface CandidateSide {
  /** 设备编号，如 R01 */
  source_id: string
  kind: 'radar' | 'ais' | 'eo' | 'sonar'
  /** 后端原始航迹号 */
  track_id?: string | null
}

export interface Cluster {
  /** 簇编号（后端生成，如 UW001） */
  global_id: string
  /** 展示用全局目标号（如 U001）—— 与 targets[].global_track_id 对齐，便于界面上簇与目标列对应上 */
  display_id?: string
  members: Record<string, any>[]
  pair_costs?: Record<string, any>[]
  /** 簇内两两代价均值 */
  mean_cost: number
  /** 过门限配对占比 */
  pass_ratio?: number
  gate_pass?: boolean | null
  state: 'confirmed' | 'pending' | 'unlinked'
}

export interface Device {
  /** 设备编号，如 R01 / A01 / E01 / S01 */
  source_id: string
  /** 感知类型 —— 决定它参与哪个关联域 */
  kind: 'radar' | 'ais' | 'eo' | 'sonar'
  label: string
  status?: 'active' | 'offline' | 'maintenance' | 'unknown'
  state_label?: string
  /** 底图归一化横坐标 */
  view_u?: number
  /** 底图归一化纵坐标 */
  view_v?: number
  lat?: number
  lon?: number
  east_m?: number
  north_m?: number
  /** 覆盖范围。雷达/光电：radius_m + bearing_deg + angle_deg；声纳：radius_m + 波束节点 */
  coverage?: Record<string, any>
}

export interface Event {
  event_id: string
  time_ms: number
  level: 'info' | 'warning' | 'critical'
  /** 事件类别，便于前端筛选 */
  category?: 'association' | 'quality' | 'anomaly' | 'kinematics' | 'system'
  title: string
  description?: string
  target_id?: string | null
  domain?: 'surface' | 'underwater' | 'system'
  source_ids?: string[]
  data_mode?: string
  acknowledged?: boolean
}

export interface FusedTrack {
  global_track_id: string
  domain: 'surface' | 'underwater'
  samples: Sample[]
  /** 参与融合的源数量 */
  n_sources?: number
  sources?: string[]
  /** 融合模式：BOTH_MEASURED / A_ONLY / B_ONLY / BOTH_PREDICTED / N_MEASURED / SINGLE_SONAR_X / NONE */
  fusion_mode?: string
  confidence?: number | null
}

export interface Meta {
  /** 数据集标识，如 mtdsp_0305 */
  dataset: string
  /** 本次快照覆盖的域。mixed = 水面+水下合并 */
  domain: 'surface' | 'underwater' | 'mixed'
  /** 回放时刻（数据集内相对时基） */
  time_ms: number
  /** 数据集总时长 */
  duration_ms: number
  /** 数据集时基（t=0 对应的 epoch 秒）。前端据此把回放时刻换算成绝对时间，不再用本地常量——避免时区歧义导致 8 小时偏差 */
  time_base_epoch_s?: number
  /** 生成时刻 ISO8601 */
  generated_at?: string
  /** 后端算法版本标识 */
  pipeline_version?: string
  /** backend=本次实时组装；cache=命中预生成缓存。前端据此显示数据来源徽标 */
  source: 'backend' | 'cache'
  /** true 表示这是过期快照（后端产物比请求时刻新） */
  stale?: boolean
}

export interface Quality {
  level?: 'ok' | 'warning' | 'critical'
  by_source?: Record<string, any>[]
  /** 关联 P/R/F1、RMSE、NEES 等 */
  metrics?: Record<string, any>
}

export interface Sample {
  time_ms: number
  east_m?: number | null
  north_m?: number | null
  depth_m?: number | null
  view_u?: number | null
  view_v?: number | null
  speed_mps?: number | null
  course_deg?: number | null
  lat?: number | null
  lon?: number | null
  bearing_deg?: number | null
  range_m?: number | null
  update_status?: string | null
  utc?: string | null
  kind?: string | null
  data_mode?: string | null
  /** 位置协方差 xx（米²） */
  cov_xx?: number | null
  /** 位置协方差 yy（米²） */
  cov_yy?: number | null
  cov_xy?: number | null
}

export interface Scene {
  session_id?: string
  origin: Record<string, any>
  duration_ms: number
  /** field=实测；simulated=仿真；mixed=混合 */
  data_mode?: 'field' | 'simulated' | 'mixed'
  /** 如 site_enu_yantai */
  coordinate_frame_id?: string
  /** 取景参数（可选，前端有默认值） */
  viewport?: Record<string, any>
}

export interface SonarFrame {
  frame_id?: string
  time_ms?: number
  image_url?: string
  width_px?: number
  height_px?: number
  data_mode?: string
  is_real_sonar?: boolean
  detections?: Record<string, any>[]
}

// ---------------------------------------------------------------------------
// 目标识别（M6）
// ---------------------------------------------------------------------------

/** 类别更新历史的一条 */
export interface RecognitionCategoryHistory {
  category: string
  first_seen_ms: number
  observations: number
}

/**
 * 单个目标的识别结论。
 *
 * 【target_id 恒定】
 * 类别从「未知」更新为具体值时，`target_id` **不变**。
 * 识别只决定「它是什么类别」，不决定「它是谁」。
 * 告警用 `(rule_id, target_id)` 关联目标 —— 正因为它恒定，
 * 告警不会因为类别更新而跟丢目标。
 */
export interface TargetRecognition {
  target_id: string
  domain?: 'surface' | 'underwater'
  name?: string | null
  category: string
  category_source?: 'registry' | 'detection' | 'none'
  recognition_state: 'identified' | 'unknown' | 'ambiguous'
  confidence?: number | null
  detection_count?: number
  first_seen_ms?: number | null
  last_seen_ms?: number | null
  category_history?: RecognitionCategoryHistory[]
}

/** 目标识别结论段 —— 后端权威结论 */
export interface Recognition {
  schema_version?: string
  has_data?: boolean
  items?: TargetRecognition[]
  counts?: Record<string, number>
  note?: string
}

export interface SourceTrack {
  global_track_id: string
  source_id: string
  /** 后端原始航迹号，如 radar:413203610 / radar_reconstructed:R21 */
  local_track_id?: string | null
  samples: Sample[]
}

export interface Target {
  /** 全局目标号：水面 T00x / 水下 U00x */
  global_track_id: string
  domain: 'surface' | 'underwater'
  name?: string
  /** 船舶 / 蛙人 / UUV 等 */
  target_type?: string
  /** AIS MMSI，水下为 null */
  mmsi?: string | null
  /** 参与该目标的感知源编号 */
  sources: string[]
  /** 关联状态。single_source = 仅一个源观测到（无可配对对象） */
  assoc_state?: 'confirmed' | 'pending' | 'unlinked' | 'single_source'
  confidence?: number | null
  active_from_ms?: number | null
  active_until_ms?: number | null
  /** 前端符号贴图名 */
  sprite?: string
  sprite_width_design_px?: number
  /** 可信度标注，如「水下域暂用前端合成数据，未接后端算法」 */
  note?: string | null
  data_mode?: string
  /** 当前时刻东向坐标（米） */
  east_m?: number | null
  /** 当前时刻北向坐标（米） */
  north_m?: number | null
  /** 深度（米，水下为负） */
  depth_m?: number | null
  speed_mps?: number | null
  course_deg?: number | null
  lat?: number | null
  lon?: number | null
  view_u?: number | null
  view_v?: number | null
  bearing_deg?: number | null
  range_m?: number | null
  update_status?: string | null
}

export interface Timeline {
  initial_state?: Record<string, any>
  keyframes?: TimelineKeyframe[]
  note?: string
}

export interface TimelineKeyframe {
  time_ms: number
  action: 'select_target' | 'show_event' | 'set_mode'
  target_id?: string
  event_id?: string
  mode?: string
}

/* ===== 枚举别名 ===== */
export type Domain = 'surface' | 'underwater'
export type BundleDomain = 'surface' | 'underwater' | 'mixed'
export type DeviceKind = 'radar' | 'ais' | 'eo' | 'sonar'
export type AssocState = 'confirmed' | 'pending' | 'unlinked'
export type TargetAssocState = 'confirmed' | 'pending' | 'unlinked' | 'single_source'
export type EventLevel = 'info' | 'warning' | 'critical'
export type EventCategory = 'association' | 'quality' | 'anomaly' | 'kinematics' | 'system'
export type DataMode = 'field' | 'simulated' | 'mixed'
export type QualityLevel = 'ok' | 'warning' | 'critical'
export type MetaSource = 'backend' | 'cache'

/* ===== 便捷类型 ===== */
export type ScenarioBundleResponse = ScenarioBundle
