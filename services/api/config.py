"""数据集注册表 —— 哪些数据集可用、产物在哪。

【设计：自动发现 + 显式注册】
自动发现让新增数据集不需要改代码；
显式注册表让「哪些是**已验证**的」有据可查 —— 界面上要能标注数据可信度。

【阶段一范围】
只支持水面域（`target_standardization` 产物）。
水下域（`sonar_pipeline`）因坐标系未解出（`glf_sensor.enu_valid=False`），
在阶段一保持关闭 —— 界面标注「水下为仿真演示数据」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .adapters.bundle_builder import DatasetPaths

#: 仓库根目录（services/api/config.py → 上溯两级）
ROOT = Path(__file__).resolve().parents[2]


@dataclass
class DatasetInfo:
    """一个数据集的注册信息。"""

    name: str
    domain: str = "surface"
    label: str = ""
    description: str = ""
    #: 产物是否已生成且可读
    available: bool = False
    #: 是否经过往返校验（界面可标注「已验证」）
    verified: bool = False
    #: 覆盖的关联域
    domains: List[str] = field(default_factory=list)
    #: 数据模式
    data_mode: str = "field"
    #: 备注（如「水下为仿真演示数据」）
    note: str = ""
    #: 统计信息
    stats: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "domain": self.domain,
            "label": self.label or self.name,
            "description": self.description,
            "available": self.available,
            "verified": self.verified,
            "domains": self.domains,
            "data_mode": self.data_mode,
            "note": self.note,
            "stats": self.stats,
        }


class DatasetRegistry:
    """数据集注册表。"""

    def __init__(self, root: Path = ROOT) -> None:
        self.root = root
        self._datasets: Dict[str, DatasetInfo] = {}
        self._discover()

    # ---- 发现 ----

    def _discover(self) -> None:
        """扫描后端产物目录，发现可用数据集。"""
        backend_root = (
            self.root
            / "services"
            / "target_standardization"
            / "output"
            / "system"
            / "alignment"
        )
        if not backend_root.exists():
            return

        for d in sorted(backend_root.iterdir()):
            if not d.is_dir():
                continue
            paths = DatasetPaths(root=self.root, name=d.name)
            if not (paths.tracks_dir.exists() and paths.tracks_dir.is_dir()):
                continue

            n_tracks = len(list(paths.tracks_dir.glob("*/*.csv")))
            info = DatasetInfo(
                name=d.name,
                domain="surface",
                label=d.name,
                description="水面域实测数据（雷达/AIS/光电）",
                available=True,
                verified=(paths.id_map_path.exists()),
                domains=["surface"],
                data_mode="field",
                stats={"backend_track_files": n_tracks},
            )
            self._datasets[d.name] = info

    # ---- 查询 ----

    def list(self) -> List[DatasetInfo]:
        return list(self._datasets.values())

    def get(self, name: str) -> Optional[DatasetInfo]:
        return self._datasets.get(name)

    def paths(self, name: str) -> DatasetPaths:
        return DatasetPaths(root=self.root, name=name)

    def default(self) -> Optional[str]:
        """默认数据集 —— 取第一个可用的。"""
        for name, info in self._datasets.items():
            if info.available:
                return name
        return None


#: 全局单例（FastAPI 依赖注入用）
registry = DatasetRegistry()
