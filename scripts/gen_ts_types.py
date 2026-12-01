#!/usr/bin/env python3
"""从 JSON Schema 生成前端 TypeScript 类型。

**为什么不用 openapi-typescript**
本契约先于 API 定义存在，FastAPI 的 OpenAPI 是从 Pydantic 派生的，
方向是单向的（模型 → 文档）。而我们需要一个**从契约出发**的生成器，
保证前端类型与 `contracts/scenario_bundle.schema.json` 严格一致。

**用法**
    python3 scripts/gen_ts_types.py
    python3 scripts/gen_ts_types.py --check     # 只校验，不写文件（CI 用）

**输出**
    apps/es-big-screen/src/water-security/integration/api-types.ts
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "contracts" / "scenario_bundle.schema.json"
OUT_PATH = (
    ROOT
    / "apps"
    / "es-big-screen"
    / "src"
    / "water-security"
    / "integration"
    / "api-types.ts"
)

# ---------------------------------------------------------------------------
# JSON Schema → TypeScript 的类型映射
# ---------------------------------------------------------------------------

# JSON Schema 类型 → TS 基础类型
_PRIMITIVE = {
    "string": "string",
    "number": "number",
    "integer": "number",
    "boolean": "boolean",
    "null": "null",
}


def ts_type(schema: Dict[str, Any], defs: Dict[str, Any]) -> str:
    """把一个 JSON Schema 片段翻译成 TS 类型表达式。"""
    if not schema:
        return "unknown"

    # $ref
    ref = schema.get("$ref")
    if ref:
        name = ref.rsplit("/", 1)[-1]
        return name

    # 枚举 → 联合字面量
    if "enum" in schema:
        vals = schema["enum"]
        if vals and all(isinstance(v, str) for v in vals):
            return " | ".join(f"'{v}'" for v in vals)
        # 【为什么要给 None 特殊处理】
        # schema 里 `["string", "null"]` 这类联合有时写成 enum: [.., null]，
        # 直接输出 `None` 会让 TS 报 "Cannot find name 'None'"。
        # 正确写法是 `null`。
        parts = []
        for v in vals:
            if v is None:
                parts.append("null")
            elif isinstance(v, str):
                parts.append(f"'{v}'")
            else:
                parts.append(str(v))
        return " | ".join(parts)

    # 联合类型（含 null）
    if "anyOf" in schema:
        parts = [ts_type(s, defs) for s in schema["anyOf"]]
        # 折叠重复
        seen: List[str] = []
        for p in parts:
            if p not in seen:
                seen.append(p)
        return " | ".join(seen)

    # 数组
    if schema.get("type") == "array":
        item = ts_type(schema.get("items", {}), defs)
        return f"{item}[]"

    # 对象（带属性）
    if schema.get("type") == "object" and "properties" in schema:
        return "Record<string, any>"

    # 基础类型
    t = schema.get("type")
    if t == "object":
        return "Record<string, any>"
    if isinstance(t, list):
        return " | ".join(_PRIMITIVE.get(x, "unknown") for x in t)
    if t in _PRIMITIVE:
        base = _PRIMITIVE[t]
        if schema.get("nullable"):
            return f"{base} | null"
        return base

    # 无类型但有属性 → 内联对象
    if "properties" in schema:
        return "Record<string, any>"

    return "unknown"


def collect_refs(node: Any, acc: set) -> None:
    """递归收集所有 $ref 名称（**含间接引用**）。

    【为什么必须递归】
    顶层 `properties` 只直接引用了 Association / Device / Target 等，
    而 Candidate / Cluster / Sample / AssocCounts 等是通过
    Association → AssocDomainResult → Candidate → CandidateSide
    **间接**引用的。若只扫一层，这些类型就不会出现在生成的 TS 里，
    前端引用 `Candidate` 时直接编译失败。
    """
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            acc.add(ref.rsplit("/", 1)[-1])
        for v in node.values():
            collect_refs(v, acc)
    elif isinstance(node, list):
        for v in node:
            collect_refs(v, acc)


def render_interface(
    name: str,
    schema: Dict[str, Any],
    defs: Dict[str, Any],
    required: set,
) -> str:
    """渲染一个 TS interface。"""
    props = schema.get("properties", {})
    lines = [f"export interface {name} {{"]
    for pname, pschema in props.items():
        opt = "" if pname in required else "?"
        t = ts_type(pschema, defs)
        desc = pschema.get("description")
        if desc:
            # 描述转成单行注释
            first = desc.strip().split("\n")[0]
            lines.append(f"  /** {first} */")
        lines.append(f"  {pname}{opt}: {t}")
    lines.append("}")
    return "\n".join(lines)


def generate() -> str:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    defs = schema.get("$defs", {})

    # 只导出被引用到的 defs（从顶层 properties 出发，**递归**收集）
    used: set = set()
    collect_refs(schema.get("properties", {}), used)

    # 递归展开：某个 def 被用到，它内部引用的 def 也要导出
    frontier = list(used)
    while frontier:
        cur = frontier.pop()
        d = defs.get(cur)
        if not d:
            continue
        sub: set = set()
        collect_refs(d, sub)
        for s in sub:
            if s not in used:
                used.add(s)
                frontier.append(s)

    parts: List[str] = [
        "/**",
        " * 统一场景数据包的 TypeScript 类型。",
        " *",
        " * 【不要手工修改本文件】",
        " *   由 `scripts/gen_ts_types.py` 从 `contracts/scenario_bundle.schema.json` 生成。",
        " *   改契约请改 JSON Schema，然后重新运行生成脚本。",
        " *",
        " * 【这份类型代表什么】",
        " *   算法全部在后端跑，前端只做展示 —— 所以前端**不应**再出现",
        " *   任何代价计算、门限判定、指派逻辑。",
        " *   关联状态一律读 `association.surface.candidates[].state`。",
        " */",
        "",
    ]

    # 顶层
    top_props = schema.get("properties", {})
    top_required = set(schema.get("required", []))
    parts.append("export interface ScenarioBundle {")
    for pname, pschema in top_props.items():
        opt = "" if pname in top_required else "?"
        t = ts_type(pschema, defs)
        desc = pschema.get("description")
        if desc:
            parts.append(f"  /** {desc.strip().split(chr(10))[0]} */")
        parts.append(f"  {pname}{opt}: {t}")
    parts.append("}")
    parts.append("")

    # defs
    for name in sorted(used):
        d = defs.get(name)
        if not d:
            continue
        req = set(d.get("required", []))
        parts.append(render_interface(name, d, defs, req))
        parts.append("")

    # 类型别名（枚举）
    #
    # 【为什么不用 `Literal<...>`】
    # `Literal` 是 TypeScript 的**内置类型工具**，从 TS 5.0 起
    # 需要显式 import（`import type { Literal } from 'ts-toolbelt'`）
    # 或依赖较新的 lib 声明 —— 引入额外依赖不划算。
    # 直接展开成字面量联合 `'a' | 'b'` 效果完全等价，且零依赖。
    parts.append("/* ===== 枚举别名 ===== */")
    aliases = {
        "Domain": "'surface' | 'underwater'",
        "BundleDomain": "'surface' | 'underwater' | 'mixed'",
        "DeviceKind": "'radar' | 'ais' | 'eo' | 'sonar'",
        "AssocState": "'confirmed' | 'pending' | 'unlinked'",
        "TargetAssocState":
            "'confirmed' | 'pending' | 'unlinked' | 'single_source'",
        "EventLevel": "'info' | 'warning' | 'critical'",
        "EventCategory":
            "'association' | 'quality' | 'anomaly' | 'kinematics' | 'system'",
        "DataMode": "'field' | 'simulated' | 'mixed'",
        "QualityLevel": "'ok' | 'warning' | 'critical'",
        "MetaSource": "'backend' | 'cache'",
    }
    for aname, atype in aliases.items():
        parts.append(f"export type {aname} = {atype}")
    parts.append("")

    # 便捷类型
    parts.append("/* ===== 便捷类型 ===== */")
    parts.append("export type ScenarioBundleResponse = ScenarioBundle")
    parts.append("")

    return "\n".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只校验，不写文件")
    args = ap.parse_args()

    content = generate()

    if args.check:
        if not OUT_PATH.exists():
            print(f"✗ {OUT_PATH} 不存在")
            return 1
        cur = OUT_PATH.read_text(encoding="utf-8")
        if cur != content:
            print("✗ TS 类型与 schema 不同步，请运行：python3 scripts/gen_ts_types.py")
            return 1
        print("✓ TS 类型与 schema 同步")
        return 0

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(content, encoding="utf-8")
    print(f"✓ 已生成 {OUT_PATH.relative_to(ROOT)}  ({len(content)} 字节)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
