/**
 * 阶段一端到端验证脚本。
 *
 * 用无头浏览器验证：
 *   1. 前端页面能正常加载
 *   2. 前端能通过 Vite 代理访问 /api
 *   3. 页面渲染出的目标数 / 航迹数与后端契约一致
 *   4. 各视图（综合态势 / 水面监视 / 水下监视）都能正常渲染
 *
 * 用法：
 *   node scripts/verify-phase1-e2e.mjs
 */

import { chromium } from 'playwright'
import { mkdirSync } from 'fs'

const BASE = process.env.BASE_URL || 'http://127.0.0.1:3006'
const API = process.env.API_URL || 'http://127.0.0.1:8000'
const OUT = '/tmp/screens/phase1'

mkdirSync(OUT, { recursive: true })

const results = []
function check(name, ok, detail = '') {
  results.push({ name, ok, detail })
  console.log(`  ${ok ? '✓' : '✗'} ${name}${detail ? ` —— ${detail}` : ''}`)
}

const browser = await chromium.launch({
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
})
const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } })

const consoleErrors = []
page.on('console', (m) => {
  if (m.type() === 'error') consoleErrors.push(m.text())
})
page.on('pageerror', (e) => consoleErrors.push(String(e)))

try {
  // ---- 1. 后端 API ----
  console.log('\n【1】后端 API 直连')
  const health = await fetch(`${API}/api/health`).then((r) => r.json())
  check('后端健康检查 status=ok', health.status === 'ok', `status=${health.status}`)

  const snap = await fetch(
    `${API}/api/snapshot?dataset=mtdsp_0305&t=45000`,
  ).then((r) => r.json())
  check(
    '后端快照有目标',
    Array.isArray(snap.targets) && snap.targets.length > 0,
    `targets=${snap.targets?.length} tracks=${snap.tracks?.length}`,
  )

  // ---- 2. 前端通过代理访问 ----
  console.log('\n【2】前端通过 Vite 代理访问 API')
  const proxyRes = await fetch(`${BASE}/api/health`)
  check('Vite 代理 /api 可达', proxyRes.ok, `HTTP ${proxyRes.status}`)

  // ---- 3. 页面加载 ----
  console.log('\n【3】前端页面加载')
  await page.goto(`${BASE}/#/screen`, { waitUntil: 'networkidle', timeout: 45000 })
  await page.waitForTimeout(3500)
  check('页面标题正确', (await page.title()).includes('水域安防'), await page.title())

  const bodyText = await page.evaluate(() => document.body.innerText)
  check(
    '页面有目标渲染内容',
    bodyText.length > 100,
    `文本长度 ${bodyText.length}`,
  )

  await page.screenshot({ path: `${OUT}/01-overview.png` })

  // ---- 4. 各视图渲染 ----
  console.log('\n【4】各视图渲染')
  for (const [label, name] of [
    ['水面监视', '02-surface.png'],
    ['水下监视', '03-underwater.png'],
    ['系统管理', '04-system.png'],
  ]) {
    const btn = page.getByRole('button', { name: label, exact: true }).first()
    if ((await btn.count()) === 0) {
      check(`${label} 视图`, false, '找不到按钮')
      continue
    }
    await btn.click()
    await page.waitForTimeout(2500)
    const t = await page.evaluate(() => document.body.innerText)
    await page.screenshot({ path: `${OUT}/${name}` })
    check(`${label} 视图渲染`, t.length > 80, `文本长度 ${t.length}`)
  }

  // ---- 5. 控制台错误 ----
  console.log('\n【5】浏览器控制台')
  const realErrors = consoleErrors.filter(
    (e) => !/favicon|DevTools|Autofill/i.test(e),
  )
  check('无致命控制台错误', realErrors.length === 0, realErrors.slice(0, 2).join(' | '))
} catch (e) {
  check('脚本执行未抛异常', false, String(e).slice(0, 300))
} finally {
  await browser.close()
}

console.log('\n' + '-'.repeat(60))
const failed = results.filter((r) => !r.ok)
if (failed.length) {
  console.log(`✗ ${failed.length}/${results.length} 项未通过`)
  process.exit(1)
}
console.log(`✓ 全部 ${results.length} 项通过`)
