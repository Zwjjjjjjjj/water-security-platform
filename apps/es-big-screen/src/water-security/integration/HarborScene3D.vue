<script setup lang="ts">
/**
 * 水面监视 · 三维港区场景（Three.js）
 *
 * 【参照体系】
 * 三维世界用「站心 ENU 米制」：x = 东（m），z = -北（m，Three 的 z 轴朝南为正），y = 高度。
 * 真实目标/设备来自现有数据契约（snapshot.targets 的 east_m / north_m、
 * snapshot.devices 的 view_u / view_v），不为了美术效果改动任何真实坐标。
 *
 * 【设备位置】
 * devices 只给了底图归一化坐标 view_u / view_v。这里按与 ChartSceneV2 相同的
 * V2 底图锚定参数（BG_ANCHOR / BG_UNIT，1920×700 视口）换算成米制，
 * 保证三维里的设备与二维底图上的设备是同一个位置。
 *
 * 【静态地标】
 * 山体、厂房、防波堤、码头是程序化重建的近似模型（非高精度地理数据），
 * 位置取自参考图构图，属于美术重建；船与设备锚点则来自真实数据。
 */
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as THREE from 'three'

const props = defineProps<{
  /** adaptBundle 之后的快照数据 */
  data: any
  /** 当前回放时刻 */
  timeMs: number
  /** 总时长 */
  durationMs: number
  /** 当前选中目标 */
  selectedTargetId?: string | null
  /** 目标跟随 */
  follow?: boolean
  /** 暂停（驱动探测动画相位） */
  paused?: boolean
  /** 图层开关（与二维场景共用 Pinia） */
  layers?: { coverage?: boolean; fused_tracks?: boolean }
  /** 电子围栏开关 */
  fence?: boolean
}>()

const emit = defineEmits<{ (e: 'select-target', id: string | null): void }>()

const host = ref<HTMLDivElement | null>(null)
const labels = ref<Array<{ id: string; text: string; x: number; y: number; kind: string; visible: boolean }>>([])

/* ---------------------------------------------------------------------------
 * 米制 ↔ 设计坐标
 * ------------------------------------------------------------------------- */

/** 与 ChartSceneV2 保持一致的 V2 底图锚定参数 */
const BG_ANCHOR = { e: -2200, n: 4900 }
const BG_UNIT = { e: 3.4, n: 3.8 }
const VIEW_W = 1920
const VIEW_H = 700

/** 底图归一化坐标（view_u / view_v）→ 站心 ENU 米制 */
function viewToEnu(u: number, v: number): [number, number] {
  return [BG_ANCHOR.e + u * VIEW_W * BG_UNIT.e, BG_ANCHOR.n - v * VIEW_H * BG_UNIT.n]
}

/* ---------------------------------------------------------------------------
 * 渲染器状态
 * ------------------------------------------------------------------------- */

let renderer: THREE.WebGLRenderer | null = null
let scene: THREE.Scene | null = null
let camera: THREE.PerspectiveCamera | null = null
let clock: THREE.Clock | null = null
let rafId = 0
let resizeObs: ResizeObserver | null = null

/** 动态对象：按 id 索引，每帧更新 */
const dyn = {
  ships: new Map<string, THREE.Group>(),
  wakes: new Map<string, THREE.Line>(),
  trackHist: new Map<string, THREE.Line>(),
  radarSweep: null as THREE.Mesh | null,
  sonarCones: [] as THREE.Mesh[],
  labels: [] as THREE.Object3D[],
  fences: [] as THREE.Object3D[],
}

/* 相机轨道参数（无外部依赖的简易轨道控制） */
const orbit = { theta: -0.62, phi: 0.62, dist: 3600, target: new THREE.Vector3(0, 0, 0) }
const HOME = { theta: -0.62, phi: 0.62, dist: 3600 }

/* 场景用地范围（由数据包围盒决定，单位 m） */
let bounds = { minE: -2600, maxE: 1000, minN: 3000, maxN: 5000 }
function centerE() { return (bounds.minE + bounds.maxE) / 2 }
function centerN() { return (bounds.minN + bounds.maxN) / 2 }
function spanE() { return bounds.maxE - bounds.minE }
function spanN() { return bounds.maxN - bounds.minN }

/**
 * 真实数据（目标航迹 + 设备位置）的取景范围。
 *
 * 美术地标（山体、海面）刻意铺得很大，若按整个场景包围盒取景，
 * 港湾会被缩成一小块。取景以「数据实际覆盖的区域」为准，
 * 保证港口两端、声纳站和目标都在画面内且占满有效区域。
 */
function dataBounds() {
  let minE = bounds.minE, maxE = bounds.maxE, minN = bounds.minN, maxN = bounds.maxN
  for (const d of props.data?.devices?.items ?? []) {
    const [e, n] = viewToEnu(d.view_u ?? 0.5, d.view_v ?? 0.5)
    minE = Math.min(minE, e); maxE = Math.max(maxE, e)
    minN = Math.min(minN, n); maxN = Math.max(maxN, n)
  }
  return {
    cx: (minE + maxE) / 2,
    cn: (minN + maxN) / 2,
    spanE: Math.max(1, maxE - minE),
    spanN: Math.max(1, maxN - minN),
  }
}

/* ---------------------------------------------------------------------------
 * 环境：山体 / 建筑 / 海面 / 防波堤
 * ------------------------------------------------------------------------- */

/** 确定性伪随机，保证每次构建同一座山 */
function mulberry32(seed: number) {
  return () => {
    seed |= 0
    seed = (seed + 0x6d2b79f5) | 0
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

/**
 * 山体：多层起伏网格，半透明深蓝 + 青色三角网格 + 发光山脊。
 *
 * 只有一个山脊层（高度最大），其余层是它按比例缩小、后退的副本，
 * 制造「远山」的空间层次。山体位于港区北侧（north 更大处），
 * 并延伸覆盖左侧栏后方的区域。
 */
function buildMountains(): THREE.Group {
  const g = new THREE.Group()
  const rand = mulberry32(20261218)
  const W = spanE() * 2.2
  const D = spanN() * 1.6
  const layers = [
    { zOff: spanN() * 1.1, h: 1000, color: 0x104a7c, o: 0.55 },
    { zOff: spanN() * 0.9, h: 900, color: 0x0d3e6e, o: 0.5 },
    { zOff: spanN() * 0.55, h: 750, color: 0x11507e, o: 0.58 },
    { zOff: spanN() * 0.3, h: 520, color: 0x1a6296, o: 0.66 },
  ]
  // 山脊高度函数：几个高斯峰叠加
  const peaks = Array.from({ length: 7 }, (_, i) => ({
    x: (i / 6 - 0.5) * W * 0.9 + (rand() - 0.5) * W * 0.1,
    z: (rand() - 0.4) * D * 0.3,
    s: 160 + rand() * 220,
    a: 0.5 + rand() * 0.5,
  }))
  const heightAt = (x: number, z: number) => {
    let h = 0
    for (const p of peaks) {
      const dx = (x - p.x) / p.s
      const dz = (z - p.z) / (p.s * 1.6)
      h = Math.max(h, p.a * Math.exp(-(dx * dx + dz * dz)))
    }
    // 细碎起伏
    h += 0.12 * Math.sin(x * 0.004 + z * 0.006) + 0.08 * Math.sin(x * 0.011 - z * 0.003)
    return Math.max(0, h)
  }

  const NX = 120
  const NZ = 24
  for (const L of layers) {
    const geo = new THREE.PlaneGeometry(W, D, NX, NZ)
    geo.rotateX(-Math.PI / 2)
    const pos = geo.attributes.position as THREE.BufferAttribute
    for (let i = 0; i < pos.count; i++) {
      const x = pos.getX(i)
      const z = pos.getZ(i)
      const edge = Math.min(1, Math.max(0, (D / 2 - Math.abs(z)) / (D * 0.18)))
      pos.setY(i, heightAt(x, z) * L.h * edge)
    }
    geo.computeVertexNormals()

    // 半透明深蓝面
    const mat = new THREE.MeshBasicMaterial({
      color: L.color, transparent: true, opacity: L.o * 1.5,
      side: THREE.DoubleSide, depthWrite: false,
    })
    const mesh = new THREE.Mesh(geo, mat)

    // 青色三角网格线框
    const wire = new THREE.LineSegments(
      new THREE.WireframeGeometry(geo),
      new THREE.LineBasicMaterial({ color: 0x28e8ff, transparent: true, opacity: 0.42 }),
    )
    const group = new THREE.Group()
    group.add(mesh, wire)
    group.position.set(centerE(), 0, -centerN() - L.zOff)
    g.add(group)
  }

  // 发光山脊：沿山脊线的一串点，加粗亮青
  const ridgePts: THREE.Vector3[] = []
  for (let i = 0; i <= 120; i++) {
    const x = (i / 120 - 0.5) * W * 0.95
    const z = -spanN() * 0.3
    const y = heightAt(x, z) * layers[0].h
    ridgePts.push(new THREE.Vector3(centerE() + x, y * 0.98, -centerN() + z))
  }
  const ridgeGeo = new THREE.BufferGeometry().setFromPoints(ridgePts)
  const ridge = new THREE.Line(ridgeGeo, new THREE.LineBasicMaterial({ color: 0x8ef8ff, transparent: true, opacity: 0.95 }))
  g.add(ridge)
  // 紫蓝渐变层：山脊下方一抹紫
  const purple = new THREE.Line(ridgeGeo.clone(), new THREE.LineBasicMaterial({ color: 0x7a5cff, transparent: true, opacity: 0.35 }))
  purple.position.y = -60
  g.add(purple)
  return g
}

/** 一栋半透明厂房/办公楼：冰蓝外壳 + 青白轮廓 + 内部梁柱楼板 */
function makeBuilding(w: number, d: number, h: number, kind: 'hall' | 'office' | 'tank'): THREE.Group {
  const g = new THREE.Group()
  const shellColor = 0x9fe8ff
  const edgeColor = 0xd8fbff
  if (kind === 'tank') {
    const geo = new THREE.CylinderGeometry(w / 2, w / 2, h, 24, 1, true)
    const shell = new THREE.Mesh(geo, new THREE.MeshBasicMaterial({
      color: shellColor, transparent: true, opacity: 0.16, side: THREE.DoubleSide, depthWrite: false,
    }))
    const edges = new THREE.LineSegments(
      new THREE.EdgesGeometry(new THREE.CylinderGeometry(w / 2, w / 2, h, 24)),
      new THREE.LineBasicMaterial({ color: edgeColor, transparent: true, opacity: 0.7 }),
    )
    const top = new THREE.Mesh(
      new THREE.CircleGeometry(w / 2, 24),
      new THREE.MeshBasicMaterial({ color: 0xbff4ff, transparent: true, opacity: 0.2, side: THREE.DoubleSide }),
    )
    top.rotation.x = -Math.PI / 2
    top.position.y = h / 2
    g.add(shell, edges, top)
    g.position.y = h / 2
    return g
  }
  const box = new THREE.BoxGeometry(w, h, d)
  const shell = new THREE.Mesh(box, new THREE.MeshBasicMaterial({
    color: shellColor, transparent: true, opacity: 0.14, side: THREE.DoubleSide, depthWrite: false,
  }))
  shell.position.y = h / 2
  const edges = new THREE.LineSegments(
    new THREE.EdgesGeometry(box),
    new THREE.LineBasicMaterial({ color: edgeColor, transparent: true, opacity: 0.75 }),
  )
  edges.position.y = h / 2
  g.add(shell, edges)

  // 楼板
  const floors = Math.max(2, Math.round(h / 12))
  for (let f = 1; f < floors; f++) {
    const slab = new THREE.Mesh(
      new THREE.PlaneGeometry(w * 0.96, d * 0.96),
      new THREE.MeshBasicMaterial({ color: 0x7fdcff, transparent: true, opacity: 0.12, side: THREE.DoubleSide }),
    )
    slab.rotation.x = -Math.PI / 2
    slab.position.y = (h / floors) * f
    g.add(slab)
  }
  // 柱（四角 + 中柱）
  const colMat = new THREE.LineBasicMaterial({ color: 0xbff0ff, transparent: true, opacity: 0.5 })
  const cols: Array<[number, number]> = [
    [-w / 2, -d / 2], [w / 2, -d / 2], [-w / 2, d / 2], [w / 2, d / 2], [0, 0],
  ]
  for (const [cx, cz] of cols) {
    const cg = new THREE.BufferGeometry().setFromPoints([
      new THREE.Vector3(cx, 0, cz), new THREE.Vector3(cx, h, cz),
    ])
    g.add(new THREE.Line(cg, colMat))
  }
  // 屋顶梁架
  const roofMat = new THREE.LineBasicMaterial({ color: 0xe0fcff, transparent: true, opacity: 0.6 })
  const roofPts: THREE.Vector3[] = []
  for (let i = 0; i <= 4; i++) {
    const x = -w / 2 + (w / 4) * i
    roofPts.push(new THREE.Vector3(x, h, -d / 2), new THREE.Vector3(x, h, d / 2))
  }
  for (let i = 0; i <= 3; i++) {
    const z = -d / 2 + (d / 3) * i
    roofPts.push(new THREE.Vector3(-w / 2, h, z), new THREE.Vector3(w / 2, h, z))
  }
  g.add(new THREE.LineSegments(new THREE.BufferGeometry().setFromPoints(roofPts), roofMat))
  // 内部微光
  const glow = new THREE.Mesh(
    new THREE.BoxGeometry(w * 0.9, h * 0.85, d * 0.9),
    new THREE.MeshBasicMaterial({ color: 0x2a6f9e, transparent: true, opacity: 0.08 }),
  )
  glow.position.y = h / 2
  g.add(glow)
  return g
}

/**
 * 建筑群：沿北侧岸线排布（参考图构图）。
 * 位置是「港区岸线」上的相对布局，近似重建，不是地理测绘结果。
 */
function buildBuildings(): THREE.Group {
  const g = new THREE.Group()
  // 参考图地标（设计坐标换算为米制 ENU）：厂房 / 吊机 / 右后楼
  const defs: Array<{ e: number; n: number; w: number; d: number; h: number; kind: 'hall' | 'office' | 'tank' }> = [
    { e: 337.8, n: 4272.5, w: 220, d: 90, h: 46, kind: 'hall' },
    { e: 560, n: 4320, w: 160, d: 70, h: 58, kind: 'hall' },
    { e: 1626.2, n: 4425.1, w: 110, d: 70, h: 72, kind: 'office' },
    { e: 1200, n: 4200, w: 70, d: 70, h: 30, kind: 'tank' },
    { e: 1290, n: 4130, w: 60, d: 60, h: 34, kind: 'tank' },
    { e: 150, n: 4370, w: 90, d: 50, h: 26, kind: 'office' },
  ]
  for (const b of defs) {
    const o = makeBuilding(b.w, b.d, b.h, b.kind)
    o.position.x = b.e
    o.position.z = -b.n
    g.add(o)
  }

  // 红色吊机（实体材质）：位于岸线旁的码头前沿
  for (const [ce, cn, hh] of [[1177.2, 4312.0, 120], [980, 4380, 100]] as const) {
    const crane = new THREE.Group()
    const red = new THREE.MeshStandardMaterial({ color: 0xd0452f, roughness: 0.6, metalness: 0.3 })
    const legMat = red
    const leg = (x: number, z: number) => {
      const m = new THREE.Mesh(new THREE.BoxGeometry(6, hh, 6), legMat)
      m.position.set(x, hh / 2, z)
      crane.add(m)
    }
    leg(-14, -10); leg(14, -10); leg(-14, 10); leg(14, 10)
    const boom = new THREE.Mesh(new THREE.BoxGeometry(160, 5, 5), red)
    boom.position.set(30, hh, 0)
    crane.add(boom)
    const cab = new THREE.Mesh(new THREE.BoxGeometry(16, 12, 12), red)
    cab.position.set(-10, hh - 8, 0)
    crane.add(cab)
    crane.position.set(ce, 0, -cn)
    g.add(crane)
  }
  return g
}

/** 海面：大范围网格 + 顶点波纹（内外海振幅不同） */
let seaGeo: THREE.PlaneGeometry | null = null
let seaBase: Float32Array | null = null
function buildSea(): THREE.Mesh {
  const W = spanE() * 4
  const D = spanN() * 4
  seaGeo = new THREE.PlaneGeometry(W, D, 160, 120)
  seaGeo.rotateX(-Math.PI / 2)
  seaBase = new Float32Array((seaGeo.attributes.position as THREE.BufferAttribute).array as Float32Array)
  const mesh = new THREE.Mesh(
    seaGeo,
    new THREE.MeshStandardMaterial({
      color: 0x0b5078, roughness: 0.18, metalness: 0.8,
      transparent: true, opacity: 0.97,
    }),
  )
  mesh.position.set(centerE(), -8, -centerN())
  mesh.receiveShadow = true
  return mesh
}

function updateSea(t: number) {
  if (!seaGeo || !seaBase) return
  const pos = seaGeo.attributes.position as THREE.BufferAttribute
  const arr = pos.array as Float32Array
  // 港内（北侧，靠近岸边）平缓；外海（南侧）波动更大
  for (let i = 0; i < arr.length; i += 3) {
    const x = seaBase[i]
    const z = seaBase[i + 2]
    const offshore = Math.min(1, Math.max(0, (z + spanN() * 0.4) / (spanN() * 1.2)))
    const amp = 2 + offshore * 8
    arr[i + 1] = Math.sin(x * 0.012 + t * 1.3) * amp * 0.5
      + Math.cos(z * 0.02 - t * 0.9) * amp * 0.35
      + Math.sin((x + z) * 0.007 + t * 0.6) * amp * 0.25
  }
  pos.needsUpdate = true
  seaGeo.computeVertexNormals()
}

/** 防波堤：前堤折线 + 右堤折线，实体石质 */
function buildBreakwaters(): THREE.Group {
  const g = new THREE.Group()
  const mat = new THREE.MeshStandardMaterial({ color: 0x1b2a33, roughness: 0.9, metalness: 0.05 })
  const addWall = (pts: Array<[number, number]>) => {
    for (let i = 0; i < pts.length - 1; i++) {
      const [x0, z0] = pts[i]
      const [x1, z1] = pts[i + 1]
      const len = Math.hypot(x1 - x0, z1 - z0)
      const wall = new THREE.Mesh(new THREE.BoxGeometry(len, 14, 22), mat)
      wall.position.set((x0 + x1) / 2, 2, (z0 + z1) / 2)
      wall.rotation.y = -Math.atan2(z1 - z0, x1 - x0)
      g.add(wall)
    }
  }
  // 参考图堤岸折线（设计坐标换算为米制 ENU）
  addWall([[-1184.9, 3896.5], [-677.3, 3529.0], [193.3, 3339.6], [1321.7, 3495.1]])
  addWall([[2102.5, 4258.3], [2465.6, 4111.3], [2672.6, 3608.2]])
  return g
}

/** 码头地面（实体） */
function buildQuay(): THREE.Group {
  const g = new THREE.Group()
  const quay = new THREE.Mesh(
    new THREE.BoxGeometry(spanE() * 1.6, 10, 380),
    new THREE.MeshStandardMaterial({ color: 0x0d2233, roughness: 0.85 }),
  )
  quay.position.set(centerE(), 2, -4400)
  g.add(quay)
  return g
}

/* ---------------------------------------------------------------------------
 * 数据驱动图层
 * ------------------------------------------------------------------------- */

/** 设备（雷达/声纳/AIS/光电）：真实位置 + 模型 */
function buildDevices(): THREE.Group {
  const g = new THREE.Group()
  const devices: any[] = props.data?.devices?.items ?? []
  for (const d of devices) {
    const [e, n] = viewToEnu(d.view_u ?? 0.5, d.view_v ?? 0.5)
    const x = e
    const z = -n
    if (d.kind === 'radar') {
      // 雷达塔（实体柱）+ 扫掠扇面
      const tower = new THREE.Mesh(
        new THREE.CylinderGeometry(4, 6, 60, 8),
        new THREE.MeshStandardMaterial({ color: 0x2b4a5a, metalness: 0.6, roughness: 0.4 }),
      )
      tower.position.set(x, 30, z)
      g.add(tower)
      const r = Math.min(2600, (d.coverage?.radius_m ?? 6000) * 0.42)
      const angle = ((d.coverage?.angle_deg ?? 48) * Math.PI) / 180
      const bearing = (((d.coverage?.bearing_deg ?? 95) - 90) * Math.PI) / 180
      const ringMat = new THREE.MeshBasicMaterial({
        color: 0xf8d828, transparent: true, opacity: 0.26, side: THREE.DoubleSide, depthWrite: false,
      })
      for (const rr of [r * 0.5, r * 0.75, r]) {
        const ring = new THREE.Mesh(new THREE.RingGeometry(rr - 2, rr, 64, 1, bearing - angle / 2, angle), ringMat)
        ring.rotation.x = -Math.PI / 2
        ring.position.set(x, 4, z)
        g.add(ring)
      }
      const sweep = new THREE.Mesh(
        new THREE.CircleGeometry(r, 48, bearing - angle / 2, angle),
        new THREE.MeshBasicMaterial({
          color: 0xf8d828, transparent: true, opacity: 0.1, side: THREE.DoubleSide,
          depthWrite: false, blending: THREE.AdditiveBlending,
        }),
      )
      sweep.rotation.x = -Math.PI / 2
      sweep.position.set(x, 5, z)
      dyn.radarSweep = sweep
      g.add(sweep)
    } else if (d.kind === 'sonar') {
      // 声纳岸站 + 青绿色半透明扇形（朝水域，即向南）
      const head = new THREE.Mesh(
        new THREE.CylinderGeometry(3, 3, 12, 8),
        new THREE.MeshStandardMaterial({ color: 0x1de0c8, emissive: 0x0a5a50, roughness: 0.5 }),
      )
      head.position.set(x, 6, z)
      g.add(head)
      const r = Math.min(420, (d.coverage?.range_m ?? 80) * 2.6)
      const angle = (((d.coverage?.angle_deg ?? 100) * Math.PI) / 180)
      const cone = new THREE.Mesh(
        new THREE.CircleGeometry(r, 40, -Math.PI / 2 - angle / 2, angle),
        new THREE.MeshBasicMaterial({
          color: 0x08f8c8, transparent: true, opacity: 0.22, side: THREE.DoubleSide,
          depthWrite: false, blending: THREE.AdditiveBlending,
        }),
      )
      cone.rotation.x = -Math.PI / 2
      cone.position.set(x, 2, z)
      dyn.sonarCones.push(cone)
      g.add(cone)
      // 前沿弧
      const arcPts: THREE.Vector3[] = []
      for (let i = 0; i <= 24; i++) {
        const a = -Math.PI / 2 - angle / 2 + (angle * i) / 24
        arcPts.push(new THREE.Vector3(x + Math.cos(a) * r, 3, z + Math.sin(a) * r))
      }
      g.add(new THREE.Line(
        new THREE.BufferGeometry().setFromPoints(arcPts),
        new THREE.LineBasicMaterial({ color: 0x6effe4, transparent: true, opacity: 0.8 }),
      ))
    } else if (d.kind === 'ais') {
      // AIS 岸台：小天线塔
      const mast = new THREE.Mesh(new THREE.CylinderGeometry(1.4, 2, 34, 6),
        new THREE.MeshStandardMaterial({ color: 0x9fb8c4, metalness: 0.7, roughness: 0.3 }))
      mast.position.set(x, 17, z)
      g.add(mast)
    } else if (d.kind === 'eo') {
      // 光电转塔
      const base = new THREE.Mesh(new THREE.CylinderGeometry(4, 5, 16, 10),
        new THREE.MeshStandardMaterial({ color: 0x46585f, metalness: 0.6, roughness: 0.4 }))
      base.position.set(x, 8, z)
      const dome = new THREE.Mesh(new THREE.SphereGeometry(5, 16, 12),
        new THREE.MeshStandardMaterial({ color: 0x86a5b0, metalness: 0.8, roughness: 0.2 }))
      dome.position.set(x, 18, z)
      g.add(base, dome)
    }
    // 设备标签
    labelsPush(d.source_id, d.label || d.kind, x, 40, -z, 'device')
  }
  return g
}

/** 电子围栏：两堤头之间的黄色虚线（设计坐标 913,519 → 1238,465 换算为米制） */
function buildFence(): THREE.Group {
  const g = new THREE.Group()
  const ends: Array<[number, number]> = [[1364.6, 3432.9], [2633.5, 3585.5]]
  const pts: THREE.Vector3[] = []
  for (let i = 0; i <= 120; i++) {
    const t = i / 120
    const x = ends[0][0] + (ends[1][0] - ends[0][0]) * t
    const n = ends[0][1] + (ends[1][1] - ends[0][1]) * t
    pts.push(new THREE.Vector3(x, 34, -n))
  }
  const line = new THREE.Line(
    new THREE.BufferGeometry().setFromPoints(pts),
    new THREE.LineDashedMaterial({ color: 0xffe04a, dashSize: 16, gapSize: 10, transparent: true, opacity: 1 }),
  )
  line.computeLineDistances()
  // 抬高到水面之上，避免被海面深度遮挡
  line.renderOrder = 30
  line.material.depthTest = false
  dyn.fences.push(line)
  g.add(line)
  // 加宽的半透明发光带：1px 细线在远处几乎不可见，用面片补足可辨识度
  const bandPts: THREE.Vector3[] = []
  for (let i = 0; i <= 120; i++) {
    const t = i / 120
    const x = ends[0][0] + (ends[1][0] - ends[0][0]) * t
    const n = ends[0][1] + (ends[1][1] - ends[0][1]) * t
    bandPts.push(new THREE.Vector3(x, 0, -n + 14), new THREE.Vector3(x, 0, -n - 14))
  }
  const bandGeo = new THREE.BufferGeometry()
  const bandPos: number[] = []
  for (let i = 0; i < 120; i++) {
    const a = bandPts[i * 2], b = bandPts[i * 2 + 1], c2 = bandPts[i * 2 + 2], d = bandPts[i * 2 + 3]
    bandPos.push(a.x, 33, a.z, b.x, 33, b.z, c2.x, 33, c2.z)
    bandPos.push(b.x, 33, b.z, d.x, 33, d.z, c2.x, 33, c2.z)
  }
  bandGeo.setAttribute('position', new THREE.Float32BufferAttribute(bandPos, 3))
  // 虚线段：用有实际尺寸的方片拼成虚线。
  // 1px 细线在 6km 相机距离下不足一个像素，必须给段面片足够宽度。
  const segMat = new THREE.MeshBasicMaterial({
    color: 0xffe04a, transparent: true, opacity: 0.95, side: THREE.DoubleSide, depthTest: false,
  })
  const segLen = 34
  const segGap = 22
  const totalLen = Math.hypot(ends[1][0] - ends[0][0], ends[1][1] - ends[0][1])
  const dirE = (ends[1][0] - ends[0][0]) / totalLen
  const dirN = (ends[1][1] - ends[0][1]) / totalLen
  for (let s = 0; s + segLen < totalLen; s += segLen + segGap) {
    const e0 = ends[0][0] + dirE * s
    const n0 = ends[0][1] + dirN * s
    const seg = new THREE.Mesh(new THREE.PlaneGeometry(segLen, 10), segMat)
    seg.position.set(e0 + (dirE * segLen) / 2, 34, -(n0 + (dirN * segLen) / 2))
    seg.rotation.x = -Math.PI / 2
    seg.rotation.z = -Math.atan2(dirN, dirE)
    seg.renderOrder = 31
    g.add(seg)
  }
  // 竖向光柱：细线在远处容易消失，加一排矮光柱增强可辨识度
  const postMat = new THREE.MeshBasicMaterial({
    color: 0xffe04a, transparent: true, opacity: 0.9, depthWrite: false,
  })
  for (let i = 0; i < 16; i++) {
    const t = i / 15
    const x = ends[0][0] + (ends[1][0] - ends[0][0]) * t
    const n = ends[0][1] + (ends[1][1] - ends[0][1]) * t
    const post = new THREE.Mesh(new THREE.CylinderGeometry(6, 6, 120, 6), postMat)
    post.position.set(x, 60, -n)
    post.renderOrder = 29
    g.add(post)
  }
  return g
}

/** 标签收集（世界坐标 → 每帧投影到屏幕） */
const labelAnchors: Array<{ id: string; text: string; pos: THREE.Vector3; kind: string }> = []
function labelsPush(id: string, text: string, x: number, y: number, zNeg: number, kind: string) {
  labelAnchors.push({ id, text, pos: new THREE.Vector3(x, y, zNeg), kind })
}

/** 船舶模型：按域区分，水面为船体，水下为菱形标记 */
function makeShip(domain: string, selected: boolean): THREE.Group {
  const g = new THREE.Group()
  if (domain === 'underwater') {
    const mat = new THREE.MeshBasicMaterial({
      color: selected ? 0xf8d828 : 0x08f8f8, transparent: true, opacity: 0.95,
      side: THREE.DoubleSide,
    })
    const diamond = new THREE.Mesh(new THREE.OctahedronGeometry(16, 0), mat)
    diamond.position.y = 8
    g.add(diamond)
    // 点线连到水面（深度未知，保持未知：不画到底，只画一小段提示）
    const stemPts = [new THREE.Vector3(0, 8, 0), new THREE.Vector3(0, -10, 0)]
    g.add(new THREE.Line(
      new THREE.BufferGeometry().setFromPoints(stemPts),
      new THREE.LineDashedMaterial({ color: 0x08f8f8, dashSize: 3, gapSize: 3, transparent: true, opacity: 0.6 }),
    ))
    return g
  }
  const hullColor = selected ? 0xf8d828 : 0x8fb4c4
  const hull = new THREE.Mesh(
    new THREE.CapsuleGeometry(9, 34, 4, 10).rotateZ(Math.PI / 2),
    new THREE.MeshStandardMaterial({ color: hullColor, metalness: 0.5, roughness: 0.45 }),
  )
  hull.position.y = 4
  hull.scale.set(1, 0.55, 0.6)
  const cabin = new THREE.Mesh(
    new THREE.BoxGeometry(14, 8, 10),
    new THREE.MeshStandardMaterial({ color: 0xd8ecf4, roughness: 0.5 }),
  )
  cabin.position.set(-2, 9, 0)
  g.add(hull, cabin)
  return g
}

/* ---------------------------------------------------------------------------
 * 相机 / 交互
 * ------------------------------------------------------------------------- */

function applyCamera() {
  if (!camera) return
  const sp = Math.sin(orbit.phi)
  camera.position.set(
    orbit.target.x + orbit.dist * sp * Math.sin(orbit.theta),
    orbit.target.y + orbit.dist * Math.cos(orbit.phi),
    orbit.target.z + orbit.dist * sp * Math.cos(orbit.theta),
  )
  camera.lookAt(orbit.target)
}

let dragging = false
let lastX = 0
let lastY = 0
function onPointerDown(e: PointerEvent) {
  dragging = true
  lastX = e.clientX
  lastY = e.clientY
  ;(e.target as Element).setPointerCapture?.(e.pointerId)
}
function onPointerMove(e: PointerEvent) {
  if (!dragging) return
  const dx = e.clientX - lastX
  const dy = e.clientY - lastY
  lastX = e.clientX
  lastY = e.clientY
  orbit.theta -= dx * 0.005
  orbit.phi = Math.min(1.42, Math.max(0.18, orbit.phi - dy * 0.004))
  applyCamera()
}
function onPointerUp() { dragging = false }
function onWheel(e: WheelEvent) {
  e.preventDefault()
  orbit.dist = Math.min(16000, Math.max(600, orbit.dist * (e.deltaY > 0 ? 1.1 : 0.9)))
  applyCamera()
}

/** 屏幕空间拾取：标签最近命中即选中 */
function onClick(e: MouseEvent) {
  if (!host.value) return
  const rect = host.value.getBoundingClientRect()
  const mx = e.clientX - rect.left
  const my = e.clientY - rect.top
  let best: { id: string; d: number } | null = null
  for (const l of labels.value) {
    if (!l.visible) continue
    const d = Math.hypot(l.x - mx, l.y - my)
    if (d < 28 && (!best || d < best.d)) best = { id: l.id, d }
  }
  if (best) emit('select-target', best.id)
}

/* ---------------------------------------------------------------------------
 * 每帧更新
 * ------------------------------------------------------------------------- */

/** 快照目标由父组件通过 data 旁的派生数据提供：这里直接读 props.data 的目标 + 当前时刻最近的整轨样本 */
function targetSamples(): Array<{ id: string; domain: string; x: number; z: number; course: number | null }> {
  const out: Array<{ id: string; domain: string; x: number; z: number; course: number | null }> = []
  const targets: any[] = props.data?.targets?.items ?? []
  const tracks: any[] = props.data?.tracks?.items ?? []
  for (const t of targets) {
    if (props.timeMs < (t.active_from_ms ?? 0) || props.timeMs > (t.active_until_ms ?? Infinity)) continue
    const tr = tracks.find((x) => x.global_track_id === t.global_track_id)
    if (!tr?.samples?.length) continue
    // 找到当前时刻之前最近的一帧实体观测
    let prev: any = null
    let next: any = null
    for (const s of tr.samples) {
      if (s.time_ms <= props.timeMs) prev = s
      else { next = s; break }
    }
    const use = prev ?? next
    if (!use || use.east_m == null || use.north_m == null) continue
    out.push({
      id: t.global_track_id,
      domain: t.domain || 'surface',
      x: use.east_m,
      z: -use.north_m,
      course: use.course_deg ?? null,
    })
  }
  return out
}

function updateDynamics(t: number) {
  if (!camera || !host.value) return
  const targets = targetSamples()
  const alive = new Set<string>()
  for (const tg of targets) {
    alive.add(tg.id)
    const sel = tg.id === props.selectedTargetId
    let ship = dyn.ships.get(tg.id)
    if (!ship) {
      ship = makeShip(tg.domain, sel)
      dyn.ships.set(tg.id, ship)
      scene!.add(ship)
    }
    ship.position.set(tg.x, 0, tg.z)
    if (tg.course != null) ship.rotation.y = -((tg.course - 90) * Math.PI) / 180
    // 选中态颜色通过重建太贵：只调整缩放置亮
    ship.scale.setScalar(sel ? 1.35 : 1)

    // 尾迹：沿船尾方向的渐隐短线
    let wake = dyn.wakes.get(tg.id)
    if (!wake) {
      const pts = Array.from({ length: 12 }, () => new THREE.Vector3())
      const geo = new THREE.BufferGeometry().setFromPoints(pts)
      wake = new THREE.Line(geo, new THREE.LineBasicMaterial({ color: 0x9fe8ff, transparent: true, opacity: 0.5 }))
      dyn.wakes.set(tg.id, wake)
      scene!.add(wake)
    }
    const course = tg.course ?? 0
    const rad = -((course - 90) * Math.PI) / 180
    const wp = wake.geometry.attributes.position as THREE.BufferAttribute
    for (let i = 0; i < 12; i++) {
      const back = 18 + i * 9
      wp.setXYZ(i, tg.x - Math.sin(rad) * back + Math.sin(t + i) * (i * 0.6), 2, tg.z - Math.cos(rad) * back)
    }
    wp.needsUpdate = true
    wake.geometry.computeBoundingSphere()

    // 目标标签
    labelsPushOnce(tg.id, tg.id, tg.x, 30, tg.z, tg.domain)
  }
  // 不再活跃的目标：移除
  for (const [id, obj] of dyn.ships) {
    if (!alive.has(id)) { scene!.remove(obj); dyn.ships.delete(id) }
  }
  for (const [id, obj] of dyn.wakes) {
    if (!alive.has(id)) { scene!.remove(obj); dyn.wakes.delete(id) }
  }

  // 雷达扫掠旋转
  if (dyn.radarSweep) {
    const m = dyn.radarSweep.material as THREE.MeshBasicMaterial
    m.opacity = props.layers?.coverage === false ? 0 : 0.08 + 0.05 * Math.sin(t * 2)
    dyn.radarSweep.rotation.z = props.paused ? dyn.radarSweep.rotation.z : dyn.radarSweep.rotation.z - 0.012
  }
  // 声纳脉冲
  for (const c of dyn.sonarCones) {
    const m = c.material as THREE.MeshBasicMaterial
    m.opacity = props.layers?.coverage === false ? 0 : 0.1 + 0.05 * Math.sin(t * 1.6)
  }
  // 围栏显隐
  for (const f of dyn.fences) f.visible = props.fence !== false
  // 航迹图层：短历史线
  updateTrackHistory(targets)
}

/** 临时标签（每帧重建的动态目标标签） */
const dynLabels = new Map<string, { id: string; text: string; pos: THREE.Vector3; kind: string }>()
function labelsPushOnce(id: string, text: string, x: number, y: number, zNeg: number, kind: string) {
  const l = dynLabels.get(id)
  if (l) l.pos.set(x, y, zNeg)
  else dynLabels.set(id, { id, text, pos: new THREE.Vector3(x, y, zNeg), kind })
}

/** 历史航迹：从整条轨迹里取当前时刻之前的一小段 */
function updateTrackHistory(targets: Array<{ id: string; x: number; z: number }>) {
  const tracks: any[] = props.data?.tracks?.items ?? []
  const show = props.layers?.fused_tracks !== false
  for (const tg of targets) {
    let line = dyn.trackHist.get(tg.id)
    const tr = tracks.find((x) => x.global_track_id === tg.id)
    const pts = (tr?.samples ?? [])
      .filter((s: any) => s.time_ms <= props.timeMs && s.east_m != null && s.north_m != null)
      .map((s: any) => new THREE.Vector3(s.east_m, 3, -s.north_m))
    if (!show || pts.length < 2) { if (line) line.visible = false; continue }
    if (!line) {
      line = new THREE.Line(
        new THREE.BufferGeometry().setFromPoints(pts),
        new THREE.LineDashedMaterial({ color: 0x6ef4ff, dashSize: 8, gapSize: 6, transparent: true, opacity: 0.55 }),
      )
      dyn.trackHist.set(tg.id, line)
      scene!.add(line)
    } else {
      line.geometry.setFromPoints(pts)
      line.visible = true
    }
    line.computeLineDistances()
  }
}

/** 把所有标签投影到屏幕（每帧） */
function projectLabels() {
  if (!camera || !host.value) return
  const w = host.value.clientWidth
  const h = host.value.clientHeight
  const all = [...labelAnchors.map((a) => ({ ...a })), ...Array.from(dynLabels.values())]
  const out: typeof labels.value = []
  const tmp = new THREE.Vector3()
  for (const a of all) {
    tmp.copy(a.pos).project(camera)
    const x = (tmp.x * 0.5 + 0.5) * w
    const y = (-tmp.y * 0.5 + 0.5) * h
    out.push({ id: a.id, text: a.text, x, y, kind: a.kind, visible: tmp.z < 1 && x > -60 && x < w + 60 && y > -30 && y < h + 30 })
  }
  // 简单避让：同类标签距离过近时降级隐藏（保留目标优先级最高）
  const prio = (k: string) => (k === 'surface' || k === 'underwater' ? 0 : 1)
  out.sort((a, b) => prio(a.kind) - prio(b.kind))
  const kept: typeof out = []
  for (const l of out) {
    if (!l.visible) continue
    if (kept.some((k) => Math.hypot(k.x - l.x, k.y - l.y) < 40)) { l.visible = false }
    kept.push(l)
  }
  labels.value = out
}

/* ---------------------------------------------------------------------------
 * 生命周期
 * ------------------------------------------------------------------------- */

function buildScene() {
  if (!host.value) return
  scene = new THREE.Scene()
  // 参考图是「深海蓝傍晚」：整体偏亮青蓝，雾色取深青
  scene.fog = new THREE.FogExp2(0x0a3a5c, 0.00008)

  // 由数据计算用地包围盒
  const targets: any[] = props.data?.targets?.items ?? []
  const tracks: any[] = props.data?.tracks?.items ?? []
  let minE = Infinity, maxE = -Infinity, minN = Infinity, maxN = -Infinity
  for (const tr of tracks) for (const s of tr.samples ?? []) {
    if (s.east_m == null || s.north_m == null) continue
    minE = Math.min(minE, s.east_m); maxE = Math.max(maxE, s.east_m)
    minN = Math.min(minN, s.north_m); maxN = Math.max(maxN, s.north_m)
  }
  if (Number.isFinite(minE)) {
    const padE = (maxE - minE) * 0.25 + 200
    const padN = (maxN - minN) * 0.25 + 200
    bounds = { minE: minE - padE, maxE: maxE + padE, minN: minN - padN, maxN: maxN + padN }
  }
  void targets

  // 光照：傍晚冷光 + 一点暖色岸边灯
  scene.add(new THREE.AmbientLight(0x8fc0e8, 3.0))
  const moon = new THREE.DirectionalLight(0xbfe4ff, 3.1)
  moon.position.set(-800, 1200, 600)
  scene.add(moon)
  const warm = new THREE.PointLight(0xffb060, 3000, 2200, 2)
  warm.position.set(centerE(), 60, -centerN() - 100)
  scene.add(warm)
  // 岸边暖灯：沿码头的点精灵，水中留下短倒影
  const lampGeo = new THREE.BufferGeometry()
  const lampPos: number[] = []
  for (let i = 0; i < 14; i++) lampPos.push(centerE() - 700 + i * 110, 18, -4380)
  lampGeo.setAttribute('position', new THREE.Float32BufferAttribute(lampPos, 3))
  scene.add(new THREE.Points(lampGeo, new THREE.PointsMaterial({
    color: 0xffc070, size: 10, transparent: true, opacity: 0.9, sizeAttenuation: true,
  })))

  scene.add(buildSea())
  scene.add(buildMountains())
  scene.add(buildBuildings())
  scene.add(buildBreakwaters())
  scene.add(buildQuay())
  scene.add(buildDevices())
  scene.add(buildFence())

  camera = new THREE.PerspectiveCamera(42, 1, 5, 60000)
  // 距离按真实数据跨度自适应；中心取港湾构图核心（港内水域，略偏东）
  const focus = dataBounds()
  orbit.target.set(focus.cx + focus.spanE * 0.12, 0, -focus.cn + focus.spanN * 0.06)
  orbit.dist = Math.max(focus.spanE, focus.spanN) * 0.62
  applyCamera()

  renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true })
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1))
  renderer.setClearColor(0x0a3c60, 1)
  host.value.appendChild(renderer.domElement)

  resize()
  clock = new THREE.Clock()
  animate()
}

function resize() {
  if (!host.value || !camera || !renderer) return
  const w = host.value.clientWidth || 800
  const h = host.value.clientHeight || 600
  renderer.setSize(w, h, false)
  camera.aspect = w / h
  camera.updateProjectionMatrix()
}

function resetView() {
  orbit.theta = HOME.theta
  orbit.phi = HOME.phi
  const focus = dataBounds()
  orbit.dist = Math.max(focus.spanE, focus.spanN) * 0.62
  orbit.target.set(focus.cx + focus.spanE * 0.12, 0, -focus.cn + focus.spanN * 0.06)
  applyCamera()
}

function animate() {
  rafId = requestAnimationFrame(animate)
  if (!renderer || !scene || !camera || !clock) return
  const t = clock.getElapsedTime()
  updateSea(t)
  updateDynamics(t)
  projectLabels()
  // 目标跟随：相机中心平滑移向选中目标
  if (props.follow && props.selectedTargetId) {
    const ship = dyn.ships.get(props.selectedTargetId)
    if (ship) orbit.target.lerp(ship.position, 0.05)
  }
  applyCamera()
  renderer.render(scene, camera)
}

onMounted(buildScene)
onBeforeUnmount(() => {
  cancelAnimationFrame(rafId)
  resizeObs?.disconnect()
  renderer?.dispose()
  if (host.value && renderer) host.value.removeChild(renderer.domElement)
  scene = null
  renderer = null
  camera = null
})

// 容器尺寸变化
onMounted(() => {
  if (host.value) {
    resizeObs = new ResizeObserver(() => resize())
    resizeObs.observe(host.value)
  }
})

// 选中目标变化：更新跟随目标
watch(() => props.selectedTargetId, () => { /* 目标在下一帧读取 */ })

defineExpose({ resetView })
</script>

<template>
  <div
    ref="host"
    class="harbor3d"
    @pointerdown="onPointerDown"
    @pointermove="onPointerMove"
    @pointerup="onPointerUp"
    @pointercancel="onPointerUp"
    @wheel="onWheel"
    @click="onClick"
  >
    <div class="h3d-labels">
      <span
        v-for="l in labels"
        v-show="l.visible"
        :key="l.id"
        class="h3d-label"
        :class="'is-' + l.kind"
        :style="{ left: l.x + 'px', top: l.y + 'px' }"
      >{{ l.text }}</span>
    </div>
    <div class="h3d-hint">拖拽旋转 · 滚轮缩放</div>
  </div>
</template>

<style scoped>
.harbor3d { position: absolute; inset: 0; overflow: hidden; cursor: grab; }
.harbor3d:active { cursor: grabbing; }
.h3d-labels { position: absolute; inset: 0; pointer-events: none; }
.h3d-label {
  position: absolute; transform: translate(-50%, -50%);
  font-size: 13px; font-weight: 700; letter-spacing: 0.04em;
  color: #08f8f8; text-shadow: 0 0 6px rgba(0, 20, 40, 0.9), 0 1px 2px #001;
  white-space: nowrap;
}
.h3d-label.is-underwater { color: #08f8c8; }
.h3d-label.is-device { color: #f8d828; font-size: 12px; }
.h3d-hint {
  position: absolute; right: 14px; bottom: 12px; font-size: 12px;
  color: rgba(200, 235, 255, 0.6); pointer-events: none; letter-spacing: 0.05em;
}
</style>
