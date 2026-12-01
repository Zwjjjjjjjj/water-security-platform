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
from contextlib import asynccontextmanager
from typing import Any, Dict

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import registry
from .routers import snapshot, system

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
    yield
    logger.info("服务已关闭")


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
# 路由
# ---------------------------------------------------------------------------
app.include_router(system.router, prefix="/api")
app.include_router(snapshot.router, prefix="/api")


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
