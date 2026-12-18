<script setup lang="ts">
/**
 * 综合态势 —— 港区数字孪生工作台（按《港区数字孪生前端还原指令》布局）。
 *
 * 【与原 OverviewBoard 的关系】
 * 原 OverviewBoard 是「四模块工作总览」四宫格。参考图是另一种组织方式：
 * 中央一幅全幅场景，左右各四块数据面板，顶栏 + 底栏。
 * 四个原有模块（标准化 / 时空对齐 / 关联 / 识别）并没有被丢弃，
 * 而是收进「详情抽屉」，从顶栏的「算法详情」按钮随时可打开。
 *
 * 【布局】
 * 参考图实测 1672×941。左右侧栏、顶底栏用 DOM 叠在场景之上。
 * 设计尺寸固定，由外层缩放容器整体等比缩放；
 * 用 CSS 变量 `--k` 表达「当前视口 / 设计尺寸」的缩放系数，
 * 指针坐标一律以容器的 bounding rect 为准（不用 e.clientX 直接当设计坐标）。
 *
 * 【数据】
 * 八个面板全部接真实数据（props.data / snapshot / streamState）：
 *   · 场景、时间轴、图表、设备、事件共用同一回放时刻 props.timeMs
 *   · 选中目标由 store.selectedTargetId 驱动，右三「目标详情」跟随它
 *   · 光电监控按时段关联真实帧，无对应帧时给明确空态
 */
import { computed, ref } from 'vue'
import { useWaterStore } from '@/store/water'
import { streamState } from '@/water-security/integration/stream-client'
import { dataMsToEpoch, formatClock, DATASET_DURATION_MS } from '@/water-security/integration/live-clock'
import OverviewBoard from './OverviewBoard.vue'
import HarborScene3D from './HarborScene3D.vue'

const props = defineProps<{
  /** 原始全量数据 */
  data: any
  /** 当前回放时刻（毫秒） */
  timeMs: number
  /** 会话总时长 */
  durationMs: number
  /** 资源基地址 */
  assetBase: string
  /** 当前选中的目标 */
  selectedTargetId: string | null
  /** 当前场景快照（adaptBundle 之后的结构） */
  snapshot: any
}>()

const emit = defineEmits<{
  (e: 'select-target', id: string | null): void
}>()

const store = useWaterStore()

/* ---------------------------------------------------------------------------
 * 设计尺寸与缩放
 * ------------------------------------------------------------------------- */

/** 参考图实测尺寸（设计坐标原点在左上角） */
const DESIGN_W = 1672
const DESIGN_H = 941

/** 当前视口的缩放系数 —— 由外层传入的容器尺寸计算 */
const viewport = ref({ w: DESIGN_W, h: DESIGN_H })

/**
 * 缩放系数。
 *
 * 【为什么用 min 等比缩放而不是拉伸】
 * 指令要求「参考宽高比下按比例缩放设计坐标，其他宽高比响应式适配」。
 * 等比缩放保证面板宽高比不变形；多出的空间由场景自然延伸填补。
 */
const scale = computed(() =>
  Math.min(viewport.value.w / DESIGN_W, viewport.value.h / DESIGN_H),
)

/** 供模板绑定 CSS 变量 `--k` */
const designStyle = computed(() => ({
  '--k': scale.value,
  width: `${DESIGN_W}px`,
  height: `${DESIGN_H}px`,
}))

/** 记录容器尺寸（ResizeObserver 由 index.vue 触发 setViewport） */
function setViewport(w: number, h: number) {
  viewport.value = { w: Math.max(1, w), h: Math.max(1, h) }
}

/* ---------------------------------------------------------------------------
 * 时间
 * ------------------------------------------------------------------------- */

/** 当前回放时刻的绝对时钟（沿用后端权威时基） */
const clockNow = computed(() => formatClock(dataMsToEpoch(props.timeMs)))
const clockTotal = computed(() => formatClock(dataMsToEpoch(props.durationMs || DATASET_DURATION_MS)))

/** 相对回放时刻「00:38」 */
const relNow = computed(() => {
  const s = Math.round(props.timeMs / 1000)
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
})

/** 进度百分比（0–100），拖动条用 */
const progressPct = computed(() => {
  const dur = props.durationMs || DATASET_DURATION_MS
  return dur > 0 ? Math.max(0, Math.min(100, (props.timeMs / dur) * 100)) : 0
})

/* ---------------------------------------------------------------------------
 * 目标
 * ------------------------------------------------------------------------- */

/** 目标列表（当前时刻可见） */
const targets = computed<any[]>(() => props.snapshot?.targets ?? [])

/** 当前选中目标 */
const currentTarget = computed<any>(() =>
  targets.value.find((t) => t.global_track_id === props.selectedTargetId) ?? targets.value[0] ?? null,
)

/** 选中目标是否水下 */
function isUnderwater(t: any): boolean {
  return t?.domain === 'underwater'
}

/* ---------------------------------------------------------------------------
 * 设备
 * ------------------------------------------------------------------------- */

const devices = computed<any[]>(() => props.data?.devices?.items ?? [])

/**
 * 设备状态 → 四档。
 *
 * 指令：在线状态取设备数据，过期或缺报显示未知。
 * 后端给 status=active/offline/maintenance，这里映射成显示用的档位。
 */
function deviceState(d: any): 'online' | 'offline' | 'unknown' {
  const s = String(d?.status ?? '').toLowerCase()
  if (s === 'active') return 'online'
  if (s === 'offline') return 'offline'
  return 'unknown'
}
const STATE_LABEL: Record<string, string> = { online: '在线', offline: '离线', unknown: '未知' }

/** 点击设备 → 选中它在场景里的高亮（目前通过目标选择联动不了设备，先记录） */
const activeDeviceId = ref<string | null>(null)
function focusDevice(d: any) {
  activeDeviceId.value = activeDeviceId.value === d.source_id ? null : d.source_id
}

/* ---------------------------------------------------------------------------
 * 目标趋势 / 分布
 * ------------------------------------------------------------------------- */

/**
 * 趋势数据 —— 按回放时刻分桶统计当前活跃目标数。
 *
 * 【口径】
 * 用 snapshot.targets 的 active_from_ms / active_until_ms 判断某个时刻是否活跃，
 * 以 target_id 去重（同一目标只计一次）。
 * 桶宽 BUCKET_MS，横轴覆盖当前已回放到的部分（不显示未来）。
 */
const BUCKET_MS = 10000
const trendData = computed(() => {
  const all = props.snapshot?.targets ?? []
  const upTo = props.timeMs
  const points: { t: number; surface: number; underwater: number }[] = []
  for (let t = 0; t <= upTo; t += BUCKET_MS) {
    let s = 0
    let u = 0
    for (const tg of all) {
      const from = tg.active_from_ms ?? 0
      const until = tg.active_until_ms ?? props.durationMs
      if (t >= from && t <= until) {
        if (isUnderwater(tg)) u += 1
        else s += 1
      }
    }
    points.push({ t, surface: s, underwater: u })
  }
  return points
})

/** 折线 path（水面 / 水下） */
function trendPath(key: 'surface' | 'underwater', w = 300, h = 120): string {
  const pts = trendData.value
  if (pts.length < 2) return ''
  const maxV = Math.max(1, ...pts.map((p) => p[key]))
  const maxT = pts[pts.length - 1].t || 1
  return pts
    .map((p, i) => `${i === 0 ? 'M' : 'L'}${((p.t / maxT) * w).toFixed(1)},${(h - (p[key] / maxV) * (h - 8) - 4).toFixed(1)}`)
    .join(' ')
}

/** 目标分布 —— 当前帧水面 / 水下计数 */
const distribution = computed(() => {
  let s = 0
  let u = 0
  for (const t of targets.value) isUnderwater(t) ? u++ : s++
  return { surface: s, underwater: u, total: s + u }
})

/** 圆环 dash 参数（半径 58，周长 2πr） */
const DONUT_R = 58
const DONUT_C = 2 * Math.PI * DONUT_R
const donutSegments = computed(() => {
  const d = distribution.value
  const total = Math.max(1, d.total)
  const surfLen = (d.surface / total) * DONUT_C
  const underLen = (d.underwater / total) * DONUT_C
  return { surface: surfLen, underwater: underLen }
})

/* ---------------------------------------------------------------------------
 * 数据接入量
 * ------------------------------------------------------------------------- */

/**
 * 按时间窗统计源观测条数（雷达蓝 / 声纳青）。
 *
 * 数据里 tracks 是已标准化的航迹点，按 source kind 分组。
 * 每根柱 = 一个 30s 窗口内的巡测点数。
 */
const INGEST_WINDOW_MS = 30000
const ingestBars = computed(() => {
  /*
    【数据形状】data.tracks 是 { items: [...] }（适配层输出），不是数组。
    直接 for...of 迭代对象会抛异常，导致整页白屏。
  */
  const tracks: any[] = props.data?.tracks?.items ?? props.snapshot?.source_tracks ?? []
  const devKind = new Map<string, string>()
  for (const d of devices.value) devKind.set(d.source_id, d.kind)
  const windows = Math.max(1, Math.ceil((props.durationMs || DATASET_DURATION_MS) / INGEST_WINDOW_MS))
  const radar = new Array(windows).fill(0)
  const sonar = new Array(windows).fill(0)
  /*
    【计数口径】每条 track item 含 source_tracks[].samples（按源切分的点迹）。
    统计的是「源观测点条数」，不是目标数：
    窗口内每个样本点计 1，按 source_id 的 kind 归入雷达/声纳。
  */
  for (const tr of tracks) {
    for (const st of tr.source_tracks || []) {
      const kind = devKind.get(st.source_id) ?? ''
      for (const smp of st.samples || []) {
        const t = smp.time_ms ?? smp.t_ms ?? 0
        const idx = Math.min(windows - 1, Math.floor(t / INGEST_WINDOW_MS))
        if (kind === 'sonar') sonar[idx] += 1
        else if (kind === 'radar' || kind === 'ais') radar[idx] += 1
      }
    }
  }
  const maxV = Math.max(1, ...radar, ...sonar)
  return { radar, sonar, maxV, unit: '点/30s' }
})

/* ---------------------------------------------------------------------------
 * 光电监控
 * ------------------------------------------------------------------------- */

/**
 * 光电帧 —— 当前时刻有没有真实帧。
 *
 * 【为什么可能没有】
 * 光电只在特定时段有采集。没有对应帧时给明确空态，
 * 不拿别的时段画面冒充（指令明确要求）。
 */
const eoFrame = computed<string | null>(() => {
  const frames: any[] = props.data?.eo_frames ?? props.snapshot?.eo_frames ?? []
  if (!frames.length) return null
  // 取时间上最接近且不超过当前时刻的帧
  let best: any = null
  for (const f of frames) {
    const t = f.time_ms ?? f.t_ms ?? 0
    if (t <= props.timeMs && (!best || t > (best.time_ms ?? 0))) best = f
  }
  return best?.url ?? best?.path ?? null
})

/* ---------------------------------------------------------------------------
 * 事件记录
 * ------------------------------------------------------------------------- */

/** 事件按时间倒序，只显示已发生的（不显示未来） */
const recentEvents = computed<any[]>(() =>
  (props.data?.events?.items ?? [])
    .filter((e: any) => (e.time_ms ?? 0) <= props.timeMs)
    .slice()
    .sort((a: any, b: any) => (b.time_ms ?? 0) - (a.time_ms ?? 0))
    .slice(0, 4),
)

function jumpToEvent(e: any) {
  if (e.target_id) emit('select-target', e.target_id)
  // 跳转时间由外层 seek 处理
  jumpTo.value?.(e.time_ms ?? 0)
}
const jumpTo = ref<((t: number) => void) | null>(null)
function setSeekHandler(fn: (t: number) => void) {
  jumpTo.value = fn
}
defineExpose({ setViewport, setSeekHandler })

/* ---------------------------------------------------------------------------
 * 图层控制
 * ------------------------------------------------------------------------- */

/**
 * 四个独立开关。
 *
 * 【映射】
 * · 雷达扫描 → store.layers.coverage（水面）/ 声纳覆盖（水下）
 * · 声纳覆盖 → 同 coverage，但语义按域切换
 * · 电子围栏 → 本地开关（场景中围栏图层）
 * · 目标航迹 → store.layers.fused_tracks
 */
const layerFence = ref(true)
const layerRadar = computed({
  get: () => store.layers.coverage,
  set: (v: boolean) => { store.layers.coverage = v },
})
const layerTrack = computed({
  get: () => store.layers.fused_tracks,
  set: (v: boolean) => { store.layers.fused_tracks = v },
})

/* ---------------------------------------------------------------------------
 * 详情抽屉
 * ------------------------------------------------------------------------- */

const detailOpen = ref(false)

/* ---------------------------------------------------------------------------
 * 头部 / 底栏
 * ------------------------------------------------------------------------- */

const navItems = [
  { mode: 'overview', label: '综合态势' },
  { mode: 'surface', label: '水面监视' },
  { mode: 'underwater', label: '水下监视' },
] as const

function goto(mode: string) {
  store.setMode(mode as any)
}

/** 场景版本 V1 / V2（三维场景内已固定，不再暴露切换） */

const connLabel = computed(() => {
  const s = streamState.status
  if (s === 'offline') return '离线模式'
  if (s === 'live') return '已连接'
  if (s === 'reconnecting' || streamState.paused) return '重连中'
  return '连接中'
})
const connKind = computed(() => {
  const s = streamState.status
  if (s === 'offline') return 'offline'
  if (s === 'live') return 'live'
  return 'reconnecting'
})
</script>

<template>
  <div class="harbor-stage" :style="designStyle">
    <!-- 全幅三维场景（底层） -->
    <div class="harbor-scene">
      <HarborScene3D
        :data="data"
        :time-ms="timeMs"
        :duration-ms="durationMs"
        :selected-target-id="selectedTargetId"
        :follow="store.follow"
        :paused="!store.playing"
        :layers="store.layers"
        :fence="layerFence"
        @select-target="emit('select-target', $event)"
      />
    </div>

    <!-- 顶栏 -->
    <header class="harbor-header">
      <h1><i class="bar" />水域安防数字孪生平台</h1>
      <nav>
        <button
          v-for="n in navItems"
          :key="n.mode"
          :class="{ on: store.mode === n.mode }"
          @click="goto(n.mode)"
        >{{ n.label }}</button>
      </nav>
      <div class="harbor-header-right">
        <span class="conn" :class="'is-' + connKind" data-conn-status><i />{{ connLabel }}</span>
        <button class="hdr-btn" @click="detailOpen = true">算法详情</button>
      </div>
    </header>

    <!-- 左侧四块 -->
    <aside class="harbor-col harbor-left">
      <!-- 左一 感知设备 -->
      <section class="hp hp-devices" data-panel="devices">
        <h2>感知设备</h2>
        <div class="dev-grid">
          <button
            v-for="d in devices"
            :key="d.source_id"
            class="dev"
            :class="['st-' + deviceState(d), { on: activeDeviceId === d.source_id }]"
            @click="focusDevice(d)"
          >
            <i class="dev-ring" />
            <b>{{ d.source_id }}</b>
            <span>{{ d.label || d.kind }}</span>
            <small>{{ STATE_LABEL[deviceState(d)] }}</small>
          </button>
          <div v-if="!devices.length" class="empty">暂无设备</div>
        </div>
      </section>

      <!-- 左二 目标趋势 -->
      <section class="hp hp-trend" data-panel="trend">
        <h2>目标趋势</h2>
        <svg viewBox="0 0 300 120" preserveAspectRatio="none" class="trend-svg">
          <path :d="trendPath('surface')" class="ln-surface" />
          <path :d="trendPath('underwater')" class="ln-under" />
        </svg>
        <div class="legend">
          <span><i class="sw-surface" />水面</span>
          <span><i class="sw-under" />水下</span>
        </div>
      </section>

      <!-- 左三 目标分布 -->
      <section class="hp hp-dist" data-panel="distribution">
        <h2>目标分布</h2>
        <div class="dist-row">
          <svg viewBox="0 0 140 140" class="donut">
            <circle cx="70" cy="70" :r="DONUT_R" class="donut-bg" />
            <circle
              cx="70" cy="70" :r="DONUT_R" class="donut-surface"
              :stroke-dasharray="`${donutSegments.surface} ${DONUT_C}`"
            />
            <circle
              cx="70" cy="70" :r="DONUT_R" class="donut-under"
              :stroke-dasharray="`${donutSegments.underwater} ${DONUT_C}`"
              :stroke-dashoffset="-donutSegments.surface"
            />
            <text x="70" y="66" class="donut-num">{{ distribution.total }}</text>
            <text x="70" y="86" class="donut-cap">目标</text>
          </svg>
          <ul class="dist-legend">
            <li><i class="sw-surface" />水面 <b>{{ distribution.surface }}</b></li>
            <li><i class="sw-under" />水下 <b>{{ distribution.underwater }}</b></li>
          </ul>
        </div>
      </section>

      <!-- 左四 数据接入量 -->
      <section class="hp hp-ingest" data-panel="ingest">
        <h2>数据接入量<small>{{ ingestBars.unit }}</small></h2>
        <div class="bars">
          <div v-for="(_, i) in ingestBars.radar" :key="i" class="bar-group">
            <i class="bar-radar" :style="{ height: (ingestBars.radar[i] / ingestBars.maxV) * 100 + '%' }" />
            <i class="bar-sonar" :style="{ height: (ingestBars.sonar[i] / ingestBars.maxV) * 100 + '%' }" />
          </div>
        </div>
        <div class="legend">
          <span><i class="sw-radar" />雷达</span>
          <span><i class="sw-sonar" />声纳</span>
        </div>
      </section>
    </aside>

    <!-- 右侧四块 -->
    <aside class="harbor-col harbor-right">
      <!-- 右一 光电监控 -->
      <section class="hp hp-eo" data-panel="eo">
        <h2>光电监控<span class="eo-id">E01</span></h2>
        <div class="eo-window">
          <img v-if="eoFrame" :src="eoFrame" alt="光电帧" />
          <div v-else class="eo-empty">
            <svg viewBox="0 0 300 130" aria-hidden="true">
              <rect x="6" y="6" width="288" height="118" fill="none" stroke="rgba(8,184,232,.22)" />
              <path d="M6 40h288M6 70h288M6 100h288" stroke="rgba(8,184,232,.1)" />
              <circle cx="150" cy="65" r="24" fill="none" stroke="rgba(8,248,248,.35)" />
              <path d="M150 41v-8M150 97v-8M126 65h-8M182 65h-8" stroke="rgba(8,248,248,.35)" />
            </svg>
            <span>当前时刻无光电帧</span>
          </div>
          <span class="eo-corner tl" /><span class="eo-corner tr" />
          <span class="eo-corner bl" /><span class="eo-corner br" />
          <span class="eo-tag">{{ relNow }} · 回放</span>
        </div>
      </section>

      <!-- 右二 事件记录 -->
      <section class="hp hp-events" data-panel="events">
        <h2>事件记录</h2>
        <ul>
          <li v-for="e in recentEvents" :key="e.event_id" @click="jumpToEvent(e)">
            <time>{{ formatClock(dataMsToEpoch(e.time_ms || 0)) }}</time>
            <b>{{ e.event_id }}</b>
            <span>{{ e.title }}</span>
          </li>
          <li v-if="!recentEvents.length" class="empty">暂无事件</li>
        </ul>
      </section>

      <!-- 右三 目标详情 -->
      <section class="hp hp-detail" data-panel="detail">
        <h2>目标详情<span v-if="currentTarget" class="detail-id">{{ currentTarget.global_track_id }}</span></h2>
        <template v-if="currentTarget">
          <p class="detail-name">{{ currentTarget.target_type || '未知目标' }}</p>
          <div class="detail-grid">
            <div><small>航速</small><b>{{ currentTarget.speed_mps != null ? currentTarget.speed_mps.toFixed(1) + ' m/s' : '—' }}</b></div>
            <div><small>航向</small><b>{{ currentTarget.course_deg != null ? currentTarget.course_deg.toFixed(0) + '°' : '—' }}</b></div>
            <div><small>区域</small><b>{{ isUnderwater(currentTarget) ? '水下' : '港区' }}</b></div>
            <div><small>状态</small><b>{{ currentTarget.assoc_state === 'confirmed' ? '跟踪中' : currentTarget.assoc_state || '跟踪中' }}</b></div>
          </div>
        </template>
        <div v-else class="empty">当前时刻无目标</div>
      </section>

      <!-- 右四 图层控制 -->
      <section class="hp hp-layers" data-panel="layers">
        <h2>图层控制</h2>
        <label class="lay"><span>雷达扫描</span><input v-model="layerRadar" type="checkbox" /></label>
        <label class="lay"><span>声纳覆盖</span><input v-model="layerRadar" type="checkbox" /></label>
        <label class="lay"><span>电子围栏</span><input v-model="layerFence" type="checkbox" /></label>
        <label class="lay"><span>目标航迹</span><input v-model="layerTrack" type="checkbox" /></label>
      </section>
    </aside>

    <!-- 底栏 -->
    <footer class="harbor-footer">
      <button class="ft-btn on" @click="store.follow = false">全域总览</button>
      <button class="ft-btn" :class="{ on: store.follow }" @click="store.follow = !store.follow">目标跟随</button>
      <span class="ft-sep" />
      <button class="ft-play" @click="store.playing = !store.playing">
        {{ store.playing ? '❚❚' : '▶' }}
      </button>
      <span class="ft-time">{{ clockNow }}</span>
      <div class="ft-track">
        <input
          type="range" min="0" :max="durationMs" step="100" :value="timeMs"
          class="ft-range" @input="jumpTo && jumpTo(Number(($event.target as HTMLInputElement).value))"
        />
        <i class="ft-progress" :style="{ width: progressPct + '%' }" />
        <i class="ft-knob" :style="{ left: progressPct + '%' }" />
      </div>
      <span class="ft-total">{{ clockTotal }}</span>
    </footer>

    <!-- 详情抽屉：原有四模块工作总览 -->
    <div v-if="detailOpen" class="detail-drawer">
      <button class="drawer-close" @click="detailOpen = false">关闭</button>
      <OverviewBoard
        :data="data"
        :time-ms="timeMs"
        :duration-ms="durationMs"
        :asset-base="assetBase"
        :selected-target-id="selectedTargetId"
        @select-target="emit('select-target', $event)"
      />
    </div>
  </div>
</template>

<style scoped>
/* 设计坐标固定 1672×941，由外层容器缩放；--k 是当前缩放系数 */
.harbor-stage {
  position: relative;
  transform-origin: top left;
  transform: scale(var(--k, 1));
  background: transparent;
  overflow: hidden;
  color: #eaf6ff;
}
.harbor-scene { position: absolute; inset: 0; }

/* ---- 顶栏 ---- */
.harbor-header {
  position: absolute; left: 0; top: 0; width: 1672px; height: 48px;
  display: flex; align-items: center;
  background: linear-gradient(180deg, rgba(4,28,52,.88) 0%, rgba(4,28,52,.35) 70%, transparent 100%);
}
.harbor-header h1 {
  margin: 0 0 0 45px; font-size: 26px; font-weight: 500; letter-spacing: 2px; color: #eaf6ff;
  display: flex; align-items: center; gap: 10px;
}
.harbor-header h1 .bar { width: 4px; height: 18px; background: #08f8f8; }
.harbor-header nav { position: absolute; left: 454px; transform: translateX(-50%); display: flex; gap: 40px; }
.harbor-header nav button {
  font-size: 19px; color: #8fb9cc; background: none; border: none; padding: 0 6px 6px; cursor: pointer;
}
.harbor-header nav button.on {
  color: #eaf6ff; border-bottom: 2px solid #08f8f8;
  background: linear-gradient(180deg, transparent 40%, rgba(8,152,248,.25));
}
.harbor-header-right { position: absolute; right: 20px; display: flex; gap: 10px; align-items: center; }
.hdr-btn {
  font-size: 14px; color: #bfe9f5; background: #0a2a44; border: 1px solid #1d5d7d;
  border-radius: 3px; padding: 4px 10px; cursor: pointer;
}
.conn {
  font-size: 13px; display: inline-flex; align-items: center; gap: 6px;
  border: 1px solid #1d5d7d; border-radius: 3px; padding: 3px 8px; color: #9fc3d2;
}
.conn i { width: 8px; height: 8px; border-radius: 50%; background: #6b91a6; }
.conn.is-live i { background: #29e6a8; }
.conn.is-reconnecting { color: #ffe36b; border-color: #a8892b; }
.conn.is-reconnecting i { background: #f3c343; }
.conn.is-offline i { background: #55707f; }

/* ---- 侧栏 ---- */
.harbor-col { position: absolute; top: 67px; display: flex; flex-direction: column; gap: 13px; }
.harbor-left { left: 22px; width: 322px; }
.harbor-right { left: 1330px; width: 324px; }

/* 面板通用外观：几乎无底色，四角短青线，标题左侧短竖条 */
.hp {
  position: relative; box-sizing: border-box;
  background: rgba(4, 44, 76, 0.10);
  padding: 8px 12px 10px;
  font-size: 16px;
  color: #eaf6ff;
  text-shadow: 0 1px 3px rgba(0, 12, 26, 0.85);
}
.hp::before, .hp::after {
  content: ''; position: absolute; width: 14px; height: 14px; pointer-events: none;
}
.hp::before { left: 0; top: 0; border-left: 1px solid #08f8f8; border-top: 1px solid #08f8f8; }
.hp::after { right: 0; bottom: 0; border-right: 1px solid #08f8f8; border-bottom: 1px solid #08f8f8; }
.hp h2 {
  margin: 0 0 6px; font-size: 19px; font-weight: 500; color: #eafaff;
  display: flex; align-items: center; gap: 8px;
}
.hp h2::before { content: ''; width: 4px; height: 18px; background: #08f8f8; }
.hp h2 small { font-size: 13px; color: #8fb9cc; font-weight: 400; }

/* 各块高度按参考图 */
.hp-devices { height: 200px; }
.hp-trend { height: 191px; }
.hp-dist { height: 172px; }
.hp-ingest { height: 185px; }
.hp-eo { height: 199px; }
.hp-events { height: 162px; }
.hp-detail { height: 195px; }
.hp-layers { height: 187px; }

/* 设备 2×2 */
.dev-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.dev {
  display: grid; grid-template-columns: 26px 1fr auto; align-items: center; gap: 4px 8px;
  background: #06283f; border: 1px solid #14506e; border-radius: 4px; color: #dff3fb;
  padding: 6px 8px; font-size: 13px; cursor: pointer; text-align: left;
}
.dev b { font-size: 14px; }
.dev span { color: #9fc3d2; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dev small { grid-column: 3; color: #78a0b3; }
.dev-ring { width: 16px; height: 16px; border: 2px solid #55707f; border-radius: 50%; }
.dev.st-online .dev-ring { border-color: #29e6a8; }
.dev.st-offline .dev-ring { border-color: #ff6b6b; }
.dev.on { border-color: #08f8f8; box-shadow: 0 0 8px rgba(8,248,248,.4); }

/* 趋势 */
.trend-svg { width: 100%; height: 110px; }
.ln-surface { fill: none; stroke: #08f8f8; stroke-width: 1.6; }
.ln-under { fill: none; stroke: #f8d828; stroke-width: 1.6; }
.legend { display: flex; gap: 14px; font-size: 12px; color: #9fc3d2; margin-top: 4px; }
.legend span { display: inline-flex; align-items: center; gap: 5px; }
.sw-surface { width: 10px; height: 10px; background: #08f8f8; display: inline-block; }
.sw-under { width: 10px; height: 10px; background: #f8d828; display: inline-block; }
.sw-radar { width: 10px; height: 10px; background: #0898f8; display: inline-block; }
.sw-sonar { width: 10px; height: 10px; background: #08f8f8; display: inline-block; }

/* 分布 */
.dist-row { display: flex; align-items: center; gap: 20px; }
.donut { width: 130px; height: 130px; transform: rotate(-90deg); }
.donut text { transform: rotate(90deg); transform-origin: 70px 70px; }
.donut-bg { fill: none; stroke: #0d3a54; stroke-width: 14; }
.donut-surface { fill: none; stroke: #08f8f8; stroke-width: 14; }
.donut-under { fill: none; stroke: #f8d828; stroke-width: 14; }
.donut-num { fill: #eaf6ff; font-size: 26px; text-anchor: middle; }
.donut-cap { fill: #7ba3b5; font-size: 12px; text-anchor: middle; }
.dist-legend { list-style: none; margin: 0; padding: 0; font-size: 14px; color: #bfe0ec; }
.dist-legend li { display: flex; align-items: center; gap: 8px; margin: 6px 0; }
.dist-legend b { margin-left: auto; color: #eaf6ff; }

/* 接入量柱图 */
.bars { display: flex; align-items: flex-end; gap: 3px; height: 120px; padding: 4px 0; }
.bar-group { flex: 1; display: flex; align-items: flex-end; gap: 1px; height: 100%; }
.bar-group i { flex: 1; min-height: 1px; }
.bar-radar { background: #0898f8; }
.bar-sonar { background: #08f8f8; }

/* 光电 */
.eo-window {
  position: relative; width: 100%; aspect-ratio: 16 / 7; background:
    radial-gradient(ellipse at 50% 45%, rgba(16, 90, 130, .55), rgba(2, 19, 31, .9) 70%),
    repeating-linear-gradient(0deg, rgba(8, 184, 232, .05) 0 2px, transparent 2px 4px);
  border: 1px solid #14506e; display: flex; align-items: center; justify-content: center;
  overflow: hidden;
}
.eo-window img { width: 100%; height: 100%; object-fit: cover; }
.eo-empty {
  position: absolute; inset: 0; display: flex; flex-direction: column;
  align-items: center; justify-content: center; gap: 4px; color: #8fc8dd; font-size: 13px;
}
.eo-empty svg { width: 92%; height: 82%; }
.eo-corner { position: absolute; width: 12px; height: 12px; border-color: #f8d828; }
.eo-corner.tl { left: 4px; top: 4px; border-left: 2px solid; border-top: 2px solid; }
.eo-corner.tr { right: 4px; top: 4px; border-right: 2px solid; border-top: 2px solid; }
.eo-corner.bl { left: 4px; bottom: 4px; border-left: 2px solid; border-bottom: 2px solid; }
.eo-corner.br { right: 4px; bottom: 4px; border-right: 2px solid; border-bottom: 2px solid; }
.eo-tag { position: absolute; left: 8px; bottom: 6px; font-size: 12px; color: #f8d828; }
.eo-id { margin-left: auto; color: #f8d828; font-size: 13px; }

/* 事件 */
.hp-events ul { list-style: none; margin: 0; padding: 0; }
.hp-events li {
  display: flex; gap: 8px; align-items: baseline; font-size: 14px; padding: 5px 2px;
  border-bottom: 1px solid rgba(20, 80, 110, .5); cursor: pointer; color: #dff3fb;
}
.hp-events li:hover { background: rgba(8, 248, 248, .08); }
.hp-events time { color: #6f97aa; font-variant-numeric: tabular-nums; }
.hp-events b { color: #08f8f8; font-weight: 500; }
.hp-events span { color: #cfe8f2; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

/* 目标详情 */
.detail-id { margin-left: auto; color: #f8d828; font-size: 15px; }
.detail-name { margin: 0 0 8px; color: #bfe0ec; font-size: 14px; }
.detail-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px 12px; }
.detail-grid small { display: block; color: #8fb9cc; font-size: 13px; }
.detail-grid b { font-size: 16px; font-weight: 500; }

/* 图层 */
.lay { display: flex; align-items: center; justify-content: space-between; padding: 8px 4px;
  border-bottom: 1px solid rgba(20, 80, 110, .5); font-size: 14px; cursor: pointer; }
.lay input { width: 42px; height: 22px; accent-color: #08b8e8; }

/* ---- 底栏 ---- */
.harbor-footer {
  position: absolute; left: 0; bottom: 0; width: 1672px; height: 67px;
  display: flex; align-items: center; gap: 14px; padding: 0 24px; box-sizing: border-box;
  background: linear-gradient(0deg, rgba(4,28,52,.9) 0%, rgba(4,28,52,.4) 75%, transparent 100%);
}
.ft-btn {
  height: 38px; min-width: 137px; background: #06283f; color: #9fc3d2;
  border: 1px solid #14506e; border-radius: 3px; font-size: 15px; cursor: pointer;
}
.ft-btn.on { color: #eaf6ff; border-color: #08f8f8; box-shadow: 0 0 10px rgba(8,248,248,.3); }
.ft-sep { width: 1px; height: 34px; background: #14506e; margin: 0 10px; }
.ft-play {
  width: 40px; height: 40px; border-radius: 50%; background: #082f4a; color: #08f8f8;
  border: 1px solid #08f8f8; font-size: 15px; cursor: pointer;
}
.ft-time { font-size: 16px; min-width: 86px; font-variant-numeric: tabular-nums; }
.ft-track { position: relative; flex: 1; height: 20px; display: flex; align-items: center; }
.ft-range { position: absolute; inset: 0; width: 100%; opacity: 0; cursor: pointer; z-index: 2; margin: 0; }
.ft-track::before { content: ''; position: absolute; left: 0; right: 0; top: 9px; height: 3px; background: #123c56; }
.ft-progress { position: absolute; left: 0; top: 9px; height: 3px; background: #08f8f8; }
.ft-knob { position: absolute; top: 5px; width: 11px; height: 11px; margin-left: -5px; border-radius: 50%; background: #fff; }
.ft-total { font-size: 16px; color: #9fc3d2; min-width: 70px; text-align: right; font-variant-numeric: tabular-nums; }

/* 详情抽屉 */
.detail-drawer {
  position: absolute; inset: 48px 0 67px; background: #041c34; z-index: 20; overflow: auto;
}
.drawer-close {
  position: absolute; right: 18px; top: 12px; z-index: 21;
  background: #0a2a44; color: #bfe9f5; border: 1px solid #1d5d7d; border-radius: 3px;
  padding: 5px 12px; cursor: pointer;
}

.empty { color: #9fc3d2; font-size: 13px; padding: 6px 2px; }
</style>
