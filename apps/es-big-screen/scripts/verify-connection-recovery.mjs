// 无头验收：用假的 WebSocket / fetch / 定时器驱动真实的 stream-client 状态机。
// 不依赖 DOM，因此能在 Node 里直接跑。四个场景与用户给的验收表一一对应。
//
// 用法（在 apps/es-big-screen 下）：
//   npx esbuild src/water-security/integration/stream-client.ts \
//     --bundle --format=esm --platform=node --outfile=/tmp/sc.mjs \
//     --define:import.meta.env='{"VITE_USE_API":"1","VITE_API_BASE":"/api"}'
//   node scripts/verify-connection-recovery.mjs

// ---- 假定时器（确定性，不真的等退避秒数）----
let timers = []
let tid = 1
globalThis.window = {
  setTimeout(fn, ms) { const id = tid++; timers.push({ id, fn, ms }); return id },
  clearTimeout(id) { timers = timers.filter((t) => t.id !== id) },
  setInterval() { return 0 },
  clearInterval() {},
}
globalThis.location = { protocol: 'http:', host: '127.0.0.1:5173' }
function runNextTimer() { const t = timers.shift(); if (t) t.fn() }

// ---- 假 WebSocket ----
class FakeWS {
  constructor(url) {
    this.url = url
    this.readyState = 0
    FakeWS.instances.push(this)
  }
  close() {
    this.readyState = 3
    const cb = this.onclose
    this.onclose = null
    cb && cb()
  }
  send() {}
  // 测试辅助：模拟握手成功
  open() { this.readyState = 1; this.onopen && this.onopen() }
  // 测试辅助：模拟连接断开
  drop() { this.readyState = 3; const cb = this.onclose; this.onclose = null; cb && cb() }
  // 测试辅助：模拟服务端推消息
  push(obj) { this.onmessage && this.onmessage({ data: JSON.stringify(obj) }) }
}
FakeWS.OPEN = 1
FakeWS.instances = []
globalThis.WebSocket = FakeWS

// ---- 假 fetch（按路径返回可配置的数据）----
let fetchRoutes = {}
let fetchCalls = []
globalThis.fetch = async (url) => {
  fetchCalls.push(String(url))
  const path = String(url)
  const body = fetchRoutes[path] ?? fetchRoutes[path.split('?')[0]] ?? {}
  return { ok: true, status: 200, json: async () => body }
}

const tick = () => new Promise((r) => setTimeout(r, 0))

const sc = await import('/tmp/sc.mjs')
const { streamState, alertList } = sc

let pass = 0
let fail = 0
function check(name, cond, detail = '') {
  if (cond) { pass++; console.log(`  ✓ ${name}`) }
  else { fail++; console.log(`  ✗ ${name} ${detail}`) }
}

// ===================================================================
console.log('\n场景 1：后端未启动时打开页面 → 显示「重连中」，启动后端后无需刷新接入')
// ===================================================================
sc.connectStream('ds1')
check('首次进入为 connecting', streamState.status === 'connecting', `got ${streamState.status}`)
check('已发起第一个 WS 连接', FakeWS.instances.length === 1)

FakeWS.instances[0].drop() // 后端没起 → 连接失败
check('断开后状态为「重连中」而非永久离线', streamState.status === 'reconnecting', `got ${streamState.status}`)
check('标记数据暂停更新', streamState.paused === true)
check('记录重试次数', streamState.retry === 1, `retry=${streamState.retry}`)

runNextTimer() // 退避到点，重试
check('退避后自动发起第二次连接', FakeWS.instances.length === 2)
FakeWS.instances[1].open() // 此时后端已启动
await tick()
check('后端就绪后自动连上（无需刷新）', streamState.status === 'live', `got ${streamState.status}`)
check('连接成功后解除暂停', streamState.paused === false)

// ===================================================================
console.log('\n场景 2：回放中重启后端 → 显示暂停；恢复后时钟与航迹同步到后端当前状态')
// ===================================================================
let resyncCount = 0
let appliedServerTime = 0
sc.setResyncHandler(async () => {
  resyncCount++
  // 模拟 resyncState：从后端拿到权威时刻并校准
  appliedServerTime = 123456
  streamState.serverTimeMs = appliedServerTime
})

// 正常收到观测
FakeWS.instances[1].push({ type: 'observation', stream_id: 's', seq: 10, ts_ms: Date.now(), data: { obs_id: 'o1', time_ms: 1000, source_id: 'S01', east_m: 1, north_m: 2 } })
check('已记录 seq', streamState.lastSeq === 10, `lastSeq=${streamState.lastSeq}`)

FakeWS.instances[1].drop() // 后端重启 → 断开
check('断线即暂停', streamState.paused === true)
check('断线状态为重连中', streamState.status === 'reconnecting')

runNextTimer()
FakeWS.instances[2].open() // 重连成功
await tick()
check('重连成功后触发一次状态重同步', resyncCount === 1, `resync=${resyncCount}`)
check('重同步后时钟被校准到后端时刻', streamState.serverTimeMs === appliedServerTime)
check('重同步完成后回到 live', streamState.status === 'live', `got ${streamState.status}`)
check('重同步完成后解除暂停', streamState.paused === false)

// 重连后第一条观测的 seq 必然跳跃，不应被误判成丢包再 resync 一次
const gapsBefore = streamState.gapCount
FakeWS.instances[2].push({ type: 'observation', stream_id: 's', seq: 99, ts_ms: Date.now(), data: { obs_id: 'o2', time_ms: 2000, source_id: 'S01', east_m: 3, north_m: 4 } })
check('重连后首条观测不误判丢包', streamState.gapCount === gapsBefore, `gaps ${gapsBefore}→${streamState.gapCount}`)
check('航迹位置已更新到最新观测', sc.livePositions.S01?.obs_id === 'o2')

// ===================================================================
console.log('\n场景 3：确认告警后断线重连 → 告警仍为已确认，与服务端一致')
// ===================================================================
const ackedRecord = {
  alert_id: 'A1', rule_id: 'target_lost', target_id: 'U003', source_id: 'S01',
  first_trigger_ms: 1, last_seen_ms: 2, severity: 'warning', label: '目标丢失',
  message: 'x', acked: true, acked_at_ms: 5, trigger_count: 1,
}
// 先收到一条未确认告警，再收到「已确认」的同步
FakeWS.instances[2].push({ type: 'alert', stream_id: 's', seq: 100, ts_ms: Date.now(), data: { ...ackedRecord, acked: false, acked_at_ms: undefined } })
sc.handleStreamMessage({ type: 'alert_ack', stream_id: 's', seq: 101, ts_ms: Date.now(), data: ackedRecord })
check('告警已确认', alertList.find((a) => a.alert_id === 'A1')?.acked === true)

// 断线重连：resync 会全量拉取告警，服务端返回的仍是已确认
fetchRoutes['/api/alerts?dataset=ds1'] = { dataset: 'ds1', count: 1, alerts: [ackedRecord] }
sc.setResyncHandler(async () => { await sc.loadAlerts('ds1') })
FakeWS.instances[2].drop()
runNextTimer()
FakeWS.instances[3].open()
await tick(); await tick()
check('重连后告警仍为已确认', alertList.find((a) => a.alert_id === 'A1')?.acked === true)

// ===================================================================
console.log('\n场景 4：主动切离线模式 → 本地回放正常，停止实时重试')
// ===================================================================
const instancesBefore = FakeWS.instances.length
sc.disconnectStream()
check('状态为离线模式', streamState.status === 'offline', `got ${streamState.status}`)
// 触发任何残留定时器，都不应再建连
while (timers.length) runNextTimer()
check('离线后不再发起重连', FakeWS.instances.length === instancesBefore, `instances ${instancesBefore}→${FakeWS.instances.length}`)

sc.reconnectStream('ds1')
check('切回实时后重新建连', FakeWS.instances.length === instancesBefore + 1)
FakeWS.instances[instancesBefore].open()
await tick()
check('切回后恢复已连接', streamState.status === 'live', `got ${streamState.status}`)

console.log(`\n结果：${pass} 通过，${fail} 失败`)
process.exit(fail ? 1 : 0)
