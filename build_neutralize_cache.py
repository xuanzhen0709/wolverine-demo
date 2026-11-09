"""从 JYDB 拉取行业/市值，按因子日期对齐成宽表缓存。

产出 neutralize.CACHE 指向的目录（仓库根目录 neutralize_cache/，不入 git）：
  industry.parquet  index=因子日期, columns=symbol, values=申万一级行业代码(int32, 0=缺失)
  total_mv.parquet  index=交易日,   columns=symbol, values=总市值(float32, 元)
  meta.parquet      因子日期 -> 取市值用的上一交易日
"""
import os
import numpy as np
import pandas as pd
from sqlalchemy import create_engine

from neutralize import CACHE   # 缓存目录与使用侧共用一处定义
from utils import SW_INDUSTRY_SWITCH_DATE

DSN = "mssql+pymssql://public_data:public_data@dbs.cfi/JYDB"
FACTOR_ROOT = "output/mid"          # 只用来取日期表，任一因子目录均可

SW_OLD, SW_NEW = 24, 38             # 申万2014版 / 申万(新)
MARKET = {83: "SH", 90: "SZ"}


def to_int(ts, default):
    """datetime -> YYYYMMDD 整数；NaT 取 default。"""
    s = pd.to_datetime(ts)
    return np.where(s.isna(), default,
                    s.dt.year * 10000 + s.dt.month * 100 + s.dt.day).astype(np.int64)


def main():
    os.makedirs(CACHE, exist_ok=True)
    engine = create_engine(DSN)

    dates = np.array(sorted(int(d) for d in os.listdir(FACTOR_ROOT) if d.isdigit()))
    print(f"因子日期 {len(dates)} 个: {dates[0]} .. {dates[-1]}")

    # symbol <-> InnerCode / CompanyCode；X 开头是退市后的历史代码，与 6 位交易代码无关
    secu = pd.read_sql("""
        SELECT InnerCode, CompanyCode, SecuCode, SecuMarket FROM SecuMain
        WHERE SecuCategory=1 AND SecuMarket IN (83,90) AND SecuCode NOT LIKE 'X%'""", engine)
    secu["symbol"] = secu.SecuCode + "." + secu.SecuMarket.map(MARKET)
    assert secu.symbol.is_unique
    symbols = np.array(sorted(secu.symbol))
    col_of = {s: i for i, s in enumerate(symbols)}
    print(f"A股 symbol {len(symbols)} 个")

    # ---- 行业：区间表 -> 逐日展开 ----
    ind = pd.read_sql(f"""
        SELECT CompanyCode, Standard, InfoPublDate, CancelDate, FirstIndustryCode
        FROM DZ_ExgIndustry
        WHERE Standard IN ({SW_OLD},{SW_NEW}) AND FirstIndustryCode IS NOT NULL""", engine)
    ind["start"] = to_int(ind.InfoPublDate, 0)
    ind["end"] = to_int(ind.CancelDate, 99999999)      # CancelDate 为空 = 至今有效
    ind["code"] = ind.FirstIndustryCode.astype(np.int32)
    ind = ind.merge(secu[["CompanyCode", "symbol"]], on="CompanyCode")
    ind["col"] = ind.symbol.map(col_of).astype(np.int32)

    ind_mat = np.zeros((len(dates), len(symbols)), dtype=np.int32)
    for std in (SW_OLD, SW_NEW):
        # 遵循项目统一切换日；各版本内部再按历史有效区间取分类。
        rows = (np.flatnonzero(dates < SW_INDUSTRY_SWITCH_DATE) if std == SW_OLD
                else np.flatnonzero(dates >= SW_INDUSTRY_SWITCH_DATE))
        g = ind[ind.Standard == std]
        start, end, code, col = g.start.values, g.end.values, g.code.values, g.col.values
        for r in rows:
            d = dates[r]
            m = (start <= d) & (end > d)
            ind_mat[r, col[m]] = code[m]
        print(f"Standard={std}: {len(rows)} 天, 区间 {len(g)} 条")

    industry = pd.DataFrame(ind_mat, index=pd.Index(dates, name="date"), columns=symbols)
    industry.to_parquet(os.path.join(CACHE, "industry.parquet"))

    # ---- 总市值：按交易日存原值，滞后一天在使用侧做 ----
    mv_mat = np.full((len(dates), len(symbols)), np.nan, dtype=np.float32)
    inner_to_col = dict(zip(secu.InnerCode, secu.symbol.map(col_of)))
    # 需要覆盖到首个因子日的上一交易日，故起点前推
    lo = f"{dates[0]//10000 - 1}-01-01"
    cal = pd.read_sql(f"""
        SELECT DISTINCT TradingDay FROM DZ_StockPerformance
        WHERE TradingDay >= '{lo}' ORDER BY TradingDay""", engine)
    cal = pd.Series(to_int(cal.TradingDay, 0)).values
    cal = cal[cal <= dates[-1]]
    row_of = {d: i for i, d in enumerate(cal)}
    mv_mat = np.full((len(cal), len(symbols)), np.nan, dtype=np.float32)

    for yr in range(int(str(cal[0])[:4]), int(str(cal[-1])[:4]) + 1):
        chunk = pd.read_sql(f"""
            SELECT InnerCode, TradingDay, TotalMV FROM DZ_StockPerformance
            WHERE TradingDay >= '{yr}-01-01' AND TradingDay < '{yr+1}-01-01'
              AND TotalMV IS NOT NULL AND TotalMV > 0""", engine)
        d = pd.Series(to_int(chunk.TradingDay, 0))
        r = d.map(row_of)
        c = chunk.InnerCode.map(inner_to_col)
        ok = r.notna() & c.notna()
        mv_mat[r[ok].astype(int).values, c[ok].astype(int).values] = \
            chunk.TotalMV[ok].astype(np.float32).values
        print(f"{yr}: {len(chunk)} 行, 落表 {int(ok.sum())}")

    total_mv = pd.DataFrame(mv_mat, index=pd.Index(cal, name="date"), columns=symbols)
    total_mv.to_parquet(os.path.join(CACHE, "total_mv.parquet"))

    # ---- 因子日 -> 上一交易日 ----
    prev_idx = np.searchsorted(cal, dates, side="left") - 1
    assert prev_idx.min() >= 0, "首个因子日之前没有交易日"
    meta = pd.DataFrame({"date": dates, "mv_date": cal[prev_idx]}).set_index("date")
    meta.to_parquet(os.path.join(CACHE, "meta.parquet"))

    print(f"\nindustry {industry.shape}  total_mv {total_mv.shape}")
    print(f"行业覆盖率 {(ind_mat > 0).mean():.4f}  市值覆盖率 {np.isfinite(mv_mat).mean():.4f}")


if __name__ == "__main__":
    main()
