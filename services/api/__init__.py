"""水域安防数字孪生平台 · 算法服务。

【一句话】
把后端算法产物（`target_standardization` / `sonar_pipeline`）
组装成前端大屏要的契约数据包。

【分层】
    routers/   HTTP 端点
    schemas/   契约的 Python 侧（Pydantic）
    adapters/  ★核心★ 后端产物 → 契约的转换器
    config.py  数据集注册表
    cache.py   bundle 缓存
"""

__version__ = "0.1.0"
