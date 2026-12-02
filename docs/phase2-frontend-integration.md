# 阶段二：前端切后端数据源 + 水下 N 元关联后端化

> **状态**：已完成，验证全通。
> **分支**：`feature/phase2-frontend-integration`（父提交 `af02ffa` 阶段一）
>
> 阶段一建立了统一契约与 FastAPI 骨架，但前端**仍在读静态 JSON**
> 并**在浏览器内自算航迹关联**。阶段二把「算法结论」彻底交给后端。

---

## 一、这一阶段改了什么

| # | 事项 | 落地位置 |
|---|---|---|
| M2a | 偏差标定落盘 + 配置化读取 | `config/datasets/{ds}/calibration.json` |
| M2b | 设备/目标/事件注册表上移后端 | `config/datasets/{ds}/registry.json` |
| M2c | 三态关联映射规则配置化 | `config/assoc_state_rules.json` |
| M2d | **水下 N 元关联后端化** | `services/api/adapters/underwater_assoc.py` |
| M4a | 契约 bundle → 前端 store 适配层 | `integration/store-adapter.ts` |
| M4b | 前端数据源切换（可降级） | `useWaterDemo.ts` |
| M4c | 前端关联改读后端结果 | `integration/pipeline.ts` |

---

## 二、核心原则

| # | 原则 | 落地方式 |
|---|---|---|
| **P1** | 单一算法源 | 前端不得出现任何代价计算/门限判定/指派逻辑 |
| **P2** | 契约先行 | 前后端从同一 JSON Schema 生成类型，CI 拦截漂移 |
| **P3** | 失败即显式 | 后端不可用 → 界面显示「算法服务不可用」，**绝不静默降级** |

### P3 为什么这么重要

静默降级听起来是「容错」，实际是**把两套算法的口径混进同一个界面**：
后端说「已确认 5 条」，前端悄悄退回自算说「已确认 4 条」，
用户看到的数字既不是后端的也不是前端的 —— 无法追溯。

所以 `useWaterDemo.ts` 里：

```ts
if (!USE_API) {
  /* 离线演示：显式开关 VITE_USE_API=0 */
  const d = await loadDemoData(assetBase)
  ...
}

/* API 模式：失败即抛错，不退回静态数据 */
const health = await fetchHealth()
if (!health.default_dataset) {
  throw new Error(`${API_UNAVAILABLE_MSG}：后端未发现任何可用数据集`)
}
```

---

## 三、水下 N 元关联后端化（本次最实质的改动）

### 3.1 为什么必须后端算

水面是**异构三源**（AIS / 雷达 / 光电），量纲与误差特性不同，
用「两两配对 + 全局编号」表达最贴切；
水下是**同构多声纳**（S01/S02/S03），测的都是「距离 + 方位」，
关联结论的语义是「**这几个声纳共同指向了同一个水下目标**」——
必须表达成**簇**（N 元组），而不是两两连线。

阶段一结束时后端水下域是 `has_data: false`，界面上「水下关联簇 = 0」。

### 3.2 复用现成引擎

```
services/two_sonar_association/src/
├── n_way_align.py            NWayAligner        —— N 声纳对齐公共时间轴
└── n_partite_association.py   NPartiteAssociator —— 锚点 + 扩展的 N 元簇搜索
```

`adapters/underwater_assoc.py` 负责把契约数据喂进去、把结论取出来。

### 3.3 关键：局部航迹号必须先匿名化

**这是整个改动最容易做错、也最能决定「结论是真的还是假的」的一点。**

算法在**不知道真值**的前提下工作。若直接拿 `U001` 这种真值编号当局部航迹号，
算法就等于「作弊」 —— 它只要把同名轨迹配到一起即可，
根本没有验证「能否从观测中重新发现关联」。

所以流程是：

```
真值 U001/S01  →  匿名 S01_L02      （真值与局部号无关，随机分配）
真值 U001/S02  →  匿名 S02_L03
真值 U001/S03  →  匿名 S03_L03
                      ↓
              N 元簇搜索（算法不知道真值）
                      ↓
              簇 {S01_L02, S02_L03, S03_L03}
                      ↓
              映射回真值 → U001
```

匿名化由 `anonymize_local_tracks()` 完成，固定种子 `42`（保证可复现）。

### 3.4 参数：数据集自带配置

共享的 `services/two_sonar_association/config/n_sonar_association.json`
是给 **DFKI 像素域仿真**用的：位置门限 30 **像素**（约 0.45 m）。

本数据集的声纳观测已解算到统一 ENU（**米**），
实测跨站残差中位数 8~17 m —— 直接套用会把所有配对判成不通过。

所以数据集自带 `config/datasets/mtdsp_0305/underwater_assoc.json`：

```json
{
  "anchor_sensor_id": "S01",
  "max_time_gap_s": 0.3,
  "position_gate_m": 60.0,
  "position_threshold_m": 30.0,
  "position_var_m2": 25.0,
  "cluster_confirm_cost": 0.35,
  "cluster_pending_cost": 0.6
}
```

`position_var_m2 = 25`（σ = 5 m）不是随手填的：
合成声纳的实测残差中位数就在这个量级。取 1.0 会让马氏距离分量恒为 1.0，
代价被完全吃掉，判定失去意义。

### 3.5 性能：预热 + 缓存

N 元簇搜索要遍历三声纳两两代价，约 **18 s**。

- **缓存**：按「数据指纹 + 参数」缓存。关联是离线批处理结论，
  不随回放时刻变 —— 前端反复请求不同 `time_ms` 不会重算。
- **预热**：`main.py` 启动时在**后台线程**里算一次。
  不阻塞启动（服务立刻可接收请求），但前 20 秒内水下簇是空的。
  若等到首屏请求才现算，前端会卡在「加载中」20 秒，看起来像服务挂了。

实测：预热完成后 `/api/snapshot` 响应 **0.48 s**。

### 3.6 实测结果

```
簇 UW001 → U001  confirmed  mean_cost=0.1526  pass_ratio=1.00
簇 UW002 → U002  confirmed  mean_cost=0.1546  pass_ratio=1.00
簇 UW003 → U003  confirmed  mean_cost=0.2794  pass_ratio=1.00
```

三个水下目标全部找到对应的三声纳簇，代价均在确认门限（0.35）内。

---

## 四、契约扩展

### 4.1 `Cluster.display_id`

界面上「全局目标列」列的是 `U001`，若簇那栏写 `UW001`，
同一个东西两个名字，用户根本对不上。

故契约加 `display_id`：

```json
"Cluster": {
  "properties": {
    "global_id":  { "description": "簇编号（后端生成，如 UW001）" },
    "display_id": { "description": "展示用全局目标号（如 U001）" }
  }
}
```

前端 `pipeline.ts` 用 `display_id` 作为 `globalId`。

### 4.2 唯一真相源链路

```
contracts/scenario_bundle.schema.json   ← 唯一真相源
services/api/schemas/bundle.py          ← Pydantic（运行时校验）
apps/.../integration/api-types.ts       ← TS（编译期类型，脚本生成）
scripts/check_contract_sync.py          ← 双向字段比对，CI 用
```

本次 `display_id` 的加入走的就是这条链路：
改 schema → 改 Pydantic → `gen_ts_types.py` 重新生成 → `check_contract_sync.py` 通过。

---

## 五、前端适配层

### 5.1 为什么需要 `store-adapter.ts`

后端返回**统一契约**，前端消费的是 `demo-engine.loadDemoData()` 那套结构。
场景组件（`ChartSceneV2.vue` / `SceneUnderwaterV2.vue`）与四个模块
都是**像素级敏感**的 —— 改一个字段名就可能让船体贴图错位几十像素。

所以适配层的输出与 `loadDemoData()` 的结果**逐字段对齐**，
于是 `VITE_USE_API=0`（离线）与 `=1`（在线）两条路径
下游代码完全相同 —— **渲染层零改动**。

### 5.2 适配层不做任何算法

```ts
export function adaptBundle(bundle: ScenarioBundle): AdaptedData {
  // ...
  /* 后端关联结果 —— 前端不再自算 */
  assoc_backend: bundle.association,
  data_source: 'api',
}
```

关联三态、代价、门限判定一律读后端结果。

### 5.3 `pipeline.ts` 瘦身

```ts
if (data?.assoc_backend) {
  return buildAssocModuleFromBackend(data, data.assoc_backend, ...)
}
/* 离线模式（VITE_USE_API=0）没有后端结果，才走自算分支 */
```

前端仍保留**标准化**与**时空对齐**的统计 ——
它们是**展示层统计**，不是关联算法。

---

## 六、验证

### 6.1 契约

```
✓ 契约三方同步（JSON Schema ↔ Pydantic ↔ TypeScript）
✓ 契约往返无损：265 点，时间偏差 0 ms，坐标最大偏差 0.007071 m
✓ ENU ↔ view_u/view_v 往返误差 6.431e-13 m
```

### 6.2 类型

```
✓ vue-tsc --noEmit → 0 错误
```

### 6.3 在线端到端（`scripts/verify-phase2-e2e.mjs`）

```
【1】后端 API 与契约
  ✓ 后端健康检查 status=ok
  ✓ 快照含契约必需字段
  ✓ 快照含融合航迹 fused[]           —— fused=6
  ✓ 快照含声纳帧 sonar_frames[]       —— sonar_frames=61
  ✓ 快照含演示时间轴 timeline          —— keyframes=5
  ✓ 后端关联三态计数非空               —— {"confirmed":5,"pending":2,"unlinked":14}
  ✓ 后端水下 N 元簇非空               —— clusters=3 states=[confirmed×3]
  ✓ 水下簇每个声纳各一条航迹

【2】前端代理
  ✓ Vite 代理 /api 可达

【3】API 模式渲染
  ✓ 页面标题正确 / 无报错 / 有内容
  ✓ 水面监视 渲染有内容 · 感知设备 6 · 目标 4
  ✓ 水下监视 渲染有内容 · 感知设备 6 · 目标 4
  ✓ 关联「水面确认」与后端一致      —— 前端=5 后端=5
  ✓ 关联「水面待确认」与后端一致    —— 前端=2 后端=2
  ✓ 关联「水下关联簇」与后端一致    —— 前端=3 后端=3
  ✓ 关联模块有统一编号 chips

【4】后端不可用时显式报错（不静默降级）
  ✓ 显示「算法服务不可用」
  ✓ 不显示旧的目标列表

【5】控制台
  ✓ 无 JS 运行时错误

  结果：25/25 通过
```

### 6.4 离线端到端（`scripts/verify-offline-e2e.mjs`）

```
✓ 离线模式无报错 / 有内容
✓ 离线模式未请求后端 API —— api 调用 0 次
✓ 水面监视 / 水下监视 渲染有内容
✓ 关联三态计数非零 —— 已确认=4 待确认=0
✓ 无 JS 运行时错误

  结果：11/11 通过
```

> 两种模式的关联计数**不同**（在线 5/2/3 vs 离线 4/0/3）——
> 这是**预期的**：在线走后端 Hungarian + 配置化三态规则，
> 离线走前端自算。阶段二的目标不是让两者数字相同，
> 而是让**在线模式的口径唯一且可追溯**。

---

## 七、当前运行状态

```
后端    http://127.0.0.1:8000   （文档 /api/docs）
前端    http://127.0.0.1:3006   （/api 已代理到 8000）
离线前端 http://127.0.0.1:3007   （VITE_USE_API=0）
```

启动脚本：`scripts/start-api.sh`（含健康检查轮询）。

---

## 八、尚未做（阶段三候选）

1. **WebSocket 服务端** —— 客户端封装（`RealtimeClient`，指数退避重连）已就绪，
   服务端 `/api/stream` 未实现。
2. **告警确认闭环** —— `/api/alerts/{id}/ack` 未实现。
3. **数据质量指标端点** —— `/api/quality` 未实现。
4. **实时声纳/光电数据接入** —— 当前水下域仍是合成演示数据，
   `sonar_pipeline` 的真实产物（GLF/DFKI）因坐标系未解出（`glf_sensor.enu_valid=False`）
   尚未接入。
5. **前端时基统一** —— 后端已有 `time_base_epoch_s`，
   前端 `live-clock.ts` 仍用本地锚点推导。
