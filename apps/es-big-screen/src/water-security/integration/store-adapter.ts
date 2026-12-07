/**
 * API bundle → 前端数据结构的适配层。
 *
 * 【为什么需要这一层】
 * 后端 `/api/snapshot` 返回**统一契约**（`contracts/scenario_bundle.schema.json`），
 * 前端消费的是 `demo-engine.loadDemoData()` 载入的那套结构：
 *
 *   data.scene          场景元信息
 *   data.devices.items  设备清单
 *   data.targets.items  目标清单
 *   data.tracks.items   航迹（每个目标：合并 samples + 分源 source_tracks）
 *   data.events.items   事件
 *   data.sonar_frames   声纳图像帧
 *   data.timeline       演示脚本关键帧
 *
 * 本文件把前者变成后者，**且不做任何算法计算**：
 * 关联三态、代价、门限判定一律读后端结果 —— 前端绝不重算。
 *
 * 【为什么输出结构要「一模一样」】
 * 场景组件（`ChartSceneV2.vue` / `SceneUnderwaterV2.vue`）与
 * 四个模块（`OverviewBoard.vue`）都是像素级敏感的：
 * 改一个字段名就可能让船体贴图错位几十像素。
 * 所以适配层的输出与 `loadDemoData()` 的结果**逐字段对齐**，
 * 于是 `VITE_USE_API=0`（离线静态数据）与 `=1`（在线 API）
 * 两种模式下下游代码路径完全相同 —— 渲染层零改动。
 *
 * 【前端还剩什么算法】
 * 阶段二之后前端**不再**算关联代价与三态；
 * 但标准化（字段映射）与时空对齐（时间容差）仍在前端，
 * 因为它们是**展示层统计**，不是关联算法。
 * 关联（`buildAssocModule`）改为直接读后端 `association` 结果。
 */

import type {
  ScenarioBundle,
  Target,
  Sample,
  Device,
  Event,
  TargetRecognition,
} from './api-types'

// ---------------------------------------------------------------------------
// 类型
// ---------------------------------------------------------------------------

/** 前端 `data` 结构的形状（与 `loadDemoData()` 一致） */
export interface AdaptedData {
  scene: {
    schema_version?: string
    data_mode: string
    session_id: string
    duration_ms: number
    coordinate_frame_id?: string
    position_unit?: string
    time_unit?: string
    coordinate_note?: string
    viewport?: Record<string, any>
    projection?: Record<string, any>
    origin: { lat: number; lon: number }
    source?: string
  }
  devices: { items: Device[] }
  targets: { items: any[] }
  tracks: { items: any[] }
  events: { items: Event[] }
  sonar_frames: {
    meta?: Record<string, any>
    source_id?: string
    data_mode?: string
    frames: any[]
  }
  timeline: {
    initial_state?: Record<string, any>
    keyframes: any[]
    note?: string
  }
  /**
   * 后端关联结果（原样透传）。
   *
   * `buildAssocModule` 检测到它就**不再自算**，
   * 直接用后端的三态与候选对。
   */
  assoc_backend?: any
  /**
   * 后端目标识别结论（原样透传）。
   *
   * 【为什么要单独一段，而不是散在各目标里】
   * 识别结论有**自己的生命周期**：
   *   · `target_id` 恒定（身份）
   *   · `category` 会随观测更新（判定）
   *   · `category_history` 记录更新轨迹
   * 把它聚成一段，前端就能「一次拿到全部结论」，
   * 而不必去猜哪个目标的类别是最新的。
   */
  recognition?: {
    schema_version?: string
    has_data?: boolean
    items: TargetRecognition[]
    counts?: Record<string, number>
    note?: string
  }
  /** 数据来源标记 —— 前端可据此显示「算法服务」徽标 */
  data_source?: 'api' | 'static'
  /** 后端元信息 */
  meta?: any
}

// ---------------------------------------------------------------------------
// 工具
// ---------------------------------------------------------------------------

/**
 * 契约 Sample 里可能为空的字段 —— 归一化成 `null` 而不是 `undefined`。
 *
 * 【为什么必须归一化】
 * 后端用 `response_model_exclude_none=True` 序列化，
 * **值为 null 的字段整个键都不出现在 JSON 里**
 * （`JSON.parse` 出来是 `undefined` 而不是 `null`）。
 *
 * 而前端各处都写的是 `s.depth_m == null` ——
 * 在 JS 里 `undefined == null` 为 `true`，
 * 所以「缺失」和「null」在这些判断里**行为一致**，不会出错。
 *
 * 但仍要显式归一化，理由是：
 *   1. `JSON.stringify` 时 `undefined` 会被**整个丢掉**，
 *      下游若要把它写进 DOM/JSON 会得到 `undefined` 字面量；
 *   2. 有一处代码用 `?? null` 之外的写法（如 `Object.hasOwn` 判断）；
 *   3. 归一化后前后端两条路径（API / 离线静态）字段集合完全一致，
 *      切换数据源时不会出现「某个字段时有时无」。
 */
const NULLABLE_NUM_FIELDS = [
  'east_m',
  'north_m',
  'depth_m',
  'view_u',
  'view_v',
  'speed_mps',
  'course_deg',
  'lat',
  'lon',
  'bearing_deg',
  'range_m',
  'cov_xx',
  'cov_yy',
  'cov_xy',
] as const

function normalizeSample(s: any): any {
  const out: any = { ...s }
  for (const k of NULLABLE_NUM_FIELDS) {
    if (out[k] === undefined) out[k] = null
  }
  if (out.update_status === undefined) out.update_status = null
  return out
}

/** 按 `time_ms` 升序排序 */
function byTime(a: any, b: any): number {
  return (a.time_ms ?? 0) - (b.time_ms ?? 0)
}

// ---------------------------------------------------------------------------
// 主入口
// ---------------------------------------------------------------------------

/**
 * 把契约 bundle 适配成前端 `data` 结构。
 *
 * @param bundle 后端 `/api/snapshot` 的返回值
 */
export function adaptBundle(bundle: ScenarioBundle): AdaptedData {
  const scene = (bundle.scene || {}) as any
  const meta = bundle.meta || ({} as any)
  const origin = (scene.origin || { lat: 37.53297, lon: 121.4199 }) as {
    lat: number
    lon: number
  }

  /* ---------------- 设备 ---------------- */
  const devices: Device[] = (bundle.devices || []).map((d) => {
    const out: any = { ...d }
    /* 旧结构里 `coverage` 可能是 null，这里保持 null 而不是省略 */
    if (out.coverage === undefined) out.coverage = null
    return out as Device
  })

  /* ---------------- 目标识别结论（M6）---------------- */
  //
  // 【原则：原样透传，不在前端加工】
  // 识别结论由后端 `adapters/recognition.py` 派生，
  // 前端**只读**—— 不汇总 detections、不重算类别、不猜置信度。
  //
  // 【为什么 target_id 不做映射】
  // 后端的 `recognition.items[].target_id` 就是 `targets[].global_track_id`，
  // 两者已经对齐。适配层若再「转换」一次，
  // 就多了一个可能不一致的地方 —— 而 M6 的核心约定正是
  // 「类别更新时 target_id 不变」，这个约定必须只有一处真值。
  //
  // 【为什么放在目标之前处理】
  // 识别结论要用来给目标填「识别类别」——
  // 顺序反了就得回头改一遍目标数组。
  const recognitionItems: TargetRecognition[] = (bundle.recognition?.items ?? []).map(
    (r): TargetRecognition => ({
      target_id: r.target_id,
      domain: r.domain,
      name: r.name ?? null,
      category: r.category ?? '未知',
      category_source: r.category_source ?? 'none',
      recognition_state: r.recognition_state ?? 'unknown',
      confidence: r.confidence ?? null,
      detection_count: r.detection_count ?? 0,
      first_seen_ms: r.first_seen_ms ?? null,
      last_seen_ms: r.last_seen_ms ?? null,
      category_history: (r.category_history ?? []).map((h) => ({
        category: h.category,
        first_seen_ms: h.first_seen_ms ?? 0,
        observations: h.observations ?? 0,
      })),
    }),
  )

  /** target_id → 识别结论（查表用） */
  const recogByTarget = new Map<string, TargetRecognition>()
  for (const r of recognitionItems) recogByTarget.set(r.target_id, r)

  /* ---------------- 目标 ---------------- */
  const targets: any[] = (bundle.targets || []).map((t: Target) => {
    /* 识别结论（若后端给了） */
    const recog = recogByTarget.get(t.global_track_id)
    const out: any = {
      global_track_id: t.global_track_id,
      name: t.name ?? null,
      /* 【M6：类别以识别结论为准】
       *
       * 后端识别的 `category` 已综合了「注册表声明」与「检测汇总」，
       * 是权威结论。前端直接用它，不再各自判一次。
       *
       * 没有识别结论时（后端未提供该段）才退回注册表的 `target_type`。
       */
      target_type: recog?.category ?? t.target_type ?? null,
      domain: t.domain || 'surface',
      sources: t.sources ?? [],
      /* 旧结构字段名是 `association_status` */
      association_status: t.assoc_state ?? 'single_source',
      active_from_ms: t.active_from_ms ?? 0,
      active_until_ms: t.active_until_ms ?? scene.duration_ms ?? 302000,
      sprite: t.sprite ?? null,
      sprite_width_design_px: t.sprite_width_design_px ?? null,
      latitude_deg: t.lat ?? null,
      longitude_deg: t.lon ?? null,
      depth_m: t.depth_m ?? null,
      data_mode: t.data_mode ?? 'field',
      mmsi: t.mmsi ?? null,
    }
    if (t.note) out.note = t.note
    /* 【M6：把识别结论挂到目标上】
     *
     * 目标详情面板要显示「识别类别 / 状态 / 置信度 / 类别历史」，
     * 直接读 `out.recognition` 即可，不必再回查 `data.recognition`。
     *
     * 注意：**这里挂的是结论的引用，不是复制** ——
     * 复制会制造第二份真值，两份可能不一致。
     */
    if (recog) {
      out.recognition = recog
    }
    return out
  })

  /* ---------------- 航迹 ---------------- */
  //
  // 旧结构：每个目标一条 `tracks.items[]` 记录，含
  //   · `samples`      —— 该目标的**合并**航迹（各源点迹拼接）
  //   · `source_tracks`—— 按源切分的点迹
  //
  // 契约：`tracks[]` 是**按源**的（每条一个 source_id），
  // `fused[]` 是融合后的统一航迹。
  //
  // 所以这里：
  //   · `source_tracks` ← 契约 `tracks[]` 按目标分组
  //   · `samples`       ← 契约 `fused[]`（后端算好的融合航迹）
  //
  // 【为什么用后端的 fused 而不是自己拼】
  // 旧前端 `tracks.json` 的 `samples` 是早期导出的拼接产物，
  // 含重复时刻（雷达 AIS 快照拷贝）且航向与源点迹不一致。
  // 后端 `fused[]` 的口径明确：同一时刻一条、按距离加权、航向矢量平均。
  const srcTracksByTarget = new Map<string, any[]>()
  for (const tr of bundle.tracks || []) {
    const list = srcTracksByTarget.get(tr.global_track_id) ?? []
    list.push({
      source_id: tr.source_id,
      samples: (tr.samples || []).map(normalizeSample).sort(byTime),
    })
    srcTracksByTarget.set(tr.global_track_id, list)
  }

  const fusedByTarget = new Map<string, any[]>()
  for (const f of bundle.fused || []) {
    fusedByTarget.set(f.global_track_id, (f.samples || []).map(normalizeSample).sort(byTime))
  }

  const trackItems: any[] = []
  for (const t of bundle.targets || []) {
    const gid = t.global_track_id
    const sourceTracks = srcTracksByTarget.get(gid) ?? []
    /* 没有源点迹的目标不入表 —— 旧数据也是这样（无数据的目标不画线） */
    if (!sourceTracks.length) continue

    let samples = fusedByTarget.get(gid) ?? []
    if (!samples.length) {
      /* 后端没给融合航迹时，用源点迹拼接兜底（保证至少有航迹可画） */
      const pool: any[] = []
      for (const st of sourceTracks) pool.push(...st.samples)
      samples = pool.sort(byTime)
    }

    trackItems.push({
      global_track_id: gid,
      samples,
      source_tracks: sourceTracks,
    })
  }

  /* ---------------- 事件 ---------------- */
  const events: Event[] = (bundle.events || []).map((e) => ({ ...e }))

  /* ---------------- 声纳图像帧 ---------------- */
  const frames = (bundle.sonar_frames || []).map((f) => ({
    frame_id: f.frame_id ?? '',
    time_ms: f.time_ms ?? 0,
    image_url: f.image_url ?? '',
    width_px: f.width_px ?? 0,
    height_px: f.height_px ?? 0,
    detections: f.detections ?? [],
    data_mode: f.data_mode ?? 'synthetic',
    is_real_sonar: !!f.is_real_sonar,
  }))

  /* ---------------- 演示脚本时间轴 ---------------- */
  const timeline = bundle.timeline || ({} as any)

  return {
    scene: {
      schema_version: '1.0',
      data_mode: scene.data_mode || (meta as any).data_mode || 'field',
      session_id: scene.session_id || meta.dataset || 'session',
      duration_ms: scene.duration_ms ?? meta.duration_ms ?? 302000,
      coordinate_frame_id: scene.coordinate_frame_id,
      position_unit: 'm',
      time_unit: 'ms',
      viewport: scene.viewport,
      origin,
      source: 'algorithm-service',
    },
    devices: { items: devices },
    targets: { items: targets },
    tracks: { items: trackItems },
    events: { items: events },
    sonar_frames: {
      source_id: frames.length ? frames[0].frame_id.split('_')[0] : 'S01',
      data_mode: 'simulated',
      frames,
    },
    timeline: {
      initial_state: timeline.initial_state ?? {},
      keyframes: timeline.keyframes ?? [],
      note: timeline.note,
    },
    /* 后端关联结果 —— 前端不再自算 */
    assoc_backend: bundle.association,
    /* 后端识别结论 —— 前端不再自行汇总 detections */
    recognition: {
      schema_version: bundle.recognition?.schema_version ?? '1.0',
      has_data: bundle.recognition?.has_data ?? false,
      items: recognitionItems,
      counts: bundle.recognition?.counts ?? {},
      note: bundle.recognition?.note,
    },
    data_source: 'api',
    meta,
  }
}
