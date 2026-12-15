import { ref, shallowRef, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { useWaterStore } from '@/store/water'
import { loadDemoData, getDemoSnapshot, getScriptedState, formatTime, clampTime } from '@/water-security/integration/demo-engine.js'
import {
  USE_API,
  API_UNAVAILABLE_MSG,
  fetchHealth,
  fetchSnapshot,
  fetchStreamState,
} from '@/water-security/integration/api-client'
import { adaptBundle } from '@/water-security/integration/store-adapter'
import {
  connectStream,
  disconnectStream,
  loadAlerts,
  markReconnecting,
  reconnectStream,
  setResyncHandler,
  setStreamDataset,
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
      /*
        【断线期间停住播放头】
        实时监控的语义是「画面跟着后端回放走」。
        连接断开时后端不再推数据，若播放头继续按墙钟前移，
        画面会走到没有数据的空白处、看起来像卡死或乱跳。
        所以断线（paused）时保持当前位置，恢复后再由 resync 校准。
      */
      if (streamState.paused) {
        prevTs = now
        return
      }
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
 * 【后端不可用时：显式状态 + 后台重试，而不是空白报错】
 *
 * 原先 API 模式下后端不可用会直接抛错，页面停在「算法服务不可用」，
 * 必须手动刷新才能接入。但值守场景里「先开页面、后起后端」很常见，
 * 所以现在改成：
 *   1. 先用**本地回放数据**兜底，让页面能正常渲染；
 *   2. 顶栏显示「重连中」（`streamState` 由重试循环驱动）；
 *   3. 后台按指数退避反复探测 `/health`，一旦后端就绪就自动接入流式回放，
 *      无需刷新。
 *
 * 仍然不静默：接入后以**后端**数据为准，本地兜底只是过渡。
 * （若确实需要纯离线演示，请显式设 `VITE_USE_API=0`。）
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
      const d = await loadFromBackend()
      return d
    })()
  }
  return loading
}

/** 从后端拉一次完整状态（健康检查 → 快照 → 时基 → 适配）。 */
async function loadFromBackend(): Promise<any> {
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
  /*
    【先读后端权威状态，再拉快照】
    断线期间后端仍在推进回放，前端不知道它走到了哪。
    `/stream/state` 一次给全：当前时刻、seq、是否在播放。
    用它的时刻去拉快照，画面才与后端一致；同时把 seq 对齐，
    避免重连后第一条观测被误判为丢包。
  */
  const state = await fetchStreamState().catch(() => null)
  const nowMs = state?.time_ms ?? streamState.serverTimeMs ?? 0
  if (state) {
    streamState.serverTimeMs = state.time_ms
    streamState.streamId = state.stream_id
    streamState.dataset = state.dataset
    streamState.durationMs = state.duration_ms
    if (state.seq >= 0) streamState.lastSeq = state.seq
  }
  const bundle = await fetchSnapshot(health.default_dataset, nowMs)
  setTimeBase(bundle.meta?.time_base_epoch_s)
  const d = adaptBundle(bundle)
  cached = d
  dataRef.value = d
  /*
    【用后端当前时刻校准实时锚点】
    实时播放头 = liveDataMs(anchorEpochMs, anchorDataMs, now, direction)。
    把锚点重设为「现在 ↔ 后端当前时刻」，
    恢复后的播放头即从后端当前位置继续，而不是从断线前的旧位置。
  */
  anchorEpochMs = Date.now()
  anchorDataMs = nowMs
  if (activeStore) activeStore.time_ms = nowMs
  /**
   * 告警也要重新拉。
   *
   * 【为什么】
   * seq 缺口意味着中间的消息丢了 —— 里面可能就有告警。
   * 只重拉 bundle 的话，丢掉的告警永远补不回来。
   * 全量合并会保留已确认状态（服务端为准），所以确认过的不会丢。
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
    let bootstrappedFromLocal = false
    try {
      await ensureData(assetBase)
    } catch (e: any) {
      /*
        【后端未启动时打开页面】
        不把页面停在报错上：用本地数据先渲染，
        顶栏交给 tryStartRealtime 显示「重连中」，后台继续探测。
      */
      if (!USE_API) {
        error.value = e?.message || String(e)
        return
      }
      try {
        const d = await loadDemoData(assetBase)
        cached = d
        dataRef.value = d
        bootstrappedFromLocal = true
      } catch (e2: any) {
        error.value = e2?.message || String(e2)
        return
      }
    }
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
      void tryStartRealtime(bootstrappedFromLocal)
    }
  })
  onBeforeUnmount(() => {
    releaseLoop()
    if (heartbeatTimer) {
      clearInterval(heartbeatTimer)
      heartbeatTimer = 0
    }
    if (probeTimer) {
      window.clearTimeout(probeTimer)
      probeTimer = 0
    }
    if (USE_API) {
      disconnectStream()
    }
  })

  /**
   * 尝试接入实时流。
   *
   * 【为什么不成功也不放弃】
   * 后端可能还没启动（场景 1）。此时：
   *   · 界面已经在用本地兜底数据渲染；
   *   · 顶栏显示「重连中」；
   *   · 后台按指数退避继续探测，一旦就绪自动接入，无需刷新。
   *
   * @param fromLocal 是否正处于本地兜底状态（接入成功后要用后端数据替换）
   */
  let probeTimer = 0
  let probeRetry = 0
  async function tryStartRealtime(fromLocal: boolean): Promise<void> {
    // 用户已主动切离线：探测循环不再把连接拉起
    if (streamState.status === 'offline') return
    try {
      const health = await fetchHealth()
      if (!health.default_dataset) throw new Error('尚未发现可用数据集')
      if (fromLocal) {
        /*
          本地兜底 → 后端：整体换成后端快照，并把播放头对齐后端当前时刻。
          先拉告警再连 WS（理由见「先拉后连」的说明）。
        */
        const state = await fetchStreamState().catch(() => null)
        await loadFromBackend()
        anchorEpochMs = Date.now()
        anchorDataMs = state?.time_ms ?? 0
        store.time_ms = anchorDataMs
      }
      await loadAlerts(health.default_dataset)
      setStreamDataset(health.default_dataset)
      connectStream(health.default_dataset)
      probeRetry = 0
    } catch {
      if (probeTimer) window.clearTimeout(probeTimer)
      probeRetry += 1
      const delay = Math.min(15000, 1000 * 2 ** (probeRetry - 1))
      // 让顶栏在这次探测窗口里显示重连中
      markReconnecting(probeRetry, delay)
      probeTimer = window.setTimeout(() => {
        probeTimer = 0
        void tryStartRealtime(fromLocal)
      }, delay)
    }
  }

  /**
   * 主动切换「实时 / 离线模式」。
   *
   * 【为什么不是简单的 connect/disconnect】
   * 切到离线 = 停止接收实时增量、停止重试，但**本地回放照常**。
   * 切回实时 = 重新连 WS，并由重连后的 resync 校准状态。
   */
  function toggleOfflineMode() {
    if (!USE_API) return
    if (streamState.status === 'offline') {
      reconnectStream()
    } else {
      disconnectStream()
    }
  }

  function seek(t: number) {    if (!dataRef.value) { store.setTime(t); return }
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
    toggleOfflineMode,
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
