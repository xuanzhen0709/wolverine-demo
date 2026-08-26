"""因子的申万一级行业 + 总市值中性化。

对每个截面（单日单时点）做 OLS：
    factor ~ 行业哑变量 + log(总市值)
取残差作为中性化后的因子。用 Frisch-Waugh 实现（组内去均值后对 size 一元回归），
与显式哑变量 OLS 数值等价，复杂度 O(n) 而非 O(n·k^2)。

市值取因子日的上一交易日，因为 DZ_StockPerformance.TotalMV 用当日收盘价计算，
当日值含当日收益，对盘中因子构成前视。
"""
import os
import numpy as np
import pandas as pd

# 行业/市值缓存由 build_neutralize_cache.py 从 JYDB 生成，体积大不入 git
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "neutralize_cache")


class Neutralizer:
    """按日期缓存行业/市值，对宽表因子逐行做截面中性化。

    宽表 = index 为 exchtime、columns 为 symbol，与 ic.ipynb 的 load_wide 一致。
    """

    def __init__(self, cache_dir=CACHE, min_valid=30, min_group=3,
                 winsor_mad=None, industry=True, size=True):
        ind = pd.read_parquet(os.path.join(cache_dir, "industry.parquet"))
        mv = pd.read_parquet(os.path.join(cache_dir, "total_mv.parquet"))
        meta = pd.read_parquet(os.path.join(cache_dir, "meta.parquet"))

        # 两张表列对齐到同一 symbol 轴，之后按列号索引，避免逐日 reindex
        self.symbols = ind.columns.to_numpy()
        assert (mv.columns.to_numpy() == self.symbols).all()
        self.col_of = {s: i for i, s in enumerate(self.symbols)}

        self.ind_mat = np.ascontiguousarray(ind.to_numpy(dtype=np.int32))
        self.ind_row = {int(d): i for i, d in enumerate(ind.index)}
        self.mv_mat = np.ascontiguousarray(mv.to_numpy(dtype=np.float64))
        self.mv_row = {int(d): i for i, d in enumerate(mv.index)}
        self.mv_date = {int(d): int(v) for d, v in meta.mv_date.items()}

        self.min_valid = min_valid      # 截面有效样本下限，不足则该行全 NaN
        self.min_group = min_group      # 行业成员数下限，不足的行业整组置 NaN
        self.winsor_mad = winsor_mad    # 因子按 MAD 缩尾的倍数，None 关闭；OLS 斜率不抗厚尾，需要时开
        self.use_industry = industry
        self.use_size = size

    # ---- 单日的行业 / log 市值，按给定 symbol 顺序取 ----
    def day_covariates(self, date, cols):
        date = int(date)
        if date not in self.ind_row:
            raise KeyError(f"{date} 不在缓存里，新增交易日后需重跑 build_neutralize_cache.py")
        idx = np.array([self.col_of.get(c, -1) for c in cols])
        known = idx >= 0

        ind = np.zeros(len(cols), dtype=np.int32)
        ind[known] = self.ind_mat[self.ind_row[date], idx[known]]

        mv = np.full(len(cols), np.nan)
        r = self.mv_row.get(self.mv_date.get(date, -1))
        if r is not None:
            mv[known] = self.mv_mat[r, idx[known]]

        with np.errstate(invalid="ignore", divide="ignore"):
            logmv = np.where(mv > 0, np.log(mv), np.nan)
        return ind, logmv

    @staticmethod
    def _winsor(y, k):
        med = np.median(y)
        mad = np.median(np.abs(y - med)) * 1.4826
        if not np.isfinite(mad) or mad <= 0:
            return y
        return np.clip(y, med - k * mad, med + k * mad)

    def _resid_one(self, y, ind, logmv):
        """单个截面的残差；返回与 y 等长、无效位置为 NaN 的数组。"""
        out = np.full(len(y), np.nan)
        ok = np.isfinite(y)
        if self.use_industry:
            ok &= ind > 0
        if self.use_size:
            ok &= np.isfinite(logmv)
        if ok.sum() < self.min_valid:
            return out

        yy = y[ok].astype(np.float64)
        gid = ind[ok] if self.use_industry else np.zeros(ok.sum(), dtype=np.int32)
        if self.winsor_mad:
            yy = self._winsor(yy, self.winsor_mad)

        # 组内去均值 = 对行业哑变量回归取残差；不做行业中性时全体算一组，等价于去截距
        codes, inv = np.unique(gid, return_inverse=True)
        cnt = np.bincount(inv, minlength=len(codes))
        yr = yy - (np.bincount(inv, weights=yy, minlength=len(codes)) / cnt)[inv]

        if self.use_size:
            s = logmv[ok].astype(np.float64)
            sr = s - (np.bincount(inv, weights=s, minlength=len(codes)) / cnt)[inv]
            den = sr @ sr
            if den > 0:
                yr -= (sr @ yr) / den * sr   # den==0：行业内市值无变异，size 无可解释部分

        if self.use_industry:
            yr[cnt[inv] < self.min_group] = np.nan   # 单成员行业残差恒为 0，是伪中性值

        out[np.flatnonzero(ok)] = yr
        return out

    def transform(self, wide, date):
        """宽表因子 -> 中性化残差，index/columns 不变。"""
        cols = wide.columns.to_numpy()
        ind, logmv = self.day_covariates(date, cols)
        X = wide.to_numpy(dtype=float)
        R = np.vstack([self._resid_one(X[i], ind, logmv) for i in range(len(X))])
        return pd.DataFrame(R, index=wide.index, columns=wide.columns)
