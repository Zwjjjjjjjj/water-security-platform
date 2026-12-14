"""FastAPI 应用入口。

【为什么 API 层薄、薄、薄】
所有算法都在后端的 `target_standardization` / `sonar_pipeline` 里，
这一层只做三件事：
  1. **协议转换** —— HTTP/WS ↔ 内部调用
  2. **契约校验** —— 出参经 Pydantic 校验，坏数据不发到前端
  3. **组装** —— 把后端产物组装成前端要的 bundle

**绝不在这一层做算法** —— 一旦在这里出现代价计算/门限判定，
就又回到了「两套算法」的老问题。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from .adapters.bundle_builder import build_bundle
from .config import registry
from .routers import quality, snapshot, system
from .stream import stream_manager
from .stream.router import router as stream_router
from .alerts.router import router as alerts_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("water-security-api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动 / 关闭钩子。"""
    datasets = registry.list()
    logger.info("数据集注册表：%d 个", len(datasets))
    for d in datasets:
        logger.info(
            "  · %s  domain=%s  可用=%s  已验证=%s",
            d.name,
            d.domain,
            d.available,
            d.verified,
        )
    default = registry.default()
    if not default:
        logger.warning(
            "未发现任何已生成的后端产物 —— "
            "API 将返回 503。前端应显示「算法服务不可用」。"
        )
    else:
        logger.info("默认数据集：%s", default)

    # ---------------------------------------------------------------------
    # 预热（阶段二）
    # ---------------------------------------------------------------------
    #
    # 【为什么需要预热】
    # 水下 N 元关联的簇搜索要遍历三声纳两两代价，约 15~20 s。
    # 若等到前端第一次请求才现算，前端会**卡在「加载中」20 秒**，
    # 看起来像服务挂了。
    #
    # 关联结论与回放时刻无关（离线批处理），
    # 所以启动时算一次、缓存起来，之后所有请求都是毫秒级。
    #
    # 【为什么不阻塞启动】
    # 预热跑在后台线程里 —— 服务**立刻**可以接收请求，
    # 只是前几十秒内水下簇还是空的。
    # 前端拿到空簇会明确显示「水下无关联结果」，
    # 而不是卡住或显示假数据。
    #
    # 【预热失败不阻断启动】
    # 水下引擎依赖缺失不该让整个 API 起不来。
    threading.Thread(
        target=_warmup,
        args=(default,),
        name="bundle-warmup",
        daemon=True,
    ).start()

    # ---------------------------------------------------------------------
    # 流式回放（M5/M8）
    # ---------------------------------------------------------------------
    #
    # 【为什么流式回放要等预热完成再启动】
    # 回放源的建立需要 `build_bundle()` 的产物。
    # 若两者并发，冷路径的 1.5 s 组装会做两遍（浪费），且
    # 可能让流式线程拿到**半成品**。
    # 所以这里等预热线程结束再准备流式源。
    #
    # 【为什么 bind_loop 必须在这里做】
    # 发布器要把消息投递到 `asyncio.Queue`，
    # 而 Queue 只能在 event loop 线程里操作。
    # `bind_loop` 在启动时绑一次，之后观测线程（普通线程）
    # 就能通过 `call_soon_threadsafe` 跨线程投递。
    import asyncio

    stream_manager.bind_loop(asyncio.get_running_loop())

    if default:
        threading.Thread(
            target=_start_stream,
            args=(default,),
            name="stream-bootstrap",
            daemon=True,
        ).start()

    yield
    # ---------------------------------------------------------------------
    # 关闭
    # ---------------------------------------------------------------------
    #
    # 【为什么要 flush 告警】
    # `last_seen_ms` 这类批量写是节流的（默认 2 s 一次）。
    # 停机时若不 flush，最后几秒的更新会丢。
    # 告警的**触发**和**确认**是即时落盘的（关键写），不会丢 ——
    # 但心跳信息值得补上。
    try:
        from .alerts.service import alert_service

        if alert_service.flush():
            logger.info("告警数据已落盘")
    except Exception as exc:  # pragma: no cover
        logger.warning("告警落盘失败（已忽略）：%s", exc)

    logger.info("服务已关闭")


def _start_stream(dataset: str) -> None:
    """准备回放源并启动流式回放（后台线程）。"""
    import asyncio

    from .stream import stream_manager

    loop = stream_manager._loop
    speedup = float(os.environ.get("WATER_STREAM_SPEEDUP", "10"))

    async def _prepare() -> None:
        try:
            await stream_manager.prepare_source(dataset, speedup=speedup)
            stream_manager.start(dataset, speedup=speedup)
        except Exception as exc:  # pragma: no cover
            logger.warning("流式回放启动失败（不影响 REST 功能）：%s", exc)

    if loop is None or not loop.is_running():
        logger.warning("event loop 未就绪，流式回放未启动")
        return
    asyncio.run_coroutine_threadsafe(_prepare(), loop)


def _warmup(dataset: Optional[str]) -> None:
    """预热 bundle 组装（含水下 N 元关联）。"""
    if not dataset:
        return
    t0 = time.time()
    try:
        bundle = build_bundle(registry.paths(dataset), 45000)
        uw = (bundle.get("association") or {}).get("underwater") or {}
        logger.info(
            "预热完成（%.1f s）：tracks=%d fused=%d 水下簇=%d",
            time.time() - t0,
            len(bundle.get("tracks") or []),
            len(bundle.get("fused") or []),
            len(uw.get("clusters") or []),
        )
    except Exception as exc:  # pragma: no cover - 预热失败不阻断启动
        logger.warning("预热失败（不影响服务启动）：%s", exc)


app = FastAPI(
    title="水域安防数字孪生平台 · 算法服务",
    description=(
        "后端算法产物的统一服务层。\n\n"
        "**核心原则**：算法全部在后端跑，"
        "本服务只做协议转换、契约校验与数据组装，"
        "绝不在此实现任何代价计算或门限判定。\n\n"
        "数据契约见 `contracts/scenario_bundle.schema.json`。"
    ),
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)

# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------
#
# 【为什么开发期要放开】
# 前端 Vite 跑在 3006 端口，API 在 8000，跨端口即跨域。
# 生产期由 nginx 反代 /api（同源），此时 CORS 不再需要 ——
# 但保留宽松配置不影响（同源请求不受 CORS 约束）。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# gzip
# ---------------------------------------------------------------------------
#
# 【为什么必须开】
# bundle 的 JSON 体积约 6.3 MB（19,712 个样本点 × 20 个字段），
# 但它**极度冗余** —— 相邻样本的字段名大量重复，
# gzip 能压到 **611 KB**（压缩率 90.4%）。
#
# 这个开销本来是每次回放请求都要付的：
# 前端切一个时间轴刻度 → 请求 6.3 MB → 传 6.3 MB。
# 开了 gzip 后传 611 KB，**慢十倍的链路也够用**。
#
# 【为什么中间件最小压缩级别选 6】
# GZipMiddleware 默认 `compresslevel=9`，对 6.3 MB 的响应体
# 比 level 6 慢 3~4 倍，而压缩率只差 3%。
# 回放是高频请求，用 level 6 换吞吐更划算。
#
# 【最小阈值为什么是 1024】
# 小于 1 KB 的响应（健康检查等）压缩收益抵不上 CPU 开销。
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
app.include_router(system.router, prefix="/api")
app.include_router(snapshot.router, prefix="/api")
app.include_router(quality.router, prefix="/api")
app.include_router(stream_router, prefix="/api")
app.include_router(alerts_router, prefix="/api")


@app.get("/", include_in_schema=False)
async def root() -> Dict[str, Any]:
    """根路径 —— 给个明确指引，避免 404 让人摸不着头脑。"""
    return {
        "service": "水域安防数字孪生平台 · 算法服务",
        "docs": "/api/docs",
        "health": "/api/health",
        "datasets": "/api/datasets",
        "snapshot": "/api/snapshot?dataset=mtdsp_0305&t=45000",
    }
