"""M7 告警模块。

【模块边界】
- `store.py` —— 持久化（告警记录 + 确认状态同文件、原子写、串行化）
- `engine.py` —— 规则判定（去重键、冷却期、持续超速、恢复后再触发）
- `service.py` —— 装配（加载配置、建存储、建引擎、提供全局单例）
- `router.py` —— HTTP 接口（列表 + 确认）

【为什么告警判定在服务端】
前端各自判定会出现「同一时刻不同浏览器看到不同告警」，
而且前端可能没连上 → 告警漏发。
服务端判定是唯一权威口径。
"""

from .engine import AlertEngine, AlertRule
from .service import alert_service
from .store import AlertRecord, AlertStore

__all__ = [
    "AlertEngine",
    "AlertRule",
    "AlertRecord",
    "AlertStore",
    "alert_service",
]
