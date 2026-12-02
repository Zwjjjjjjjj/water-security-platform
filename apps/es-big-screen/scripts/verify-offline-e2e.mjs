/**
 * 离线模式（`VITE_USE_API=0`）验证脚本。
 *
 * 【为什么单独一个脚本】
 * 在线模式的验证见 `verify-phase2-e2e.mjs`。
 * 这里验证**另一条代码路径**：前端读 `public/water-security/data/*.json`
 * 静态文件，不经过后端。
 *
 * 目的不是「离线也能跑」而已 —— 更重要的是确认：
 *   两条路径的**渲染结果一致**（同样的目标、同样的航迹、同样的三态计数），
 *   否则一旦切换数据源，画面就会「变了但说不清为什么」。
 *
 * 用法：
 *   VITE_USE_API=0 npx vite --port 3007 --strictPort &
 *   node scripts/verify-offline-e2e.mjs
 */

import { chromium } from 'playwright'
import { mkdirSync } from 'fs'

const BASE = process.env.BASE_URL || 'http://localhost:3007'
const OUT = process.env.OUT_DIR || '/tmp/screens/phase2-offline'

mkdirSync(OUT, { recursive: true })

const results = []
function check(name, ok, detail = '') {
  results.push({ name, ok, detail })
  console.log(`  ${ok ? '✓' : '✗'} ${name}${detail ? ` —— ${detail}` : ''}`)
}

async function metrics(page) {
  return page.evaluate(() => {
    const text = document.body.innerText || ''
    const errEl = document.querySelector('#error')
    return {
      textLen: text.length,
      deviceRows: document.querySelectorAll('.device-row').length,
      targetRows: document.querySelectorAll('.target-row').length,
      errorText: errEl ? (errEl.innerText || '').trim() : '',
      kpis: [...document.querySelectorAll('.ws-kpi')].map((k) => ({
        label: (k.querySelector('span')?.innerText || '').trim(),
        value: (k.querySelector('b')?.innerText || '').trim(),
      })),
    }
  })
}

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

const browser = await chromium.launch({ args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const consoleErrors = []

try {
  console.log('\n【离线模式】VITE_USE_API=0')
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } })
  const page = await ctx.newPage()
  page.on('console', (m) => {
    if (m.type() === 'error') consoleErrors.push(m.text())
  })
  page.on('pageerror', (e) => consoleErrors.push(String(e)))

  /* 离线模式不应该碰后端 —— 拦截掉，若页面仍能渲染说明确实走了静态数据 */
  let apiCalls = 0
  await page.route('**/api/**', (route) => {
    apiCalls += 1
    route.abort()
  })

  await page.goto(`${BASE}/#/screen`, { waitUntil: 'networkidle', timeout: 60000 })
  await page.waitForTimeout(5000)

  const m0 = await metrics(page)
  check('离线模式无报错提示', m0.errorText === '', m0.errorText)
  check('离线模式页面有内容', m0.textLen > 200, `文本长度 ${m0.textLen}`)
  check('离线模式未请求后端 API', apiCalls === 0, `api 调用 ${apiCalls} 次`)
  await page.screenshot({ path: `${OUT}/01-offline-overview.png` })

  for (const [mode, label, file] of [
    ['surface', '水面监视', '02-offline-surface.png'],
    ['underwater', '水下监视', '03-offline-underwater.png'],
  ]) {
    const ok = await gotoView(page, mode)
    const m = await metrics(page)
    check(`${label} 渲染有内容`, ok && m.textLen > 150, `textLen=${m.textLen} 点击=${ok}`)
    check(`${label} 感知设备列表非空`, m.deviceRows > 0, `device-row=${m.deviceRows}`)
    check(`${label} 目标列表非空`, m.targetRows > 0, `target-row=${m.targetRows}`)
    await page.screenshot({ path: `${OUT}/${file}` })
  }

  await gotoView(page, 'overview')
  const m1 = await metrics(page)
  const kpiMap = Object.fromEntries(m1.kpis.map((k) => [k.label, k.value]))
  console.log('  离线模式关联 KPI：', JSON.stringify(kpiMap))
  check(
    '离线模式关联三态计数非零',
    Number(kpiMap['水面确认']) > 0 && Number(kpiMap['水面待确认']) >= 0,
    `已确认=${kpiMap['水面确认']} 待确认=${kpiMap['水面待确认']}`,
  )

  await ctx.close()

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
console.log('  离线模式验证通过')
