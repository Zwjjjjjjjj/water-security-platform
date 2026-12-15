# 数据归档上传说明

本文档记录「必须保留的数据集归档」的上传信息。

## 基本信息

| 项 | 值 |
|----|-----|
| 仓库 | `git@github.com:Zwjjjjjjjj/water-security-platform.git` |
| 分支 | `data/must-keep-archive`（孤儿分支，独立于 main 与代码分支） |
| 归档提交 | `4c187fc`（6 批提交） |
| 归档时间 | 2026-12-15 |
| 总体积 | 约 2.2G（29 个分片，每片 80MB） |

## 为什么切片

GitHub 单文件硬上限为 100MB。原始数据中有多个文件超过该限制
（两个原始数据包约 547M/559M、`.dat` 文件 439M/243M、`.glf` 94M），
因此用 `tar` 打包后 `split -b 80M` 切成 29 片，全部低于上限。

## 归档内容

| 项 | 原路径 (/root) | 说明 |
|----|----------------|------|
| GLF 声纳 | `data/` | `log_2025-06-19-203913.glf`、`parsed/`、采集记录 xlsx |
| DFKI 潜水员 | `Diver Tracking - Sonar/` | 4 组共 2386 张 jpg + csv |
| MTDSP 第 1 组 | `data_mtdsp1_full/` | AIS/雷达 CSV |
| MTDSP 第 2 组 | `data_mtdsp2/` | 含 IF/IQ `.dat` 大文件 |
| 原始数据包 | `20250305103638_2003_AT_413203610_1.zip` | 约 547M |
| 原始数据包 | `20250312101233_2003_AT_413203610_1 (1).zip` | 约 559M |
| 雷达/AIS | `RadarPWN_TTM_verified.zip` | NMEA |
| 数据集说明 | `海上目标数据共享计划（MTDSP）…使用说明.pdf` | |

## 如何还原

```bash
# 1. 校验分片完整性
sha256sum -c SHA256SUMS.txt

# 2. 合并并解包（part-aa, part-ab, … 按文件名顺序）
cat must-keep.tar.part-* | tar -xf - -C /目标目录
```

## 相关上传记录

- 代码快照：`feature/phase2-frontend-integration` 分支，提交 `971741a`
  （连接状态显示、断线自动恢复、重连后状态同步）
- 数据归档：`data/must-keep-archive` 分支，提交 `4c187fc`（本文档所在分支）
