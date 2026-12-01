# 阶段一：统一契约 + 算法服务骨架

> 目标：把「后端算法产物 → 前端大屏」的通路打通并**可验证**，
> 但**不改变前端渲染逻辑**（那是阶段二的事）。

## 为什么先做这一步

过去前端在浏览器里重算标准化 / 时空对齐 / 关联三套算法
（`integration/pipeline.ts`），与后端 `target_standardization` /
`sonar_pipeline` 的真实算法**完全是两套实现**。
结果是界面上的「已确认 / 待确认 / 未关联」不可信。

阶段一不改这个状态，而是先把**契约**定下来、把**通路**建起来、
把**可验证性**做出来 —— 这样阶段二切换数据源时，
每一步都能用脚本证明「画面没变、数值没变」。

## 交付物

```
contracts/
  scenario_bundle.schema.json          ← 唯一真相源（JSON Schema 2020-12）

services/api/                          ← 算法服务
  main.py                              FastAPI 应用
  config.py                            数据集注册表
  cache.py                             bundle LRU 缓存
  requirements.txt
  routers/
    system.py                          /api/health /api/datasets
    snapshot.py                        /api/snapshot /api/association ...
  schemas/
    bundle.py                          契约的 Python 侧（Pydantic）
  adapters/                            ★核心★ 转换器
    coordinates.py                     ENU ↔ view_u/view_v
    bias.py                            方位零点偏差标定
    id_map.py                          后端 ID ↔ 前端 ID
    bundle_builder.py                  产物 → 契约 bundle

apps/es-big-screen/src/water-security/integration/
  api-types.ts                         契约的 TS 侧（**自动生成**）
  api-client.ts                        REST + WebSocket 客户端

scripts/
  gen_ts_types.py                      schema → TS 类型生成器
  check_contract_sync.py               三方同步校验（CI 用）
  verify_contract_roundtrip.py         往返无损验证
  start-api.sh                         服务启动脚本
```

## 核心设计

### 1. 契约三方同步

契约有三份表述，任何一份单独改动都会造成漂移：

| 文件 | 角色 | 漂移后果 |
|---|---|---|
| `contracts/scenario_bundle.schema.json` | 唯一真相源 | —— |
| `services/api/schemas/bundle.py` | 运行时校验 | 后端少传字段 → 前端拿到 `undefined` 但不报错 |
| `apps/.../api-types.ts` | 编译期类型 | 后端多传字段 → 前端编译失败（好） |

`scripts/check_contract_sync.py` 做**双向字段比对**，任何一方缺字段都报错。
它用 Python `ast` 解析 Pydantic（不用正则），因此**不需要安装 pydantic**，
在只装了 Node 的前端 CI 里也能跑。

```bash
python3 scripts/gen_ts_types.py           # 生成 TS 类型
python3 scripts/gen_ts_types.py --check   # 校验同步（CI 用）
python3 scripts/check_contract_sync.py    # 三方一致性
```

### 2. 转换层的三个「必须复用」

集成方案里最容易出错、又最不容易发现的地方 —— 任何一处搞错，
画面会**静默地错**（不报错，只显示错）。

| # | 逻辑 | 位置 | 不复用的后果（实测） |
|---|---|---|---|
| 1 | **光电方位偏差修正** | `adapters/bias.py` | 不修正 → 与 AIS 残差从 **14.9 m 涨到 351 m** → 关联崩掉 |
| 2 | **ENU ↔ view_u/view_v** | `adapters/coordinates.py` | 两套公式不一致 → 符号偏离底图几十像素 |
| 3 | **ID 映射** | `adapters/id_map.py` | 串轨、点错源 |

#### 关于偏差修正的实测结论

**哪些源该补偿，各不相同** —— 这是实测标定出来的，不是拍脑袋：

| 源 | 是否补偿 | 依据 |
|---|---|---|
| 光电 | ✅ **+5.28°** | 偏差恒定（03-05 +5.681°、03-12 +5.439°，极差 0.2417° < 0.5° 判据） |
| 雷达 | ❌ **不补偿** | 偏差非恒定（03-05 −2.038°、03-12 −1.259°，极差 0.779° **> 0.5° 判据**） |
| AIS | ❌ 不补偿 | 无自身方位零点偏差 |

实测残差对比：

```
光电 旋转 5.28° → 0.0043 m   ✓
光电 旋转 5.5°  → 14.89 m    （后端 associate.py 的默认值，不适用本数据集）
雷达 旋转 0°    → 0.0039 m   ✓
雷达 旋转 −2.4° → 187.88 m   （若误用后端默认值，雷达关联会从 confirmed 滑到 unlinked）
```

> **重要**：偏差值必须**按数据集标定并落盘**，不能写死全局常量。
> 阶段二应改为从 `artifacts/{dataset}/calibration.json` 读取。

#### 关于 ID 映射的三级判定

```
1. 后端 primary_targets.json    ← 最权威（后端自己算出的归属）
2. 点集匹配                     ← 定 source_id（R01/A01/E01 是展示层概念，后端不知道）
3. 按 MMSI / 按类型顺序           ← 兜底
```

**为什么需要点集匹配**：
同一设备可能有多条轨（光电有 `413203610@Inf` / `413203610@TV` /
`optical_det_1@TV` 等），而 `R01/A01/E01` 是**展示层概念**，
后端产物里根本没有 —— 只能靠「样本时间戳集合 ⊆ 前端样本集合」对上。

**为什么要去重**：
后端产物比前端全（光电有 3 条轨，前端只显示 1 条）。
不去重，界面会画出三条几乎重合的航迹，看起来像数据出错。
`samples` 最多的那条保留，同数时按 `local_track_id` 字典序（结果稳定可复现）。

### 3. 三态关联语义

| 前端 state | 后端判定 | 语义 |
|---|---|---|
| `confirmed` | 在 `*_accepted.csv` | Hungarian 指派成功 |
| `pending` | rejected 且 `reason == not_selected_by_hungarian` | 过门限未被选中，需人工确认 |
| `unlinked` | rejected 且其它 reason | 明确不通过 |

后端 `associate.py:435` 已有 `not_selected_by_hungarian` 这个 reason 分支，
三态的数据基础已经存在，只需分流。

> ⚠️ **规则做成可配置**（`config/assoc_state_rules.json`），需算法负责人最终确认。

### 4. 失败即显式，不静默降级

后端不可用时，**绝不**退回前端自算 —— 那等于把两套算法的不一致重新引入界面。
正确做法：显式报「算法服务不可用」，让用户知道数据不可信。

`api-client.ts` 的 `ApiError` 携带 HTTP 状态与后端文案；
`meta.source` 字段标明数据是 `backend`（实时组装）还是 `cache`（命中缓存）。

## 运行

```bash
# 1. 装依赖
pip install -r services/api/requirements.txt

# 2. 起后端
./scripts/start-api.sh                 # → http://127.0.0.1:8000
# 文档： http://127.0.0.1:8000/api/docs

# 3. 起前端（自动代理 /api → 127.0.0.1:8000）
cd apps/es-big-screen && npx vite      # → http://127.0.0.1:3006
```

## 验证

```bash
# 契约三方同步
python3 scripts/check_contract_sync.py

# 往返无损（真实后端产物 → 契约 → 前端结构）
python3 scripts/verify_contract_roundtrip.py

# 端到端（无头浏览器）
cd apps/es-big-screen && node scripts/verify-phase1-e2e.mjs
```

### 当前实测结果

```
✓ 契约三方同步：JSON Schema ↔ Pydantic ↔ TypeScript

✓ Q1 后端产物 → 契约（JSON Schema）（0 处不合法）
✓ Q2 契约 → Pydantic
✓ Q3.1 契约可映射出前端快照结构
✓ Q3.2 时间戳精确匹配（匹配 265 点，最大时间偏差 0 ms）
✓ Q3.3 坐标一致（匹配 265 点，最大偏差 0.007071 m）
✓ ENU ↔ view_u/view_v 往返无损（最大误差 6.431e-13 m）

✓ 全部 9 项通过（浏览器端到端）
✓ vue-tsc --noEmit  0 错误
```

### API 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 + 后端产物就位状态 |
| GET | `/api/datasets` | 数据集注册表 |
| GET | `/api/datasets/{name}` | 单个数据集详情 |
| GET | `/api/snapshot` | **完整场景数据包**（主入口） |
| GET | `/api/surface/snapshot` | 水面域快照 |
| GET | `/api/association` | 仅关联结果 |
| GET | `/api/targets/{id}/track` | 单目标全航迹（「查看轨迹」用） |

## 阶段一**没有**做的事（留给阶段二）

- ❌ 前端未切换数据源 —— 画面仍是旧的静态 JSON
- ❌ `pipeline.ts` 未瘦身 —— 前端自算逻辑仍在（但已不被调用路径依赖）
- ❌ WebSocket `/api/stream` 未实现 —— 客户端封装已写好，服务端待做
- ❌ 水下域未接后端 —— 界面标注「水下为仿真演示数据」，
  契约里 `targets[].note` 明确标注，避免**假 confirmed**
- ❌ 偏差标定未落盘 —— 当前按数据集写死在 `adapters/bias.py`，
  应改为 `artifacts/{dataset}/calibration.json`
- ❌ 设备注册表未上移到后端 —— 当前 `bundle_builder` 仍从前端
  `public/water-security/data/` 读 `devices.json` / `targets.json` / `events.json`

## 下一步（阶段二）

1. **M2 转换器完善** —— 偏差标定落盘、设备注册表上移、
   三态规则配置化
2. **M4 前端切数据源** —— `store-adapter.ts` 把 API bundle 适配成
   现有 store 结构，**渲染层零改动**
3. **M8 WebSocket 实时化** —— 服务端 `/api/stream` + 前端重连

## 备份

前端在阶段一开工前已做双重备份：

- Git：`stash@{0}`（已 pop，工作区完整）+ 分支 `feature/phase1-contracts-api`
- 文件归档：`/root/backups/es-big-screen-20261201/frontend-src-20261201-160535.tar.gz`
  （361 个文件，含 `src/` `public/` `scripts/` `tools/` 等，已抽查关键文件）
