# 必须保留的数据集归档

原始数据体积约 2.2G，超过 GitHub 单文件 100MB 上限，因此用 `tar` + `split` 切成 80MB 分片。

## 内容清单

| 项 | 原路径 (/root) | 说明 |
|----|----------------|------|
| GLF 声纳 | `data/` | `log_2025-06-19-203913.glf`、`parsed/`、采集记录 xlsx |
| DFKI 潜水员 | `Diver Tracking - Sonar/` | 4 组共 2386 张 jpg + csv |
| MTDSP 第 1 组 | `data_mtdsp1_full/` | AIS/雷达 CSV |
| MTDSP 第 2 组 | `data_mtdsp2/` | 含 IF/IQ `.dat` 大文件 |
| 原始数据包 | `20250305103638_2003_AT_413203610_1.zip` | 547M |
| 原始数据包 | `20250312101233_2003_AT_413203610_1 (1).zip` | 559M |
| 雷达/AIS | `RadarPWN_TTM_verified.zip` | NMEA |
| 数据集说明 | `海上目标数据共享计划（MTDSP）…使用说明.pdf` | |

## 如何还原

```bash
# 1. 校验分片完整性
sha256sum -c SHA256SUMS.txt

# 2. 合并分片并解包（按文件名顺序）
cat must-keep.tar.part-* | tar -xf - -C /目标目录
```

## 注意

- 分片必须全部下载齐全，缺一片就无法解包。
- 建议下载到同一目录后再执行 `cat`，顺序由文件名 `part-aa/ab/ac…` 保证。
