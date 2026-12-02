/**
 * 阶段二端到端验证脚本。
 *
 * 【验证什么】
 *   1. 后端 `/api/snapshot` 返回完整契约数据包（含 fused / sonar_frames / timeline）
 *   2. 前端通过 Vite 代理能拿到 `/api`
 *   3. **API 模式**（VITE_USE_API=1，默认）下页面正常渲染：
 *      · 三个视图（综合态势 / 水面监视 / 水下监视）都有内容
 *      · 目标列表有目标、感知设备有设备
 *      · 关联模块的三态计数与后端**完全一致**（前端不自算）
 *   4. **后端不可用时显式报错**，绝不静默退回静态数据
 *
 * 【为什么第 3 条的「一致」最重要】
 * 切换数据源最大的风险是「界面数字变了但说不清为什么」。
 * 这里断言前端 KPI 与后端 `association.surface.counts` 逐个相等 ——
 * 不等就说明前端还在偷偷自算，或者适配层丢字段。
 *
 * 用法：
 *   node scripts/verify-phase2-e2e.mjs
 */

import { chromium } from 'playwright'
import { mkdirSync } from 'fs'

const BASE = process.env.BASE_URL || 'http://127.0.0.1:3006'
const API = process.env.API_URL || 'http://127.0.0.1:8000'
const OUT = process.env.OUT_DIR || '/tmp/screens/phase2'

mkdirSync(OUT, { recursive: true })

const results = []
function check(name, ok, detail = '') {
  results.push({ name, ok, detail })
  console.log(`  ${ok ? '✓' : '✗'} ${name}${detail ? ` —— ${detail}` : ''}`)
}

/** 抓取页面上的关键指标 */
async function metrics(page) {
  return page.evaluate(() => {
    const text = document.body.innerText || ''
    const errEl = document.querySelector('#error')
    return {
      textLen: text.length,
      deviceRows: document.querySelectorAll('.device-row').length,
      targetRows: document.querySelectorAll('.target-row').length,
      sensorRows: document.querySelectorAll('.sensor-row').length,
      errorText: errEl ? (errEl.innerText || '').trim() : '',
      kpis: [...document.querySelectorAll('.ws-kpi')].map((k) => ({
        label: (k.querySelector('span')?.innerText || '').trim(),
        value: (k.querySelector('b')?.innerText || '').trim(),
      })),
    }
  })
}

/** 切换视图（Header 上的 data-mode 按钮） */
async function gotoView(page, mode) {
  const ok = await page.evaluate((m) => {
    const btn = document.querySelector(`header nav button[data-mode="${m}"]`)
    if (btn) {
      btn.click()
      return true
    }
    return false
  }, mode)
  await page.waitForTimeout(2000)
  return ok
}

const browser = await chromium.launch({
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
})

const consoleErrors = []

try {
  // ---- 1. 后端契约 ----
  console.log('\n【1】后端 API 与契约')
  const health = await fetch(`${API}/api/health`).then((r) => r.json())
  check('后端健康检查 status=ok', health.status === 'ok', `status=${health.status}`)

  const snap = await fetch(
    `${API}/api/snapshot?dataset=${health.default_dataset}&t=45000`,
  ).then((r) => r.json())
  check(
    '快照含契约必需字段',
    ['meta', 'scene', 'devices', 'targets', 'tracks', 'fused', 'association', 'events'].every(
      (k) => k in snap,
    ),
    Object.keys(snap).join(','),
  )
  check('快照含融合航迹 fused[]', (snap.fused?.length ?? 0) > 0, `fused=${snap.fused?.length}`)
  check(
    '快照含声纳帧 sonar_frames[]',
    (snap.sonar_frames?.length ?? 0) > 0,
    `sonar_frames=${snap.sonar_frames?.length}`,
  )
  check(
    '快照含演示时间轴 timeline',
    Array.isArray(snap.timeline?.keyframes) && snap.timeline.keyframes.length > 0,
    `keyframes=${snap.timeline?.keyframes?.length}`,
  )
  const backendCounts = snap.association?.surface?.counts ?? null
  check(
    '后端关联三态计数非空',
    !!backendCounts && backendCounts.confirmed > 0,
    JSON.stringify(backendCounts),
  )
  const uwClusters = snap.association?.underwater?.clusters ?? []
  check(
    '后端水下 N 元簇非空',
    uwClusters.length > 0,
    `clusters=${uwClusters.length} states=${JSON.stringify(
      uwClusters.map((c) => c.state),
    )}`,
  )
  check(
    '水下簇每个声纳各一条航迹',
    uwClusters.every((c) => new Set(c.members.map((m) => m.source_id)).size === c.members.length),
    JSON.stringify(uwClusters.map((c) => c.members.map((m) => m.source_id))),
  )

  // ---- 2. 代理 ----
  console.log('\n【2】前端代理')
  const proxyRes = await fetch(`${BASE}/api/health`)
  check('Vite 代理 /api 可达', proxyRes.ok, `HTTP ${proxyRes.status}`)

  // ---- 3. API 模式渲染 ----
  console.log('\n【3】API 模式渲染')
  const ctxApi = await browser.newContext({ viewport: { width: 1920, height: 1080 } })
  const pageApi = await ctxApi.newPage()
  pageApi.on('console', (m) => {
    if (m.type() === 'error') consoleErrors.push(`[api] ${m.text()}`)
  })
  pageApi.on('pageerror', (e) => consoleErrors.push(`[api] ${String(e)}`))

  await pageApi.goto(`${BASE}/#/screen`, { waitUntil: 'networkidle', timeout: 60000 })
  await pageApi.waitForTimeout(5000)
  check('页面标题正确', (await pageApi.title()).includes('水域安防'), await pageApi.title())

  const m0 = await metrics(pageApi)
  check('API 模式无报错提示', m0.errorText === '', m0.errorText)
  check('API 模式页面有内容', m0.textLen > 200, `文本长度 ${m0.textLen}`)
  await pageApi.screenshot({ path: `${OUT}/01-api-overview.png` })

  /* 各视图 */
  for (const [mode, label, file] of [
    ['surface', '水面监视', '02-api-surface.png'],
    ['underwater', '水下监视', '03-api-underwater.png'],
  ]) {
    const ok = await gotoView(pageApi, mode)
    const m = await metrics(pageApi)
    check(`${label} 渲染有内容`, ok && m.textLen > 150, `textLen=${m.textLen} 点击=${ok}`)
    /* 左侧「感知设备 / 目标列表」只存在于场景页 */
    check(`${label} 感知设备列表非空`, m.deviceRows > 0, `device-row=${m.deviceRows}`)
    check(`${label} 目标列表非空`, m.targetRows > 0, `target-row=${m.targetRows}`)
    await pageApi.screenshot({ path: `${OUT}/${file}` })
  }

  /* 回到综合态势，断言关联三态与后端一致 */
  await gotoView(pageApi, 'overview')
  const m1 = await metrics(pageApi)
  const kpiMap = Object.fromEntries(m1.kpis.map((k) => [k.label, k.value]))
  check(
    '关联「水面确认」与后端一致',
    kpiMap['水面确认'] === String(backendCounts.confirmed),
    `前端=${kpiMap['水面确认']} 后端=${backendCounts.confirmed}`,
  )
  check(
    '关联「水面待确认」与后端一致',
    kpiMap['水面待确认'] === String(backendCounts.pending),
    `前端=${kpiMap['水面待确认']} 后端=${backendCounts.pending}`,
  )
  check(
    '关联「水下关联簇」与后端一致',
    kpiMap['水下关联簇'] === String(uwClusters.length),
    `前端=${kpiMap['水下关联簇']} 后端=${uwClusters.length}`,
  )
  check(
    '关联模块有统一编号 chips',
    (await pageApi.locator('.ws-srcchips .ws-chip').count()) > 0,
    `chips=${await pageApi.locator('.ws-srcchips .ws-chip').count()}`,
  )

  /* ---- 4. 后端不可用 → 显式报错 ---- */
  console.log('\n【4】后端不可用时显式报错（不静默降级）')
  const ctxDown = await browser.newContext({ viewport: { width: 1920, height: 1080 } })
  const pageDown = await ctxDown.newPage()
  pageDown.on('pageerror', (e) => consoleErrors.push(`[down] ${String(e)}`))
  await pageDown.route('**/api/**', (route) => route.abort())
  await pageDown.goto(`${BASE}/#/screen`, { waitUntil: 'domcontentloaded', timeout: 60000 })
  await pageDown.waitForTimeout(5000)
  const mDown = await metrics(pageDown)
  check(
    '后端挂掉时显示「算法服务不可用」',
    mDown.errorText.includes('算法服务不可用'),
    mDown.errorText || `(空) textLen=${mDown.textLen}`,
  )
  check(
    '后端挂掉时不显示旧的目标列表（未静默降级）',
    mDown.targetRows === 0,
    `target-row=${mDown.targetRows}`,
  )
  await pageDown.screenshot({ path: `${OUT}/04-api-down.png` })
  await ctxDown.close()
  await ctxApi.close()

  // ---- 5. 控制台错误 ----
  console.log('\n【5】控制台')
  const realErrors = consoleErrors.filter(
    (e) => !e.includes('Failed to load resource') && !e.includes('net::ERR'),
  )
  check('无 JS 运行时错误', realErrors.length === 0, realErrors.slice(0, 3).join(' | '))
} catch (e) {
  check('脚本执行', false, String(e))
} finally {
  await browser.close()
}

const failed = results.filter((r) => !r.ok)
console.log('')
console.log('='.repeat(60))
console.log(`  结果：${results.length - failed.length}/${results.length} 通过`)
console.log('='.repeat(60))
if (failed.length) {
  for (const f of failed) console.log(`  ✗ ${f.name} —— ${f.detail}`)
  process.exit(1)
}
console.log('  阶段二端到端验证通过')
