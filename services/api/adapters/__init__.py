"""后端产物 → 前端契约的转换器。

**这一层是整个整合方案的核心。**

它解决的问题是：后端算法产物（CSV / JSONL / JSON 落盘文件）
与前端大屏消费的 JSON 结构之间存在四道鸿沟：

  1. **ID 体系不同** —— `radar:413203610` ↔ `R01`
  2. **坐标系表述不同** —— 后端只有 ENU，前端要 `view_u/view_v`
  3. **偏差修正** —— 光电坐标需绕站心旋转 +5.28° 才能与 AIS 对齐
  4. **统计口径不同** —— 「同名源跨目标点数之和」vs「按航迹点数」

四道鸿沟里任何一道没处理对，画面就会**静默地错**——不报错，只是显示错。
所以每个转换器都有对应的往返校验（`scripts/verify_contract_roundtrip.py`）。
"""

from .bias import (
    CALIBRATIONS,
    BiasCalibration,
    get_calibration,
    load_calibration_file,
    rotate_enu,
)
from .bundle_builder import (
    DatasetPaths,
    build_bundle,
    load_association,
    load_backend_tracks,
    load_frontend_meta,
)
from .coordinates import (
    clamp_uv,
    enu_to_image,
    enu_to_uv,
    image_to_enu,
    uv_to_enu,
)
from .id_map import IdMap, build_id_map

__all__ = [
    "CALIBRATIONS",
    "BiasCalibration",
    "DatasetPaths",
    "IdMap",
    "build_bundle",
    "build_id_map",
    "clamp_uv",
    "enu_to_image",
    "enu_to_uv",
    "get_calibration",
    "image_to_enu",
    "load_association",
    "load_calibration_file",
    "load_backend_tracks",
    "load_frontend_meta",
    "rotate_enu",
    "uv_to_enu",
]
