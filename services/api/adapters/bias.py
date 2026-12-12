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

  · 雷达 radar —— **补偿 −2.4°**
      偏差**不是严格常量**：03-05 包 −2.038°（σ=0.170°）、
      03-12 包 −1.259°（σ=2.002°），跨数据集极差 0.779° **超过 0.5° 判据**。
      所以「不能宣称它是一个跨数据集的精确常量」，
      但**不等于应该设成 0**。

      独立复核（`scripts/verify_radar_bias_independent.py`，
      绕开关联模块、从原始航迹 CSV 直接复算，过滤口径与
      `associate.py` 一致 —— 剔除 `ais_associated` 快照拷贝）：

          radar:413203610 ↔ ais:413203610 中位残差
            −2.400° →  25.0 m   ← 最优
            −2.038° →  34.5 m
            −1.259° →  82.8 m
             0.000° → 166.1 m   ← 已被证伪

      物理来源：`radar_cutdata_adapter.py` 第 8 条已核验 ——
      CDT 极坐标参考点比 AIS 极坐标参考点偏东约 159 m，
      3.9 km 处对应约 2.4° 方位差。**是几何推出来的，不是拟合的。**

  · AIS —— 不补偿（无自身方位零点偏差）

【不补偿的后果有多大（实测）】
  · 光电不补偿：与 AIS 残差从 ~7.9 m 涨到 **~351 m** → 关联崩掉
  · 雷达用 0.0（而非 −2.4）：引入 **~141 m** 系统误差
    → 雷达-AIS 关联从 confirmed 滑到 unlinked

【两层口径必须一致 —— 本文件是唯一真值源】
  关联层（`target_standardization/association/calibration.py`）
  与展示层（本文件）都从这里读同一份 `calibration.json`。

  曾出过的问题：关联层用 `associate.py` 的模块常量（optical 5.5 / radar −2.4），
  展示层用本文件（optical 5.28 / radar 0.0）——
  两套值让「前端画的坐标」和「前端显示的残差」不在同一坐标系，
  界面上会出现「残差 27 m，但航迹对比图上两条线差了 150 m」。

  教训：**「不确定」不能编码成「0」**——
  0.0 是一个会被证伪的具体值，不是「未知」。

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


#: 未标定数据集的兜底
#:
#: 【为什么兜底不是「全部不补偿」】
#: 早期版本兜底是全 0.0，理由是「未标定数据集宁可漏判也不误判」。
#: 但实测证明 **0.0 不是一个中性值**，而是一个**被证伪的具体值**：
#:
#:   radar:413203610 ↔ ais:413203610 的中位残差
#:     radar_bias = 0.0°  → 166.1 m
#:     radar_bias = −2.4° →  25.0 m
#:
#: 「不确定」不能编码成「没有偏差」——
#: 那等于宣称雷达航迹无需补偿，代价是引入 ~140 m 系统误差。
#:
#: 【为什么兜底取 −2.4° 而不是别的值】
#: −2.4° 是**跨数据集实测最优的公共值**：
#:   · 03-05 包 −2.404°±0.200°（稳定）
#:   · 03-12 包 −1.259°（σ=2.002°，非严格常量但同号同量级）
#:   · 物理来源明确：CDT 极坐标参考点比 AIS 参考点偏东 ~159m，
#:     3.9km 处对应 ~2.4° 方位差（radar_cutdata_adapter.py 第 8 条）
#:   · 0.0° 是**已被证伪**的对照组，不是「未知」
#:
#: 光电 5.28° 同理：03-05 +5.681°、03-12 +5.439°，跨数据集极差 0.24°，
#: 属设备级常量，可全局补偿。
#:
#: 【与算法层的一致性】
#: 算法层 `target_standardization/association/calibration.py` 的
#: `FALLBACK_BIAS_DEG` 用的也是同一组值 —— 两层兜底必须一致，
#: 否则又会出现「关联层与展示层各用各的」的老问题。
DEFAULT_CALIBRATION = BiasCalibration(
    dataset="__default__",
    bias_deg={"optical": 5.28, "radar": -2.4, "ais": 0.0, "sonar": 0.0},
    evidence={
        "*": "未标定数据集，使用跨数据集实测最优公共值（optical 5.28° / radar −2.4°）",
    },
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
