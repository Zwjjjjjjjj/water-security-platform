/**
 * 实时监控时间轴 —— 统一管理「数据时间 ↔ 墙钟时间」的换算。
 *
 * 【为什么需要这一层】
 * 原始数据集是一段 302 s 的历史录像（相对时基 t0）。
 * 监控大屏要表现的是「实时」：
 *   · 时钟要显示**真实日期时间**（2026-11-21 11:28:05），不是 00:45；
 *   · 播放头要贴着「现在」，随墙钟持续前进；
 *   · 要能倒放（回看刚才发生了什么）。
 *
 * 【时间基准】
 * 数据集自带一条真值注释：
 *   「雷达/AIS 03-05 包真值，相对时基 t0 = 2025-03-05 10:35:38(local)」
 * 也就是数据集内的 t=0 对应 **2025-03-05 10:35:38**。
 * 把它换算成 epoch 毫秒后，数据里的每个时刻都能映射到一个绝对时间。
 *
 * 【实时模式怎么「持续有数据」】
 * 实时监控不可能等到 2025 年的录像才出画面，
 * 所以实时模式采用**滚动窗口**：
 * 数据末端（t = duration）锚定到「现在」，
 * 播放头随墙钟前进，超出末端后数据从头循环（表现为持续滚动的监控回放）。
 */

/**
 * 数据集时基：2025-03-05 10:35:38
 *
 * 【这是兜底值，不是权威值】
 * 权威时基由**后端**通过 `meta.time_base_epoch_s` 给出
 * （源自 `config/datasets/{dataset}/calibration.json`）。
 *
 * 【为什么必须由后端给 —— 一个真实的 8 小时 bug】
 * 后端 CSV 的 `time_utc` 字段写的是 `'2025-03-05 10:35:38'`，
 * 配套的 `time_epoch_s = 1741170938.0`，即**按 UTC 解读**。
 * 而前端原先写死 `'2025-03-05T10:35:38'`，
 * 浏览器按**本地时区**解析 —— 东八区得到 `1741142138000`，
 * 与后端差 **8 小时**，界面上的绝对时间全线错位。
 *
 * 本地常量仅在离线模式（`VITE_USE_API=0`）或后端未给时基时兜底。
 */
export const DATASET_EPOCH_ISO = '2025-03-05T10:35:38'

/**
 * 兜底时基的 epoch 毫秒。
 *
 * 【注意时区】
 * 这个字符串**没有时区后缀**，按 JS 规范会被当作**本地时间**解析。
 * 若要严格等价于后端的 UTC 解读，应写 `2025-03-05T10:35:38Z`。
 * 但离线模式的静态数据本身就是按本地口径生成的，
 * 保持现状可避免离线回放出现新的偏移。
 */
export const DATASET_EPOCH_MS = new Date(DATASET_EPOCH_ISO).getTime()

/** 数据集总时长（毫秒） */
export const DATASET_DURATION_MS = 302000

/* ---------------------------------------------------------------------------
 * 运行时时基（由后端 meta 覆盖）
 * ------------------------------------------------------------------------- */

/**
 * 当前生效的时基（epoch 毫秒）。
 *
 * 初始为兜底常量；API 模式拿到 bundle 后由 `setTimeBase()` 覆盖。
 */
let runtimeEpochMs = DATASET_EPOCH_MS

/**
 * 设置运行时时基。
 *
 * @param epochSeconds 后端给出的 `meta.time_base_epoch_s`（epoch **秒**）
 * @returns 是否设置成功（非法值返回 false，保留兜底）
 */
export function setTimeBase(epochSeconds: number | null | undefined): boolean {
  if (typeof epochSeconds !== 'number' || !Number.isFinite(epochSeconds) || epochSeconds <= 0) {
    return false
  }
  runtimeEpochMs = Math.round(epochSeconds * 1000)
  return true
}

/** 当前生效的时基（epoch 毫秒） */
export function getTimeBaseMs(): number {
  return runtimeEpochMs
}

/**
 * 数据集内时刻 → 绝对时间戳。
 */
export function dataMsToEpoch(dataMs: number): number {
  return runtimeEpochMs + dataMs
}

/**
 * 绝对时间戳 → 数据集内时刻（超界则取模循环）。
 */
export function epochToDataMs(epochMs: number): number {
  const rel = epochMs - runtimeEpochMs
  if (rel < 0) return 0
  return rel % DATASET_DURATION_MS
}

/** 补零 */
function p2(n: number): string {
  return String(n).padStart(2, '0')
}

/**
 * 格式化为「YYYY-MM-DD HH:mm:ss」。
 */
export function formatAbsolute(epochMs: number): string {
  const d = new Date(epochMs)
  return (
    `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ` +
    `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`
  )
}

/**
 * 格式化为「HH:mm:ss」。
 */
export function formatClock(epochMs: number): string {
  const d = new Date(epochMs)
  return `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`
}

/**
 * 格式化为「MM-DD HH:mm:ss」（紧凑版，用于图表轴）。
 */
export function formatShort(epochMs: number): string {
  const d = new Date(epochMs)
  return `${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`
}

/**
 * 相对偏移，格式化为「+MM:SS」或「-MM:SS」。
 */
export function formatOffset(ms: number): string {
  const sign = ms < 0 ? '-' : '+'
  const abs = Math.abs(ms)
  const s = Math.floor(abs / 1000)
  return `${sign}${p2(Math.floor(s / 60))}:${p2(s % 60)}`
}

/**
 * 计算实时模式下的播放头位置。
 *
 * 【原理】
 * `anchor` 是进入实时模式那一刻的墙钟时间，
 * `anchorDataMs` 是那一刻数据集内的位置（通常是末端）。
 * 经过 `dt` 毫秒后，数据内位置就是 `anchorDataMs + dt * direction`。
 *
 * 超出 [0, duration] 就取模循环 —— 表现为监控画面持续滚动。
 */
export function liveDataMs(
  anchorEpochMs: number,
  anchorDataMs: number,
  nowEpochMs: number,
  direction: 1 | -1,
): number {
  const dt = nowEpochMs - anchorEpochMs
  const raw = anchorDataMs + dt * direction
  /**
   * 取模循环，让监控画面持续滚动。
   *
   * 注意 JS 的 `%` 对负数会返回负值，所以要先归一化。
   */
  const wrapped = ((raw % DATASET_DURATION_MS) + DATASET_DURATION_MS) % DATASET_DURATION_MS
  return wrapped
}
