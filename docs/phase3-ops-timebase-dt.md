# 阶段三（第一批）：运维固化 + 时基统一 + dt 收尾

> **状态**：已完成并验证。
> **基线**：`293acbe`（阶段二.5）
>
> 本批对应整体排期的**第 1、2 步**，以及 M3 的 `dt` 收尾。

---

## 一、这一批改了什么

| # | 事项 | 落地位置 |
|---|---|---|
| T1 | **API 自动启动 + 看门狗自愈** | `scripts/api-watchdog.sh`、`/etc/profile.d/water-security-api.sh` |
| T1b | **一键起栈脚本** | `scripts/dev-stack.sh` |
| T1c | **systemd unit（交付环境用）** | `deploy/water-security-api.service` |
| T2 | **前端统一读取后端时基** | 契约 `Meta.time_base_epoch_s` → `live-clock.ts` 的 `setTimeBase()` |
| T3 | **dt 复算并落进契约** | `services/api/adapters/pair_dt.py`、`scripts/compute_pair_dt.py` |

---

## 二、T1：API 自动启动与自愈

### 2.1 问题

后端此前**只在手动跑过一次后**才活着。容器/会话重启，或进程因 OOM 退出后，
前端就一直显示「算法服务不可用」—— 用户看到的现象是「浏览器打不开」，
其实前端活着，是后端死了。

### 2.2 为什么不用 systemd

本环境是容器，PID 1 是平台的 bash entrypoint：

```
$ systemctl is-system-running
offline
```

systemd 不可用，也没有 crontab。所以采用「**看门狗循环 + profile 钩子**」。

### 2.3 看门狗

```bash
scripts/api-watchdog.sh daemon   # 启动看门狗
scripts/api-watchdog.sh status   # 查健康
scripts/api-watchdog.sh stop     # 停
```

关键设计：

| # | 决策 | 理由 |
|---|---|---|
| 1 | 健康检查打 `/api/health` 而非「端口能连」 | 端口通不代表服务可用；`/api/health` 返回 `default_dataset` 才是真正就绪的标志 |
| 2 | 检查间隔 10s | 兼顾「掉线恢复快」与「不打满 CPU」 |
| 3 | 进程在但不健康 → **先宽限** | 预热约 20s，这期间进程活着但数据未就绪，不该被杀 |
| 4 | 拉起后等 60s 再判定失败 | 覆盖预热时间 |

### 2.4 profile 钩子

`/etc/profile.d/water-security-api.sh` 在每次 SSH 登录时拉起看门狗（幂等）。
放 `profile.d` 而非 `bashrc`，因为非交互式 SSH（`ssh host "cmd"`）不读 `bashrc`。

### 2.5 一键起栈

```bash
./scripts/dev-stack.sh          # 后端 + 前端
./scripts/dev-stack.sh api      # 只起后端
./scripts/dev-stack.sh status   # 看状态
```

**注意**：前端必须**前台跑**且不重定向输出 ——
Cursor 的 `vscode.tunnel-forwarding` 靠扫描 Vite 的 stdout 发现端口并建立
客户端侧代理。之前把输出重定向到文件（`> /tmp/vite.log`），隧道就再也
发现不了端口，表现为「容器内 curl 正常，但浏览器打不开」。

### 2.6 交付环境用 systemd

`deploy/water-security-api.service` 已写好，直接装：

```bash
sudo cp deploy/water-security-api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now water-security-api
```

**不要与看门狗叠加** —— systemd 自带 `Restart=always`，两个守护会互相抢端口。

### 2.7 实测

```
杀掉 uvicorn pid=8321
→ 1 秒后 watchdog 拉起新进程 pid=8517
→ /api/health 立即返回 200
```

---

## 三、T2：前端统一读取后端时基

### 3.1 发现的真实 bug（8 小时）

后端 CSV 的时间字段：

```
time_utc     = '2025-03-05 10:35:38.000'
time_epoch_s = 1741170938.0        ← 按 UTC 解读
```

前端原先写死：

```ts
export const DATASET_EPOCH_ISO = '2025-03-05T10:35:38'
export const DATASET_EPOCH_MS = new Date(DATASET_EPOCH_ISO).getTime()
```

这个字符串**没有时区后缀**，按 JS 规范被当作**浏览器本地时间**解析。
在东八区：

```
前端：1741142138000
后端：1741170938000
差  ：-8 小时
```

界面上所有绝对时间全线错位。

### 3.2 修法：契约透出权威时基

契约 `Meta` 新增 `time_base_epoch_s`（epoch **秒**）：

```
contracts/scenario_bundle.schema.json   ← 唯一真相源
services/api/schemas/bundle.py          ← Pydantic
apps/.../api-types.ts                   ← TS（脚本生成）
```

后端从 `calibration.json` 读取并透出：

```python
def _time_base_epoch_s(dataset: str) -> Optional[float]:
    calib = get_calibration(dataset)
    if calib.time_base_epoch_s:
        return float(calib.time_base_epoch_s)
    fallback = T0_EPOCH.get(dataset)
    return float(fallback) if fallback else None
```

前端改为运行时可设：

```ts
export function setTimeBase(epochSeconds: number | null | undefined): boolean
export function getTimeBaseMs(): number
```

`useWaterDemo.ts` 在拿到 bundle 后**立即**设置（必须在任何 `dataMsToEpoch` 调用之前）：

```ts
setTimeBase(bundle.meta?.time_base_epoch_s)
```

**离线模式**（`VITE_USE_API=0`）没有后端 meta，保留本地常量兜底 ——
静态数据本身就是按本地口径生成的，保持现状可避免新的偏移。

### 3.3 实测（浏览器时区 Asia/Shanghai）

| | 修复前 | 修复后 |
|---|---|---|
| 回放模式显示 | `2025-03-05 10:35:43` | `2025-03-05 18:35:43` |
| 对应 epoch | 1741142138000（错 8h） | 1741170938000 ✓ |

`18:35:43` (+08) 正是 epoch 1741170938.0 的本地表示。

---

## 四、T3：dt 复算（M3 收尾）

### 4.1 为什么原来没有 dt

后端 `associate.py` 的 `pair_score()` 把一条航迹插值到另一条的时间轴上，
逐点算空间残差，只把 `median_m / mean_m / overlap` 写进 accepted CSV，
**时间差从未落盘**。于是 `bundle_builder` 只能写 `"dt": None`。

### 4.2 dt 的定义

| 项 | 定义 |
|---|---|
| **单位** | 秒（内部）/ 毫秒（契约输出） |
| **含义** | 重叠段内逐配对点「另一方经过基准位置的时刻 − 基准时刻」 |
| **方向** | `dt = t_other − t_base`，正值表示**另一方更晚**观测到同一位置；契约里以 `track_a` 为基准 |
| **聚合** | 逐点 dt 的**中位数**（与 `median_m` 同口径，抗离群） |

**求解方法**：基准点 P_base 落在另一方相邻两点 P0/P1 之间；
另一方在该段内线性运动，故 `位置 lerp(P0,P1,w) ↔ 时刻 lerp(t0,t1,w)`。
把 P_base 投影到直线 P0→P1 求 w：

```
w = dot(P_base − P0, P1 − P0) / |P1 − P0|²
```

夹到 [0,1] 避免外推。

### 4.3 缺失条件（保留 null，不猜）

1. 重叠配对点数 < `MIN_OVERLAP_POINTS`（3）—— 样本太少不可信；
2. 夹住 t 的两点跨度 > `MAX_INTERP_SPAN_S`（300s）—— 跨度太大，插值等于外推；
3. 任一端点到 t 的距离 > `MAX_INTERP_DT_S`（15s）—— 超出插值窗；
4. 两条航迹时间范围**不相交**；
5. 源文件缺 `time_epoch_s`。

### 4.4 参数必须与后端一致

`MAX_INTERP_DT_S = 15.0`、`MAX_INTERP_SPAN_S = 300.0`、`MIN_OVERLAP_POINTS = 3`
—— 与 `services/target_standardization/association/associate.py` 完全一致。

复算结果与后端 `accepted` CSV 的 `overlap` **逐对吻合**（3 / 9 / 4 / 37 / 45 …），
证明配对逻辑与后端完全同源。

### 4.5 独立复核（用原始时间戳）

不用任何插值，直接比对各源的原始时间戳网格：

```
radar  ↔ optical_det_1：逐点差 = [0,0,0,0,+1,+1,+1,-1,-1,-1,…]  中位 0.0s
                              复算 dt |median| = 0.982s  ✓ 一致
ais    ↔ optical_det_1：逐点差 = [-18,-13,-8,-3,+2,+7,+13,+18,…]
                              复算 dt = -7.0s  ✓ 一致
```

### 4.6 顺带发现：accepted CSV 的偏差值与标定不一致

用 `calibration.json`（optical=+5.28, radar=0.0）复算：

| 候选对 | 后端 accepted | 复算（标定值） | 复算（模块默认 optical=+5.5） |
|---|---|---|---|
| optical_ais | median 14.9m | median **5.1m** | median **14.9m** ✓ |
| radar_ais | median 27.1m | median 4.8m | — |
| radar_optical | median 22.1m | median 5.9m | — |

结论：`accepted` CSV 是用 `associate.py` 的**模块默认值**
（`OPTICAL_BIAS_DEG = 5.5`、`RADAR_BIAS_DEG = -2.4`）生成的，
**不是**用落盘的标定值（+5.28 / 0.0）。

**这解释了标定文档里的实测结论**：
- 文档说「光电旋转 5.28° → 残差 0.0043 m」，而 accepted 表里是 14.9m；
- 文档说「雷达不补偿」，但 accepted 表明显带了 −2.4° 的补偿痕迹。

也就是说 **accepted CSV 与 `calibration.json` 的口径不一致**，
标定文件是在 accepted 之后才标定的、且未重新跑关联。

**影响**：`bundle_builder` 的 `candidates[].dist` 直接取自 accepted CSV，
所以界面上「残差」显示的是**旧口径**的值。
dt 不受影响（dt 是时间量，与空间偏差无关），但 `dist` 口径需要后续统一。

> **待办（未做）**：用标定值重跑 `run_associate.py`，刷新 accepted/rejected CSV，
> 或在 `bundle_builder` 里注明 `dist` 的口径来源。

---

## 五、验证

```
✓ 契约三方同步（JSON Schema ↔ Pydantic ↔ TypeScript）
✓ 契约往返无损（357 点，时间偏差 0 ms，坐标偏差 ≤0.007 m）
✓ vue-tsc --noEmit → 0 错误
✓ 阶段二端到端 25/25 通过（BASE_URL=http://127.0.0.1:3021）
✓ 离线端到端 11/11 通过（独立 VITE_USE_API=0 实例，端口 3008）
✓ 看门狗自愈实测：kill uvicorn → 1s 后自动恢复
✓ 时基实测：回放模式 18:35:43 == epoch 1741170938.0
✓ dt：21/21 候选对有值，取值 {0, -500, -1500, -2000, +7000} ms
```

---

## 六、尚未做（本批之外）

| # | 事项 | 归属 |
|---|---|---|
| 1 | `accepted` CSV 与标定口径不一致（见 §4.6） | M3 收尾 · 待算法负责人决策 |
| 2 | 前端时基的**离线模式**仍是本地常量 | 已知取舍，见 §3.2 |
| 3 | 前端连接状态指示灯 + 后端不可用时自动重连 | A 组剩余 |
| 4 | `/api/underwater/snapshot` | 排期第 3 步 |
| 5 | 真实声纳标定（GLF/DFKI → ENU，残差 < 10 m） | 排期第 3 步 · 独立风险项 |
| 6 | M5 存储与发布器 / M8 WebSocket / M7 告警 | 排期第 4 步 |
| 7 | Parquet 归档 / `/api/quality` / M6 接入编排 / M10 部署与 CI | 排期第 5 步 |
