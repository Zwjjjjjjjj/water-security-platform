"""关联三态映射规则 —— 从配置读取，不写死在代码里。

【为什么规则要配置化】
三态语义（confirmed / pending / unlinked）是**产品口径**，
不同场景可能对同一条后端 reason 给出不同解读：

  · `not_selected_by_hungarian` —— 过了门限但没被指派选中。
    默认映射为 `pending`（算法建议配对，等人工确认），
    但若某次演示希望「算法说接近就算确认」，可以改成 `confirmed`。

  · `gate_fail` / `overlap_insufficient` —— 明确不通过，
    无论如何都该是 `unlinked`。

把规则写死在 `bundle_builder` 里，每改一次口径就要改代码 + 重新部署。
配置化之后，改一个 JSON 即可。

【规则语义】
  · `accepted` 文件里的配对 → `accepted_state`（默认 confirmed）
  · `rejected` 文件里的配对 → 按 `priority` 升序逐条匹配 reason，
    首个命中的规则给出状态；全不命中则用 `default_rejected_state`
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

#: 仓库根目录（services/api/adapters/assoc_rules.py → 上溯三级）
ROOT = Path(__file__).resolve().parents[3]

#: 规则文件路径
RULES_PATH = ROOT / "config" / "assoc_state_rules.json"


@dataclass
class RejectedRule:
    """一条 rejected reason → 状态的映射规则。"""

    priority: int
    match: str  # exact | prefix | contains
    value: str
    state: str
    note: str = ""

    def matches(self, reason: str) -> bool:
        r = (reason or "").strip()
        if self.match == "exact":
            return r == self.value
        if self.match == "prefix":
            return r.startswith(self.value)
        if self.match == "contains":
            return self.value in r
        return False


@dataclass
class AssocStateRules:
    """三态映射规则集。"""

    version: str = "1.0"
    accepted_state: str = "confirmed"
    default_rejected_state: str = "unlinked"
    rejected_rules: List[RejectedRule] = field(default_factory=list)
    source: str = "builtin-default"

    # ---- 判定 ----

    def state_for_accepted(self) -> str:
        return self.accepted_state

    def state_for_rejected(self, reason: str) -> str:
        """rejected 配对 → 三态。

        按 priority 升序，首个命中的规则生效；全不命中用兜底状态。
        """
        for rule in sorted(self.rejected_rules, key=lambda r: r.priority):
            if rule.matches(reason):
                return rule.state
        return self.default_rejected_state


#: 内置兜底规则（与 `config/assoc_state_rules.json` 语义一致）
DEFAULT_RULES = AssocStateRules(
    version="builtin-1.0",
    accepted_state="confirmed",
    default_rejected_state="unlinked",
    rejected_rules=[
        RejectedRule(
            priority=10,
            match="exact",
            value="not_selected_by_hungarian",
            state="pending",
            note="过门限但未被 Hungarian 选中：需人工确认",
        ),
    ],
    source="builtin-default",
)


#: 已加载规则的缓存
_RULES_CACHE: Optional[AssocStateRules] = None


def load_rules_file(path: Path) -> AssocStateRules:
    """从 JSON 读规则。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rules = [
        RejectedRule(
            priority=int(r.get("priority", 100)),
            match=str(r.get("match", "exact")),
            value=str(r.get("value", "")),
            state=str(r.get("state", "unlinked")),
            note=str(r.get("note", "")),
        )
        for r in (data.get("rejected_rules") or [])
    ]
    return AssocStateRules(
        version=str(data.get("version", "unknown")),
        accepted_state=str(data.get("accepted_state", "confirmed")),
        default_rejected_state=str(data.get("default_rejected_state", "unlinked")),
        rejected_rules=rules,
        source=str(path),
    )


def get_rules(*, refresh: bool = False) -> AssocStateRules:
    """取当前规则集。

    读取失败（文件缺失 / 格式错误）时退回内置兜底，
    保证服务不会因为配置问题整个挂掉 —— 但**不会**静默改变语义：
    兜底与配置文件默认语义一致，且 `source` 字段会暴露来源。
    """
    global _RULES_CACHE
    if not refresh and _RULES_CACHE is not None:
        return _RULES_CACHE

    if RULES_PATH.exists():
        try:
            _RULES_CACHE = load_rules_file(RULES_PATH)
            return _RULES_CACHE
        except (json.JSONDecodeError, OSError, ValueError):
            pass

    return DEFAULT_RULES
