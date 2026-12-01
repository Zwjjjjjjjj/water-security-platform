#!/usr/bin/env python3
"""校验契约三方同步：JSON Schema ↔ Pydantic 模型 ↔ 前端 TS 类型。

【为什么需要这个脚本】
契约有三份表述，任何一份单独改动都会造成漂移：

    contracts/scenario_bundle.schema.json          ← 唯一真相源
    services/api/schemas/bundle.py                 ← Pydantic（运行时校验）
    apps/.../integration/api-types.ts              ← TS（前端编译期）

漂移的后果很隐蔽：后端多传一个字段，前端 TS 里没有 → 编译不过（好）；
后端少传一个字段，Pydantic 默认值兜住 → 前端拿到 undefined 但不报错（坏）。

所以本脚本做**双向字段比对**，任何一方缺字段都报错。

【为什么用 ast 而不是正则解析 Pydantic】
Pydantic 字段的写法变化很多（`= None` / `= Field(...)` / `= Field(default_factory=...)`），
正则很难覆盖全。用 `ast` 解析语法树是唯一可靠的做法 ——
且它**不需要安装 pydantic**，契约校验在任何环境（含只装 Node 的前端 CI）都能跑。

【用法】
    python3 scripts/check_contract_sync.py        # CI 用，缺字段即失败
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "contracts" / "scenario_bundle.schema.json"
BUNDLE_PATH = ROOT / "services" / "api" / "schemas" / "bundle.py"
TS_PATH = (
    ROOT
    / "apps"
    / "es-big-screen"
    / "src"
    / "water-security"
    / "integration"
    / "api-types.ts"
)

errors: List[str] = []
notes: List[str] = []


def fail(msg: str) -> None:
    errors.append(msg)


# ---------------------------------------------------------------------------
# 1. 用 ast 解析 Pydantic 模型
# ---------------------------------------------------------------------------


def parse_pydantic_models(path: Path) -> Dict[str, Dict[str, str]]:
    """解析出 {类名: {字段名: 注解源码}}。

    只认直接继承 BaseModel 的类 —— 别名类（如 `Domain = Literal[...]`）
    不是模型，不参与字段比对。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    models: Dict[str, Dict[str, str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = []
        for b in node.bases:
            if isinstance(b, ast.Name):
                bases.append(b.id)
            elif isinstance(b, ast.Attribute):
                bases.append(b.attr)
        if "BaseModel" not in bases:
            continue

        fields: Dict[str, str] = {}
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                ann = ast.unparse(stmt.annotation)
                fields[stmt.target.id] = ann
            elif isinstance(stmt, ast.Assign):
                # 无注解的类属性赋值 —— 不是字段
                continue

        models[node.name] = fields

    return models


# ---------------------------------------------------------------------------
# 2. 读前端 TS 类型
# ---------------------------------------------------------------------------


def parse_ts_interfaces(path: Path) -> Dict[str, Dict[str, bool]]:
    """解析出 {接口名: {字段名: 是否可选}}。"""
    src = path.read_text(encoding="utf-8")

    out: Dict[str, Dict[str, bool]] = {}
    iface_re = re.compile(r"export interface (\w+) \{")
    matches = list(iface_re.finditer(src))

    for i, m in enumerate(matches):
        name = m.group(1)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(src)
        block = src[start:end]

        # 只取到本接口的收尾 `}`（接口体第一个顶格 `}`）
        brace_end = re.search(r"^\}", block, re.M)
        if brace_end:
            block = block[: brace_end.start()]

        fields: Dict[str, bool] = {}
        for fm in re.finditer(r"^\s{2}(\w+)(\??):", block, re.M):
            fields[fm.group(1)] = bool(fm.group(2))

        out[name] = fields

    return out


# ---------------------------------------------------------------------------
# 3. 比对
# ---------------------------------------------------------------------------


def compare() -> None:
    for p in (SCHEMA_PATH, BUNDLE_PATH, TS_PATH):
        if not p.exists():
            fail(f"文件不存在：{p}")
    if errors:
        return

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    defs: Dict[str, Any] = schema.get("$defs", {})
    pyd = parse_pydantic_models(BUNDLE_PATH)
    ts = parse_ts_interfaces(TS_PATH)

    # ---- 顶层 ----
    top_props = set(schema.get("properties", {}).keys())
    top_required = set(schema.get("required", []))

    pyd_top = pyd.get("ScenarioBundle", {})
    ts_top = ts.get("ScenarioBundle", {})

    for f in sorted(top_props - set(pyd_top)):
        fail(f"顶层字段 '{f}' 在 schema 有，Pydantic 缺")
    for f in sorted(set(pyd_top) - top_props):
        fail(f"顶层字段 '{f}' 在 Pydantic 有，schema 缺")

    for f in sorted(top_props - set(ts_top)):
        fail(f"顶层字段 '{f}' 在 schema 有，TS 类型缺")
    for f in sorted(set(ts_top) - top_props):
        fail(f"顶层字段 '{f}' 在 TS 类型有，schema 缺")

    for f in sorted(top_required & set(ts_top)):
        if ts_top[f]:
            fail(f"顶层字段 '{f}' 在 schema 是 required，TS 里却是可选（'?'）")

    # ---- $defs ----
    for def_name, def_schema in sorted(defs.items()):
        props = set(def_schema.get("properties", {}).keys())
        required = set(def_schema.get("required", []))

        # --- Pydantic ---
        if def_name not in pyd:
            notes.append(f"schema 定义了 '{def_name}' 但 Pydantic 无同名模型")
        else:
            pyd_fields = set(pyd[def_name].keys())
            for f in sorted(props - pyd_fields):
                fail(f"{def_name}.{f} 在 schema 有，Pydantic 缺")
            for f in sorted(pyd_fields - props):
                fail(f"{def_name}.{f} 在 Pydantic 有，schema 缺")

        # --- TS ---
        if def_name not in ts:
            notes.append(f"schema 定义了 '{def_name}' 但 TS 无同名接口")
        else:
            ts_fields = ts[def_name]
            for f in sorted(props - set(ts_fields)):
                fail(f"{def_name}.{f} 在 schema 有，TS 类型缺")
            for f in sorted(set(ts_fields) - props):
                fail(f"{def_name}.{f} 在 TS 类型有，schema 缺")
            # required 一致性
            for f in sorted(required):
                if f in ts_fields and ts_fields[f]:
                    fail(
                        f"{def_name}.{f} 在 schema 是 required，TS 里却是可选（'?'）"
                    )


def main() -> int:
    compare()

    if notes:
        print("提示：")
        for n in notes:
            print(f"  · {n}")
        print()

    if errors:
        print(f"✗ 契约不同步（{len(errors)} 处）：")
        for e in errors:
            print(f"  · {e}")
        return 1

    print("✓ 契约三方同步：JSON Schema ↔ Pydantic ↔ TypeScript")
    return 0


if __name__ == "__main__":
    sys.exit(main())
