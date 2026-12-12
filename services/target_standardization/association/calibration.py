"""关联层的标定入口 —— 统一读 `calibration.json`，不再用模块常量。

【为什么需要这一层】
系统里有**两处**做方位零点偏差修正，它们曾各用各的值：

  · 关联层 `associate.py`      —— 用模块常量 optical=5.5° / radar=−2.4°
  · 展示层 `bundle_builder.py` —— 用标定文件 optical=5.28° / radar=0.0°

结果是前端同时看到「展示口径的坐标」和「关联口径的残差」，
两者不在同一坐标系里 —— 界面显示「残差 27 m」，
但航迹对比图上两条线差了 150 m 以上。

本模块让**所有**入口都从同一份标定文件取参数，
从根上消除口径漂移的可能。

【标定文件的优先级】
`artifacts/{dataset}/calibration.json`（运行时副本，可重新标定覆写）
  → `config/datasets/{dataset}/calibration.json`（版本化真值，入库）
  → 兜底（见 `FALLBACK_BIAS_DEG`）

【为什么兜底不是 0.0】
历史上「不可全局补偿」被编码成了 `radar: 0.0`。
但 0.0 不是一个「未知」—— 它是一个**被实测证伪的具体值**：
radar:413203610 ↔ ais:413203610 的中位残差
  · radar_bias = 0.0°  → 166.1 m
  · radar_bias = −2.4° →  25.0 m
把「不确定」写成「没有偏差」，等于宣称雷达航迹无需补偿，
代价是引入 ~140 m 系统误差。

【取值依据】
实测（`scripts/verify_radar_bias_independent.py`，绕开本模块、
直接从原始航迹 CSV 复算，过滤口径与 `associate.py` 一致）：

| 配对 | −2.4° | −2.038° | −1.259° | 0.0° |
|---|---|---|---|---|
| radar:413203610 ↔ ais:413203610 | **25.0 m** | 34.5 m | 82.8 m | 166.1 m |

| 配对 | 5.0° | **5.28°** | 5.44° | 5.5° | 5.681° |
|---|---|---|---|---|---|
| optical:optical_det_1@TV ↔ ais:413203610 | 21.2 m | **7.9 m** | 12.7 m | 16.1 m | 27.5 m |
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger("water-security.association.calibration")

#: 仓库根目录（services/target_standardization/association/calibration.py → 上溯三级）
ROOT = Path(__file__).resolve().parents[3]

#: 版本化标定真值目录
CONFIG_CALIB_DIR = ROOT / "config" / "datasets"

#: 运行时标定副本目录
ARTIFACT_CALIB_DIR = ROOT / "artifacts"


@dataclass
class BiasCalibration:
    """某个数据集的方位零点偏差标定。"""

    dataset: str
    #: 传感器类型 → 偏差角（度）。未列出的传感器不补偿。
    bias_deg: Dict[str, float] = field(default_factory=dict)
    #: 每个源的补偿依据（审计用，不参与计算）
    evidence: Dict[str, str] = field(default_factory=dict)
    #: 时基（epoch 秒）
    time_base_epoch_s: float = 0.0
    #: 标定来源文件路径（审计用）
    source: str = "builtin"

    def bias_for(self, sensor: str) -> float:
        return float(self.bias_deg.get(sensor, 0.0))


#: 兜底标定 —— 取实测最优值
#:
#: 【为什么不是「全部不补偿」】
#: 早期版本兜底是全 0.0，理由是「未标定数据集宁可漏判也不误判」。
#: 但实测证明 radar=0.0 不是「中性值」，而是一个**有 166 m 系统误差的具体值** ——
#: 它比 −2.4° 差得多。全 0.0 的兜底等于「所有源都不补偿」，
#: 光电会因此从 ~8 m 涨到 ~351 m，关联直接崩掉。
#:
#: 所以兜底取**跨数据集实测最优的公共值**：
#:   · optical 5.28° —— 03-05/03-12 实测 5.44~5.68°，跨数据集极差 0.24°，
#:     属设备级常量，可全局补偿
#:   · radar −2.4°  —— 03-05 稳定 −2.404°±0.200°；03-12 −1.259°（σ=2.002°）
#:     非严格常量，但 −2.4° 明显优于 0.0°
FALLBACK_BIAS_DEG = {"optical": 5.28, "radar": -2.4, "ais": 0.0, "sonar": 0.0}

FALLBACK = BiasCalibration(
    dataset="__fallback__",
    bias_deg=dict(FALLBACK_BIAS_DEG),
    evidence={"*": "未找到标定文件，使用跨数据集实测最优公共值"},
    source="builtin-fallback",
)

#: 缓存（按数据集）
_CACHE: Dict[str, BiasCalibration] = {}


def _candidates(dataset: str) -> List[Path]:
    """标定文件查找顺序（前者优先）。"""
    return [
        ARTIFACT_CALIB_DIR / dataset / "calibration.json",
        CONFIG_CALIB_DIR / dataset / "calibration.json",
    ]


def load_calibration_file(path: Path) -> BiasCalibration:
    """从 `calibration.json` 读标定。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return BiasCalibration(
        dataset=data.get("dataset", "unknown"),
        bias_deg={k: float(v) for k, v in (data.get("bias_deg") or {}).items()},
        evidence=dict(data.get("evidence") or {}),
        time_base_epoch_s=float(data.get("time_base_epoch_s") or 0.0),
        source=str(path),
    )


def get_calibration(dataset: str, *, refresh: bool = False) -> BiasCalibration:
    """取某数据集的标定；读不到则返回兜底。

    缓存只缓存「成功读到文件」的结果；兜底不缓存，
    这样运行期生成标定文件后无需重启进程。
    """
    if not refresh and dataset in _CACHE:
        return _CACHE[dataset]

    for path in _candidates(dataset):
        if not path.exists():
            continue
        try:
            calib = load_calibration_file(path)
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            logger.warning("标定文件读取失败（已跳过）：%s —— %s", path, exc)
            continue
        _CACHE[dataset] = calib
        logger.info(
            "关联层标定已加载：dataset=%s optical=%.3f° radar=%.3f° 来源=%s",
            dataset,
            calib.bias_for("optical"),
            calib.bias_for("radar"),
            calib.source,
        )
        return calib

    return FALLBACK


def bias_pair(dataset: str) -> tuple[float, float]:
    """取 (optical_bias_deg, radar_bias_deg)。

    供 `run_associate.py` / `multisensor_system.py` 的入口使用，
    保证**关联层与展示层用的是同一套值**。
    """
    calib = get_calibration(dataset)
    return calib.bias_for("optical"), calib.bias_for("radar")


def resolve_dataset_name(explicit: Optional[str] = None) -> str:
    """推断当前数据集名。

    优先用显式参数；否则读 `config/datasets/` 下唯一的数据集目录；
    再否则用环境变量 `WATER_DATASET`。
    """
    if explicit:
        return explicit
    env = os.environ.get("WATER_DATASET")
    if env:
        return env
    if CONFIG_CALIB_DIR.exists():
        dirs = sorted(p.name for p in CONFIG_CALIB_DIR.iterdir() if p.is_dir())
        if len(dirs) == 1:
            return dirs[0]
        if dirs:
            return dirs[0]
    return "mtdsp_0305"
