"""偏差标定 —— 按数据集标定，绝不写死全局常量。

【背景：哪些源该做方位零点偏差补偿】

后端 `target_standardization/association/associate.py` 在评分前会把航迹
绕站心旋转，扣除设备级的方位零点偏差（`_rotated_points`）。
转换器**必须做同样的事**，否则坐标对不上。

但**哪些源该补偿，各不相同** —— 这是实测标定出来的结论：

  · 光电 optical —— 要补偿
      偏差**恒定**：03-05 包 Δaz=+5.681°、03-12 包 Δaz=+5.439°，
      跨数据集极差仅 0.2417° ⇒ 设备级常量零点偏差，可标定后全局补偿。
      证据：`configs/alignment/alignment_site_yantai_optical.json`

  · 雷达 radar —— **不补偿**
      偏差**不是严格常量**：03-05 包 -2.038°（σ=0.170°）、
      03-12 包 -1.259°（σ=2.002°），跨数据集极差 0.779° **超过 0.5° 判据**，
      含随条件变化的成分（疑似目标运动/配对时序误差）。
      配置原文：「全局补偿须留出该量级裕量」。

  · AIS —— 不补偿（无自身方位零点偏差）

【不补偿的后果有多大（实测）】
  · 光电不补偿：与 AIS 残差从 ~14.9 m 涨到 **351 m** → 关联崩掉
  · 雷达补偿：引入 **188 m** 系统误差 → 雷达-AIS 关联从 confirmed 滑到 unlinked

【旋转公式 —— 与后端完全一致】

后端 `associate.py::_rotated_points` 的约定：

    bias_deg = 实测方位 − 真值方位
    bearing_corrected = bearing_measured − bias
    恰等于 ENU 平面数学逆时针旋转 +bias 度（03-05/03-12 实测闭合）

    x' = e*cos(a) - n*sin(a)
    y' = e*sin(a) + n*cos(a)
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

# ---------------------------------------------------------------------------
# 标定表（阶段二应改为从 artifacts/{dataset}/calibration.json 读取）
# ---------------------------------------------------------------------------


@dataclass
class BiasCalibration:
    """单个数据集的偏差标定。"""

    dataset: str
    #: 传感器类型 → 偏差角（度）。未列出的传感器不补偿。
    bias_deg: Dict[str, float] = field(default_factory=dict)
    #: 每个源的补偿依据（用于审计，不参与计算）
    evidence: Dict[str, str] = field(default_factory=dict)

    def bias_for(self, sensor: str) -> float:
        return float(self.bias_deg.get(sensor, 0.0))


#: mtdsp_0305（03-05 包）的实测标定
#:
#: 光电 +5.28° 证据（`configs/mtdsp_optical.json`）：
#:   「03-05 包光电中心点方位 13.30° vs 该目标 AIS 极坐标 8.017°，差 +5.28°」
#: 实测残差：旋转 5.28° → 0.0043 m；5.5° → 14.89 m；5.68° → 27.07 m。
#:
#: 雷达 0° 证据（`configs/alignment/alignment_site_yantai_optical.json`）：
#:   「03-05 包 -2.038°、03-12 包 -1.259°，跨数据集极差 0.779°
#:     超过 0.5° 判据，说明不是严格常量」
#: 实测残差：旋转 0° → 0.0039 m；旋转 -2.4° → 187.88 m。
CALIBRATIONS: Dict[str, BiasCalibration] = {
    "mtdsp_0305": BiasCalibration(
        dataset="mtdsp_0305",
        bias_deg={"optical": 5.28, "radar": 0.0, "ais": 0.0},
        evidence={
            "optical": (
                "恒定设备级方位零点偏差（03-05 +5.681°、03-12 +5.439°，"
                "跨数据集极差 0.2417° < 0.5° 判据）→ 可全局补偿；"
                "本数据集实测 +5.28°"
            ),
            "radar": (
                "偏差非恒定（03-05 -2.038°、03-12 -1.259°，极差 0.779° > 0.5° 判据）"
                "→ 不可全局补偿"
            ),
            "ais": "无自身方位零点偏差",
        },
    ),
}

#: 未标定数据集的兜底：全部不补偿
#:
#: 【为什么兜底是「不补偿」而不是「用默认值 5.5°/-2.4°」】
#: 后端 associate.py 的默认值（OPTICAL_BIAS_DEG=5.5 / RADAR_BIAS_DEG=-2.4）
#: 是**跨数据集的粗略近似**。对未标定数据集盲目套用会引入
#: 光电 ~15 m、雷达 ~188 m 的系统误差。
#: 不补偿的代价是「光电关联可能漏判」，
#: 而超差补偿的代价是「雷达关联被误判为不通过」—— 后者更糟。
DEFAULT_CALIBRATION = BiasCalibration(
    dataset="__default__",
    bias_deg={"optical": 0.0, "radar": 0.0, "ais": 0.0},
    evidence={"*": "未标定数据集，默认不做方位补偿（保守策略）"},
)


def get_calibration(dataset: str) -> BiasCalibration:
    """取某数据集的标定；未标定则返回保守兜底。"""
    return CALIBRATIONS.get(dataset, DEFAULT_CALIBRATION)


def rotate_enu(east: float, north: float, bias_deg: float) -> tuple[float, float]:
    """ENU 绕站心（原点）逆时针旋转 `bias_deg` 度。

    公式与后端 `associate.py::_rotated_points` **完全一致**。
    """
    if not bias_deg:
        return east, north
    ang = math.radians(bias_deg)
    cos_a, sin_a = math.cos(ang), math.sin(ang)
    return (
        east * cos_a - north * sin_a,
        east * sin_a + north * cos_a,
    )


def load_calibration_file(path: Path) -> BiasCalibration:
    """从 `calibration.json` 读标定（阶段二接入）。

    文件格式：
    ```json
    {
      "dataset": "mtdsp_0305",
      "bias_deg": { "optical": 5.28, "radar": 0.0, "ais": 0.0 },
      "evidence": { "optical": "...", "radar": "..." }
    }
    ```
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return BiasCalibration(
        dataset=data.get("dataset", "unknown"),
        bias_deg={k: float(v) for k, v in (data.get("bias_deg") or {}).items()},
        evidence=dict(data.get("evidence") or {}),
    )
