"""目标识别 —— 从检测结果派生「目标 → 类别」的结论。

【为什么要有这一层】
原始的 `sonar_frames[].detections[]` 只说「某个框被标成了某个标签」，
它**不回答**界面真正关心的问题：
- 这个目标**是什么类别**？（蛙人 / UUV / 微型潜航器 / 未知）
- 这个类别是**什么时候**确定的？
- 结论**有多大把握**？

前端若自己去汇总 detections，就等于把「识别判定」搬回了前端 ——
这正是阶段一到阶段三一直在消除的「两套算法」问题。
所以判定必须在后端做完，前端只读结论。

【三种来源，按可信度排序】
    1. **注册表声明**（`config/datasets/{ds}/registry.json` 的 `target_type`）
       —— 人工登记的类别，最可信，但它**静态**：不会随观测更新。
    2. **检测框标签**（detections 的 `label`）
       —— 算法逐帧给出的标签，能反映「识别到了什么」。
    3. **无信息** → `unknown`

【类别更新的稳定性 —— 这是本模块最关键的口径】
需求：「同一目标从『未知』更新为具体类别时，`target_id` 保持稳定」。

本模块的做法：
- `target_id` **永远**取注册表的 `global_track_id`，
  **不参与**识别结论的生成 —— 识别只决定「类别是什么」，不决定「它是谁」。
- 类别变化被记录在 `category_history` 里（带时间戳），
  这样界面能显示「本目标从未知更新为蛙人（t=26s）」，
  而 `target_id` 纹丝不动。
- 告警用 `(rule_id, target_id)` 关联目标 ——
  因为 `target_id` 恒定，告警不会因为类别更新而「跟丢」。

【为什么识别结论不随 `time_ms` 变化】
识别是**离线批处理结论**（对全部帧汇总），不是逐时刻状态。
但为了让前端能显示「截至当前时刻的结论」，
结论里带 `first_seen_ms` / `last_seen_ms`，前端可以据此判断是否已生效。
这与 `association` 的处理口径一致（关联结论也不随 `time_ms` 变）。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("water-security.recognition")

#: 未识别时的类别
UNKNOWN_CATEGORY = "未知"

#: 检测标签里类别部分的分隔符
#:
#: 【为什么要拆标签】
#: 演示数据的 label 形如 `"U001 · 模拟目标"` ——
#: 前半是目标号，后半才是**类别**。
#: 前端原先直接展示整个 label，于是界面上写的是「U001 · 模拟目标」，
#: 既不是类别也不是纯目标号 —— 三者混在一起。
#: 拆开后：类别 = "模拟目标"，目标号 = "U001"。
LABEL_SEPARATOR = "·"


def split_label(label: str) -> Tuple[Optional[str], str]:
    """把检测标签拆成（目标号前缀, 类别）。

    >>> split_label("U001 · 模拟目标")
    ('U001', '模拟目标')
    >>> split_label("蛙人")
    (None, '蛙人')

    【为什么要拆而不是直接用整个 label】
    整个 label 里混了目标号与类别。
    目标号是**标识**（要稳定），类别是**判定**（会更新）。
    混在一起就没法保证「类别更新时 target_id 不变」。
    """
    if not label:
        return None, UNKNOWN_CATEGORY
    parts = [p.strip() for p in label.split(LABEL_SEPARATOR) if p.strip()]
    if len(parts) >= 2:
        # 第一个是目标号前缀，其余合并成类别
        return parts[0], " ".join(parts[1:])
    return None, parts[0]


def _dominant(counts: Dict[str, int]) -> Optional[str]:
    """取出现次数最多的类别。

    【平局怎么破】
    按「次数降序 + 类别名字典序升序」——
    保证**确定性**。
    否则同一份数据两次处理可能选出不同类别，
    界面上的类别会莫名其妙变一次。
    """
    if not counts:
        return None
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def build_recognition(
    targets: List[Dict[str, Any]],
    sonar_frames: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """从目标清单 + 声纳帧派生识别结论。

    Args:
        targets: 目标清单（含 `global_track_id` / `target_type` / `name`）
        sonar_frames: 声纳图像帧（含 `detections`）

    Returns:
        `recognition` 段落 —— 目标级结论 + 类别历史。
    """
    # --- 1. 汇总每个目标从检测框里得到的类别 ---
    #
    # counts[target_id][category] = 出现次数
    counts: Dict[str, Dict[str, int]] = {}
    #: target_id → 首次/末次出现该类别的时刻
    seen_range: Dict[str, Tuple[int, int]] = {}
    #: target_id → 各类别的首次出现时刻
    first_seen: Dict[str, Dict[str, int]] = {}
    #: 检测框总数（用于算置信度）
    detection_counts: Dict[str, int] = {}

    for frame in sonar_frames:
        time_ms = int(frame.get("time_ms") or 0)
        for det in frame.get("detections") or []:
            target_id = det.get("target_id")
            if not target_id:
                # 没有 target_id 的检测框无法归属到目标 —— 跳过
                # 【为什么跳过而不是随便挂一个】
                # 随便挂会让识别结论指向**错误的目标**，
                # 那比「这个框没归属」更糟。
                continue
            _, category = split_label(det.get("label") or "")
            if category == UNKNOWN_CATEGORY:
                continue

            per_target = counts.setdefault(target_id, {})
            per_target[category] = per_target.get(category, 0) + 1

            detection_counts[target_id] = detection_counts.get(target_id, 0) + 1

            lo, hi = seen_range.get(target_id, (time_ms, time_ms))
            seen_range[target_id] = (min(lo, time_ms), max(hi, time_ms))

            fs = first_seen.setdefault(target_id, {})
            if category not in fs:
                fs[category] = time_ms

    # --- 2. 逐目标合成结论 ---
    items: List[Dict[str, Any]] = []
    for tgt in targets:
        gid = tgt.get("global_track_id")
        if not gid:
            continue

        declared = (tgt.get("target_type") or "").strip()
        per_target = counts.get(gid, {})
        detected = _dominant(per_target)
        total_det = detection_counts.get(gid, 0)

        # -- 状态判定 --
        #
        # 【三态】
        # `identified` —— 已有明确类别（注册表声明或检测一致）
        # `unknown`    —— 完全没有类别信息
        # `ambiguous`  —— 检测给出了多个不同类别，说法不一
        #
        # 【为什么要有 ambiguous】
        # 强行选一个会让界面显示「这就是蛙人」，
        # 但实际上算法在两帧之间摇摆。
        # 显式标出「说法不一」比假装确定更有用。
        if len(per_target) > 1:
            state = "ambiguous"
        elif declared or detected:
            state = "identified"
        else:
            state = "unknown"

        # -- 类别取值 --
        #
        # 注册表声明优先 —— 它是人工登记的，最可信。
        # 检测标签次之。
        if declared:
            category = declared
            category_source = "registry"
        elif detected:
            category = detected
            category_source = "detection"
        else:
            category = UNKNOWN_CATEGORY
            category_source = "none"

        # -- 置信度 --
        #
        # 检测占多数时：一致性比例（最高类别占比）
        # 纯注册表声明：给 1.0（人工登记的确定性）
        # 无信息：0.0
        confidence: Optional[float] = None
        if state == "ambiguous" and total_det > 0:
            confidence = round((max(per_target.values()) / total_det), 4)
        elif category_source == "registry":
            confidence = 1.0
        elif category_source == "detection" and total_det > 0:
            confidence = round((max(per_target.values()) / total_det), 4)

        # -- 类别历史 --
        #
        # 记录「类别从什么变成什么、什么时候变的」。
        # 关键：**target_id 不出现在这里，也永远不变** ——
        # 类别变了，身份不变。
        history: List[Dict[str, Any]] = []
        if per_target:
            for cat in sorted(per_target.keys()):
                history.append(
                    {
                        "category": cat,
                        "first_seen_ms": first_seen.get(gid, {}).get(cat, 0),
                        "observations": per_target[cat],
                    }
                )
            history.sort(key=lambda h: h["first_seen_ms"])

        lo, hi = seen_range.get(gid, (None, None))
        items.append(
            {
                # ★ 稳定标识 —— 识别结论不参与它的生成
                "target_id": gid,
                "domain": tgt.get("domain", "surface"),
                "name": tgt.get("name"),
                "category": category,
                "category_source": category_source,
                "recognition_state": state,
                "confidence": confidence,
                "detection_count": total_det,
                "first_seen_ms": lo,
                "last_seen_ms": hi,
                "category_history": history,
            }
        )

    # --- 3. 汇总统计 ---
    by_state: Dict[str, int] = {}
    for it in items:
        st = it["recognition_state"]
        by_state[st] = by_state.get(st, 0) + 1

    return {
        "schema_version": "1.0",
        "has_data": bool(items),
        "items": items,
        "counts": {
            "total": len(items),
            "identified": by_state.get("identified", 0),
            "unknown": by_state.get("unknown", 0),
            "ambiguous": by_state.get("ambiguous", 0),
        },
        # 【口径说明】
        # 识别结论不随 `time_ms` 变化 ——
        # 它是对全部帧的离线汇总结论。
        # 前端按 `first_seen_ms` 判断「截至当前时刻是否已生效」。
        "note": (
            "目标级识别结论。target_id 恒定，类别更新只影响 category 与 "
            "category_history。置信度为检测一致性占比；注册表声明记为 1.0。"
        ),
    }
