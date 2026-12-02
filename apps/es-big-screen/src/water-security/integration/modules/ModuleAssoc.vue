<script setup lang="ts">

/** 模块标题图标 */
const MOD_ICON =
  '<circle cx="5" cy="7" r="2.6" fill="currentColor"/><circle cx="19" cy="7" r="2.6" fill="currentColor"/><circle cx="12" cy="18" r="2.6" fill="currentColor"/><path d="M7 8.6l3.4 6.4M17 8.6l-3.4 6.4" stroke="currentColor" stroke-width="1.5" fill="none"/>'

/**
 * 模块 3：航迹关联
 *
 * 【按域分治 —— 水上 / 水下是两套不同的关联问题】
 *
 *   水面（surface）—— **异构三源融合**
 *     AIS（被动报文）/ 雷达（主动照射）/ 光电（光电凝视）
 *     量纲与误差特性都不同 → 两两配对 + 统一目标编号。
 *     界面呈现：传感器列（雷达 / AIS / 光电）→ 连线 → 全局目标列。
 *
 *   水下（underwater）—— **同构多声纳融合**
 *     多个声纳阵测的都是「距离 + 方位」，量纲一致 → **N 元簇级**关联。
 *     界面呈现：声纳列（S01 / S02 / S03）→ 连线 → 水下目标列，
 *     并额外给出「关联簇」摘要（每个簇含几个声纳、平均代价多少）。
 *
 * 【为什么必须分开，而不是一个下拉框切换】
 * 两种关联的**语义**根本不同：
 *   水面是「谁和谁是同一个物体」，用两两连线表达；
 *   水下是「这几个声纳联合观测到了哪个目标」，用**簇**表达。
 * 混在一个视图里，读者无法区分「A 线和 B 线」是不是一回事。
 * 所以这里用**两个并列面板**，一眼就能看出各是什么问题。
 *
 * 【数据来源】pipeline.buildAssocModule()，全部来自 tracks.json 的 source_tracks。
 */
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import {
  KIND_LABEL,
  type AssocModule,
  type AssocDomainResult,
  type Candidate,
  type UnderwaterCluster,
} from '../pipeline'
import { PALETTE, KIND_COLOR, STATE_COLOR, STATE_LABEL, scale, extent } from '../chart-utils'

const props = defineProps<{
  mod: AssocModule
  selectedTargetId: string | null
  domainFilter: string | null
}>()

const emit = defineEmits<{
  (e: 'select-target', id: string): void
  (e: 'select-candidate', c: Candidate): void
  (e: 'open-detail', id: string): void
  (e: 'domain-change', domain: 'surface' | 'underwater'): void
}>()

/**
 * 切换关联域。
 *
 * 通知父组件（OverviewBoard）把顶部「关联域」下拉框同步到同一个域，
 * 这样「模块内页签」与「顶部下拉框」始终一致，
 * 不会出现两处显示不同域的情况。
 */
function pickDomain(domain: 'surface' | 'underwater') {
  emit('domain-change', domain)
}

/**
 * 当前激活的关联域。
 *
 * `domainFilter` 由顶部「关联域」下拉框控制（null = 全部）。
 * 但本模块**始终以两个并列面板**呈现两个域，
 * 所以这里的 filter 只用来决定**哪个面板高亮/展开**，
 * 而不是把另一个域藏起来 —— 域边界必须始终可见。
 */
const activeDomain = computed<'surface' | 'underwater'>(() => {
  if (props.domainFilter === 'underwater') return 'underwater'
  if (props.domainFilter === 'surface') return 'surface'
  /* 未指定时：有水下数据就优先展示水下（多声纳是本次的重点），
   * 否则展示水面。 */
  return props.mod.underwater.hasData ? 'underwater' : 'surface'
})

/* ================================================================== *
 * 左：航迹匹配三列（两个域各一套）
 * ================================================================== */

/**
 * 构造一个域的「传感器列 → 连线 → 全局目标列」数据结构。
 *
 * 【编号规则】
 * 一条 `source_track` = 一个航迹盒子，盒子编号用「源航迹序号」。
 * 水面按**传感器类型**分列（雷达 / AIS / 光电各一列），
 * 水下按**声纳**分列（S01 / S02 / S03 各一列）——
 * 因为水下是同构多声纳，每个声纳都是独立的一列观测者。
 */
function buildMatchCols(dom: AssocDomainResult) {
  /* 已确认的配对（数据层面同属一个全局目标） */
  const confirmed = dom.confirmed.filter((c) => c.globalId)

  /* 全局目标列 —— 只列有跨源配对的目标 */
  const gidMap = new Map<string, { gid: string; domain: string; sources: string[]; pending: boolean }>()
  for (const t of dom.tracks) {
    const srcs = t.sources.map((s) => s.sourceId)
    gidMap.set(t.globalId, { gid: t.globalId, domain: t.domain, sources: srcs, pending: false })
  }

  /* 待确认的配对也进「全局目标」列（虚线框），方便人工复核 */
  const pendingList = dom.pending.slice(0, 5)
  for (const c of pendingList) {
    if (!c.globalId) continue
    const e = gidMap.get(c.globalId)
    if (e) e.pending = true
    else gidMap.set(c.globalId, { gid: c.globalId, domain: '', sources: [c.a.sourceId], pending: true })
  }

  /**
   * 源航迹列。
   *
   * 【为什么一个 source_track 就是一个盒子】
   * 如果按设备聚合成一个盒子，就只剩「S01」一个条目，
   * 完全看不出「哪条源航迹配到了哪个全局目标」。
   *
   * 【必须同时保存「传感器编号」与「航迹标签」】
   *   sensorId —— 真实设备编号（S01 / S02 / S03），
   *               用于**分列**与**列头标题**；
   *   label   —— 展示用航迹标签（S001 / S002 …），
   *               画在盒子里。
   * 早先把展示标签写进了 `sourceId` 字段，
   * 于是水下按标签分组，列头变成「声纳 S001 / S002」——
   * 而用户要的是与设备编号对应的「声纳 S01 / S02 / S03」。
   */
  const srcCol = new Map<string, { sensorId: string; label: string; kind: string; count: number; gids: string[] }>()
  /** 每条源航迹的唯一键：全局目标 + 源 */
  const trackKey = (gid: string, sourceId: string) => `${gid}::${sourceId}`
  /** 源航迹 → 展示编号 */
  const srcTrackLabel = new Map<string, string>()
  /** 按源编号累计序号 */
  const kindSeq = new Map<string, number>()

  for (const t of dom.tracks) {
    for (const s of t.sources) {
      const key = trackKey(t.globalId, s.sourceId)
      const seq = (kindSeq.get(s.sourceId) ?? 0) + 1
      kindSeq.set(s.sourceId, seq)
      /* 编号规则：源编号首字母 + 三位序号（S01 → S001，R01 → R001） */
      const base = s.sourceId.replace(/[^0-9A-Za-z]/g, '').slice(0, 1).toUpperCase() || 'T'
      srcTrackLabel.set(key, `${base}${String(seq).padStart(3, '0')}`)

      const e = srcCol.get(key) ?? {
        sensorId: s.sourceId,
        label: srcTrackLabel.get(key)!,
        kind: s.kind,
        count: 0,
        gids: [],
      }
      e.count += 1
      e.gids.push(t.globalId)
      srcCol.set(key, e)
    }
  }

  /**
   * 分列。
   *
   * 【水面 vs 水下分列口径不同】
   *   水面 —— 按**传感器类型**分列（雷达 / AIS / 光电），
   *           因为它们是异构的，量纲不同，读者关心「哪类传感器参与了关联」。
   *   水下 —— 按**声纳编号**分列（S01 / S02 / S03），
   *           因为它们是同构的，读者关心「哪几个阵在协同观测这个目标」。
   */
  const cols: {
    key: string
    kind: string
    title: string
    items: { sourceId: string; gids: string[]; key: string }[]
  }[] = []

  if (dom === props.mod.underwater) {
    /* 水下：按**传感器编号**分列（不是按航迹标签） */
    const bySonar = new Map<string, { sensorId: string; kind: string; items: any[] }>()
    for (const [key, e] of srcCol.entries()) {
      const col = bySonar.get(e.sensorId) ?? { sensorId: e.sensorId, kind: e.kind, items: [] }
      col.items.push({ sourceId: e.label, gids: e.gids, key })
      bySonar.set(e.sensorId, col)
    }
    for (const [, col] of [...bySonar.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
      cols.push({
        key: col.sensorId,
        kind: col.kind,
        title: `声纳 ${col.sensorId}`,
        items: col.items,
      })
    }
  } else {
    /* 水面：按传感器类型分列 */
    const byKind = new Map<string, { kind: string; items: any[] }>()
    for (const [key, e] of srcCol.entries()) {
      const col = byKind.get(e.kind) ?? { kind: e.kind, items: [] }
      col.items.push({ sourceId: e.label, gids: e.gids, key })
      byKind.set(e.kind, col)
    }
    for (const [, col] of [...byKind.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
      cols.push({
        key: col.kind,
        kind: col.kind,
        title: `${KIND_LABEL[col.kind] ?? col.kind}航迹`,
        items: col.items,
      })
    }
  }

  /* 配对连线：源航迹 → 全局目标 */
  const links: {
    from: string
    to: string
    kind: string
    state: string
    cost: number
    dt: number
    dist: number
  }[] = []
  for (const c of confirmed) {
    if (!c.globalId) continue
    /* 连线的起点用**展示编号**，与左侧盒子对齐 */
    const aKey = trackKey(c.globalId, c.a.sourceId)
    const bKey = trackKey(c.globalId, c.b.sourceId)
    const fromLabel = srcTrackLabel.get(aKey) ?? c.a.sourceId
    links.push({
      from: fromLabel,
      to: c.globalId,
      kind: c.a.kind,
      state: c.state,
      cost: c.cost,
      dt: c.dt,
      dist: c.dist,
    })
    /* 另一端也在同一全局目标下 → 同样画一条 */
    const bLabel = srcTrackLabel.get(bKey) ?? c.b.sourceId
    if (bLabel !== fromLabel) {
      links.push({
        from: bLabel,
        to: c.globalId,
        kind: c.b.kind,
        state: c.state,
        cost: c.cost,
        dt: c.dt,
        dist: c.dist,
      })
    }
  }

  return {
    cols,
    /* 排序用**传感器编号**，不用展示标签（标签带序号，排序无意义） */
    srcList: [...srcCol.values()].sort((a, b) => a.sensorId.localeCompare(b.sensorId)),
    gidList: [...gidMap.values()]
      .filter((g) => g.sources.length > 1 || g.pending)
      .slice(0, 6),
    links,
    pending: pendingList,
    confirmed: confirmed.slice(0, 6),
  }
}

/** 水面：异构三源（雷达 / AIS / 光电）两两配对 */
const surfaceCols = computed(() => buildMatchCols(props.mod.surface))
/** 水下：同构多声纳（N 元簇级）关联 */
const underwaterCols = computed(() => buildMatchCols(props.mod.underwater))

/**
 * 水下关联簇的展示摘要。
 *
 * 【为什么水下要额外给「簇」摘要】
 * 水下的关联结论是「**这几个声纳**共同指向了**这个水下目标**」，
 * 光看两两连线读者还要自己数线头数；
 * 这里直接把「簇里有几个声纳、平均代价多少」列出来。
 */
const clusterRows = computed(() =>
  props.mod.underwater.clusters.map((c: UnderwaterCluster) => ({
    globalId: c.globalId,
    sonars: c.members.map((m) => m.sourceId),
    n: c.members.length,
    meanCost: c.meanCost,
    passRatio: c.passRatio,
    state: c.state,
  })),
)

/** 连线区尺寸（像素） */
const LINK_W = 56
const LINK_H = 220

/**
 * 均匀抽稀采样点。
 *
 * 航迹动辄上千个点，全画会糊成一片实心带，
 * 这里按固定上限等距抽取，保证视觉密度可控。
 */
function sampleMarks(pts: { x: number; y: number }[], max = 14): { x: number; y: number }[] {
  if (pts.length <= max) return pts
  const step = (pts.length - 1) / (max - 1)
  const out: { x: number; y: number }[] = []
  for (let i = 0; i < max; i++) out.push(pts[Math.round(i * step)])
  return out
}

/**
 * 连线纵坐标。
 *
 * 按「源航迹 → 全局目标」的真实配对逐条连线：
 * 已确认的排在前面且用绿色实线，待确认的用灰色虚线。
 */
function linkY(l: { from: string; state: string }, i: number): number {
  return 26 + (i % 6) * 30
}

/**
 * ENU 图宽度（像素）—— 与容器等宽，SVG 单位 = CSS 像素，
 * 避免 `preserveAspectRatio="none"` 把文字横向拉变形。
 */
const chartW = ref(420)

/**
 * 航迹对比图绘制高度。
 *
 * 固定 260px 时，容器有 380px 高，图表就缩在中间、上下留白。
 * 跟着容器走才能铺满右上面板。
 */
const overlayH = ref(260)

/**
 * 图表尺寸测量。
 *
 * 【为什么要测量"可见"的那张 SVG】
 * 水面/水下各有一张 ENU 图，但同一时刻只有一张是显示的（`v-show`）。
 * 若固定取第一张，页面默认停在水面时就会一直读到水下那张的 0 尺寸，
 * 切到水下后图就画不出来。这里对两张图都建观察，
 * 回调里挑**当前有实际宽度**的那张来更新尺寸。
 */
let ro: ResizeObserver | null = null
onMounted(() => {
  const svgs = Array.from(document.querySelectorAll<SVGSVGElement>('.ws-mod--assoc .ws-svg'))
  if (!svgs.length) return
  ro = new ResizeObserver(() => {
    const visible = svgs.find((s) => s.clientWidth > 40 && s.clientHeight > 40)
    if (!visible) return
    const rect = visible.getBoundingClientRect()
    if (rect.width > 40) chartW.value = Math.round(rect.width)
    if (rect.height > 80) overlayH.value = Math.round(rect.height)
  })
  svgs.forEach((s) => ro!.observe(s))
  /* 初始值（首次渲染时 SVG 可能还没布局完成） */
  const first = svgs.find((s) => s.clientWidth > 40)
  if (first) {
    const rect = first.getBoundingClientRect()
    if (rect.width > 40) chartW.value = Math.round(rect.width)
    if (rect.height > 80) overlayH.value = Math.round(rect.height)
  }
})
onBeforeUnmount(() => ro?.disconnect())

/* ---------- 右：航迹对比（ENU） ---------- */
/**
 * ENU 对比图。
 *
 * 【水面 / 水下画各自的图】
 * 两个域的目标分布在完全不同的空间里
 * （水面在港湾北侧、水下在港池与堤外），
 * 画在同一张图上会让水面航迹缩成一小团。
 * 所以每个域各画各的。
 */
function buildOverlay(dom: AssocDomainResult) {
  const H = Math.max(160, overlayH.value)
  const W = chartW.value
  const all: { east: number; north: number }[] = []
  for (const t of dom.tracks) {
    for (const s of t.sources) {
      for (const p of s.pts) {
        if (Number.isFinite(p.east) && Number.isFinite(p.north))
          all.push({ east: p.east, north: p.north })
      }
    }
  }
  if (!all.length) {
    return {
      H,
      paths: [] as any[],
      ring: null as { x: number; y: number; gid: string } | null,
      legend: [] as any[],
      ax: [] as any[],
    }
  }
  const [eMin, eMax] = extent(all.map((p) => p.east))
  const [nMin, nMax] = extent(all.map((p) => p.north))
  const padE = Math.max(40, (eMax - eMin) * 0.1)
  const padN = Math.max(40, (nMax - nMin) * 0.1)
  const e0 = eMin - padE
  const e1 = eMax + padE
  const n0 = nMin - padN
  const n1 = nMax + padN
  const X = (v: number) => scale(v, e0, e1, 48, W - 16)
  const Y = (v: number) => scale(v, n0, n1, H - 28, 16)

  const paths = dom.tracks.map((t) => ({
    globalId: t.globalId,
    dim: !!props.selectedTargetId && props.selectedTargetId !== t.globalId,
    lines: t.sources
      .filter((s) => s.pts.length > 1)
      .map((s) => ({
        sourceId: s.sourceId,
        kind: s.kind,
        d: s.pts
          .filter((p) => Number.isFinite(p.east) && Number.isFinite(p.north))
          .map((p, i) => `${i ? 'L' : 'M'}${X(p.east).toFixed(1)},${Y(p.north).toFixed(1)}`)
          .join(' '),
        head: s.pts.length
          ? { x: X(s.pts[s.pts.length - 1].east), y: Y(s.pts[s.pts.length - 1].north) }
          : null,
        /* 均匀抽稀的采样点标记（最多 14 个，避免糊成一片） */
        marks: sampleMarks(
          s.pts
            .filter((p) => Number.isFinite(p.east) && Number.isFinite(p.north))
            .map((p) => ({ x: X(p.east), y: Y(p.north) })),
        ),
      })),
  }))

  /* 「全局目标」参考圈 —— 取已确认配对的中心 */
  let ring: { x: number; y: number; gid: string } | null = null
  const conf = dom.confirmed.filter((c) => c.globalId)
  if (conf.length) {
    const t = dom.tracks.find((x) => x.globalId === conf[0].globalId)
    if (t) {
      const pts = t.sources.flatMap((s) => s.pts)
      if (pts.length) {
        const ce = pts.reduce((a, p) => a + (p.east ?? 0), 0) / pts.length
        const cn = pts.reduce((a, p) => a + (p.north ?? 0), 0) / pts.length
        ring = { x: X(ce), y: Y(cn), gid: t.globalId }
      }
    }
  }

  /* 图例：按源分色 */
  const seen = new Map<string, { color: string; label: string }>()
  for (const path of paths) {
    for (const ln of path.lines) {
      const key = `${ln.kind}:${ln.sourceId}`
      if (seen.has(key)) continue
      seen.set(key, {
        color: KIND_COLOR[ln.kind] ?? PALETTE.cyan,
        label: `${KIND_LABEL[ln.kind] ?? ln.kind}(${ln.sourceId})`,
      })
    }
  }
  const legend = [...seen.values()].slice(0, 4)

  return {
    H,
    paths,
    ring,
    legend,
    ax: [
      { x: 48, y: H - 28, label: `E ${e0.toFixed(0)}` },
      { x: W - 16, y: H - 28, label: `E ${e1.toFixed(0)}` },
      { x: 48, y: 16, label: `N ${n1.toFixed(0)}` },
    ],
  }
}

const surfaceOverlay = computed(() => buildOverlay(props.mod.surface))
const underwaterOverlay = computed(() => buildOverlay(props.mod.underwater))
</script>

<template>
  <section class="ws-mod ws-mod--assoc">
    <header class="ws-mod-head">
      <h3 class="ws-mod-title">
        <span class="ws-mod-ico">
          <svg viewBox="0 0 24 24" v-html="MOD_ICON" />
        </span>
        航迹关联
        <em class="ws-mod-sub">| 水上异构三源 · 水下多声纳协同</em>
      </h3>
      <div class="ws-mod-right">
        <button class="ws-mod-more" type="button" title="查看详情" @click="emit('open-detail', 'assoc')">查看详情 ↗</button>
      </div>
    </header>

    <div v-if="!mod.hasData" class="ws-mod-empty">暂无数据</div>

    <template v-else>
      <!--
        ===== 域页签 =====

        两个域**各自成面板，但同一时刻只显示一个**。
        【为什么不是并排】
        模块格子本身就不宽，并排两个域会让每块只剩半幅宽度，
        而每块内部还要再排「传感器列 + 连线 + 目标列」和一张 ENU 图，
        两层网格一挤压内容就互相重叠（这正是之前的效果问题）。
        改成页签后，单个域可以占满整个模块宽度，列宽才够用。

        页签本身**始终可见**，域边界因此始终清楚 ——
        不会出现「雷达航迹 ↔ 声纳航迹」被误读成合法关联连线。
      -->
      <nav class="ws-assoc-tabs">
        <button
          type="button"
          class="ws-assoc-tab is-surface"
          :class="{ 'is-on': activeDomain === 'surface' }"
          @click="pickDomain('surface')"
        >
          水面 · AIS / 雷达 / 光电
          <em>{{ mod.surface.counts.confirmed }}</em>
        </button>
        <button
          type="button"
          class="ws-assoc-tab is-underwater"
          :class="{ 'is-on': activeDomain === 'underwater' }"
          @click="pickDomain('underwater')"
        >
          水下 · 多声纳协同
          <em>{{ mod.underwater.clusters.length }}</em>
        </button>
      </nav>

      <div class="ws-assoc-main">
        <!-- ==================== 水面：异构三源两两关联 ==================== -->
        <div
          v-show="activeDomain === 'surface'"
          class="ws-assoc-panel is-surface is-on"
        >
          <header class="ws-domain-head">
            <span class="ws-domain-tag">水面</span>
            <h4>异构三源关联 <em>AIS · 雷达 · 光电 两两配对</em></h4>
          </header>

          <div class="ws-panel-body">
            <!-- 传感器列 → 连线 → 全局目标列 -->
            <div class="ws-match-cols" :style="{ '--ncol': surfaceCols.cols.length }">
              <div
                v-for="(col, ci) in surfaceCols.cols"
                :key="col.key"
                class="ws-match-col"
                :style="{ 'grid-column': ci + 1 }"
              >
                <h5>{{ col.title }}</h5>
                <div class="ws-trk-boxes">
                  <button
                    v-for="it in col.items"
                    :key="it.sourceId"
                    type="button"
                    class="ws-trk-box"
                    :style="{ '--c': KIND_COLOR[col.kind] ?? PALETTE.cyan }"
                  >
                    {{ it.sourceId }}
                  </button>
                </div>
              </div>

              <!-- 连接线区：实心箭头 -->
              <div class="ws-match-links" :style="{ 'grid-column': surfaceCols.cols.length + 1 }">
                <svg :viewBox="`0 0 ${LINK_W} ${LINK_H}`" class="ws-ml-svg" preserveAspectRatio="none">
                  <g v-for="(l, i) in surfaceCols.links" :key="i">
                    <line
                      :x1="4"
                      :y1="linkY(l, i)"
                      :x2="LINK_W - 10"
                      :y2="linkY(l, i)"
                      :stroke="l.state === 'confirmed' ? '#3ddc97' : 'rgba(143,185,204,0.5)'"
                      stroke-width="1.6"
                      :stroke-dasharray="l.state === 'confirmed' ? 'none' : '4 3'"
                    />
                    <path
                      :d="`M ${LINK_W - 10} ${linkY(l, i) - 4} L ${LINK_W - 2} ${linkY(l, i)} L ${LINK_W - 10} ${linkY(l, i) + 4} Z`"
                      :fill="l.state === 'confirmed' ? '#3ddc97' : 'rgba(143,185,204,0.5)'"
                    />
                  </g>
                </svg>
              </div>

              <!-- 全局目标列 -->
              <div class="ws-match-col" :style="{ 'grid-column': surfaceCols.cols.length + 2 }">
                <h5>水面全局目标</h5>
                <div class="ws-trk-boxes">
                  <button
                    v-for="g in surfaceCols.gidList"
                    :key="g.gid"
                    type="button"
                    class="ws-trk-box ws-trk-box--gid"
                    :class="{ 'is-on': selectedTargetId === g.gid, 'is-pending': g.pending }"
                    @click="emit('select-target', g.gid)"
                  >
                    {{ g.gid }}
                  </button>
                </div>
                <div v-if="!surfaceCols.gidList.length" class="ws-none">暂无跨源目标</div>
              </div>
            </div>

            <!-- 对应关系 -->
            <div class="ws-pending">
              <h5>对应关系</h5>
              <div class="ws-pd">
                <span class="ws-pd-tag is-confirmed">已确认</span>
                <span class="ws-pd-pair">
                  {{ surfaceCols.confirmed.slice(0, 3).map((c) => `${c.a.sourceId}↔${c.b.sourceId}`).join('、') || '—' }}
                </span>
              </div>
              <div class="ws-pd">
                <span class="ws-pd-tag is-pending">待确认</span>
                <span class="ws-pd-pair">
                  <template v-if="surfaceCols.pending.length">
                    <em v-for="(c, i) in surfaceCols.pending" :key="i" class="ws-pd-item">
                      {{ c.a.sourceId }} ↔ {{ c.b.sourceId }}
                      <b>{{ c.cost.toFixed(2) }}</b>
                    </em>
                  </template>
                  <template v-else>—</template>
                </span>
              </div>
            </div>
          </div>

          <!-- 水面 ENU 对比图 -->
          <div class="ws-assoc-ov">
            <h4>水面航迹对比（ENU） <em>统一坐标</em></h4>
            <svg
              :viewBox="`0 0 ${chartW} ${surfaceOverlay.H}`"
              class="ws-svg"
              preserveAspectRatio="xMidYMid meet"
            >
              <line
                v-for="i in 6"
                :key="'gx' + i"
                :x1="(chartW / 6) * i"
                :x2="(chartW / 6) * i"
                y1="0"
                :y2="surfaceOverlay.H - 22"
                :stroke="PALETTE.grid"
                stroke-width="1"
              />
              <line
                v-for="i in 5"
                :key="'gy' + i"
                x1="0"
                :x2="chartW"
                :y1="16 + ((surfaceOverlay.H - 44) / 4) * (i - 1)"
                :y2="16 + ((surfaceOverlay.H - 44) / 4) * (i - 1)"
                :stroke="PALETTE.grid"
                stroke-width="1"
              />
              <g v-for="p in surfaceOverlay.paths" :key="p.globalId" :opacity="p.dim ? 0.14 : 1">
                <g v-for="l in p.lines" :key="l.sourceId">
                  <path :d="l.d" fill="none" :stroke="KIND_COLOR[l.kind] ?? PALETTE.cyan" stroke-width="2" />
                  <circle
                    v-for="(pt, pi) in l.marks"
                    :key="'m' + pi"
                    :cx="pt.x"
                    :cy="pt.y"
                    r="2.6"
                    :fill="KIND_COLOR[l.kind] ?? PALETTE.cyan"
                  />
                  <circle v-if="l.head" :cx="l.head.x" :cy="l.head.y" r="4" :fill="KIND_COLOR[l.kind] ?? PALETTE.cyan" />
                </g>
              </g>
              <g v-if="surfaceOverlay.ring">
                <circle :cx="surfaceOverlay.ring.x" :cy="surfaceOverlay.ring.y" r="13" fill="none" :stroke="PALETTE.cyan" stroke-width="2" />
                <text :x="surfaceOverlay.ring.x + 17" :y="surfaceOverlay.ring.y + 4" class="ws-svg-cyan">
                  {{ surfaceOverlay.ring.gid }}
                </text>
              </g>
              <text v-for="a in surfaceOverlay.ax" :key="'a' + a.label" :x="a.x" :y="a.y + 13" class="ws-svg-tick">
                {{ a.label }}
              </text>
              <text x="6" :y="14" class="ws-svg-tick">N/米</text>
              <text :x="chartW - 36" :y="surfaceOverlay.H - 6" class="ws-svg-tick">E/米</text>
            </svg>
            <div class="ws-legend">
              <span v-for="(lg, li) in surfaceOverlay.legend" :key="'lg' + li">
                <i :style="{ background: lg.color }" />{{ lg.label }}
              </span>
              <span v-if="surfaceOverlay.ring"><i style="background: #22e4ee" />全局目标{{ surfaceOverlay.ring.gid }}</span>
            </div>
          </div>
        </div>

        <!-- ==================== 水下：同构多声纳簇级关联 ==================== -->
        <div
          v-show="activeDomain === 'underwater'"
          class="ws-assoc-panel is-underwater is-on"
        >
          <header class="ws-domain-head">
            <span class="ws-domain-tag">水下</span>
            <h4>同构多声纳 N 元关联 <em>各声纳联合观测同一水下目标</em></h4>
          </header>

          <div class="ws-panel-body">
            <!-- 声纳列 → 连线 → 水下目标列 -->
            <div class="ws-match-cols" :style="{ '--ncol': underwaterCols.cols.length }">
              <div
                v-for="(col, ci) in underwaterCols.cols"
                :key="col.key"
                class="ws-match-col"
                :style="{ 'grid-column': ci + 1 }"
              >
                <h5>{{ col.title }}</h5>
                <div class="ws-trk-boxes">
                  <button
                    v-for="it in col.items"
                    :key="it.sourceId"
                    type="button"
                    class="ws-trk-box"
                    :style="{ '--c': KIND_COLOR[col.kind] ?? PALETTE.cyan }"
                  >
                    {{ it.sourceId }}
                  </button>
                </div>
              </div>

              <!-- 连接线区 -->
              <div class="ws-match-links" :style="{ 'grid-column': underwaterCols.cols.length + 1 }">
                <svg :viewBox="`0 0 ${LINK_W} ${LINK_H}`" class="ws-ml-svg" preserveAspectRatio="none">
                  <g v-for="(l, i) in underwaterCols.links" :key="i">
                    <line
                      :x1="4"
                      :y1="linkY(l, i)"
                      :x2="LINK_W - 10"
                      :y2="linkY(l, i)"
                      :stroke="l.state === 'confirmed' ? '#3ddc97' : 'rgba(143,185,204,0.5)'"
                      stroke-width="1.6"
                      :stroke-dasharray="l.state === 'confirmed' ? 'none' : '4 3'"
                    />
                    <path
                      :d="`M ${LINK_W - 10} ${linkY(l, i) - 4} L ${LINK_W - 2} ${linkY(l, i)} L ${LINK_W - 10} ${linkY(l, i) + 4} Z`"
                      :fill="l.state === 'confirmed' ? '#3ddc97' : 'rgba(143,185,204,0.5)'"
                    />
                  </g>
                </svg>
              </div>

              <!-- 水下目标列 -->
              <div class="ws-match-col" :style="{ 'grid-column': underwaterCols.cols.length + 2 }">
                <h5>水下全局目标</h5>
                <div class="ws-trk-boxes">
                  <button
                    v-for="g in underwaterCols.gidList"
                    :key="g.gid"
                    type="button"
                    class="ws-trk-box ws-trk-box--gid"
                    :class="{ 'is-on': selectedTargetId === g.gid, 'is-pending': g.pending }"
                    @click="emit('select-target', g.gid)"
                  >
                    {{ g.gid }}
                  </button>
                </div>
                <div v-if="!underwaterCols.gidList.length" class="ws-none">暂无跨声纳目标</div>
              </div>
            </div>

            <!-- 关联簇摘要：每簇含几个声纳、平均代价多少 -->
            <div class="ws-pending">
              <h5>关联簇（N 元）</h5>
              <div v-if="!clusterRows.length" class="ws-none">暂无多声纳关联簇</div>
              <div v-for="c in clusterRows" v-else :key="c.globalId" class="ws-pd">
                <span class="ws-pd-tag is-confirmed">{{ c.n }} 声纳</span>
                <span class="ws-pd-pair">
                  {{ c.sonars.join(' + ') }} → {{ c.globalId }}
                  <em class="ws-pd-item">
                    平均代价 <b>{{ c.meanCost.toFixed(3) }}</b>
                    · 门限通过 {{ (c.passRatio * 100).toFixed(0) }}%
                  </em>
                </span>
              </div>
            </div>
          </div>

          <!-- 水下 ENU 对比图 -->
          <div class="ws-assoc-ov">
            <h4>水下单声纳航迹对比（ENU） <em>多声纳观测叠加</em></h4>
            <svg
              :viewBox="`0 0 ${chartW} ${underwaterOverlay.H}`"
              class="ws-svg"
              preserveAspectRatio="xMidYMid meet"
            >
              <line
                v-for="i in 6"
                :key="'ugx' + i"
                :x1="(chartW / 6) * i"
                :x2="(chartW / 6) * i"
                y1="0"
                :y2="underwaterOverlay.H - 22"
                :stroke="PALETTE.grid"
                stroke-width="1"
              />
              <line
                v-for="i in 5"
                :key="'ugy' + i"
                x1="0"
                :x2="chartW"
                :y1="16 + ((underwaterOverlay.H - 44) / 4) * (i - 1)"
                :y2="16 + ((underwaterOverlay.H - 44) / 4) * (i - 1)"
                :stroke="PALETTE.grid"
                stroke-width="1"
              />
              <g v-for="p in underwaterOverlay.paths" :key="p.globalId" :opacity="p.dim ? 0.14 : 1">
                <g v-for="l in p.lines" :key="l.sourceId">
                  <path :d="l.d" fill="none" :stroke="KIND_COLOR[l.kind] ?? PALETTE.cyan" stroke-width="2" />
                  <circle
                    v-for="(pt, pi) in l.marks"
                    :key="'um' + pi"
                    :cx="pt.x"
                    :cy="pt.y"
                    r="2.6"
                    :fill="KIND_COLOR[l.kind] ?? PALETTE.cyan"
                  />
                  <circle v-if="l.head" :cx="l.head.x" :cy="l.head.y" r="4" :fill="KIND_COLOR[l.kind] ?? PALETTE.cyan" />
                </g>
              </g>
              <g v-if="underwaterOverlay.ring">
                <circle :cx="underwaterOverlay.ring.x" :cy="underwaterOverlay.ring.y" r="13" fill="none" :stroke="PALETTE.cyan" stroke-width="2" />
                <text :x="underwaterOverlay.ring.x + 17" :y="underwaterOverlay.ring.y + 4" class="ws-svg-cyan">
                  {{ underwaterOverlay.ring.gid }}
                </text>
              </g>
              <text v-for="a in underwaterOverlay.ax" :key="'ua' + a.label" :x="a.x" :y="a.y + 13" class="ws-svg-tick">
                {{ a.label }}
              </text>
              <text x="6" :y="14" class="ws-svg-tick">N/米</text>
              <text :x="chartW - 36" :y="underwaterOverlay.H - 6" class="ws-svg-tick">E/米</text>
            </svg>
            <div class="ws-legend">
              <span v-for="(lg, li) in underwaterOverlay.legend" :key="'ulg' + li">
                <i :style="{ background: lg.color }" />{{ lg.label }}
              </span>
              <span v-if="underwaterOverlay.ring"><i style="background: #22e4ee" />水下目标{{ underwaterOverlay.ring.gid }}</span>
            </div>
          </div>
        </div>
      </div>

      <!-- ===== 底部关键统计 ===== -->
      <footer class="ws-mod-foot">
        <div class="ws-kpi">
          <span>水面确认</span>
          <b class="is-ok">{{ mod.surface.counts.confirmed }}</b>
        </div>
        <div class="ws-kpi">
          <span>水面待确认</span>
          <b :class="mod.surface.counts.pending ? 'is-warn' : ''">{{ mod.surface.counts.pending }}</b>
        </div>
        <div class="ws-kpi">
          <span>水下关联簇</span>
          <b class="is-ok">{{ mod.underwater.clusters.length }}</b>
        </div>
        <div class="ws-kpi">
          <span>参与声纳</span>
          <b>{{ underwaterCols.cols.length }}</b>
        </div>
        <div class="ws-kpi ws-kpi--grow">
          <span>统一编号</span>
          <div class="ws-srcchips">
            <button
              v-for="t in mod.surface.tracks.filter((x) => x.sources.length > 1)"
              :key="t.globalId"
              type="button"
              class="ws-chip is-surface"
              :class="{ 'is-on': selectedTargetId === t.globalId }"
              @click="emit('select-target', t.globalId)"
            >
              {{ t.globalId }}
              <em>水面</em>
            </button>
            <button
              v-for="t in mod.underwater.tracks.filter((x) => x.sources.length > 1)"
              :key="t.globalId"
              type="button"
              class="ws-chip is-underwater"
              :class="{ 'is-on': selectedTargetId === t.globalId }"
              @click="emit('select-target', t.globalId)"
            >
              {{ t.globalId }}
              <em>水下</em>
            </button>
          </div>
        </div>
      </footer>
    </template>
  </section>
</template>

<style scoped lang="scss">
.ws-mod {
  display: flex;
  flex-direction: column;
  height: 100%;
  padding: 10px 14px 10px;
  background: linear-gradient(180deg, rgba(8, 42, 68, 0.9), rgba(4, 25, 46, 0.9));
  border: 1px solid rgba(34, 228, 238, 0.3);
  border-radius: 6px;
  overflow: hidden;
}
.ws-mod-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-bottom: 7px;
  border-bottom: 1px solid rgba(34, 228, 238, 0.2);
}
.ws-mod-title {
  display: flex;
  align-items: center;
  gap: 9px;
  margin: 0;
  font-size: 19px;
  line-height: 1.3;
  font-weight: 700;
  color: #e1f7ff;
  letter-spacing: 1px;
  white-space: nowrap;
}
.ws-mod-ico {
  color: #22e4ee;
  display: flex;
  align-items: center;
  flex: 0 0 auto;
}
.ws-mod-ico svg { width: 21px; height: 21px; display: block; }
.ws-mod-sub {
  font-size: 15px;
  font-weight: 400;
  font-style: normal;
  color: #7fa8bd;
  padding-left: 9px;
  border-left: 1px solid rgba(143, 185, 204, 0.35);
}
.ws-mod-right { display: flex; align-items: center; gap: 10px; flex: 0 0 auto; }
.ws-mod-more {
  background: none;
  border: none;
  color: #22e4ee;
  font-size: 14.5px;
  line-height: 1.3;
  cursor: pointer;
  padding: 0;
  white-space: nowrap;
}
.ws-mod-empty { flex: 1; display: flex; align-items: center; justify-content: center; color: #7fa8bd; font-size: 14px; }

/* ===== 域页签 ===== */
/**
 * 【为什么需要页签】
 * 水面与水下是两套不同的关联问题（异构三源两两配对 vs 同构多声纳 N 元簇），
 * 页签把两者在视觉上分开，同时给出各自的规模数字。
 * 两个面板**始终都在 DOM 里**（只是非激活的排在后面），
 * 这样域边界始终可见，不会让人误以为跨域连线是合法关联。
 */
.ws-assoc-tabs {
  display: flex;
  gap: 8px;
  padding-top: 8px;
  flex: 0 0 auto;
}
.ws-assoc-tab {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 7px 10px;
  font-size: 14.5px;
  font-weight: 600;
  letter-spacing: 0.4px;
  color: #8fb9cc;
  background: rgba(4, 25, 46, 0.72);
  border: 1px solid rgba(34, 228, 238, 0.22);
  border-radius: 4px;
  cursor: pointer;
  transition: all 0.15s;
}
.ws-assoc-tab:hover { color: #d9f2ff; border-color: rgba(34, 228, 238, 0.45); }
.ws-assoc-tab em {
  font-style: normal;
  font-family: 'Consolas', 'Courier New', monospace;
  font-size: 14px;
  padding: 1px 7px;
  border-radius: 9px;
  background: rgba(34, 228, 238, 0.16);
  color: #22e4ee;
}
.ws-assoc-tab.is-surface.is-on {
  color: #04141f;
  background: linear-gradient(135deg, #22e4ee, #17b7c9);
  border-color: #22e4ee;
}
.ws-assoc-tab.is-surface.is-on em { background: rgba(4, 20, 31, 0.28); color: #04141f; }
.ws-assoc-tab.is-underwater.is-on {
  color: #04141f;
  background: linear-gradient(135deg, #39d98a, #21a86a);
  border-color: #39d98a;
}
.ws-assoc-tab.is-underwater.is-on em { background: rgba(4, 20, 31, 0.28); color: #04141f; }

/* ===== 主体：两个域面板并排 ===== */
.ws-assoc-main {
  flex: 1;
  min-height: 0;
  /* 单栏：同一时刻只有一个域面板，占满整个模块宽度 */
  display: grid;
  grid-template-columns: 1fr;
  gap: 12px;
  padding-top: 8px;
}
/**
 * 单个域面板。
 *
 * 【为什么内部是「左匹配列 / 右 ENU 图」的左右分栏】
 * 模块格子只有 ~443px 高，扣掉标题栏、域页签、底部统计后，
 * 留给面板的高度仅 ~277px。而「传感器列 + 对应关系 + ENU 图」纵向堆叠
 * 需要 500px 以上 → 内容溢出、与相邻元素重叠（之前的效果问题）。
 * 改成左右分栏后：
 *   - 左栏拿 ~60% 宽度排「传感器列 → 连线 → 目标列」；
 *   - 右栏拿 ~34% 宽度放 ENU 图；
 * 两边高度只用 250px 左右，各自从容。
 *
 * 水面（青）与水下（绿）用不同的描边色与标签色，
 * 一眼就能分清「这一块讲的是哪一类关联」。
 */
.ws-assoc-panel {
  min-height: 0;
  min-width: 0;
  display: grid;
  /* 第 1 列：匹配列 + 对应关系；第 2 列：ENU 图 */
  grid-template-columns: minmax(0, 1fr) minmax(200px, 34%);
  grid-template-rows: auto minmax(0, 1fr);
  column-gap: 10px;
  row-gap: 6px;
  background: rgba(2, 16, 32, 0.5);
  border: 1px solid rgba(34, 228, 238, 0.14);
  border-radius: 4px;
  padding: 7px 9px;
  transition: opacity 0.18s, border-color 0.18s;
}
/* 域标题横跨整行 */
.ws-assoc-panel > .ws-domain-head { grid-column: 1 / -1; }
/* 左栏：匹配列 + 对应关系 */
.ws-assoc-panel > .ws-panel-body { grid-column: 1; grid-row: 2; }
/* 右栏：ENU 图 */
.ws-assoc-panel > .ws-assoc-ov { grid-column: 2; grid-row: 2; }
.ws-assoc-panel.is-surface.is-on { border-color: rgba(34, 228, 238, 0.5); }
.ws-assoc-panel.is-underwater.is-on { border-color: rgba(57, 217, 138, 0.5); }

/* 域标题条 */
.ws-domain-head {
  display: flex;
  align-items: center;
  gap: 9px;
  flex: 0 0 auto;
}
.ws-domain-tag {
  flex: 0 0 auto;
  padding: 2px 9px;
  font-size: 13.5px;
  font-weight: 700;
  letter-spacing: 1px;
  border-radius: 3px;
  color: #04141f;
}
.ws-assoc-panel.is-surface .ws-domain-tag { background: #22e4ee; }
.ws-assoc-panel.is-underwater .ws-domain-tag { background: #39d98a; }
.ws-domain-head h4 {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
  color: #e1f7ff;
  letter-spacing: 0.5px;
  display: flex;
  align-items: baseline;
  gap: 8px;
}
.ws-domain-head h4 em {
  font-style: normal;
  font-size: 13px;
  font-weight: 400;
  color: #7fa8bd;
}

/* 面板主体：匹配三列 + 对应关系 */
.ws-panel-body {
  min-height: 0;
  min-width: 0;
  display: grid;
  /* 上：匹配三列（吃掉剩余高度） | 下：对应关系 / 关联簇摘要（固定上限） */
  grid-template-rows: minmax(0, 1fr) auto;
  gap: 6px;
}

/* ---- 匹配三列 ---- */
.ws-match-cols {
  min-height: 0;
  min-width: 0;
  display: grid;
  /* 源航迹列（ncol 列） | 连接列 | 统一编号列
     统一编号列给足宽度 —— 编号是这一块的主角，
     挤在 58px 里只能看到半截编号。 */
  grid-template-columns:
    repeat(var(--ncol, 2), minmax(44px, 1fr))
    40px
    minmax(76px, 1.1fr);
  gap: 4px;
}
.ws-match-links { min-width: 0; }
.ws-match-col {
  min-height: 0;
  min-width: 0;
  overflow: auto;
  /* 纵向 flex：让 .ws-trk-boxes 能 flex:1 撑满列高 */
  display: flex;
  flex-direction: column;
}
.ws-match-col h5 {
  margin: 0 0 8px;
  font-size: 14.5px;
  line-height: 1.3;
  font-weight: 600;
  color: #22e4ee;
  text-align: center;
  flex: 0 0 auto;
}
.ws-assoc-panel.is-underwater .ws-match-col h5 { color: #39d98a; }
/* ========== 航迹框（效果图：圆角描边框 + 编号） ========== */
/**
 * 航迹框列。
 *
 * 【为什么要 `flex-start` 而不是 `space-between`】
 * `space-between` 是为了让三列的框在视觉上对齐成行（高容器时的效果）。
 * 但模块格子只有 ~277px 高时，拉开间距会把框撑出列、
 * 与下方内容重叠 —— 这正是之前「图层重叠」的原因。
 * 现在改为紧凑顶部排布 + 列内滚动：
 * 高度够时仍能自然向下延伸，不够时内部滚动而不外溢。
 */
.ws-trk-boxes {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  justify-content: flex-start;
  gap: 6px;
  align-items: center;
  overflow: auto;
}
.ws-trk-box {
  width: 100%;
  padding: 6px 4px;
  text-align: center;
  font-family: 'Consolas', 'Courier New', monospace;
  font-size: 15px;
  font-weight: 700;
  letter-spacing: 0.6px;
  color: #d9f2ff;
  background: rgba(8, 40, 66, 0.85);
  border: 1px solid var(--c, #22e4ee);
  border-radius: 5px;
  cursor: pointer;
  transition: all 0.15s;
  box-shadow: 0 0 8px rgba(34, 228, 238, 0.1);
}
.ws-trk-box:hover { background: rgba(14, 66, 104, 0.95); box-shadow: 0 0 12px rgba(34, 228, 238, 0.3); }
.ws-trk-box--gid {
  color: #22e4ee;
  border-color: rgba(34, 228, 238, 0.75);
  background: rgba(6, 52, 84, 0.9);
}
.ws-trk-box--gid.is-on {
  color: #04141f;
  background: linear-gradient(135deg, #22e4ee, #17b7c9);
  box-shadow: 0 0 14px rgba(34, 228, 238, 0.45);
}
.ws-trk-box--gid.is-pending {
  color: #ffb547;
  border-color: rgba(255, 181, 71, 0.65);
  border-style: dashed;
  background: rgba(60, 42, 12, 0.5);
}

/* 药丸框 —— 效果图：源航迹是暗底白字，全局目标是青框青字 */
.ws-pill {
  display: block;
  width: 100%;
  padding: 5px 6px;
  margin-bottom: 7px;
  text-align: center;
  font-size: 14.5px;
  font-weight: 600;
  letter-spacing: 0.5px;
  font-family: 'Consolas', 'Courier New', monospace;
  color: #d6e9f2;
  background: rgba(4, 25, 46, 0.85);
  border: 1px solid rgba(143, 185, 204, 0.3);
  border-radius: 4px;
  cursor: default;
}
.ws-pill--gid {
  cursor: pointer;
  color: #22e4ee;
  border-color: rgba(34, 228, 238, 0.55);
  background: rgba(6, 45, 72, 0.85);
}
.ws-pill--gid:hover { background: rgba(34, 228, 238, 0.14); }
.ws-pill--gid.is-on {
  color: #04141f;
  background: linear-gradient(135deg, #22e4ee, #17b7c9);
  border-color: #22e4ee;
  box-shadow: 0 0 12px rgba(34, 228, 238, 0.45);
}
.ws-ml-svg { width: 100%; height: 100%; }

/* 待确认 */
.ws-pending {
  border-top: 1px dashed rgba(143, 185, 204, 0.22);
  padding-top: 6px;
  max-height: 76px;
  overflow: auto;
}
.ws-pending h5 { margin: 0 0 4px; font-size: 14px; color: #22e4ee; font-weight: 600; }
.ws-pd {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 14.5px;
  padding: 3px 0;
  border-bottom: 1px dashed rgba(143, 185, 204, 0.1);
}
.ws-pd-tag {
  flex: 0 0 auto;
  font-size: 15px;
  padding: 0 6px;
  border-radius: 8px;
  line-height: 15px;
}
.ws-pd-tag.is-confirmed { color: #39d98a; background: rgba(57, 217, 138, 0.16); border: 1px solid rgba(57, 217, 138, 0.45); }
.ws-pd-tag.is-pending { color: #ffb547; background: rgba(255, 181, 71, 0.16); border: 1px solid rgba(255, 181, 71, 0.45); }
.ws-pd-pair { color: #e1f7ff; display: flex; flex-wrap: wrap; gap: 4px 10px; }
.ws-pd-item { font-style: normal; color: #7fa8bd; }
.ws-pd-item b { color: #ffb547; font-weight: 600; margin-left: 3px; }

/* ---- 右：航迹对比 ---- */
.ws-assoc-ov {
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: rgba(2, 16, 32, 0.5);
  border: 1px solid rgba(34, 228, 238, 0.14);
  border-radius: 4px;
  padding: 7px 9px;
}
.ws-assoc-ov h4 {
  padding-left: 8px;
  border-left: 3px solid #22e4ee;
  margin: 0 0 5px;
  font-size: 15px;
  font-weight: 600;
  color: #22e4ee;
  display: flex;
  justify-content: space-between;
  align-items: baseline;
}
.ws-assoc-ov h4 em { font-style: normal; color: #7fa8bd; font-weight: 400; font-size: 15px; }
/* 水下面板的 ENU 图用绿色描边，与水面面板区分 */
.ws-assoc-panel.is-underwater .ws-assoc-ov {
  border-color: rgba(57, 217, 138, 0.2);
}
.ws-assoc-panel.is-underwater .ws-assoc-ov h4 {
  border-left-color: #39d98a;
  color: #39d98a;
}
.ws-assoc-panel.is-underwater .ws-svg-cyan { fill: #39d98a; }
.ws-svg { flex: 1; width: 100%; min-height: 0; overflow: visible; }
.ws-svg-tick { fill: #7fa8bd; font-size: 14px; text-anchor: middle; }
.ws-svg-amber { fill: #ffb547; font-size: 15px; }
.ws-svg-cyan { fill: #22e4ee; font-size: 15px; font-weight: 700; }
.ws-legend {
  display: flex;
  gap: 11px;
  flex-wrap: wrap;
  margin-top: 4px;
  font-size: 14.5px;
  color: #8fb4c8;
}
.ws-legend span { display: inline-flex; align-items: center; gap: 5px; font-size: 14.5px; }
.ws-legend i { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
.ws-none { color: #7fa8bd; text-align: center; padding: 12px 0 !important; font-size: 14px; }

/* ===== 底部关键统计 ===== */
.ws-mod-foot {
  display: flex;
  gap: 0;
  align-items: center;
  justify-content: space-around;
  padding-top: 9px;
  margin-top: 8px;
  border-top: 1px solid rgba(34, 228, 238, 0.2);
}
.ws-kpi {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 1px;
  position: relative;
  flex: 0 0 auto;
  padding: 0 14px;
}
.ws-kpi + .ws-kpi::before {
  content: '';
  position: absolute;
  left: 0;
  top: 12%;
  bottom: 12%;
  width: 1px;
  background: rgba(143, 185, 204, 0.24);
}
.ws-kpi--grow {
  flex: 1;
  min-width: 0;
  align-items: flex-start;
  padding-left: 16px;
}
.ws-kpi span { font-size: 14px; color: #7fa8bd; }
.ws-kpi b { font-size: 19px; color: #e1f7ff; line-height: 1.2; }
.ws-kpi b.is-ok { color: #39d98a; }
.ws-kpi b.is-bad { color: #ff6b6b; }
.ws-kpi b.is-warn { color: #ffb547; }
.ws-srcchips { display: flex; gap: 5px; flex-wrap: wrap; }
.ws-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  font-size: 14px;
  color: #cfeaf5;
  background: rgba(4, 25, 46, 0.7);
  border: 1px solid rgba(143, 185, 204, 0.24);
  border-radius: 9px;
  cursor: pointer;
}
.ws-chip em { font-style: normal; color: #7fa8bd; }
.ws-chip.is-on { border-color: #22e4ee; background: rgba(34, 228, 238, 0.12); }
/* 水下目标的编号用绿色，水面用青色 —— 底部一排也能分清域 */
.ws-chip.is-surface { border-color: rgba(34, 228, 238, 0.4); }
.ws-chip.is-underwater { border-color: rgba(57, 217, 138, 0.45); }
.ws-chip.is-underwater.is-on { border-color: #39d98a; background: rgba(57, 217, 138, 0.14); }
</style>
