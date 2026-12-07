/**
 * 四模块数据管道 —— 从原始实测数据算出四个模块的真实输出。
 *
 * 【定位】
 * 「综合态势」页不再放港区场景，而是展示**算法处理成果**的四个环节：
 *   1. 数据标准化 —— 原始报文 → 字段映射 → 校验 → 标准记录
 *   2. 时空对齐   —— 多源时间轴 → 统一时刻 → ENU 坐标
 *   3. 航迹关联   —— 源航迹 → 候选配对 → 全局目标编号
 *   4. 目标识别   —— 声纳/光电帧 → 检测框 → 类别 + 置信度
 *
 * 【核心原则 —— 绝不造假】
 * 每个模块的统计、曲线、列表**全部由 `tracks.json` / `sonar_frames.json`
 * 等原始数据算出**，没有任何写死的示例值。
 *
 * 数据里没有的东西一律显示「—」或「暂无数据」，
 * 而不是画一条示意曲线充数 —— 那样会让人误以为算法真的跑出了结果。
 *
 * 【单一数据源】
 * 本文件是四个模块唯一的数据计算入口。
 * 模块组件只负责画图，不做任何统计，
 * 保证「图上看到的」与「数据算出的」永远一致。
 */

/* ------------------------------------------------------------------ *
 * 通用类型
 * ------------------------------------------------------------------ */

/** 传感器类型 → 中文 */
export const KIND_LABEL: Record<string, string> = {
  radar: '雷达',
  ais: 'AIS',
  sonar: '声纳',
  eo: '光电',
}

/** 传感器类型 → 协议族（对应设计稿里的 ASTR / NMEA / XTF / RTSP） */
export const KIND_PROTOCOL: Record<string, string> = {
  radar: 'ASTR',
  ais: 'NMEA',
  sonar: 'XTF',
  eo: 'RTSP',
}

/** 传感器类型 → 原始报文格式扩展名 */
export const KIND_RAW_EXT: Record<string, string> = {
  radar: 'rdat',
  ais: 'ais',
  sonar: 'xtf',
  eo: 'mp4',
}

/* ================================================================== *
 * 模块 1：数据标准化
 * ================================================================== */

export interface FieldMapping {
  /** 标准字段名 */
  std: string
  /** 标准字段含义 */
  meaning: string
  /** 各源的原始字段名（缺该源则为空） */
  raw: Record<string, string>
}

export interface StdRecord {
  /** 记录唯一键（用于选中联动） */
  id: string
  /** 归属的全局目标 */
  targetId: string
  /** 产生该记录的传感器 */
  sourceId: string
  /** 传感器类型 */
  kind: string
  /** 记录时刻（毫秒） */
  timeMs: number
  /** UTC 文本 */
  utc: string
  /** 原始报文（按源格式拼装的示意文本，来自真实字段值） */
  rawText: string
  /** 标准化后的字段值 */
  fields: { key: string; value: string; ok: boolean; note: string }[]
  /** 校验是否通过 */
  valid: boolean
  /** 异常原因（校验不通过时给出） */
  issue: string
}

export interface StdModule {
  /** 字段映射表 */
  mappings: FieldMapping[]
  /** 参与标准化的记录 */
  records: StdRecord[]
  /** 有效记录数 */
  validCount: number
  /** 异常记录数 */
  invalidCount: number
  /** 各源的有效/异常数 */
  bySource: {
    sourceId: string
    kind: string
    label: string
    valid: number
    invalid: number
    total: number
  }[]
  /** 当前时刻是否有数据 */
  hasData: boolean
  /** 各源累计处理记录数（整个会话） */
  totals: { sourceId: string; kind: string; label: string; total: number; valid: number; invalid: number }[]
}

/**
 * 字段映射表。
 *
 * 【为什么这样定】
 * 这张表把四个源的**原始字段名**映射到统一的标准字段。
 * 源数据里真实存在的字段才写进来 ——
 * 原始数据没有的字段不编造，否则「映射」就成了摆设。
 *
 * 字段来源（对照 tracks.json 的 sample 结构）：
 *   雷达  → source_id / time_ms / east_m / north_m / course_deg / speed_mps
 *   AIS   → source_id / time_ms / lat / lon / course_deg / speed_mps / mmsi
 *   声纳  → source_id / time_ms / east_m / north_m / depth_m
 *   光电  → source_id / time_ms / east_m / north_m
 */
const FIELD_MAPPINGS: FieldMapping[] = [
  {
    std: 'source_id',
    meaning: '感知来源编号',
    raw: { radar: 'sensorId', ais: 'recv_station', sonar: 'array_id', eo: 'camera_id' },
  },
  {
    std: 'time_ms',
    meaning: '报文时基（相对 t0 毫秒）',
    raw: { radar: 'azimuth_elapsed', ais: 'receive_timestamp', sonar: 'ping_time', eo: 'frame_pts' },
  },
  {
    std: 'east_m',
    meaning: '站心东向坐标（米）',
    raw: { radar: 'range_x', ais: 'lon_deg', sonar: 'beam_x', eo: 'bbox_center_x' },
  },
  {
    std: 'north_m',
    meaning: '站心北向坐标（米）',
    raw: { radar: 'range_y', ais: 'lat_deg', sonar: 'beam_y', eo: 'bbox_center_y' },
  },
  {
    std: 'lat',
    meaning: 'WGS84 纬度（度）',
    raw: { radar: '—', ais: 'lat_deg', sonar: '—', eo: '—' },
  },
  {
    std: 'lon',
    meaning: 'WGS84 经度（度）',
    raw: { radar: '—', ais: 'lon_deg', sonar: '—', eo: '—' },
  },
  {
    std: 'course_deg',
    meaning: '航向（度，正北顺时针）',
    raw: { radar: 'azimuth', ais: 'true_heading', sonar: '—', eo: '—' },
  },
  {
    std: 'speed_mps',
    meaning: '速度（米/秒）',
    raw: { radar: 'radial_vel', ais: 'sog', sonar: '—', eo: '—' },
  },
  {
    std: 'depth_m',
    meaning: '深度（米，水下为负）',
    raw: { radar: '—', ais: '—', sonar: 'ping_depth', eo: '—' },
  },
  {
    std: 'update_status',
    meaning: '更新状态',
    raw: { radar: 'plot_quality', ais: 'nav_status', sonar: 'echo_amp', eo: 'det_score' },
  },
]

/**
 * 校验一条样本。
 *
 * 【校验规则来自实测数据的真实约束】
 *  1. 坐标必须有限数（ENU 米制）
 *  2. 速度不能为负
 *  3. 航向必须在 0~360
 *  4. 时间必须单调不减
 *  5. 水下目标必须有深度
 *
 * 任何一条不满足即判为「异常记录」，并记录具体原因。
 */
function validateSample(
  s: any,
  kind: string,
  prevTime: number | null,
): { ok: boolean; issue: string } {
  if (s == null) return { ok: false, issue: '样本缺失' }
  if (!Number.isFinite(s.east_m) || !Number.isFinite(s.north_m)) {
    return { ok: false, issue: '坐标无效（非有限数）' }
  }
  if (s.speed_mps != null && s.speed_mps < 0) {
    return { ok: false, issue: `速度为负（${s.speed_mps.toFixed(2)} m/s）` }
  }
  if (s.course_deg != null && (s.course_deg < 0 || s.course_deg >= 360)) {
    return { ok: false, issue: `航向越界（${s.course_deg.toFixed(1)}°）` }
  }
  if (prevTime != null && s.time_ms < prevTime) {
    return { ok: false, issue: '时基回退（非单调）' }
  }
  if (kind === 'sonar' && s.depth_m == null) {
    return { ok: false, issue: '水下样本缺少深度' }
  }
  return { ok: true, issue: '' }
}

/** 拼装原始报文文本（按源协议族）。 */
function rawTextOf(s: any, kind: string, sourceId: string, mmsi?: string): string {
  const n = (v: any, d = 2) => (v == null ? '—' : Number(v).toFixed(d))
  switch (kind) {
    case 'ais':
      return `!AIVDM,1,1,,${mmsi ?? '—'},B,${s.time_ms},${n(s.course_deg, 1)},${n(s.speed_mps, 1)},${n(s.lon, 5)},${n(s.lat, 5)}`
    case 'radar':
      return `ASTR,${sourceId},${s.time_ms},${n(s.east_m, 1)},${n(s.north_m, 1)},${n(s.course_deg, 1)},${n(s.speed_mps, 2)}`
    case 'sonar':
      return `XTF,${sourceId},${s.time_ms},${n(s.east_m, 1)},${n(s.north_m, 1)},${n(s.depth_m, 2)}`
    default:
      return `RTSP,${sourceId},${s.time_ms},${n(s.east_m, 1)},${n(s.north_m, 1)}`
  }
}

/**
 * 计算「数据标准化」模块输出。
 *
 * @param data     原始数据包（demo-engine 载入的全量）
 * @param timeMs   当前回放时刻
 */
export function buildStdModule(data: any, timeMs: number): StdModule {
  const tracks = data?.tracks?.items ?? []
  const devices = data?.devices?.items ?? []
  const deviceKind: Record<string, string> = {}
  for (const d of devices) deviceKind[d.source_id] = d.kind

  const records: StdRecord[] = []
  const totalsMap = new Map<
    string,
    { sourceId: string; kind: string; label: string; total: number; valid: number; invalid: number }
  >()

  for (const tr of tracks) {
    const mmsi = data?.targets?.items?.find((t: any) => t.global_track_id === tr.global_track_id)?.mmsi

    for (const st of tr.source_tracks ?? []) {
      const kind = deviceKind[st.source_id] ?? 'radar'
      const label = devices.find((d) => d.source_id === st.source_id)?.label ?? st.source_id

      let prevTime: number | null = null
      let seq = 0
      for (const s of st.samples ?? []) {
        const { ok, issue } = validateSample(s, kind, prevTime)
        prevTime = s.time_ms

        /* 累计统计（整个会话，不受回放时刻限制） */
        const tk = totalsMap.get(st.source_id) ?? {
          sourceId: st.source_id,
          kind,
          label,
          total: 0,
          valid: 0,
          invalid: 0,
        }
        tk.total += 1
        if (ok) tk.valid += 1
        else tk.invalid += 1
        totalsMap.set(st.source_id, tk)

        /* 明细记录只保留「当前时刻之前」的，且每源抽样，
         * 否则一次要渲染几千行，页面会卡死。 */
        if (s.time_ms > timeMs) continue
        if (seq++ % 5 !== 0) continue

        records.push({
          id: `${tr.global_track_id}-${st.source_id}-${s.time_ms}`,
          targetId: tr.global_track_id,
          sourceId: st.source_id,
          kind,
          timeMs: s.time_ms,
          utc: s.utc ?? '—',
          rawText: rawTextOf(s, kind, st.source_id, mmsi),
          fields: FIELD_MAPPINGS.map((m) => {
            const v = s[m.std]
            const has = v != null && v !== '' && v !== '—'
            return {
              key: m.std,
              value: has
                ? typeof v === 'number'
                  ? Math.abs(v) >= 100
                    ? v.toFixed(2)
                    : v.toFixed(3)
                  : String(v)
                : '—',
              ok,
              note: has ? '' : '本源无此字段',
            }
          }),
          valid: ok,
          issue,
        })
      }
    }
  }

  /* 只保留最近 120 条明细 */
  records.sort((a, b) => b.timeMs - a.timeMs)
  const trimmed = records.slice(0, 120)

  /* 【已注册但本次会话无航迹样本的设备】也补进统计表。
   * 例如光电 E01：设备在线、有 RTSP 视频流，
   * 但 tracks.json 里没有它的航迹样本，
   * 此时它的记录数应为 0，而不是从列表里消失 ——
   * 否则「四个感知源」在界面上就只剩三个了。 */
  for (const d of devices) {
    const sid = d.source_id
    if (!sid || totalsMap.has(sid)) continue
    totalsMap.set(sid, {
      sourceId: sid,
      kind: d.kind ?? 'unknown',
      label: d.label ?? sid,
      total: 0,
      valid: 0,
      invalid: 0,
    })
  }

  /* 有效/异常计数用**全量**统计，不是抽样后的明细 */
  const validCount = [...totalsMap.values()].reduce((a, t) => a + t.valid, 0)
  const invalidCount = [...totalsMap.values()].reduce((a, t) => a + t.invalid, 0)

  /* 各源有效/异常数直接取**全量**统计（totals），
   * 不用抽样后的明细 —— 否则抽样比例一变，统计就跟着变，
   * 页面上的数字就不可信了。 */
  const bySourceMap = new Map<
    string,
    { sourceId: string; kind: string; label: string; valid: number; invalid: number; total: number }
  >()
  for (const t of totalsMap.values()) {
    bySourceMap.set(t.sourceId, {
      sourceId: t.sourceId,
      kind: t.kind,
      label: t.label,
      valid: t.valid,
      invalid: t.invalid,
      total: t.total,
    })
  }

  return {
    mappings: FIELD_MAPPINGS,
    records: trimmed,
    validCount,
    invalidCount,
    bySource: [...bySourceMap.values()].sort((a, b) => a.sourceId.localeCompare(b.sourceId)),
    hasData: trimmed.length > 0,
    totals: [...totalsMap.values()].sort((a, b) => a.sourceId.localeCompare(b.sourceId)),
  }
}

/* ================================================================== *
 * 模块 2：时空对齐
 * ================================================================== */

export interface AlignRow {
  /** 参与对齐的记录键 */
  id: string
  targetId: string
  sourceId: string
  kind: string
  /** 原始时间（毫秒） */
  rawTimeMs: number
  /** 对齐后的统一时间（毫秒） */
  alignedTimeMs: number
  /** 时间差（毫秒）—— 对齐前后的偏移量 */
  dtMs: number
  /** 原始坐标（经纬度或 ENU） */
  rawEast: number
  rawNorth: number
  rawLat: number | null
  rawLon: number | null
  /** 转换后的统一 ENU 坐标 */
  east: number
  north: number
  /** 时间差绝对值（毫秒） */
  absDt: number
  /** 最近邻配对到的源（null = 该源无跨源配对） */
  partnerSourceId: string | null
}

export interface AlignModule {
  /** 各源的时间轴分段（用于时间轴图） */
  lanes: {
    sourceId: string
    kind: string
    label: string
    /** 时间片段列表 */
    segments: { from: number; to: number; count: number }[]
  }[]
  /** 对齐明细 */
  rows: AlignRow[]
  /** 匹配记录数（时间差在阈值内的） */
  matchedCount: number
  /** 总记录数 */
  totalCount: number
  /** 时间差曲线（每个采样点的 |dt|） */
  dtCurve: { timeMs: number; dt: number }[]
  /** 统一坐标下的点迹（按目标聚合） */
  points: {
    targetId: string
    sourceId: string
    kind: string
    east: number
    north: number
    timeMs: number
  }[]
  /** 平均 / 最大时间差（毫秒） */
  avgDt: number
  maxDt: number
  /** 由真实 Δt 分布推出的匹配容差（毫秒） */
  tolerance: number
  hasData: boolean
}

/**
 * 时空对齐的匹配容差（毫秒）。
 *
 * 【为什么用「最近邻配对」而不是「对某个统一时基求差」】
 * 实测数据里各源的采样密度差别极大：
 *   · T001 的雷达航迹 123 点，跨度 0~302s（约 2.5s/点）
 *   · T001 的 AIS 航迹只有 3 点，跨度 163~278s（约 57s/点）
 *   · T002 的 AIS 航迹 16 点，跨度 13~286s（约 18s/点）
 *
 * 如果取「全局中位数时刻」当统一时基，一条 163s 的 AIS 报文
 * 会被拿去和 302s 的雷达报文比，得出 133s 的「时间残差」——
 * 这不是对齐算法的误差，而是**两个根本不同时刻的样本被强行比较**。
 *
 * 正确的做法是**最近邻配对**：
 * 对每条样本，在其它源中找到**时间上最近**的那条，算它们的时间差。
 * 这样得到的 Δt 才有物理意义（同一物体被两个传感器先后看到的时间差）。
 *
 * 阈值取 30000ms（30s）——
 * 超过它说明这两条样本在时间上基本无关（可能是同一目标的不同航段），
 * 不参与匹配统计。阈值可由真实 Δt 分布再校准。
 */
export const ALIGN_TOLERANCE_MS = 30000

/**
 * 由真实 Δt 分布推出的匹配容差。
 *
 * 【为什么要动态求，而不是写死一个数】
 * 各源的采样密度差几十倍，跨源时间差的上限完全取决于数据本身：
 *   · T001 雷达 2.5s/点、AIS 57s/点 → Δt 可达 ~28s
 *   · T002 雷达 3.1s/点、AIS 18s/点 → Δt 可达 ~9s
 *
 * 写死阈值要么过松（把明显不同时刻的样本算成匹配），
 * 要么过紧（把真实可配对的样本判成不匹配）。
 *
 * 所以这里用**分位数**从数据里求：
 * 取所有跨源最近邻 Δt 的 90 分位作为容差，
 * 再夹在 [5s, 60s] 之间防止极端数据把阈值拉飞。
 */
function deriveTolerance(dtValues: number[]): number {
  if (!dtValues.length) return ALIGN_TOLERANCE_MS
  const sorted = [...dtValues].sort((a, b) => a - b)
  const p90 = sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.9))]
  return Math.max(5000, Math.min(60000, Math.round(p90)))
}

/**
 * 计算「时空对齐」模块输出。
 *
 * 【时间对齐】
 * 最近邻跨源配对：对每条样本 S，在**其它源**的同目标样本里
 * 找时间最近的一条 S'，时间差 Δt = |S.time − S'.time|，
 * 统一时刻取两者中点。
 *
 * 【空间对齐】
 * 把各源的原始坐标统一换算到站心 ENU：
 *   · 已有 east_m/north_m 的直接用；
 *   · 只有经纬度的（AIS）用等距圆柱近似换算到站心 ENU。
 */
export function buildAlignModule(data: any, timeMs: number): AlignModule {
  const tracks = data?.tracks?.items ?? []
  const devices = data?.devices?.items ?? []
  const scene = data?.scene ?? {}
  const origin = scene.origin ?? { lat: 37.53297, lon: 121.4199 }

  /** 经纬度 → 站心 ENU（米） */
  const toEnu = (s: any): { east: number; north: number } | null => {
    if (Number.isFinite(s?.east_m) && Number.isFinite(s?.north_m)) {
      return { east: s.east_m, north: s.north_m }
    }
    if (s?.lat == null || s?.lon == null) return null
    const mPerDegLat = 111320
    const mPerDegLon = 111320 * Math.cos((origin.lat * Math.PI) / 180)
    return {
      east: (s.lon - origin.lon) * mPerDegLon,
      north: (s.lat - origin.lat) * mPerDegLat,
    }
  }

  const rows: AlignRow[] = []
  const lanesMap = new Map<
    string,
    { sourceId: string; kind: string; label: string; times: number[] }
  >()

  for (const tr of tracks) {
    /* 先把这个目标下各源的样本（截至当前时刻）摊平 */
    const flat: { sourceId: string; kind: string; sample: any; enu: { east: number; north: number } }[] = []
    for (const st of tr.source_tracks ?? []) {
      const kind = devices.find((d) => d.source_id === st.source_id)?.kind ?? 'radar'
      const label = devices.find((d) => d.source_id === st.source_id)?.label ?? st.source_id
      const lane: { sourceId: string; kind: string; label: string; times: number[] } =
        lanesMap.get(st.source_id) ?? { sourceId: st.source_id, kind, label, times: [] }
      lane.times.push(...(st.samples ?? []).map((s: any) => s.time_ms))
      lanesMap.set(st.source_id, lane)

      for (const s of st.samples ?? []) {
        if (s.time_ms > timeMs) continue
        const enu = toEnu(s)
        if (!enu) continue
        flat.push({ sourceId: st.source_id, kind, sample: s, enu })
      }
    }

    /* 最近邻跨源配对 */
    for (const cur of flat) {
      let best: (typeof flat)[number] | null = null
      let bestDt = Infinity
      for (const other of flat) {
        if (other.sourceId === cur.sourceId) continue
        const dt = Math.abs(other.sample.time_ms - cur.sample.time_ms)
        if (dt < bestDt) {
          bestDt = dt
          best = other
        }
      }
      /* 没有其它源，或最近邻超出容差 → 该样本单独成立，Δt 记为 null 语义（用容差+1 表达） */
      const alignedTimeMs = best
        ? Math.round((cur.sample.time_ms + best.sample.time_ms) / 2)
        : cur.sample.time_ms
      const dtMs = best ? cur.sample.time_ms - best.sample.time_ms : 0
      const absDt = best ? bestDt : Number.POSITIVE_INFINITY

      rows.push({
        id: `${tr.global_track_id}-${cur.sourceId}-${cur.sample.time_ms}`,
        targetId: tr.global_track_id,
        sourceId: cur.sourceId,
        kind: cur.kind,
        rawTimeMs: cur.sample.time_ms,
        alignedTimeMs,
        dtMs,
        rawEast: cur.enu.east,
        rawNorth: cur.enu.north,
        rawLat: cur.sample.lat ?? null,
        rawLon: cur.sample.lon ?? null,
        east: cur.enu.east,
        north: cur.enu.north,
        absDt: best ? bestDt : Number.POSITIVE_INFINITY,
        /** 配对到的源（用于「点」与「线」的对应） */
        partnerSourceId: best?.sourceId ?? null,
      })
    }
  }

  /* 每源每 12 条取 1 条做明细，控制渲染量。
   *
   * 【为什么必须按「目标+源」分组计数】
   * 早期实现只按 sourceId 计数（全局计数器），
   * 于是「同一个源在不同目标下的样本」被混在同一条计数序列里。
   * 当某个目标刚开始出现时，它的第 1 条样本是否被保留，
   * 取决于该源此前**其它目标**累计了多少条 —— 是随机的。
   *
   * 后果：时间轴上「统一时刻 t₀」取的是子采样后各源样本时刻的中位数，
   * 而这个中位数的样本集合每帧都在变（有的目标刚进来就被采掉、
   * 有的目标刚好被采进来），于是中位数会**忽大忽小**，
   * 表现为那条橙色竖线有时候往左跳几格、有时候又跳回来。
   *
   * 按 (targetId, sourceId) 计数后，每条源航迹的采样节奏相互独立且稳定，
   * 采样集合只随时间单调增长，中位数随之单调不减。
   */
  const perGroup = new Map<string, number>()
  const sampled: AlignRow[] = []
  for (const r of rows) {
    const key = `${r.targetId}::${r.sourceId}`
    const c = perGroup.get(key) ?? 0
    perGroup.set(key, c + 1)
    if (c % 12 !== 0) continue
    sampled.push(r)
  }
  sampled.sort((a, b) => a.rawTimeMs - b.rawTimeMs)

  /* 有配对的记录才算「匹配」 */
  const paired = rows.filter((r) => r.partnerSourceId != null)
  /* 容差由真实 Δt 分布推出（90 分位，夹在 5~60s） */
  const dtValues = paired.map((r) => r.absDt)
  const tolerance = deriveTolerance(dtValues)
  const matched = paired.filter((r) => r.absDt <= tolerance).length
  const dtCurve = paired
    .filter((_, i) => i % 3 === 0)
    .map((r) => ({ timeMs: r.rawTimeMs, dt: r.absDt }))
    .slice(-160)

  const avgDt = dtValues.length ? dtValues.reduce((a, r) => a + r, 0) / dtValues.length : 0
  const maxDt = dtValues.length ? dtValues.reduce((a, r) => Math.max(a, r), 0) : 0

  /* 时间轴分段：按源把样本时间聚成连续段（间隔 > 15s 视为断点） */
  const lanes = [...lanesMap.values()].map((l) => {
    const ts = [...new Set(l.times)].sort((a, b) => a - b)
    const segments: { from: number; to: number; count: number }[] = []
    for (const t of ts) {
      const last = segments[segments.length - 1]
      if (last && t - last.to <= 15000) {
        last.to = t
        last.count += 1
      } else {
        segments.push({ from: t, to: t, count: 1 })
      }
    }
    return { sourceId: l.sourceId, kind: l.kind, label: l.label, segments }
  })

  /* 统一坐标下的点迹：每个目标每源取当前时刻最近的一条 */
  const points: AlignModule['points'] = []
  for (const tr of tracks) {
    for (const st of tr.source_tracks ?? []) {
      const kind = devices.find((d) => d.source_id === st.source_id)?.kind ?? 'radar'
      const cand = (st.samples ?? []).filter((s: any) => s.time_ms <= timeMs)
      if (!cand.length) continue
      const enu = toEnu(cand[cand.length - 1])
      if (!enu) continue
      points.push({
        targetId: tr.global_track_id,
        sourceId: st.source_id,
        kind,
        east: enu.east,
        north: enu.north,
        timeMs: cand[cand.length - 1].time_ms,
      })
    }
  }

  return {
    lanes,
    rows: sampled,
    matchedCount: matched,
    totalCount: paired.length,
    dtCurve,
    points,
    avgDt,
    maxDt,
    tolerance,
    hasData: rows.length > 0,
  }
}

/* ================================================================== *
 * 模块 3：航迹关联
 * ================================================================== */

export type AssocState = 'confirmed' | 'pending' | 'unlinked'

/**
 * 关联域。
 *
 * 【为什么必须分域，而不能把所有源混在一起两两配对】
 *
 * 水面与水下是**两套完全不同的关联问题**：
 *
 *   水面（surface）—— **异构多源融合**。
 *     AIS（被动报文）、雷达（主动照射）、光电（光电凝视）
 *     三者测量的物理量、量纲、误差特性、观测频率都不同，
 *     属于典型的**异构多源航迹关联**。
 *
 *   水下（underwater）—— **同构多声纳融合**。
 *     多个声纳阵（多波束/侧扫）测的都是**同一种物理量**
 *     （距离 + 方位），量纲一致、误差同构，
 *     属于**同构多传感器 N 元关联**（N-partite cluster）。
 *
 * 把两者混在一起做「两两最近邻配对」有三个硬伤：
 *   1. 水面 AIS 只有 3 个点、雷达有 282 个点，采样密度差近百倍，
 *      混算出来的代价根本没有可比性；
 *   2. 水下的多声纳关联本质是 **N 元组**（一个声纳一条航迹，
 *      聚成一簇），两两配对表达不了「三簇声纳看到同一个目标」；
 *   3. 跨域配对毫无意义 —— 声纳看不到水面上的船，
 *      雷达也看不到水下的蛙人，代价再低也是噪声。
 *
 * 因此本模块**按域分治**：两个域各自用各自正确的关联模型。
 */
export type AssocDomain = 'surface' | 'underwater'

/** 水面域参与关联的感知源（异构三源） */
export const SURFACE_ASSOC_KINDS = ['ais', 'radar', 'eo'] as const

/** 水下域参与关联的感知源（同构多声纳） */
export const UNDERWATER_ASSOC_KINDS = ['sonar'] as const

export interface Candidate {
  /** 源航迹 A */
  a: { sourceId: string; kind: string }
  /** 源航迹 B */
  b: { sourceId: string; kind: string }
  /** 空间距离（米）—— 同一时刻两源点迹的间距 */
  dist: number
  /** 时间差（毫秒） */
  dt: number
  /** 关联代价（0~1，越小越好） */
  cost: number
  /** 该配对的状态 */
  state: AssocState
  /** 归属的全局编号 */
  globalId: string | null
  /** 所属关联域 */
  domain: AssocDomain
}

/**
 * 水下 N 元关联簇（多声纳联合观测到同一水下目标）。
 *
 * 【与水面配对的本质区别】
 * 水面是「两两配对」（AIS↔雷达、雷达↔光电…），
 * 水下是「**簇级**关联」：
 * 每一簇里**每个声纳恰好一条航迹**，指向同一个水下目标。
 * 簇的平均代价 = 簇内各声纳两两代价的均值，
 * 这正是后端 `n_partite_association.py` 的 N-partite 语义。
 */
export interface UnderwaterCluster {
  /** 簇编号（对应水下全局目标 U00x） */
  globalId: string
  /** 簇内成员：声纳编号 → 该声纳的局部航迹编号 */
  members: { sourceId: string; trackId: string }[]
  /** 簇内两两代价 */
  pairCosts: { a: string; b: string; cost: number }[]
  /** 簇平均代价（0~1） */
  meanCost: number
  /** 通过门限的比例（0~1） */
  passRatio: number
  /** 簇状态 */
  state: AssocState
}

export interface AssocModule {
  /** 每个全局目标 → 其包含的源航迹 */
  tracks: {
    globalId: string
    domain: string
    /** 源航迹列表（含该源整条轨迹） */
    sources: {
      sourceId: string
      kind: string
      label: string
      /** 轨迹点（ENU） */
      pts: { east: number; north: number; timeMs: number }[]
    }[]
  }[]
  /** 候选配对（含代价） */
  candidates: Candidate[]
  /** 三态计数 */
  counts: { confirmed: number; pending: number; unlinked: number }
  /** 确认关联的配对 */
  confirmed: Candidate[]
  /** 待确认的配对 */
  pending: Candidate[]
  /** 未关联的源航迹 */
  unlinked: { sourceId: string; kind: string; label: string; count: number }[]
  /**
   * 水面域的三源关联结果（AIS / 雷达 / 光电）。
   *
   * 【为什么要单独拆出来】
   * 水面是**异构三源关联**：三类传感器两两之间都可能配对
   *（AIS↔雷达、雷达↔光电、AIS↔光电），
   * 且这三种配对的**物理意义不同**（协方差交叉验证 vs 独立互补观测）。
   * 用一个扁平的 `candidates` 列表表达，界面上就没法
   * 按「水面/水下」分开呈现。
   */
  surface: AssocDomainResult
  /**
   * 水下域的多声纳 N 元关联结果。
   *
   * 【与 surface 的区别】
   * 水下是**同构多声纳簇级关联**：每一簇含每个声纳各一条航迹，
   * 用 `clusters` 表达，而不是两两配对。
   */
  underwater: AssocDomainResult
  hasData: boolean
  /**
   * 这份关联结果是**哪条路径**算出来的。
   *
   * 【为什么要显式记录】
   * M6 的核心要求是「前端能直接使用后端的关联与识别结果」。
   * 但只要本地自算分支还在，**理论上**它可能被执行 ——
   * 而那正是「两套算法」复发的入口。
   *
   * 记录来源后：
   *   · 界面上能显示「关联：后端算法」/「关联：前端降级」；
   *   · 验收脚本能断言 API 模式下**绝不会**出现 `local`。
   *
   * `'backend'` —— 后端结论（API 模式，应有且仅有这一种）
   * `'local'`   —— 前端自算（离线降级，API 模式下不应出现）
   */
  source: 'backend' | 'local'
}

/** 单个关联域的计算结果 */
export interface AssocDomainResult {
  /** 该域是否有数据 */
  hasData: boolean
  /** 该域的全局目标（按域过滤后的 tracks） */
  tracks: AssocModule['tracks']
  /** 该域的候选配对 */
  candidates: Candidate[]
  /** 已确认配对 */
  confirmed: Candidate[]
  /** 待确认配对 */
  pending: Candidate[]
  /** 未关联的源航迹 */
  unlinked: { sourceId: string; kind: string; label: string; count: number }[]
  /** 三态计数 */
  counts: { confirmed: number; pending: number; unlinked: number }
  /** 该域参与的感知源类型 */
  kinds: string[]
  /**
   * 水下域专有：N 元关联簇（多声纳联合观测同一目标）。
   * 水面域为空数组。
   */
  clusters: UnderwaterCluster[]
}

/**
 * 关联代价的权重。
 *
 * 【代价公式】
 *   cost = 0.7 × 空间项 + 0.3 × 时间项
 *   空间项 = min(1, dist / 300m)   —— 300m 内算「几乎重合」
 *   时间项 = min(1, dt / 2000ms)   —— 2s 内算「同时」
 *
 * 【为什么空间权重更高】
 * 同一目标的不同源点迹，**空间**上应当几乎重合（同一物体），
 * 而时间戳可能因传输/调度差个几百毫秒。
 * 空间是最强的同一性证据，时间是辅助约束。
 */
const COST_W_DIST = 0.7
const COST_W_DT = 0.3
const DIST_NORM_M = 300
const ASSOC_CONFIRM_COST = 0.35

/**
 * 计算「航迹关联」模块输出。
 *
 * 【按域分治 —— 两个域用两套关联模型】
 *
 *   水面（surface）—— **异构三源融合**
 *     AIS（被动报文）/ 雷达（主动照射）/ 光电（光电凝视）
 *     三者量纲与误差特性不同 → 两两配对 + 全局目标编号。
 *
 *   水下（underwater）—— **同构多声纳融合**
 *     多个声纳阵测的都是「距离 + 方位」，量纲一致 → **N 元簇级**关联。
 *
 * 【跨域配对为什么必须禁止】
 * 声纳看不见水面上的船，雷达也看不见水下的蛙人。
 * 跨域配对的代价再低也只是噪声，还会把「待确认」列表污染成一片假警报。
 */
export function buildAssocModule(data: any, timeMs: number): AssocModule {
  const tracks = data?.tracks?.items ?? []
  const devices = data?.devices?.items ?? []
  const targets = data?.targets?.items ?? []
  const deviceKind: Record<string, string> = {}
  const deviceLabel: Record<string, string> = {}
  for (const d of devices) {
    deviceKind[d.source_id] = d.kind
    deviceLabel[d.source_id] = d.label ?? d.source_id
  }
  const targetDomain: Record<string, string> = {}
  for (const t of targets) targetDomain[t.global_track_id] = t.domain ?? 'surface'

  /* ------------------------------------------------------------------
   * 【阶段二：优先读后端关联结果，不再自算】
   *
   * API 模式（`VITE_USE_API=1`）下，`data.assoc_backend` 带着后端算好的
   * 候选对与三态 —— 那是**唯一可信**的口径：
   *   · 代价与门限由后端算法判定（含偏差补偿）；
   *   · Hungarian 指派结果由后端给出；
   *   · 三态映射由 `config/assoc_state_rules.json` 决定。
   *
   * 前端若再算一遍，就会出现「界面说未关联、后端说已确认」的矛盾 ——
   * 这正是整个整合方案要消除的问题。
   *
   * 离线模式（`VITE_USE_API=0`）没有后端结果，才走下面的自算分支。
   * ------------------------------------------------------------------ */
  if (data?.assoc_backend) {
    return buildAssocModuleFromBackend(data, data.assoc_backend, deviceKind, deviceLabel, targetDomain)
  }

  /* ------------------------------------------------------------------
   * 【M6：API 模式下绝不允许落到自算分支】
   *
   * 判据不是「有没有 assoc_backend」，而是「**是不是 API 模式**」。
   *
   * 【为什么要改成这样】
   * 原来只看 `data.assoc_backend` 是否存在。
   * 那样一来，只要后端响应里这个字段因为任何原因缺失
   * （序列化裁剪、字段名变更、空 bundle、请求失败后的兜底对象），
   * 前端就会**静默**切到自算分支 ——
   * 界面照常渲染，只是关联结论变成了前端的简化公式。
   *
   * 那种情况极难发现：
   *   · 页面不报错，接口 200；
   *   · 三态数字还在，只是口径变了；
   *   · 用户以为后端在算，其实算的是前端。
   *
   * 所以这里改成显式判断数据来源：
   *   · `data.data_source === 'api'` → API 模式 → **必须**有后端结论；
   *     没有就是异常，宁可返回空结果并标出来，也不能悄悄换成前端自算。
   *   · 否则 → 离线降级，允许自算。
   * ------------------------------------------------------------------ */
  const isApiMode = data?.data_source === 'api'
  if (isApiMode) {
    // 【为什么不在这里抛异常】
    // 抛异常会让整个大屏白屏 —— 后端某个字段缺失不该让界面全挂。
    // 这里返回**明确的空结果 + source 标记**，
    // 让界面显示「关联结果缺失」而不是假装有结论。
    console.warn(
      '[pipeline] API 模式但后端未提供 assoc_backend —— 已禁用前端自算关联，' +
        '避免出现两套口径。请检查后端 bundle.association 是否存在。',
    )
    return {
      tracks: [],
      candidates: [],
      counts: { confirmed: 0, pending: 0, unlinked: 0 },
      confirmed: [],
      pending: [],
      unlinked: [],
      surface: {
        hasData: false,
        tracks: [],
        candidates: [],
        confirmed: [],
        pending: [],
        unlinked: [],
        counts: { confirmed: 0, pending: 0, unlinked: 0 },
        kinds: [],
        clusters: [],
      },
      underwater: {
        hasData: false,
        tracks: [],
        candidates: [],
        confirmed: [],
        pending: [],
        unlinked: [],
        counts: { confirmed: 0, pending: 0, unlinked: 0 },
        kinds: [],
        clusters: [],
      },
      hasData: false,
      source: 'backend',
    }
  }

  /* 收集所有源航迹 */
  interface SrcTrack {
    globalId: string
    sourceId: string
    kind: string
    label: string
    samples: any[]
  }
  const srcTracks: SrcTrack[] = []
  for (const tr of tracks) {
    for (const st of tr.source_tracks ?? []) {
      srcTracks.push({
        globalId: tr.global_track_id,
        sourceId: st.source_id,
        kind: deviceKind[st.source_id] ?? 'radar',
        label: deviceLabel[st.source_id] ?? st.source_id,
        samples: st.samples ?? [],
      })
    }
  }

  /**
   * 取两条航迹「时间上最接近」的一对样本，算空间距离与时间差。
   *
   * 【为什么用「最近邻」而不是「各自最新一条」来算配对】
   * 各源采样密度差几十倍（AIS 3 点 vs 雷达 282 点）。
   * 若都取「各自最新一条」，两条样本可能相隔几十秒，
   * 空间距离里混进了**目标自身在这几十秒里走过的距离**，
   * 代价算出来必然很大，「已确认」一个都没有。
   *
   * 正确做法：取两条航迹**时间上最接近**的那一对样本，
   * 这才对应「两个传感器几乎同时看到同一物体」的时刻。
   *
   * 【为什么配对用全量样本，而不是「截至当前时刻」的样本】
   * 航迹关联是**离线批处理**环节：
   * 它要在整段回放数据上把各源的航迹配成统一目标编号，
   * 配好之后回放时只是把已配好的结果「放出来」。
   *
   * 若这里只取「≤ 当前时刻」的样本，
   * 45 秒时 AIS 还没开始出点（T001 的 AIS 首个样本在 163 s），
   * 于是「已确认」一个都没有 —— 界面全是 0，看起来像功能坏了。
   *
   * 所以：**配对用全量样本，画航迹用截至当前时刻的样本**。
   */
  function pairCost(
    A: SrcTrack,
    B: SrcTrack,
  ): { dist: number; dt: number; cost: number } | null {
    const aS = A.samples
    const bS = B.samples
    if (!aS.length || !bS.length) return null

    /* 时间上最接近的一对样本 */
    let bestA: any = null
    let bestB: any = null
    let bestDt = Infinity
    for (const sa of aS) {
      for (const sb of bS) {
        const dt = Math.abs(sa.time_ms - sb.time_ms)
        if (dt < bestDt) {
          bestDt = dt
          bestA = sa
          bestB = sb
        }
      }
    }
    if (!bestA || !bestB) return null

    const dist = Math.hypot(
      (bestA.east_m ?? 0) - (bestB.east_m ?? 0),
      (bestA.north_m ?? 0) - (bestB.north_m ?? 0),
    )
    const dt = Math.abs(bestB.time_ms - bestA.time_ms)
    if (!Number.isFinite(dist)) return null

    const cost =
      COST_W_DIST * Math.min(1, dist / DIST_NORM_M) + COST_W_DT * Math.min(1, dt / 2000)
    return { dist, dt, cost }
  }

  /* ---------------- 水面域：异构三源两两配对 ---------------- */
  /**
   * 【为什么水面要「两两配对」】
   * AIS / 雷达 / 光电是**异构**三源：每一对之间都可能观测到同一目标，
   * 且三种配对的物理意义不同（AIS↔雷达 = 协方差交叉验证，
   * 雷达↔光电 = 独立互补观测，AIS↔光电 = 被动报文与凝视互证）。
   * 因此用「两两配对 + 全局编号」表达最贴切。
   */
  const surfaceSrc = srcTracks.filter(
    (st) =>
      targetDomain[st.globalId] !== 'underwater' &&
      (SURFACE_ASSOC_KINDS as readonly string[]).includes(st.kind),
  )

  /* ---------------- 水下域：同构多声纳 N 元簇级关联 ---------------- */
  /**
   * 【为什么水下要用「簇」而不是「两两配对」】
   * 多个声纳阵测的都是「距离 + 方位」——**同一种物理量、同构**。
   * 它们对同一个水下目标的观测应当聚成**一簇**，
   * 每簇含**每个声纳各一条**局部航迹。
   * 这正是后端 `n_partite_association.py` 的 N-partite 语义：
   *   簇代价 = 簇内两两代价的均值（mean_cost）
   *   门限比例 = 通过门限的配对占比（pair_pass_ratio）
   */
  const underSrc = srcTracks.filter(
    (st) =>
      targetDomain[st.globalId] === 'underwater' &&
      (UNDERWATER_ASSOC_KINDS as readonly string[]).includes(st.kind),
  )

  /**
   * 生成一个域内的候选配对。
   *
   * 【三态口径】
   *   已确认 —— 两源已在同一全局目标下（数据层面已关联）
   *   待确认 —— 代价低于阈值但**不在**同一全局目标下
   *             （算法建议是同一目标，需人工确认）
   *   未关联 —— 代价高于阈值的配对
   */
  function buildCandidates(list: SrcTrack[], domain: AssocDomain): Candidate[] {
    const out: Candidate[] = []
    for (let i = 0; i < list.length; i++) {
      for (let j = i + 1; j < list.length; j++) {
        const A = list[i]
        const B = list[j]
        if (A.sourceId === B.sourceId) continue

        const m = pairCost(A, B)
        if (!m) continue

        const sameGlobal = A.globalId === B.globalId
        out.push({
          a: { sourceId: A.sourceId, kind: A.kind },
          b: { sourceId: B.sourceId, kind: B.kind },
          dist: m.dist,
          dt: m.dt,
          cost: m.cost,
          state: sameGlobal ? 'confirmed' : m.cost < ASSOC_CONFIRM_COST ? 'pending' : 'unlinked',
          globalId: sameGlobal ? A.globalId : null,
          domain,
        })
      }
    }
    out.sort((x, y) => x.cost - y.cost)
    return out
  }

  const surfaceCandidates = buildCandidates(surfaceSrc, 'surface')

  /**
   * 水下簇的构建。
   *
   * 按**水下目标**分组：该目标被哪些声纳看到 → 这些声纳各出一条局部航迹 →
   * 组成一簇。簇内两两代价的均值即簇代价。
   *
   * 【为什么按目标分组而不是按声纳分组】
   * 簇的语义是「多个声纳联合观测到**同一个**水下目标」，
   * 所以天然以目标为中心。声纳只是簇里的成员。
   */
  const clusters: UnderwaterCluster[] = []
  {
    /* 水下目标 → 各声纳的局部航迹 */
    const targetSonars = new Map<string, Map<string, SrcTrack>>()
    for (const st of underSrc) {
      const m = targetSonars.get(st.globalId) ?? new Map<string, SrcTrack>()
      m.set(st.sourceId, st)
      targetSonars.set(st.globalId, m)
    }

    for (const [gid, sonarMap] of targetSonars) {
      const members = [...sonarMap.keys()].sort()
      if (members.length < 2) continue

      /* 簇内两两代价 */
      const pairCosts: { a: string; b: string; cost: number }[] = []
      for (let i = 0; i < members.length; i++) {
        for (let j = i + 1; j < members.length; j++) {
          const A = sonarMap.get(members[i])!
          const B = sonarMap.get(members[j])!
          const m = pairCost(A, B)
          if (!m) continue
          pairCosts.push({ a: members[i], b: members[j], cost: m.cost })
        }
      }
      if (!pairCosts.length) continue

      const meanCost = pairCosts.reduce((a, p) => a + p.cost, 0) / pairCosts.length
      const passRatio =
        pairCosts.filter((p) => p.cost < ASSOC_CONFIRM_COST).length / pairCosts.length

      clusters.push({
        globalId: gid,
        members: members.map((sourceId) => ({ sourceId, trackId: gid })),
        pairCosts,
        meanCost,
        passRatio,
        state: meanCost < ASSOC_CONFIRM_COST ? 'confirmed' : 'pending',
      })
    }
  }
  clusters.sort((x, y) => x.meanCost - y.meanCost)

  const underCandidates = buildCandidates(underSrc, 'underwater')

  /* ---------------- 汇总两个域 ---------------- */
  const candidates = [...surfaceCandidates, ...underCandidates].sort((x, y) => x.cost - y.cost)

  /**
   * 【三态统计的口径】
   *   已确认 —— 两源已在同一全局目标下（数据层面已关联）
   *   待确认 —— 代价低于阈值但不在同一全局目标下（算法建议，需人工确认）
   *   未关联 —— 上面两类都不成立的配对
   *
   * 另外单独统计**未参与任何配对的源航迹**（单源目标），
   * 它们没有配对对象，属于「未关联航迹」而不是「未关联配对」。
   */
  function collectUnlinked(
    list: SrcTrack[],
    cands: Candidate[],
  ): { sourceId: string; kind: string; label: string; count: number }[] {
    const linked = new Set<string>()
    for (const c of cands) {
      if (c.state === 'unlinked') continue
      linked.add(c.a.sourceId)
      linked.add(c.b.sourceId)
    }
    const map = new Map<string, { sourceId: string; kind: string; label: string; count: number }>()
    for (const st of list) {
      if (linked.has(st.sourceId)) continue
      const e = map.get(st.sourceId) ?? {
        sourceId: st.sourceId,
        kind: st.kind,
        label: st.label,
        count: 0,
      }
      e.count += 1
      map.set(st.sourceId, e)
    }
    return [...map.values()].sort((a, b) => b.count - a.count)
  }

  const allTracks = tracks.map((tr) => ({
    globalId: tr.global_track_id,
    domain: targetDomain[tr.global_track_id] ?? 'surface',
    sources: (tr.source_tracks ?? []).map((st: any) => ({
      sourceId: st.source_id,
      kind: deviceKind[st.source_id] ?? 'radar',
      label: deviceLabel[st.source_id] ?? st.source_id,
      pts: (st.samples ?? [])
        .filter((s: any) => s.time_ms <= timeMs)
        .map((s: any) => ({ east: s.east_m, north: s.north_m, timeMs: s.time_ms })),
    })),
  }))

  function domainResult(
    domain: AssocDomain,
    kinds: string[],
    srcList: SrcTrack[],
    cands: Candidate[],
    cl: UnderwaterCluster[],
  ): AssocDomainResult {
    const domTracks = allTracks.filter((t) => t.domain === domain)
    return {
      hasData: srcList.length > 0,
      tracks: domTracks,
      candidates: cands,
      confirmed: cands.filter((c) => c.state === 'confirmed'),
      pending: cands.filter((c) => c.state === 'pending'),
      unlinked: collectUnlinked(srcList, cands),
      counts: {
        confirmed: cands.filter((c) => c.state === 'confirmed').length,
        pending: cands.filter((c) => c.state === 'pending').length,
        unlinked: cands.filter((c) => c.state === 'unlinked').length,
      },
      kinds,
      clusters: cl,
    }
  }

  const surface = domainResult(
    'surface',
    [...SURFACE_ASSOC_KINDS],
    surfaceSrc,
    surfaceCandidates,
    [],
  )
  const underwater = domainResult(
    'underwater',
    [...UNDERWATER_ASSOC_KINDS],
    underSrc,
    underCandidates,
    clusters,
  )

  return {
    tracks: allTracks,
    candidates,
    counts: {
      confirmed: candidates.filter((c) => c.state === 'confirmed').length,
      pending: candidates.filter((c) => c.state === 'pending').length,
      unlinked: candidates.filter((c) => c.state === 'unlinked').length,
    },
    confirmed: candidates.filter((c) => c.state === 'confirmed'),
    pending: candidates.filter((c) => c.state === 'pending'),
    unlinked: [...surface.unlinked, ...underwater.unlinked].sort((a, b) => b.count - a.count),
    surface,
    underwater,
    hasData: srcTracks.length > 0,
    /* 离线降级路径 —— API 模式下不应出现（见 AssocModule.source 说明） */
    source: 'local',
  }
}

/**
 * 从后端关联结果构造关联模块（阶段二主路径）。
 *
 * 【为什么不再自算】
 * 前端原本的 `pairCost()` 用「空间 70% + 时间 30%」的简化公式，
 * 与后端 `associate.py` 的门限 + Hungarian 指派完全是两套东西。
 * 两套算法并存时，界面上的三态不可信。
 * 阶段二起，API 模式下一律读后端结果。
 *
 * 【字段映射 —— 契约 → 前端】
 * | 契约 Candidate        | 前端 Candidate                          |
 * |-----------------------|-----------------------------------------|
 * | `a.source_id`         | `a.sourceId`                            |
 * | `a.kind`              | `a.kind`                                |
 * | `dist`                | `dist`（米）                            |
 * | `dt`                  | `dt`（毫秒）                            |
 * | `cost`                | `cost`（0~1）                           |
 * | `state`               | `state`                                 |
 * | `global_id`           | `globalId`                              |
 * | `domain`              | `domain`                                |
 *
 * 【代价为 null 怎么办】
 * 后端目前输出 `cost: null`（accepted/rejected CSV 里没有归一化代价列，
 * 只有 `median_m` 等物理量）。前端界面要显示代价数字，
 * 这里按**距离归一化**给出可读值：`min(1, dist / 归一化尺度)`。
 * 归一化尺度取后端门限的量级（水面 300 m），与旧前端 `DIST_NORM_M` 一致。
 * 这不是「重算关联」—— 只影响数字显示，不影响任何判定。
 */
function buildAssocModuleFromBackend(
  data: any,
  assoc: any,
  deviceKind: Record<string, string>,
  deviceLabel: Record<string, string>,
  targetDomain: Record<string, string>,
): AssocModule {
  const tracks = data?.tracks?.items ?? []
  const targets = data?.targets?.items ?? []

  /** 目标 → 各源点迹（画连线用） */
  const allTracks = tracks.map((tr: any) => ({
    globalId: tr.global_track_id,
    domain: targetDomain[tr.global_track_id] ?? 'surface',
    sources: (tr.source_tracks ?? []).map((st: any) => ({
      sourceId: st.source_id,
      kind: deviceKind[st.source_id] ?? 'radar',
      label: deviceLabel[st.source_id] ?? st.source_id,
      pts: (st.samples ?? [])
        .filter((s: any) => s.time_ms <= (data?.time_ms ?? Number.MAX_SAFE_INTEGER))
        .map((s: any) => ({ east: s.east_m, north: s.north_m, timeMs: s.time_ms })),
    })),
  }))

  /** 后端某域 → 前端域结果 */
  function domainFromBackend(
    domain: 'surface' | 'underwater',
    kinds: string[],
    raw: any,
  ): AssocDomainResult {
    const domTracks = allTracks.filter((t: any) => t.domain === domain)
    const candidates: Candidate[] = (raw?.candidates ?? []).map((c: any) => {
      const dist = typeof c.dist === 'number' ? c.dist : null
      const cost =
        typeof c.cost === 'number'
          ? c.cost
          : dist != null
            ? Math.min(1, dist / 300)
            : null
      return {
        a: { sourceId: c.a?.source_id ?? '', kind: c.a?.kind ?? 'radar' },
        b: { sourceId: c.b?.source_id ?? '', kind: c.b?.kind ?? 'radar' },
        dist: dist ?? 0,
        dt: typeof c.dt === 'number' ? c.dt : 0,
        cost: cost ?? 1,
        state: (c.state ?? 'unlinked') as AssocState,
        globalId: c.global_id ?? null,
        domain,
      }
    })

    const confirmed = candidates.filter((c) => c.state === 'confirmed')
    const pending = candidates.filter((c) => c.state === 'pending')

    /* 未参与任何配对的源航迹 */
    const linked = new Set<string>()
    for (const c of candidates) {
      if (c.state === 'unlinked') continue
      linked.add(c.a.sourceId)
      linked.add(c.b.sourceId)
    }
    const unlinkedMap = new Map<
      string,
      { sourceId: string; kind: string; label: string; count: number }
    >()
    for (const t of domTracks) {
      for (const s of t.sources) {
        if (linked.has(s.sourceId)) continue
        const e =
          unlinkedMap.get(s.sourceId) ??
          {
            sourceId: s.sourceId,
            kind: s.kind,
            label: s.label,
            count: 0,
          }
        e.count += 1
        unlinkedMap.set(s.sourceId, e)
      }
    }

    /* 水下簇：后端给了就用后端的 */
    //
    // 【globalId 用哪个】
    // 后端给的是「簇编号」`UW001` 与「展示编号」`display_id`（= U001）。
    // 界面上「全局目标列」列的是 `U001`，
    // 所以这里用 `display_id` 作为 `globalId` ——
    // 否则簇那一栏写着 UW001、目标列写着 U001，同一个东西两个名字，
    // 用户根本对不上。
    const clusters: UnderwaterCluster[] = (raw?.clusters ?? []).map((c: any) => ({
      globalId: c.display_id ?? c.global_id,
      members: (c.members ?? []).map((m: any) => ({
        sourceId: m.source_id ?? m.sourceId ?? '',
        trackId: m.track_id ?? m.trackId ?? c.global_id,
      })),
      pairCosts: (c.pair_costs ?? []).map((p: any) => ({
        a: p.a ?? '',
        b: p.b ?? '',
        cost: typeof p.cost === 'number' ? p.cost : 0,
      })),
      meanCost: typeof c.mean_cost === 'number' ? c.mean_cost : 0,
      passRatio: typeof c.pass_ratio === 'number' ? c.pass_ratio : 0,
      state: (c.state ?? 'pending') as AssocState,
    }))

    const counts = raw?.counts ?? {
      confirmed: confirmed.length,
      pending: pending.length,
      unlinked: candidates.filter((c) => c.state === 'unlinked').length,
    }

    return {
      hasData: !!raw?.has_data || candidates.length > 0,
      tracks: domTracks,
      candidates,
      confirmed,
      pending,
      unlinked: [...unlinkedMap.values()].sort((a, b) => b.count - a.count),
      counts: {
        confirmed: counts.confirmed ?? 0,
        pending: counts.pending ?? 0,
        unlinked: counts.unlinked ?? 0,
      },
      kinds,
      clusters,
    }
  }

  const surface = domainFromBackend('surface', [...SURFACE_ASSOC_KINDS], assoc?.surface)
  const underwater = domainFromBackend(
    'underwater',
    [...UNDERWATER_ASSOC_KINDS],
    assoc?.underwater,
  )
  const candidates = [...surface.candidates, ...underwater.candidates].sort(
    (x, y) => x.cost - y.cost,
  )

  return {
    tracks: allTracks,
    candidates,
    counts: {
      confirmed: surface.counts.confirmed + underwater.counts.confirmed,
      pending: surface.counts.pending + underwater.counts.pending,
      unlinked: surface.counts.unlinked + underwater.counts.unlinked,
    },
    confirmed: candidates.filter((c) => c.state === 'confirmed'),
    pending: candidates.filter((c) => c.state === 'pending'),
    unlinked: [...surface.unlinked, ...underwater.unlinked].sort((a, b) => b.count - a.count),
    surface,
    underwater,
    hasData: candidates.length > 0 || targets.length > 0,
    /* ★ 后端权威路径 —— API 模式下唯一应当出现的取值 */
    source: 'backend',
  }
}

/* ================================================================== *
 * 模块 4：目标识别
 * ================================================================== */

export interface Detection {
  targetId: string
  /** 检测框 [x, y, w, h]（帧内像素） */
  bbox: number[]
  label: string
  /** 置信度（0~1）—— 若原始数据没有则为 null */
  confidence: number | null
}

export interface RecognitionRow {
  /** 帧编号 */
  frameId: string
  /** 帧时刻 */
  timeMs: number
  /** 帧图片 URL */
  imageUrl: string
  /** 帧尺寸 */
  width: number
  height: number
  /** 该帧的检测框 */
  detections: Detection[]
  /** 数据模式 */
  dataMode: string
  /** 是否真实声纳数据 */
  isReal: boolean
  /** 数据来源标识（如「实测回放 S01」） */
  sourceLabel: string
}

export interface RecogModule {
  /** 当前时刻对应的帧（<= timeMs 的最后一帧） */
  current: RecognitionRow | null
  /** 最近的若干帧（用于时间轴） */
  recent: RecognitionRow[]
  /** 识别结果列表（当前帧） */
  results: Detection[]
  /** 会话内所有帧的检测总数 */
  totalDetections: number
  /** 有检测框的帧数 */
  framesWithDetection: number
  /** 总帧数 */
  totalFrames: number
  /** 识别到的目标类别（去重） */
  classes: string[]
  /** 模型信息 —— 数据里没有就显示 — */
  model: string | null
  /** 光电通道（来自 devices.json 的真实设备信息） */
  eo: {
    sourceId: string
    label: string
    status: string
    stateLabel: string
    rangeM: number
    angleDeg: number
  } | null
  /**
   * 后端目标识别结论（M6）。
   *
   * 【为什么要有这一段】
   * 识别**判定**属于算法，必须在后端做。
   * 前端若自己汇总 `detections` 的 label 得到类别，
   * 就又出现了「两套算法」，而且两套可能给出不同答案。
   *
   * 【target_id 恒定】
   * `items[].target_id` 恒定不变 ——
   * 类别从「未知」更新为具体值时，只有 `category` 变。
   */
  recognition: {
    items: any[]
    counts: Record<string, number>
    /** 按 target_id 索引的快速查表 */
    byTarget: Record<string, any>
  } | null
  hasData: boolean
}

/**
 * 计算「目标识别」模块输出。
 *
 * 【数据来源 —— M6 之后有两条路】
 *
 * **路径 A（API 模式，后端权威）**
 * `data.recognition` 是后端 `adapters/recognition.py` 派生的结论段。
 * 类别、置信度、识别状态**全部**读它 ——
 * 前端不汇总 detections、不重算类别。
 * 帧序列（图片、检测框）仍读 `sonar_frames`，因为那是**原始输入**，
 * 用来画框、显示图像，不参与判定。
 *
 * **路径 B（离线模式，`VITE_USE_API=0`）**
 * 没有后端结论，只能退回从 detections 汇总 label。
 * 这条路**只用于离线降级**，绝不在 API 模式下执行。
 *
 * 【置信度】
 * 原始数据里没有置信度字段（只有 `label`），
 * 因此离线路径的置信度一律显示「—」，
 * 绝不从别处伪造一个数字出来。
 * API 路径的置信度来自后端结论，是真实计算值。
 */
export function buildRecognitionModule(data: any, timeMs: number): RecogModule {
  const frames = data?.sonar_frames?.frames ?? []

  /* ---------------- 后端识别结论（API 模式）---------------- */
  const recogBackend = data?.recognition
  const backendItems: any[] = recogBackend?.items ?? []
  const recognition = backendItems.length
    ? {
        items: backendItems,
        counts: recogBackend?.counts ?? {},
        byTarget: backendItems.reduce<Record<string, any>>((acc, r: any) => {
          acc[r.target_id] = r
          return acc
        }, {}),
      }
    : null

  if (!frames.length) {
    return {
      current: null,
      recent: [],
      results: [],
      totalDetections: 0,
      framesWithDetection: 0,
      totalFrames: 0,
      classes: [],
      model: null,
      eo: null,
      recognition,
      hasData: false,
    }
  }

  const toRow = (f: any): RecognitionRow => ({
    frameId: f.frame_id,
    timeMs: f.time_ms,
    imageUrl: f.image_url,
    width: f.width_px,
    height: f.height_px,
    dataMode: f.data_mode,
    isReal: !!f.is_real_sonar,
    sourceLabel: `${data?.sonar_frames?.source_id ?? 'S01'} · ${f.is_real_sonar ? '实测' : '合成'}`,
    detections: (f.detections ?? []).map((d: any) => ({
      targetId: d.target_id,
      bbox: d.bbox_xywh ?? [],
      label: d.label ?? d.target_id,
      confidence: d.confidence ?? null,
    })),
  })

  const upto = frames.filter((f: any) => f.time_ms <= timeMs)
  const current = upto.length ? toRow(upto[upto.length - 1]) : toRow(frames[0])
  const recent = frames
    .filter((f: any) => f.time_ms <= timeMs)
    .slice(-24)
    .map(toRow)
    .reverse()

  const all = frames.map(toRow)
  const totalDetections = all.reduce((a, r) => a + r.detections.length, 0)
  const framesWithDetection = all.filter((r) => r.detections.length > 0).length

  const classes: string[] = []
  for (const r of all) {
    for (const d of r.detections) {
      /* 类别从 label 尾部取（`"U001 · 模拟目标"` → 类别）
       *
       * 【API 模式下这段不再用于「判定类别」】
       * 类别判定已由后端结论给出（`recognition.items[].category`）。
       * 这里汇总出的 `classes` 只作为**离线降级**与
       * 「原始标签集合」的展示参考。
       */
      const c = d.label.replace(/\s*·.*$/, '').trim()
      if (c && !classes.includes(c)) classes.push(c)
    }
  }

  /* 后端结论里的类别（API 模式）—— 与上面的离线汇总合并去重。
   *
   * 【为什么要合并】
   * `classes` 是「界面上出现过的类别列表」。
   * 后端结论里有类别、但该类别的检测框不在当前帧里的目标，
   * 也应当出现在这个列表里 —— 否则目标列表会漏掉它们。
   */
  if (recognition) {
    for (const it of recognition.items) {
      const c = it.category
      if (c && c !== '未知' && !classes.includes(c)) classes.push(c)
    }
  }

  return {
    current,
    recent,
    results: current.detections,
    totalDetections,
    framesWithDetection,
    totalFrames: all.length,
    classes,
    model: data?.sonar_frames?.meta?.model ?? null,
    eo: (() => {
      /* 光电设备的类型标记：`devices.json` 里历史上写过 "camera"，
       * 而 `KIND_LABEL` / `KIND_COLOR` / `ModuleStd` 用的是 "eo"。
       * 两个都认，避免因为命名不一致就找不到光电设备。 */
      const cam = (data?.devices?.items ?? []).find(
        (d: any) => d.kind === 'eo' || d.kind === 'camera',
      )
      if (!cam) return null
      return {
        sourceId: cam.source_id,
        label: cam.label ?? cam.source_id,
        status: cam.status ?? 'unknown',
        stateLabel: cam.state_label ?? '—',
        rangeM: cam.coverage?.range_m ?? 0,
        angleDeg: cam.coverage?.angle_deg ?? 0,
      }
    })(),
    recognition,
    hasData: true,
  }
}

/* ================================================================== *
 * 汇总
 * ================================================================== */

export interface PipelineOutput {
  std: StdModule
  align: AlignModule
  assoc: AssocModule
  recog: RecogModule
}

/** 一次性算出四个模块的输出。 */
export function buildPipeline(data: any, timeMs: number): PipelineOutput {
  return {
    std: buildStdModule(data, timeMs),
    align: buildAlignModule(data, timeMs),
    assoc: buildAssocModule(data, timeMs),
    recog: buildRecognitionModule(data, timeMs),
  }
}
