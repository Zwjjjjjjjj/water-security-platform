import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'
import { writeFileSync, mkdirSync } from 'fs'

const pathResolve = (dir: string): string => {
  return resolve(__dirname, '.', dir)
}

/**
 * 开发期截图落地中间件（仅 dev 生效）。
 *
 * 用途：把浏览器 canvas 的截图（dataURL）POST 回本地磁盘，
 * 便于在远程/无头浏览器环境里做视觉核验。
 * 生产构建不会加载本插件 —— `apply: 'serve'` 保证只在 dev server 生效。
 */
function screenshotSink() {
  return {
    name: 'ws-screenshot-sink',
    apply: 'serve' as const,
    configureServer(server: any) {
      server.middlewares.use('/__shot', (req: any, res: any) => {
        if (req.method !== 'POST') {
          res.statusCode = 405
          res.end('POST only')
          return
        }
        let body = ''
        req.on('data', (c: Buffer) => (body += c))
        req.on('end', () => {
          try {
            const { name = 'shot.jpg', b64 = '' } = JSON.parse(body)
            const outDir = resolve(__dirname, '.dev-shots')
            mkdirSync(outDir, { recursive: true })
            const buf = Buffer.from(b64, 'base64')
            writeFileSync(resolve(outDir, name), buf)
            res.setHeader('Content-Type', 'text/plain')
            res.end(`ok ${buf.length}`)
          } catch (e: any) {
            res.statusCode = 500
            res.end(String(e))
          }
        })
      })

    },
  }
}
export default defineConfig(({ mode }) => {
  return {
    plugins: [vue(), screenshotSink()],
    base: mode === 'production' ? '/es-big-screen' : '',
    resolve: {
      alias: {
        '@': pathResolve('src'),
      },
    },
    server: {
      port: 3006,
      /**
       * 算法服务代理（开发期）。
       *
       * 【为什么要代理而不是前端直连 8000】
       * 直连会引入跨域，且生产环境由 nginx 反代 `/api`（同源）。
       * 开发期用同样的路径形态，前端代码里只写 `/api/xxx`，
       * 生产环境零改动 —— 避免「开发能用、上线就挂」。
       *
       * 【代理目标】
       * - `API_TARGET` 环境变量可覆盖（英博云上 API 可能不在本机）
       * - 默认 `http://127.0.0.1:8000`
       */
      proxy: {
        '/api': {
          target: process.env.API_TARGET || 'http://127.0.0.1:8000',
          changeOrigin: true,
          /**
           * 【WebSocket 必须开】
           * Vite 的 http-proxy 默认**不代理 WebSocket 升级**。
           * 少了这一行，HTTP 请求正常，但 WS 握手会静默失败 ——
           * 现象是「前端连上了但收不到任何消息」，
           * 很容易误判成后端没推数据。
           */
          ws: true,
        },
      },
    },
  }
})
