# 变更说明

## [2.0.1] - 2026-12-16

### 背景

最新会议（如 RAN#114）的提案在「按号直下」模式下无法命中，例如 `RP-262922`：

- 3GPP 官方会议表 `DynaReport/Meetings-RP.htm` 中 `RP-114` 行为"空壳行"（有 label 与日期，
  但暂无 docs 目录链接与 TDoc 号段），原解析会因缺少 docs 链接而丢弃整行，导致候选会议只到 113；
- 从而手动指定 114 也无法定位。而文件本身是存在的：
  `https://www.3gpp.org/ftp/tsg_ran/TSG_RAN/TSGR_114/Docs/RP-262922.zip`（HEAD 200）。

根因：定位强依赖会议表单一行，索引缺行即失败。下载本质上只需要「目录 URL + 文件名」，
索引只应负责把 TDoc 号翻译成候选目录，因此本次将定位重构为**多来源候选 + 有限探测**。

### 主要变更

1. **多来源定位（`tdoc_direct.py`）**
   - 汇集成候选来源并按优先级排列后去重、按接近度排序、做有限 HEAD 探测（命中即停）：
     - **S0 手工 URL**：`--base` 直给 Docs 目录 URL，**零索引**、最高优先
     - **S1 会议表真区间**：`Meetings-<code>.htm` 中带 docs 链接 + 号段的行
     - **S2 空壳行派生**：保留有 label/日期但无 docs 链接的行（如 `RP-114`），
       fpath 优先按 FTP 真实目录对齐，否则由最近有链接行派生（`TSGR_113` → `TSGR_114`）
     - **S3 FTP 目录列举**：实时列举组根下会议目录（如 `TSGR_114..118`），比会议表更新
     - **S4 号码外推**：尾号大于最新区间上界时，按 `N+1..N+EXTRAPOLATE_K` 生成候选；
       用 TDoc 号年份前缀（`262922` → 2026）与空壳行日期年份交叉验证，同年优先
2. **候选列表与排序修正**
   - `_estimate_bounds()`：对"上方无有区间行"的空壳行，上界设为 `+inf`，新会议不再被排远；
   - `suggest_meetings(..., year_hint)`：年份一致的候选优先，打破空壳行并列；
     候选会议列表现可显示 `RP-114` 并排在首位。
3. **GUI（`tdoc_gui.pyw`）**
   - 模式③新增「Docs 目录 URL(可选)」输入框（填了走 `--base`，零索引直下）；
   - 「刷新索引缓存」勾选框同时作用于「检索候选会议」（此前只作用于下载子进程）；
   - 模式③接多来源定位核心（`tdoc_direct.py`）。
4. **配置与参数**
   - 新增 CLI：`--extrapolate` / `--no-extrapolate`、`--extrapolate-k N`、`--ftp-list` / `--no-ftp-list`
   - 新增配置键：`EXTRAPOLATE=1`、`EXTRAPOLATE_K=3`、`FTP_LIST=1`（见 `tdoc_direct.env.example`）
   - `direct_index.json` 增加 `version` 字段，`tool` 为 `tdoc_direct`；
     `_direct_log.csv` 增加 `sources` 列记录候选来源

### 兼容性

- 原有 CLI 参数与配置键行为保持；新来源默认启用，可用 `--no-extrapolate` / `--no-ftp-list` 关闭。
- 文件覆盖为同名入口：`tdoc_direct.py` 与 `tdoc_gui.pyw`（均为 v2.0.1 实现）。

### 验证

| 项目 | 结果 |
|---|---|
| `RP-262922` 自动定位并下载 | 成功（`TSGR_114`，123133 B 有效 zip） |
| 候选检索 `RP-262922` | 首项 `RP-114`（2026-12-07） |
| `--base` 零索引直下 | 成功，且不解析会议表 |
| 关闭外推时便捷兜底 | `scan` 路径仍可命中 |
| 回归 `R1-2607107` | 命中 `tsg_ran/WG1_RL1/TSGR1_126b`（区间） |
| 回归 `RP-261575` | 命中 `tsg_ran/TSG_RAN/TSGR_113`（区间） |
| GUI 构建 | 无界面构建正常（46 widgets） |
