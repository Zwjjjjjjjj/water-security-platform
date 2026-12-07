import { ref, shallowRef, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { useWaterStore } from '@/store/water'
import { loadDemoData, getDemoSnapshot, getScriptedState, formatTime, clampTime } from '@/water-security/integration/demo-engine.js'
import {
  USE_API,
  API_UNAVAILABLE_MSG,
  fetchHealth,
  fetchSnapshot,
} from '@/water-security/integration/api-client'
import { adaptBundle } from '@/water-security/integration/store-adapter'
import {
  connectStream,
  disconnectStream,
  loadAlerts,
  setResyncHandler,
  streamState,
} from '@/water-security/integration/stream-client'
import {
  DATASET_DURATION_MS,
  dataMsToEpoch,
  formatAbsolute,
  formatClock,
  formatOffset,
  formatShort,
  liveDataMs,
  setTimeBase,
} from '@/water-security/integration/live-clock'

const dataRef = shallowRef<any>(null)
let cached: any = null
let loading: Promise<any> | null = null
let rafId = 0
let prevTs = 0
let subscribers = 0
let activeStore: any = null

/**
 * 实时模式的锚点。
 *
 * 进入实时监控那一刻记录：
 *   · 墙钟时间 `anchorEpochMs`
 *   · 数据集内的位置 `anchorDataMs`
 * 之后播放头位置完全由墙钟推导，天然与真实时间同步。
 */
let anchorEpochMs = 0
let anchorDataMs = DATASET_DURATION_MS

function loop(now: number) {
  if (!subscribers) return
  if (prevTs && activeStore?.playing && dataRef.value) {
    if (activeStore.timelineMode === 'live') {
      /* ---------- 实时监控：播放头跟着墙钟走 ---------- */
      const next = liveDataMs(anchorEpochMs, anchorDataMs, Date.now(), activeStore.direction)
      activeStore.time_ms = next
      /* 锚点跟随，避免长时间运行后累积漂移 */
      anchorEpochMs = Date.now()
      anchorDataMs = next
    } else if (activeStore.timelineMode === 'replay') {
      /* ---------- 数据回放：按倍速推进/倒退 ---------- */
      const dt = Math.min(250, now - prevTs) * activeStore.speed * activeStore.direction
      let t = clampTime(dataRef.value, activeStore.time_ms + dt)
      if (activeStore.scripted) {
        const s = getScriptedState(dataRef.value, t)
        activeStore.selectedTargetId = s.selected_target_id
        /* 只有脚本里真的有 set_mode 关键帧才切页面，
           否则用户会被强行拽到 overview。 */
        if (s.mode) activeStore.mode = s.mode
      }
      activeStore.time_ms = t
      const dur = dataRef.value.scene?.duration_ms ?? DATASET_DURATION_MS
      if (activeStore.direction === 1 && t >= dur) {
        /* 正放到头 → 停住（回放模式下不循环，避免看不清） */
        activeStore.playing = false
      }
      if (activeStore.direction === -1 && t <= 0) {
        activeStore.playing = false
      }
    }
  }
  prevTs = now
  rafId = requestAnimationFrame(loop)
}

function ensureLoop(store: any) {
  activeStore = store
  if (!rafId) {
    prevTs = 0
    rafId = requestAnimationFrame(loop)
  }
}

function releaseLoop() {
  subscribers -= 1
  if (subscribers <= 0) {
    subscribers = 0
    cancelAnimationFrame(rafId)
    rafId = 0
    prevTs = 0
  }
}

/**
 * 载入数据 —— 按开关选择数据源。
 *
 * 【两种模式】
 * · `VITE_USE_API=1`（默认）—— 从后端 `/api/snapshot` 取统一契约数据包，
 *   经 `store-adapter.ts` 适配成前端结构。算法结果以后端为准。
 * · `VITE_USE_API=0` —— 读 `public/water-security/data/*.json` 静态文件
 *   （离线演示 / 后端未部署时使用）。
 *
 * 【失败不静默降级】
 * API 模式下若后端不可用，**直接报错**并显示「算法服务不可用」，
 * 绝不偷偷退回静态数据 —— 那等于把两套算法的口径混在一起，
 * 界面上的「已确认/待确认」就不可信了。
 * （若确实需要离线演示，请显式设 `VITE_USE_API=0`。）
 */
async function ensureData(assetBase: string): Promise<any> {
  if (cached) return cached
  if (!loading) {
    loading = (async () => {
      if (!USE_API) {
        const d = await loadDemoData(assetBase)
        cached = d
        dataRef.value = d
        return d
      }

      /* ---- API 模式 ---- */
      const health = await fetchHealth()
      if (!health.default_dataset) {
        throw new Error(`${API_UNAVAILABLE_MSG}：后端未发现任何可用数据集`)
      }
      const bundle = await fetchSnapshot(health.default_dataset, 0)

      /**
       * 【时基统一 —— 必须在这里做，且必须在渲染任何绝对时间之前】
       *
       * 后端的 `meta.time_base_epoch_s` 是**权威时基**
       * （源自 `config/datasets/{dataset}/calibration.json`）。
       * 前端原先用本地常量按**浏览器本地时区**解析，
       * 与后端按 UTC 的解读差 8 小时。
       *
       * 必须在 `adaptBundle` 之后、任何 `dataMsToEpoch` 调用之前设置，
       * 否则首帧算出来的绝对时间就是错的。
       */
      setTimeBase(bundle.meta?.time_base_epoch_s)

      const d = adaptBundle(bundle)
      cached = d
      dataRef.value = d
      return d
    })()
  }
  return loading
}

/**
 * 重新拉取当前状态 —— 丢包或 WS 重连后调用。
 *
 * 【为什么要重建整个 dataRef 而不是只补观测】
 * 丢包意味着「我们不知道中间漏了什么」。
 * 只补观测 → 漏掉的可能是告警、可能是目标状态，光靠观测补不回来。
 * 而 bundle 是一次性快照，包含全部当前状态，
 * 所以**整体重拉**是唯一能保证一致的做法。
 *
 * 代价是一次 4.3 MB 的传输（gzip 后约 600 KB）。
 * 丢包是**异常情况**，不是常态，所以这个代价可以接受。
 */
async function resyncState(): Promise<void> {
  if (!USE_API) return
  const health = await fetchHealth()
  if (!health.default_dataset) {
    throw new Error(`${API_UNAVAILABLE_MSG}：后端未发现任何可用数据集`)
  }
  const bundle = await fetchSnapshot(health.default_dataset, 0)
  setTimeBase(bundle.meta?.time_base_epoch_s)
  const d = adaptBundle(bundle)
  cached = d
  dataRef.value = d
  /**
   * 告警也要重新拉。
   *
   * 【为什么】
   * seq 缺口意味着中间的消息丢了 —— 里面可能就有告警。
   * 只重拉 bundle 的话，丢掉的告警永远补不回来。
   */
  await loadAlerts(health.default_dataset)
}

export function useWaterDemo() {
  const store = useWaterStore()
  const assetBase = `${import.meta.env.BASE_URL}water-security`.replace(/\/\//g, '/')
  const error = ref('')
  const ready = ref(!!cached)

  const snapshot = computed(() => {
    if (!dataRef.value) return null
    return getDemoSnapshot(dataRef.value, store.time_ms)
  })

  const scriptedState = computed(() => {
    if (!dataRef.value) return null
    return getScriptedState(dataRef.value, store.time_ms)
  })

  /**
   * 实时心跳。
   *
   * 【为什么需要它】
   * 实时模式下时钟要跟着墙钟走，而 `Date.now()` **不是响应式的** ——
   * 写在 computed 里只会在依赖变化时重算，秒针不会自己走。
   * 这里用一个 1 s 间隔的 ref 作为「秒针触发器」，
   * 让所有依赖实时时刻的计算属性每秒重算一次。
   */
  const heartbeat = ref(0)
  let heartbeatTimer = 0

  /**
   * 当前时刻的绝对时间戳。
   *
   * 实时模式下 = 真实墙钟；
   * 回放模式下 = 数据集时基 + 数据内偏移。
   */
  const currentEpochMs = computed(() => {
    if (store.timelineMode === 'live') {
      /* 依赖 heartbeat，保证每秒刷新 */
      void heartbeat.value
      return Date.now()
    }
    return dataMsToEpoch(store.time_ms)
  })

  /** 绝对时间文本「2026-11-21 11:28:05」 */
  const absoluteText = computed(() => formatAbsolute(currentEpochMs.value))

  /** 时钟文本「11:28:05」 */
  const clockText = computed(() => formatClock(currentEpochMs.value))

  /** 紧凑文本「11-21 11:28:05」 */
  const shortText = computed(() => formatShort(currentEpochMs.value))

  /** 相对「现在」的偏移「-00:42」 */
  const offsetText = computed(() => {
    if (store.timelineMode === 'live') {
      const dt = Date.now() - currentEpochMs.value
      return formatOffset(dt)
    }
    return formatOffset(store.time_ms - DATASET_DURATION_MS)
  })

  /**
   * 方向切换 → 重设锚点。
   *
   * 不这么做的话，倒放瞬间会因为 dt 沿用上一方向的累积值而瞬移。
   */
  watch(
    () => store.direction,
    () => {
      if (store.timelineMode === 'live') {
        anchorEpochMs = Date.now()
        anchorDataMs = store.time_ms
      }
    },
  )

  onMounted(async () => {
    subscribers += 1
    ensureLoop(store)
    /* 实时心跳：每秒触发一次时钟重算 */
    heartbeatTimer = window.setInterval(() => {
      heartbeat.value = Date.now()
    }, 1000)
    try {
      await ensureData(assetBase)
      ready.value = true
      /**
       * 默认进入实时监控。
       *
       * 【为什么初始位置是 0 而不是末端】
       * 实时监控是**持续滚动**的监控回放：
       * 播放头从数据集开头开始，随墙钟一秒一秒往前走，
       * 走完 302 s 自动从头再来一轮 —— 画面永远在动。
       *
       * 若从末端起步，`liveDataMs` 的取模会立刻把它绕回 0，
       * 看起来就是「刚打开就跳一下」。
       */
      store.timelineMode = 'live'
      store.time_ms = 0
      anchorEpochMs = Date.now()
      anchorDataMs = 0
      store.playing = true

      /**
       * 建立流式回放连接（M8）。
       *
       * 【为什么放在数据加载成功之后】
       * WS 推来的观测是对**当前状态**的增量描述。
       * 若在 bundle 还没到位时就连上，观测会先于基础数据到达，
       * 前端得处理「有增量、没有底图」的中间态 —— 多余的复杂度。
       * 先有底图，再接增量，顺序上更干净。
       *
       * 【为什么离线模式不连】
       * `VITE_USE_API=0` 时后端不存在，连了只会一直重连刷错误。
       */
      if (USE_API) {
        setResyncHandler(resyncState)
        const health = await fetchHealth()
        if (health.default_dataset) {
          /**
           * 拉取告警全量 —— 必须在连 WS **之前**。
           *
           * 【为什么顺序重要】
           * WS 连上后，服务端可能**立刻**推一条新告警。
           * 如果先连 WS、后拉全量，那么：
           *   1. WS 推来告警 A（增量）
           *   2. 拉全量返回 [A, B]（服务端此时的状态）
           * 全量覆盖增量 → 结果一致，没问题。
           *
           * 但反过来（先拉全量、后连 WS）：
           *   1. 拉全量返回 [A]
           *   2. WS 推来告警 B
           * 结果也是 [A, B]，没问题。
           *
           * 真正的风险是**并发**：拉全量的请求还在路上时，
           * WS 已经推了新告警。若全量响应比 WS 消息**晚**到，
           * 覆盖掉刚推来的那条 —— 告警就丢了。
           * 先拉后连 + 去重合并 → 彻底规避。
           */
          await loadAlerts(health.default_dataset)
          connectStream(health.default_dataset)
        }
      }
    } catch (e: any) {
      error.value = e?.message || String(e)
    }
  })
  onBeforeUnmount(() => {
    releaseLoop()
    if (heartbeatTimer) {
      clearInterval(heartbeatTimer)
      heartbeatTimer = 0
    }
    if (USE_API) {
      disconnectStream()
    }
  })

  function seek(t: number) {
    if (!dataRef.value) { store.setTime(t); return }
    const ct = clampTime(dataRef.value, t)
    if (store.scripted) {
      const s = getScriptedState(dataRef.value, ct)
      store.selectedTargetId = s.selected_target_id
      /* 同上：没有 set_mode 关键帧就不动当前页面 */
      if (s.mode) store.mode = s.mode as any
    }
    store.setTime(ct)
    /* 手动拖动后要重设锚点，否则实时模式会把播放头弹回去 */
    if (store.timelineMode === 'live') {
      anchorEpochMs = Date.now()
      anchorDataMs = ct
    }
  }

  /**
   * 重设实时锚点。
   *
   * 切换倒放方向时必须调用：
   * 锚点记录的是「某个墙钟时刻 ↔ 某个数据位置」的对应关系，
   * 方向一变，播放头就该从**当前位置**往回走，
   * 否则会因为 dt 是上一方向的累积量而瞬移。
   */
  function resyncAnchor() {
    anchorEpochMs = Date.now()
    anchorDataMs = store.time_ms
  }

  /**
   * 一键演示。
   *
   * 【为什么不切时间轴模式】
   * 原来这里会把 `timelineMode` 强制改成 'replay'，
   * 于是点一下「一键演示」，实时监控就被踢回数据回放，
   * 时钟从真实墙钟跳回数据集时基 —— 用户看着像程序出错。
   *
   * 演示脚本本质是「按关键帧自动选目标、自动切场景视角」，
   * 与时间轴是实时还是回放无关，所以保持当前模式即可。
   *
   * 【为什么不跳到 0】
   * 同样地，从头播会打断当前正在看的内容。
   * 这里从**当前时刻**起播，只是接管目标选择，
   * 用户随时可以再点一次暂停。
   */
  function startDemo() {
    store.scripted = true
    store.follow = false
    store.playing = true
  }

  return {
    store,
    data: dataRef,
    snapshot,
    scriptedState,
    ready,
    error,
    assetBase,
    seek,
    startDemo,
    formatTime,
    currentEpochMs,
    absoluteText,
    clockText,
    shortText,
    offsetText,
    resyncAnchor,
    /**
     * 流式回放状态 —— 供界面显示「实时回放」徽标与延迟指标。
     *
     * 【为什么直接透传 reactive 对象而不是包一层 computed】
     * 它本身就是 reactive，透传后模板里直接 `streamState.status` 就能响应。
     * 再包一层反而多一次无谓的解包。
     */
    streamState,
  }
}
