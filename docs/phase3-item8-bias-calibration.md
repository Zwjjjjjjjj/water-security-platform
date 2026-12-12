# 第 8 项：accepted CSV 与标定口径不一致 —— 根因与结论

> **状态**：根因已定位，结论待决策。
> **本文档取代** `docs/phase3-ops-timebase-dt.md` §4.6 的初步判断（那份文档的复算口径有误）。

---

## 一、原始问题

`docs/phase3-ops-timebase-dt.md` §4.6 记载：

> `accepted` CSV 是用 `associate.py` 的**模块默认值**（`OPTICAL_BIAS_DEG=5.5`、
> `RADAR_BIAS_DEG=-2.4`）生成的，**不是**用落盘的标定值（+5.28 / 0.0）。
> 结论：accepted CSV 与 `calibration.json` 的口径不一致。

初步复算给出的数字：

| 候选对 | 后端 accepted | 复算（标定值） | 复算（模块默认） |
|---|---|---|---|
| optical_ais | 14.9 m | 5.1 m | 14.9 m ✓ |
| radar_ais | 27.1 m | 4.8 m | — |
| radar_optical | 22.1 m | 5.9 m | — |

**这三个「复算（标定值）」的数字是错的** —— 见 §三。

---

## 二、真正的根因：两层各用各的 bias

系统里有**两处**独立的 bias 修正，它们用**不同的值**：

| 层 | 位置 | 用的值 | 产出 |
|---|---|---|---|
| **关联层** | `target_standardization/association/associate.py` | **模块常量** optical=5.5° / radar=−2.4° | accepted/rejected CSV 的 `median_m` → 契约 `dist` |
| **展示层** | `services/api/adapters/bundle_builder.py:1084-1090` | **标定文件** optical=5.28° / radar=0.0° | 前端画的航迹坐标 |

于是前端同时看到：

- **坐标** —— 展示口径（radar 没转、optical 转 5.28°）
- **残差** —— 关联口径（radar 转了 −2.4°、optical 转了 5.5°）

两者**不在同一坐标系**里。界面上的「残差 27.1 m」说的是「转过 −2.4° 的雷达轨」与「转过 5.5° 的 AIS 轨」之差，
而画出来的是「没转的雷达轨」与「转了 5.28° 的光电轨」。

实测量化（`scripts/diagnose_bias_layer_mismatch.py`）：

| 配对 | 关联 CSV（模块默认） | 展示口径（标定） | 差 |
|---|---|---|---|
| radar_ais | 27.1 m | **166.1 m** | 141.1 m |
| optical_ais | 16.1 m | 7.9 m | −8.2 m |
| radar_optical | 22.1 m | **165.8 m** | 145.0 m |

**这就是用户能直接看到的自相矛盾**：界面上「残差 27 m」，
但「航迹对比」图上两条线差了 150 m 以上。

---

## 三、为什么 §4.6 的复算数字是错的

§4.6 的复算**没有剔除 `ais_associated` 快照拷贝**。

雷达航迹 `radar/413203610.csv` 有 123 点，其中：

| `radar_measurement_kind` | 点数 | 含义 |
|---|---|---|
| `ais_associated` | **76** | **AIS 位置的快照拷贝**（不是雷达自己的测量） |
| `radar_detected` | 47 | 雷达实测点 |

`associate.py::load_candidates` 明确剔除前者：

```python
if sensor == "radar" and item.get("radar_measurement_kind") == "ais_associated":
    continue  # 快照拷贝不参与
```

§4.6 的复算把 76 个「AIS 位置的复制」当成雷达测量算了残差。
不旋转时它们与 AIS 天然重合 → 残差被拉到 4.8 m。

**复现验证**（同一批数据，只改是否剔除快照拷贝）：

| 样本口径 | radar_bias=0.0° | radar_bias=−2.4° |
|---|---|---|
| 含快照拷贝（123 点，§4.6 口径） | **4.8 m** | 163.8 m |
| 剔除快照拷贝（47 点，associate.py 口径） | **166.1 m** | **25.0 m** |

§4.6 的 4.8 m 精确落在第一行。

---

## 四、实测证据：哪个 bias 才对

### 4.1 独立复核方法

绕开 `associate.py` 全部逻辑，直接读 `tracks/` 下**原始航迹 CSV**：
自己读 ENU、自己做时间插值配对、自己施加不同 bias 旋转。
过滤口径与 `associate.py` 一致（剔除 `ais_associated` 快照拷贝）。

脚本：`scripts/verify_radar_bias_independent.py`

### 4.2 雷达：−2.4° 胜出

`radar:413203610 ↔ ais:413203610`（同 MMSI，真配对）：

| radar_bias | 中位残差 | 出处 |
|---|---|---|
| **−2.400°** | **25.0 m** | `associate.py` 模块默认 |
| −2.038° | 34.5 m | `alignment_site_yantai_optical.json` 实测 03-05 |
| −1.259° | 82.8 m | 同上 03-12 |
| 0.000° | 166.1 m | `calibration.json` 现值 |

残差随 bias 单调变化，**最小值在 −2.4°**。

### 4.3 光电：5.28° 胜出

`optical:optical_det_1@TV ↔ ais:413203610`：

| optical_bias | 中位残差 | 出处 |
|---|---|---|
| 5.000° | 21.2 m | |
| **5.280°** | **7.9 m** | `calibration.json` + 光电适配器文档 |
| 5.440° | 12.7 m | alignment 配置 03-12 |
| 5.500° | 16.1 m | `associate.py` 模块默认 |
| 5.681° | 27.5 m | alignment 配置 03-05 |

`optical:413203610@Inf ↔ ais:413203610`：5.28° → **5.1 m**，5.5° → 14.9 m。

### 4.4 结论

| 传感器 | 正确值 | 关联层现值 | 展示层现值 |
|---|---|---|---|
| optical | **5.28°** | 5.5° ✗ | 5.28° ✓ |
| radar | **−2.4°** | −2.4° ✓ | 0.0° ✗ |

**两层各对一半，都错一半。**

---

## 五、为什么 `calibration.json` 的 radar=0.0 是错的

`calibration.json` 的 evidence 写：

> 偏差非恒定（03-05 −2.038°、03-12 −1.259°，极差 0.779° > 0.5° 判据）→ 不可全局补偿

这条推理本身成立（偏差确实不是严格常量），
但它推出的是「**不应宣称是一个可全局补偿的常量**」，
不是「**应该设成 0**」。

把「不确定」编码成「0.0」，等于宣称「雷达没有偏差」——
而实测残差在 0.0° 时是 166.1 m，在 −2.4° 时是 25.0 m。
**0.0 不是「不知道」，0.0 是一个被证伪的具体值。**

同时 `services/api/adapters/bias.py` 的模块文档也写着：

> 雷达补偿：引入 **188 m** 系统误差 → 雷达-AIS 关联从 confirmed 滑到 unlinked

—— 188 m ≈ 166 m + 旋转引入的额外量级，方向一致。

**佐证**：`radar_cutdata_adapter.py` 第 8 条已核验：
CDT 极坐标参考点比 AIS 极坐标参考点偏东约 159 m，3.9 km 处对应约 2.4° 方位差。
这正是 −2.4° 的物理来源 —— **它不是拟合出来的，是几何推出来的。**

---

## 六、A 阶段对照实验结果

同一批原始数据、同一套门限，把标定值显式传给 `run_associate.py`：

```bash
python3 run_associate.py \
  --alignment-dir output/system/alignment/mtdsp_0305 \
  --output-dir /tmp/assoc_A_calib \
  --optical-bias-deg 5.28 --radar-bias-deg 0.0
```

脚本：`scripts/compare_assoc_calibration.py`

### 6.1 ① 空间残差逐对比较

| 配对 | 基线（5.5 / −2.4） | 对照（5.28 / 0.0） | Δ |
|---|---|---|---|
| radar:413203610 ↔ ais:413203610 | 27.1 | **153.4** | +126.3 |
| radar_reconstructed:R21 ↔ ais:413203610 | 35.5 | **155.9** | +120.4 |
| optical:413203610@Inf ↔ ais:413203610 | 14.9 | **5.1** | −9.8 |
| optical:413203610@TV ↔ ais:413203610 | 14.9 | **5.1** | −9.8 |
| optical:optical_det_1@TV ↔ ais:413203610 | 16.1 | **7.9** | −8.2 |
| radar:413203610 ↔ optical:optical_det_1@TV | 22.1 | **163.8** | +141.7 |
| radar_reconstructed:R13 ↔ optical:optical_det_1@TV | 20.7 | **168.4** | +147.7 |
| radar_reconstructed:R19/R2/R20/R4 ↔ optical:optical_det_1@TV | 589.3 / 590.3 / 595.7 / 597.2 | 763.6 / 764.8 / 770.1 / 771.9 | +163~175 |

### 6.2 ② 关联三态变化

| 组 | accepted 基线 → 对照 | 变化 |
|---|---|---|
| radar_ais | 2 → 2 | 无（但残差 27.1 → 153.4，均 < 200 m 门限） |
| optical_ais | 3 → 3 | 无（残差改善） |
| radar_optical | **8 → 4** | **4 对被淘汰，1 对被放行** |

具体变化及原因：

| 配对 | 变化 | 原因 |
|---|---|---|
| R13 ↔ optical:optical_det_1@TV | accepted → rejected | 残差 20.7 → 168.4，**超过 Hungarian 一对一约束**（同一条 R13 被分配给了 @Inf），落选原因 `not_selected_by_hungarian` |
| R13 ↔ optical:413203610@Inf | rejected → accepted | 残差 22.6 → 168.4，仍 < 600 m 门限，被指派选中 |
| R19 ↔ optical:optical_det_1@TV | accepted → rejected | 残差 589.3 → 763.6 **> 600 m 门限** |
| R2 ↔ optical:optical_det_1@TV | accepted → rejected | 残差 590.3 → 764.8 **> 600 m 门限** |
| R20 ↔ optical:optical_det_1@TV | accepted → rejected | 残差 595.7 → 770.1 **> 600 m 门限** |
| R4 ↔ optical:optical_det_1@TV | accepted → rejected | 残差 597.2 → 771.9 **> 600 m 门限** |

**关键**：那 4 对被淘汰的重建碎片，基线残差是 **589.3 / 590.3 / 595.7 / 597.2 m**
—— 距 600 m 门限只有 **2.8 ~ 10.7 m**。

也就是说：**基线把它们放进 accepted，是靠 −2.4° 旋转「刚好」把残差压到门限内的。**
换成 0.0° 后残差涨到 763~772 m，超门限被淘汰。

这四对的共同特征：都是**重建碎片**（radar_reconstructed），
对应的是**错误的关联**（真值评估里它们 mmsi_fp 的判定也不成立 —— 重建航迹无 MMSI）。

**因此：radar_optical 8 → 4 不是「标定值错了」，而是「基线那 4 对本就是勉强过门限的误关联」。**
把它们淘汰反而**提高了**关联质量。

### 6.3 ③ 时间残差 dt

- dt 由 `services/api/adapters/pair_dt.py` 从**原始航迹 CSV** 复算，
  与 bias（空间偏差补偿）**无关** → 同一配对的 dt 标定前后完全一致 ✓
- 但 accepted 集合变了（13 对 → 9 对），集合的 dt 汇总统计随之变化：
  - 消失的 5 对 dt：[radar_optical] R13↔optical_det_1@TV、R19/R2/R20/R4 ↔ optical_det_1@TV
  - 新增的 1 对 dt：[radar_optical] R13↔optical:413203610@Inf

---

## 七、待决策事项

### 7.1 修法 A（更新产物）—— 已验证

把 `calibration.json` 改成实测最优值，重跑 `run_associate.py`：

```json
"bias_deg": { "optical": 5.28, "radar": -2.4, "ais": 0.0 }
```

预期效果（已用扫描验证）：

| 组合 | radar_ais 主目标 | optical_ais | radar_optical 主对 | 入选 ra/oa/ro |
|---|---|---|---|---|
| 5.28 / **−2.4** | **27.1 m** | **7.9 m** | **16.8 m** | 2 / 3 / **4** |
| 5.28 / 0.0 | 153.4 m | 7.9 m | 163.8 m | 2 / 3 / 4 |
| 5.5 / −2.4 | 27.1 m | 16.1 m | 22.1 m | 2 / 3 / **8** |
| 5.5 / 0.0 | 153.4 m | 16.1 m | 149.0 m | 2 / 3 / 4 |

**optical=5.28 + radar=−2.4 是唯一同时让三层残差都最优的组合。**

### 7.2 修法 B（固定配置入口）—— 待实施

`run_associate.py` / `multisensor_system.py` 的入口改为
**统一读 `calibration.json`**，不再用模块常量。
这样以后重新标定 → 重跑 → 口径自动一致，不会再漂。

### 7.3 连带必须处理的

1. **`bundle_builder.py` 的展示层** 用的已经是 `calibration.json`，
   改成 radar=−2.4 后自动跟随，无需改代码 ✓
2. **`adapters/bias.py` 的 DEFAULT_CALIBRATION** 兜底值（全部 0.0）
   需要重新审视 —— 对未标定数据集，radar=0.0 已被证伪
3. **`calibration.json` 的 evidence 文案** 要改 ——
   radar 那条现在写「不可全局补偿」，但实测 −2.4° 明显优于 0.0°，
   应改为「跨数据集非严格常量，取本数据集实测最优值」
4. **重新生成 `pair_dt`**（accepted 集合变了）
5. **回归验收**：`verify_contract_roundtrip.py`、`verify_m6.py`、
   前端 `vue-tsc`、界面残差与三态核对

---

## 八、验证脚本清单

| 脚本 | 作用 |
|---|---|
| `scripts/compare_assoc_calibration.py` | A 阶段对照：逐对残差 + 三态变化 + dt 影响 |
| `scripts/verify_radar_bias_independent.py` | 独立复核：绕开 associate.py，从原始 CSV 扫 bias 曲线 |
| `scripts/verify_radar_bias_model.py` | 旋转 vs 平移模型辨析 |
| `scripts/diagnose_bias_layer_mismatch.py` | 根因定位：关联层 vs 展示层口径不一致的量化 |
