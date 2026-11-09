# Return targets

## 30 分钟

`return_30min(T) = mid(T + 30 自然分钟) / mid(T) - 1`，按同一日期、同一股票查找目标时刻。
午休计入这 30 分钟。当前或目标 mid 缺失、无对应目标时刻时，结果为 NaN。

| 当前标签 | 目标时刻 / 结果 |
|---|---|
| 09:30–11:00 | 10:00–11:30 |
| 11:01–11:30 | 午休时段无对应标签，NaN |
| 13:01–14:27 | 13:31–14:57 |
| 14:28–14:30 | 目标为 14:58–15:00，mid 已按规则置空，NaN |
| 14:31–15:00 | 无对应标签，NaN |

输入为 `output/feature/mid/<YYYYMMDD>.parquet`。
输出为 `label/return_30min/<YYYYMMDD>.parquet`，列为
`date, secID, timeTag, return_30min`，均为 DOUBLE。
标识字段、行顺序和 row group 与输入一致，每只股票每天保留 241 行；NaN 保存为浮点值，采用 ZSTD 压缩。

在项目根目录运行：

```bash
python compute_return_30min.py --start 20260828 --end 20260828 --workers 8
```

`--input-dir`、`--output-dir` 可指定目录；`--start`、`--end` 均为包含端点的日期范围。
省略日期范围时处理输入目录中的所有 Parquet 文件。

按日期文件分配到多个进程，`--workers`（或 `-j`）控制进程数，默认 8。
每个任务独立读取一天的 mid 并写出对应日期的 target；选择多个日期时可并行计算。
`--workers 1` 使用单个工作进程。进度按各日期实际完成的顺序输出。

## 隔日同时点

`compute_return_1d.py` 在输入 mid 文件按日期排序后，取紧邻的下一个文件日期 `d_next`，计算：

```text
return_1d(d, T) = mid(d_next, T) * AdjFactor(d_next)
                 / (mid(d, T) * AdjFactor(d)) - 1
```

两日按 `secID/timeTag` 对齐，输出使用当日的日期和股票池。只保留以下 9 个时间点：

| 时刻 | timeTag |
|---|---:|
| 09:30 | 0 |
| 10:00 | 600 |
| 10:30 | 1200 |
| 11:00 | 1800 |
| 11:30 | 2400 |
| 13:30 | 3001 |
| 14:00 | 3601 |
| 14:30 | 4201 |
| 14:57 | 4741 |

任一日的 mid 或 AdjFactor 缺失、非有限正数，或下一日无该股票，则该位置为 NaN，不继续跳到更后的日期。
输入目录的最后一天没有后续文件，仍输出 9 个时间点，label 全为 NaN。
复权因子来自 `--refdata-dir/<YYYYMMDD>/refdata_v3.csv`，默认目录为
`/mnt/zxuan/nas-3/ProcessedData/reference_data`。某日因子文件不存在时，对应跨日收益全为 NaN。

输出为 `label/return_1d/<YYYYMMDD>.parquet`，列为 `date, secID, timeTag, return_1d`，
均为 DOUBLE，NaN 保存为浮点值，采用 ZSTD 压缩，每个时间点一个 row group。

```bash
python compute_return_1d.py --start 20260828 --end 20260828 --workers 8
```

`--start/--end` 仅限制输出日期，查找下一日时会使用输入目录中的全部文件；
因此上例仍会读取 20260831 的 mid 和复权因子。目录参数和多进程参数与 30 分钟脚本相同。
