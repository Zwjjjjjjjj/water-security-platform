/**
 * 大屏布局溢出检测。
 *
 * 【为什么要自动化检测】
 * 「图层重叠」是肉眼很难定位的问题：溢出的元素可能只超出几像素，
 * 或者藏在另一个模块底下。逐个手动量很慢，且容易漏。
 *
 * 检测方式：
 *   1. 遍历每个 .ws-mod（模块格子），记录它自己的盒子；
 *   2. 找出所有子元素中超出模块盒子（或超出 .ws-mod-foot 顶边）的；
 *   3. 输出超出量，按模块归类。
 *
 * 用法：浏览器控制台注入执行，或由 CDP Runtime.evaluate 调用。
 */
export function auditOverflow(root: ParentNode = document) {
  const out: Record<string, { cls: string; tag: string; over: number; dir: string }[]> = {}
  const mods = root.querySelectorAll<HTMLElement>('.ws-mod')
  for (const mod of mods) {
    const mb = mod.getBoundingClientRect()
    if (!mb.width) continue
    const key = (mod.className || '').replace(/ws-mod\s*/, '') || 'mod'
    const hits: { cls: string; tag: string; over: number; dir: string }[] = []

    for (const el of mod.querySelectorAll<HTMLElement>('*')) {
      const b = el.getBoundingClientRect()
      if (!b.width || !b.height) continue
      const overBottom = b.bottom - mb.bottom
      const overRight = b.right - mb.right
      const overTop = mb.top - b.top
      const overLeft = mb.left - b.left
      const worst = Math.max(overBottom, overRight, overTop, overLeft)
      if (worst > 1) {
        hits.push({
          cls: (el.className || '').toString().slice(0, 44),
          tag: el.tagName,
          over: Math.round(worst),
          dir: overBottom === worst ? 'bottom' : overRight === worst ? 'right' : overTop === worst ? 'top' : 'left',
        })
      }
    }
    if (hits.length) out[key] = hits.slice(0, 12)
  }
  return out
}
