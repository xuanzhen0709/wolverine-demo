# Snapshot mid feature

读取 `stocks_norm_v3.CHN/snapshot@3s` 的买一、卖一价格，双边有效时计算 `(bid + ask) / 2`。
有效报价为有限正数；只有一边有效时取该边价格，双边均无效时输出 NaN。
不额外限制买卖价差或挂单量。

每天输出一个 Parquet 文件，列为 `date, secID, timeTag, mid`，均为 DOUBLE。
股票编码、排序及 ZSTD 压缩格式与 `mbo/base` 一致。
每天输出 242 个时间标签，覆盖 09:30–11:30、13:00–14:59，每分钟一行，末行为 15:01（timeTag=4821）。
13:00 独立输出一行，timeTag=2401。
09:30–11:30、13:00–14:57 和 15:01 只取标签时刻对应的 snapshot 帧，缺帧保留 NaN。
14:58、14:59 的 mid 固定为 NaN，标识字段正常填写；不使用 15:00 帧。

构建目标为 `wlsig-snapshot-mid`，安装后在项目根目录运行：

```bash
wl-sim snapshot/mid/wlsim.yml
```

日期范围由配置中的 `start/end` 指定，默认输出到 `/mnt/nas-intern/homes/zxuan/wolverine-demo/feature/mid/<YYYYMMDD>.parquet`。
