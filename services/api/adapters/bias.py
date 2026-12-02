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
from typing import Dict, List, Optional

# ---------------------------------------------------------------------------
# 标定表 —— 从落盘文件读取
# ---------------------------------------------------------------------------
#
# 【阶段二的变化】
# 标定不再写死在代码里，而是落在两个位置：
#   · `config/datasets/{dataset}/calibration.json` —— **版本化的真值源**（入库）
#   · `artifacts/{dataset}/calibration.json`      —— **运行时副本**（可被标定脚本覆写）
#
# 读取优先级：artifacts（运行时，可重标定） → config（版本化真值） → 保守兜底。
# 这样「重新标定」不需要改代码，而仓库里始终有一份可追溯的真值。


@dataclass
class BiasCalibration:
    """单个数据集的偏差标定。"""

    dataset: str
    #: 传感器类型 → 偏差角（度）。未列出的传感器不补偿。
    bias_deg: Dict[str, float] = field(default_factory=dict)
    #: 每个源的补偿依据（用于审计，不参与计算）
    evidence: Dict[str, str] = field(default_factory=dict)
    #: 时基（epoch 秒）—— 数据集内相对毫秒的换算原点
    time_base_epoch_s: float = 0.0
    #: 标定来源文件路径（审计用）
    source: str = "builtin"

    def bias_for(self, sensor: str) -> float:
        return float(self.bias_deg.get(sensor, 0.0))


#: 仓库根目录（services/api/adapters/bias.py → 上溯三级）
ROOT = Path(__file__).resolve().parents[3]

#: 版本化标定真值目录
CONFIG_CALIB_DIR = ROOT / "config" / "datasets"

#: 运行时标定副本目录
ARTIFACT_CALIB_DIR = ROOT / "artifacts"


def _calib_candidates(dataset: str) -> List[Path]:
    """标定文件的查找顺序（前者优先）。"""
    return [
        ARTIFACT_CALIB_DIR / dataset / "calibration.json",
        CONFIG_CALIB_DIR / dataset / "calibration.json",
    ]


def load_calibration_file(path: Path) -> BiasCalibration:
    """从 `calibration.json` 读标定。

    文件格式：
    ```json
    {
      "dataset": "mtdsp_0305",
      "time_base_epoch_s": 1741170938.0,
      "bias_deg": { "optical": 5.28, "radar": 0.0, "ais": 0.0 },
      "evidence": { "optical": "...", "radar": "..." }
    }
    ```
    """
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    return BiasCalibration(
        dataset=data.get("dataset", "unknown"),
        bias_deg={k: float(v) for k, v in (data.get("bias_deg") or {}).items()},
        evidence=dict(data.get("evidence") or {}),
        time_base_epoch_s=float(data.get("time_base_epoch_s") or 0.0),
        source=str(p),
    )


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
    bias_deg={"optical": 0.0, "radar": 0.0, "ais": 0.0, "sonar": 0.0},
    evidence={"*": "未标定数据集，默认不做方位补偿（保守策略）"},
    source="builtin-default",
)


#: 已加载标定的缓存（按数据集）
_CALIBRATION_CACHE: Dict[str, BiasCalibration] = {}


def get_calibration(dataset: str, *, refresh: bool = False) -> BiasCalibration:
    """取某数据集的标定；未标定则返回保守兜底。

    【读取顺序】
      1. `artifacts/{dataset}/calibration.json` —— 运行时副本（重新标定后覆写）
      2. `config/datasets/{dataset}/calibration.json` —— 版本化真值
      3. 保守兜底（全部不补偿）

    缓存只缓存「成功读到文件」的结果；兜底不缓存，
    这样运行期生成标定文件后无需重启服务。
    """
    if not refresh and dataset in _CALIBRATION_CACHE:
        return _CALIBRATION_CACHE[dataset]

    for path in _calib_candidates(dataset):
        if not path.exists():
            continue
        try:
            calib = load_calibration_file(path)
        except (json.JSONDecodeError, OSError, ValueError):
            continue
        _CALIBRATION_CACHE[dataset] = calib
        return calib

    return DEFAULT_CALIBRATION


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
