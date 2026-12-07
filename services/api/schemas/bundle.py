"""契约的 Python 侧 —— 与 contracts/scenario_bundle.schema.json 一一对应。

【为什么要同时有 JSON Schema 和 Pydantic】

  · JSON Schema 是**跨语言的唯一真相源**：前端用它生成 TS 类型，
    CI 拿它做兼容性检查。
  · Pydantic 是**运行时的校验与序列化层**：FastAPI 用它做入参/出参校验，
    请求参数非法直接 422，而不是让错误流到前端。

两者必须**手工保持同步** —— 校验脚本 `scripts/check_contract_sync.py`
会比对二者的字段集合，不一致就报错。

【命名约定】

  · 字段名与 JSON Schema 完全一致（snake_case），不另起别名；
  · 可空字段统一用 `Optional[...]` + `default=None`；
  · 枚举用 `Literal[...]`，与 schema 的 `enum` 对齐。
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# 枚举别名（与 schema 的 enum 值一一对应）
# ---------------------------------------------------------------------------

Domain = Literal["surface", "underwater"]
BundleDomain = Literal["surface", "underwater", "mixed"]
DeviceKind = Literal["radar", "ais", "eo", "sonar"]
AssocState = Literal["confirmed", "pending", "unlinked"]
TargetAssocState = Literal["confirmed", "pending", "unlinked", "single_source"]
EventLevel = Literal["info", "warning", "critical"]
EventCategory = Literal["association", "quality", "anomaly", "kinematics", "system"]
DataMode = Literal["field", "simulated", "mixed"]
QualityLevel = Literal["ok", "warning", "critical"]
MetaSource = Literal["backend", "cache"]


# ---------------------------------------------------------------------------
# 基础块
# ---------------------------------------------------------------------------


class Meta(BaseModel):
    """数据包元信息 —— 前端据此显示「数据来源」徽标。"""

    dataset: str = Field(description="数据集标识，如 mtdsp_0305")
    domain: BundleDomain = Field(description="本次快照覆盖的域")
    time_ms: int = Field(ge=0, description="回放时刻（数据集内相对时基）")
    duration_ms: int = Field(ge=0, description="数据集总时长")
    time_base_epoch_s: Optional[float] = Field(
        default=None,
        description="数据集时基（t=0 对应的 epoch 秒）。前端据此换算绝对时间",
    )
    generated_at: Optional[str] = Field(default=None, description="生成时刻 ISO8601")
    pipeline_version: Optional[str] = Field(default=None)
    source: MetaSource = Field(description="backend=实时组装；cache=命中预生成缓存")
    stale: bool = Field(default=False, description="true 表示快照已过期")


class SceneOrigin(BaseModel):
    """站心 ENU 原点（WGS84）。"""

    lat: float
    lon: float
    height_m: float = 0.0


class Scene(BaseModel):
    """场景元信息。"""

    session_id: Optional[str] = None
    origin: SceneOrigin
    duration_ms: int = Field(ge=0)
    data_mode: DataMode = "field"
    coordinate_frame_id: Optional[str] = None
    viewport: Optional[Dict[str, Any]] = None


class DeviceCoverage(BaseModel):
    """覆盖范围。雷达/光电用 radius_m + bearing_deg + angle_deg。"""

    model_config = {"extra": "allow"}


class Device(BaseModel):
    """感知设备。`kind` 决定它参与哪个关联域。"""

    source_id: str
    kind: DeviceKind
    label: str
    status: Optional[Literal["active", "offline", "maintenance", "unknown"]] = None
    state_label: Optional[str] = None
    view_u: Optional[float] = Field(default=None, ge=0.0, le=1.2)
    view_v: Optional[float] = Field(default=None, ge=0.0, le=1.2)
    lat: Optional[float] = None
    lon: Optional[float] = None
    east_m: Optional[float] = None
    north_m: Optional[float] = None
    coverage: Optional[DeviceCoverage] = None


class Sample(BaseModel):
    """单个观测点。

    east_m/north_m 是权威值（站心 ENU，米）；
    view_u/view_v 由转换器按前端同一公式反算，两者永远一致。
    """

    model_config = {"extra": "forbid"}

    time_ms: int = Field(ge=0)
    east_m: Optional[float] = None
    north_m: Optional[float] = None
    depth_m: Optional[float] = None
    view_u: Optional[float] = Field(default=None, ge=0.0, le=1.2)
    view_v: Optional[float] = Field(default=None, ge=0.0, le=1.2)
    speed_mps: Optional[float] = None
    course_deg: Optional[float] = Field(default=None, ge=0.0, le=360.0)
    lat: Optional[float] = None
    lon: Optional[float] = None
    bearing_deg: Optional[float] = None
    range_m: Optional[float] = None
    update_status: Optional[str] = None
    utc: Optional[str] = None
    kind: Optional[str] = None
    data_mode: Optional[str] = None
    cov_xx: Optional[float] = Field(default=None, description="位置协方差 xx（米²）")
    cov_yy: Optional[float] = Field(default=None, description="位置协方差 yy（米²）")
    cov_xy: Optional[float] = None


class SourceTrack(BaseModel):
    """单个感知源对某目标的观测序列（源点迹）。"""

    model_config = {"extra": "forbid"}

    global_track_id: str
    source_id: str
    local_track_id: Optional[str] = Field(
        default=None, description="后端原始航迹号，如 radar:413203610"
    )
    samples: List[Sample] = Field(default_factory=list)


class FusedTrack(BaseModel):
    """融合航迹。水面用 CWF，水下用 InformationFusionN。"""

    model_config = {"extra": "forbid"}

    global_track_id: str
    domain: Domain
    samples: List[Sample] = Field(default_factory=list)
    n_sources: Optional[int] = Field(default=None, ge=0)
    sources: List[str] = Field(default_factory=list)
    fusion_mode: Optional[str] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class Target(BaseModel):
    """全局目标。id 命名：水面 T00x / 水下 U00x。"""

    model_config = {"extra": "forbid"}

    global_track_id: str
    domain: Domain
    name: Optional[str] = None
    target_type: Optional[str] = None
    mmsi: Optional[str] = None
    sources: List[str] = Field(default_factory=list)
    assoc_state: TargetAssocState = "single_source"
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    active_from_ms: Optional[int] = Field(default=None, ge=0)
    active_until_ms: Optional[int] = Field(default=None, ge=0)
    sprite: Optional[str] = None
    sprite_width_design_px: Optional[float] = None
    data_mode: Optional[str] = None
    east_m: Optional[float] = None
    north_m: Optional[float] = None
    depth_m: Optional[float] = None
    speed_mps: Optional[float] = None
    course_deg: Optional[float] = Field(default=None, ge=0.0, le=360.0)
    lat: Optional[float] = None
    lon: Optional[float] = None
    view_u: Optional[float] = Field(default=None, ge=0.0, le=1.2)
    view_v: Optional[float] = Field(default=None, ge=0.0, le=1.2)
    bearing_deg: Optional[float] = None
    range_m: Optional[float] = None
    update_status: Optional[str] = None
    note: Optional[str] = Field(
        default=None, description="可信度标注，如「水下域暂用前端合成数据」"
    )


# ---------------------------------------------------------------------------
# 关联域
# ---------------------------------------------------------------------------


class CandidateSide(BaseModel):
    """候选配对的一侧。"""

    model_config = {"extra": "forbid"}

    source_id: str
    kind: DeviceKind
    track_id: Optional[str] = None


class Candidate(BaseModel):
    """一个候选配对。

    【三态语义 —— 必须与后端一致】
    confirmed  = Hungarian 指派成功且过门限
    pending    = 过门限但未被指派选中 —— 需人工确认
    unlinked   = 门限/重叠/偏差明确不通过
    """

    model_config = {"extra": "forbid"}

    a: CandidateSide
    b: CandidateSide
    dist: Optional[float] = Field(default=None, description="空间残差（米）")
    dt: Optional[float] = Field(default=None, description="时间残差（毫秒）")
    cost: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    state: AssocState
    global_id: Optional[str] = None
    domain: Domain
    reject_reason: Optional[str] = None
    confidence: Optional[Literal["high", "low"]] = None
    overlap: Optional[int] = Field(default=None, ge=0)
    course_diff_deg: Optional[float] = None
    speed_diff_mps: Optional[float] = None


class PairCost(BaseModel):
    """簇内两两代价。"""

    model_config = {"extra": "forbid"}

    a: str
    b: str
    cost: float


class ClusterMember(BaseModel):
    """簇成员：某声纳的一条局部航迹。"""

    model_config = {"extra": "forbid"}

    source_id: str
    track_id: Optional[str] = None


class Cluster(BaseModel):
    """水下 N 元关联簇。

    与水面「两两配对」的本质区别：水面是异构三源两两连线，
    水下是同构多声纳聚成一簇，每簇每个声纳恰好一条航迹。
    """

    model_config = {"extra": "forbid"}

    global_id: str
    display_id: Optional[str] = Field(
        default=None,
        description="展示用全局目标号（如 U001）—— 与 targets[].global_track_id 对齐",
    )
    members: List[ClusterMember] = Field(min_length=2)
    pair_costs: List[PairCost] = Field(default_factory=list)
    mean_cost: float
    pass_ratio: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    gate_pass: Optional[bool] = None
    state: AssocState


class AssocCounts(BaseModel):
    """三态计数。

    【为什么这里给默认值 0，而 schema 里是 required】
    schema 标记 required 是为了**约束后端必须显式给出三个计数**，
    不允许"忘了统计"；而 Pydantic 给默认值是为了让
    `AssocDomainResult(counts=...)` 之外的构造路径（空域、增量构造）也能跑。
    两者语义不冲突：默认值只在**字段缺失**时兜底为 0。
    """

    model_config = {"extra": "forbid"}

    confirmed: int = Field(default=0, ge=0)
    pending: int = Field(default=0, ge=0)
    unlinked: int = Field(default=0, ge=0)


class UnlinkedSource(BaseModel):
    """未参与任何配对的源航迹。"""

    model_config = {"extra": "forbid"}

    source_id: str
    kind: Optional[str] = None
    label: Optional[str] = None
    count: int = Field(ge=0)


class AssocDomainResult(BaseModel):
    """单个关联域的结果。"""

    model_config = {"extra": "forbid"}

    has_data: bool = False
    candidates: List[Candidate] = Field(default_factory=list)
    clusters: List[Cluster] = Field(default_factory=list)
    counts: AssocCounts = Field(default_factory=AssocCounts)
    unlinked: List[UnlinkedSource] = Field(default_factory=list)
    gates: Optional[Dict[str, Any]] = Field(
        default=None, description="后端实测门限与偏差修正常量"
    )


class Association(BaseModel):
    """两个关联域的结果。

    跨域配对被禁止 —— 声纳看不见水面船，雷达看不见水下蛙人。
    """

    model_config = {"extra": "forbid"}

    surface: AssocDomainResult = Field(default_factory=AssocDomainResult)
    underwater: AssocDomainResult = Field(default_factory=AssocDomainResult)


# ---------------------------------------------------------------------------
# 事件 / 质量
# ---------------------------------------------------------------------------


class Event(BaseModel):
    """事件与告警。"""

    model_config = {"extra": "forbid"}

    event_id: str
    time_ms: int = Field(ge=0)
    level: EventLevel
    category: EventCategory = "system"
    title: str
    description: Optional[str] = None
    target_id: Optional[str] = None
    domain: Optional[Literal["surface", "underwater", "system"]] = None
    source_ids: List[str] = Field(default_factory=list)
    data_mode: Optional[str] = None
    acknowledged: bool = False


class SourceQuality(BaseModel):
    """逐源质量指标。"""

    model_config = {"extra": "forbid"}

    source_id: str
    pass_rate: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    level: QualityLevel = "ok"
    missing_requirements: List[str] = Field(default_factory=list)
    spatial: Optional[Dict[str, Any]] = None
    temporal: Optional[Dict[str, Any]] = None


class Quality(BaseModel):
    """数据质量汇总。"""

    model_config = {"extra": "forbid"}

    level: QualityLevel = "ok"
    by_source: List[SourceQuality] = Field(default_factory=list)
    metrics: Dict[str, Any] = Field(default_factory=dict)


class Detection(BaseModel):
    """声纳帧内的一个检测框。"""

    model_config = {"extra": "forbid"}

    target_id: str
    bbox_xywh: List[float] = Field(default_factory=list, min_length=4, max_length=4)
    label: Optional[str] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class SonarFrame(BaseModel):
    """声纳图像帧（目标识别模块输入）。"""

    model_config = {"extra": "forbid"}

    frame_id: Optional[str] = None
    time_ms: Optional[int] = Field(default=None, ge=0)
    image_url: Optional[str] = None
    width_px: Optional[int] = Field(default=None, ge=0)
    height_px: Optional[int] = Field(default=None, ge=0)
    data_mode: Optional[str] = None
    is_real_sonar: Optional[bool] = None
    detections: List[Detection] = Field(default_factory=list)


class RecognitionCategoryHistory(BaseModel):
    """某一类别在何时首次被观察到、出现了多少次。"""

    model_config = {"extra": "forbid"}

    category: str
    first_seen_ms: int = Field(ge=0)
    observations: int = Field(ge=0)


class TargetRecognition(BaseModel):
    """单个目标的识别结论。

    【target_id 恒定】
    这是本契约的核心约定：类别从「未知」更新为具体值时，
    `target_id` **不变**。
    识别只决定「它是什么类别」，不决定「它是谁」。
    """

    model_config = {"extra": "forbid"}

    #: 稳定目标标识 —— 恒定，不随类别更新而改变
    target_id: str
    domain: Optional[Literal["surface", "underwater"]] = None
    name: Optional[str] = None
    #: 当前类别，未知时为「未知」
    category: str
    #: 类别来源：注册表声明 / 检测汇总 / 无
    category_source: Optional[Literal["registry", "detection", "none"]] = None
    #: 识别状态：已识别 / 未知 / 存疑
    recognition_state: Literal["identified", "unknown", "ambiguous"]
    #: 置信度 —— 检测来源为一致性占比，注册表声明为 1.0
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    detection_count: int = Field(default=0, ge=0)
    first_seen_ms: Optional[int] = Field(default=None, ge=0)
    last_seen_ms: Optional[int] = Field(default=None, ge=0)
    #: 类别更新历史
    category_history: List[RecognitionCategoryHistory] = Field(default_factory=list)


class Recognition(BaseModel):
    """目标识别结论段。

    与 `association` 同为「后端权威结论」——
    前端不得自行汇总 `sonar_frames[].detections`。
    """

    model_config = {"extra": "forbid"}

    schema_version: Optional[str] = None
    has_data: bool = False
    items: List[TargetRecognition] = Field(default_factory=list)
    counts: Dict[str, int] = Field(default_factory=dict)
    note: Optional[str] = None


class TimelineKeyframe(BaseModel):
    """脚本化演示关键帧（选择目标 / 切换页面 / 触发事件）。"""

    model_config = {"extra": "forbid"}

    time_ms: int = Field(ge=0)
    action: Literal["select_target", "show_event", "set_mode"]
    target_id: Optional[str] = None
    event_id: Optional[str] = None
    mode: Optional[str] = None


class Timeline(BaseModel):
    """演示脚本时间轴。纯展示编排，不参与任何算法。"""

    model_config = {"extra": "forbid"}

    initial_state: Optional[Dict[str, Any]] = None
    keyframes: List[TimelineKeyframe] = Field(default_factory=list)
    note: Optional[str] = None


# ---------------------------------------------------------------------------
# 顶层数据包
# ---------------------------------------------------------------------------


class ScenarioBundle(BaseModel):
    """统一场景数据包 —— 后端算法产物 → 前端大屏的唯一契约。

    一次请求返回完整数据包，首屏一次拉齐；
    实时增量走 WebSocket 推送，不走本结构。
    """

    model_config = {"extra": "forbid"}

    meta: Meta
    scene: Scene
    devices: List[Device] = Field(default_factory=list)
    targets: List[Target] = Field(default_factory=list)
    tracks: List[SourceTrack] = Field(default_factory=list)
    fused: List[FusedTrack] = Field(default_factory=list)
    association: Association = Field(default_factory=Association)
    events: List[Event] = Field(default_factory=list)
    quality: Optional[Quality] = None
    sonar_frame: Optional[SonarFrame] = None
    #: 声纳图像帧序列（目标识别模块的原始输入）
    sonar_frames: List[SonarFrame] = Field(default_factory=list)
    #: 目标识别结论（后端统一输出）
    recognition: Optional[Recognition] = None
    #: 演示脚本时间轴
    timeline: Optional[Timeline] = None
