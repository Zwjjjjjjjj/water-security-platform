/**
 * 水面监视页截图验收脚本。
 *
 * 用途：在真实浏览器里打开页面、等待数据与三维场景就绪，截取实际画面。
 * 用法：node scripts/shot-surface.mjs [url] [out.png] [w] [h]
 */
import { chromium } from 'playwright'

const url = process.argv[2] || 'http://127.0.0.1:5173/#/screen'
const out = process.argv[3] || '/tmp/surface.png'
const W = Number(process.argv[4] || 1672)
const H = Number(process.argv[5] || 941)

const browser = await chromium.launch({
  args: ['--use-gl=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist'],
})
const page = await browser.newPage({ viewport: { width: W, height: H }, deviceScaleFactor: 1 })
const logs = []
page.on('console', (m) => logs.push(`[${m.type()}] ${m.text()}`))
page.on('pageerror', (e) => logs.push(`[pageerror] ${e.message}`))

await page.goto(url, { waitUntil: 'networkidle', timeout: 60000 })
// 切到水面监视
await page.evaluate(() => {
  const btn = [...document.querySelectorAll('header nav button')].find((b) => b.textContent?.includes('水面监视'))
  btn?.click()
})
await page.waitForTimeout(6000)
await page.screenshot({ path: out })

// 输出关键状态
const state = await page.evaluate(() => ({
  conn: document.querySelector('[data-conn-status]')?.textContent?.trim(),
  panels: [...document.querySelectorAll('[data-panel]')].map((p) => p.getAttribute('data-panel')),
  canvas: !!document.querySelector('canvas'),
  canvasSize: (() => {
    const c = document.querySelector('canvas')
    return c ? [c.width, c.height] : null
  })(),
}))
console.log(JSON.stringify(state, null, 2))
const errs = logs.filter((l) => /pageerror|error/i.test(l)).slice(0, 12)
console.log('ERRORS:', errs.length ? '\n' + errs.join('\n') : 'none')
await browser.close()
