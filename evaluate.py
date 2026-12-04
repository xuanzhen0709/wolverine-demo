"""一站式 1day 因子评估：python -B evaluate.py xxx/factor [-j 8]
    [--ic-start 20230101 --ic-end 20261231] [--eval-dir DIR]。

factor 下为 YYYYMMDD.parquet，列 date/secID/timeTag 和一个因子列；多列时
用 --factor-col 指定。输出到 xxx/eval，且仅写入 ic.csv、group_return.csv、
group_return.png、index.csv、index_backtest.png、group_backtest.png。

默认读取2023--2026年的因子日文件计算逐年IC/RankIC和20分组收益；
--ic-start/--ic-end 控制年度统计的日期范围（含两端），缺数据年份为NaN。
年度指标对各 date/timeTag 截面等权；IC 至少2个有限配对，
Spearman 并列取平均名次。20组按有限因子升序、secID破并列等人数切分，
再在组内平均有限 return_1d，避免以未来标签可用性改变组界；不足20只或
因子常量时整截面为NaN。收益CSV为小数，柱状图为bp。
direction由所选统计区间各年未四舍五入的RankIC按原规则确定，默认使用全部四年。
IC/RankIC CSV保留12位有效数字，避免在0.01门槛处因三位小数舍入误判。
--eval-dir 可将六个评估文件写入独立目录，便于保留已有结果。

筛选仅用决策时点状态：历史代码、已知上市日、年龄>=60交易日(上市日0)、
已公告且已生效的ST、当时停牌、当时close与当日官方涨跌停价；未知或
无效上市信息/价格/边界剔除。13:00沿用11:30价格，15:01取末行。

回测调用项目 backtest/group_backtest.py 和 index_backtest.py 的账户入口，
2025--2026，10:00至15:01八账户，分组10组、费用开启、停牌冻结；指数
信号为同日同一指数池 direction*factor 的平均并列百分位排名。回测沿用
原内核交易/状态处理，不把年度筛选替换为回测原有票池。累计收益为简单
求和，MDD为含起点0的累计超额曲线绝对回撤；年度MDD各自从0开始。

数据依赖：NAS return_1d、/mnt/nas-intern/homes/zxuan_output/wolverine-demo/feature/mbo、ProcessedData/reference_data及calendar、JYDB_DSN(环境或
项目.env)，以及回测模块原有 /data 缓存。回测中间文件在NAS临时目录，
退出时清理。正常运行不打印日志；失败保留异常信息而不生成额外报告。
"""
import os
import sys

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
for _variable in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_variable] = '1'

import argparse
import contextlib
import multiprocessing
import shutil
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy.stats import rankdata

PROJECT = Path(__file__).resolve().parent
DATA = Path('/mnt/nas-intern/homes/zxuan_output/wolverine-demo')
RAW = Path('/mnt/zxuan/nas-3/ProcessedData')
LABEL_ROOT = DATA / 'return_1d'
FEATURE_ROOT = DATA / 'feature/mbo'
TICK_ROOT = Path('/mnt/nas-intern/homes/mjzhao/1min_tick/close')
YEARS = (2023, 2024, 2025, 2026)
BACKTEST_YEARS = (2025, 2026)
TAGS = (0, 600, 1200, 1800, 2401, 3001, 3601, 4201, 4821)
PRICE_TAGS = (0, 600, 1200, 1800, 2400, 3001, 3601, 4201, 4821)
PRICE_ROWS = (0, 30, 60, 90, 120, 150, 180, 210, 240)
KEYS = ['date', 'secID', 'timeTag']
GROUP_POOLS = ('TOP4000', 'zz1000', 'zz500', 'hs300')
INDEX_POOLS = ('hs300', 'zz500', 'zz1000')
POOL_NAMES = dict(TOP4000='TOP4000', hs300='HS300', zz500='ZZ500', zz1000='ZZ1000')
OUTPUT_FILES = {'ic.csv', 'group_return.csv', 'group_return.png', 'index.csv',
                'index_backtest.png', 'group_backtest.png'}
REFERENCE = {}


def read_parquet(path, columns=None):
    with pq.ParquetFile(path, pre_buffer=True) as source:
        return source.read(columns=columns, use_threads=False).to_pandas(use_threads=False)


def load_reference(start):
    """父进程加载历史参考表；数据库连接不传给fork子进程。"""
    from sqlalchemy import create_engine, text

    dsn = os.environ.get('JYDB_DSN')
    if dsn is None:
        dsn = next(line.split('=', 1)[1] for line in (PROJECT / '.env').read_text().splitlines()
                   if line.startswith('JYDB_DSN='))
    stocks = """SELECT InnerCode, CompanyCode, SecuCode, SecuMarket, SecuCategory, ListedDate
                FROM SecuMain WHERE SecuCategory=1 AND SecuMarket IN (83,90)
                AND LEN(SecuCode)=6 AND SecuCode NOT LIKE '%[^0-9]%'"""
    engine = create_engine(dsn)
    with engine.connect() as connection:
        securities = pd.read_sql_query(text(stocks), connection)
        aliases = pd.read_sql_query(text(f"""
            SELECT c.InnerCode,c.SecuCode,c.SecuMarket,c.BeginDate,c.StopDate
            FROM DZ_CodeChange c JOIN ({stocks}) s ON c.InnerCode=s.InnerCode
            WHERE c.CodeDefine=1 AND c.SecuMarket IN (83,90)
            AND LEN(c.SecuCode)=6 AND c.SecuCode NOT LIKE '%[^0-9]%'
        """), connection)
        events = pd.read_sql_query(text(f"""
            SELECT e.ID,e.InnerCode,e.InfoPublDate,e.SecurityAbbr,e.SpecialTradeTime
            FROM DZ_SpecialTrade e JOIN ({stocks}) s ON e.InnerCode=s.InnerCode
        """), connection)
        halts = pd.read_sql_query(text(f"""
            SELECT p.InnerCode,p.SuspendDate,p.SuspendTime,p.ResumptionDate,p.ResumptionTime
            FROM DZ_SuspendResumption p JOIN ({stocks}) s ON p.InnerCode=s.InnerCode
            WHERE p.ResumptionDate>=:start OR p.ResumptionDate IS NULL
        """), connection, params={'start': pd.Timestamp(str(start))})
    engine.dispose()
    calendar = np.asarray((RAW / 'calendar/ChinaTradingDates.txt').read_text().split(), dtype=np.int64)
    return prepare_reference(securities, aliases, events, halts, calendar)


def prepare_reference(securities, aliases, events, halts, calendar):
    securities, aliases, events, halts = (frame.copy() for frame in (securities, aliases, events, halts))
    for frame in (securities, aliases):
        frame['secID'] = frame.SecuCode.astype(int) + frame.SecuMarket.map({83: 2000000, 90: 1000000})
    for frame, columns in ((securities, ['ListedDate']), (aliases, ['BeginDate', 'StopDate']),
                           (events, ['InfoPublDate', 'SpecialTradeTime']),
                           (halts, ['SuspendDate', 'ResumptionDate'])):
        for column in columns:
            frame[column] = pd.to_datetime(frame[column], errors='coerce')
    # 缺失简称不是解除ST的证据，不覆盖此前已知状态。
    events = events.loc[events.SecurityAbbr.notna() & events.SecurityAbbr.str.strip().ne('')].copy()
    events['is_st'] = events.SecurityAbbr.str.contains('ST', case=False, na=False)
    events = events.sort_values(['SpecialTradeTime', 'InfoPublDate', 'ID'])
    # 日期未知的停牌不能构造区间；正常源数据应始终有开始日期。
    assert halts.SuspendDate.notna().all(), 'Unknown suspension start date.'
    halts['start'] = halts.SuspendDate.dt.normalize() + pd.to_timedelta(halts.SuspendTime.map(lambda value: clock_offset(value, False)))
    halts['end'] = halts.ResumptionDate.dt.normalize() + pd.to_timedelta(halts.ResumptionTime.map(lambda value: clock_offset(value, True)))
    assert (halts.end.isna() | halts.end.ge(halts.start)).all(), 'Invalid suspension interval.'
    calendar = np.asarray(calendar, dtype=np.int64)
    assert np.all(np.diff(calendar) > 0)
    listed = securities.ListedDate.dt.strftime('%Y%m%d').fillna('99999999').astype(np.int64)
    positions = np.searchsorted(calendar, listed)
    securities['listing_index'] = positions
    # 原始日历从2008起。此前上市的股票年龄以首日为起点的下界判定，
    # 只要下界>=60就必然满足阈值，不将其年龄重置后当作新股。
    known_day = np.isin(listed, calendar) | (listed < calendar[0])
    securities['known_listing'] = securities.ListedDate.notna() & known_day
    return dict(securities=securities, aliases=aliases, events=events, halts=halts, calendar=calendar)


def clock_offset(value, resumption):
    """JYDB时钟字符串；未知停牌时间从当日0点，未知复牌时间至翌日0点。"""
    if pd.isna(value) or str(value).strip() == '':
        return pd.Timedelta(days=1 if resumption else 0)
    if isinstance(value, (int, float, np.integer, np.floating)):
        # 未知数字单位不能按pandas默认的纳秒解释为已知的盘中时间。
        assert value == 0, 'Nonzero numeric suspension clock has an unknown unit.'
        return pd.Timedelta(0)
    text = str(value).strip()
    assert not text.replace('.', '', 1).isdigit() or float(text) == 0, 'Numeric suspension clock has an unknown unit.'
    if text in ('0', '0.0'):
        return pd.Timedelta(0)
    if text.count(':') == 1:
        text += ':00'
    result = pd.to_timedelta(text)
    assert pd.Timedelta(0) <= result < pd.Timedelta(days=1), 'Invalid suspension clock.'
    return result


def stock_status(date, secids, reference=None):
    reference = REFERENCE if reference is None else reference
    securities, aliases = reference['securities'], reference['aliases']
    day = pd.Timestamp(str(date))
    active = aliases.loc[aliases.BeginDate.le(day) & (aliases.StopDate.isna() | aliases.StopDate.gt(day))]
    # 有历史代码记录的证券只使用当日有效别名，不能把未来/现行代码倒灌到过去。
    plain = securities.loc[~securities.InnerCode.isin(aliases.InnerCode)]
    historical = securities.drop(columns='secID').merge(active[['InnerCode', 'secID']], on='InnerCode', validate='one_to_many')
    mapping = pd.concat([plain, historical], ignore_index=True).set_index('secID')
    assert not mapping.index.duplicated().any(), 'Ambiguous historical security code.'
    status = mapping.reindex(secids).copy()
    status['known_listing'] = status.known_listing.eq(True)
    status['age'] = np.searchsorted(reference['calendar'], date) - status.listing_index
    return status


def decision_time(date, tag):
    clock, seconds = ('09:30', tag * 3) if tag <= 2400 else ('13:00', (tag - 2401) * 3)
    return pd.Timestamp(f'{date} {clock}') + pd.Timedelta(seconds=int(seconds))


def eligible_stocks(frame, status, now, reference=None):
    reference = REFERENCE if reference is None else reference
    events, halts = reference['events'], reference['halts']
    available = events.loc[events.SpecialTradeTime.le(now) & events.InfoPublDate.le(now)]
    last = available.drop_duplicates('InnerCode', keep='last').set_index('InnerCode').is_st
    st = status.InnerCode.map(last).eq(True).to_numpy()
    suspended = halts.loc[halts.start.le(now) & (halts.end.isna() | halts.end.gt(now)), 'InnerCode']
    price, upper, lower = (frame[name].to_numpy(float) for name in ('close', 'LimitUp', 'LimitDown'))
    valid = np.isfinite(price) & np.isfinite(upper) & np.isfinite(lower)
    valid &= (lower > 0) & (upper > lower) & (price > lower) & (price < upper)
    valid &= status.known_listing.to_numpy(bool) & status.SecuCategory.eq(1).to_numpy() & status.age.ge(60).to_numpy()
    valid &= ~st & ~status.InnerCode.isin(suspended).to_numpy()
    return valid


def load_prices(date):
    if date < 20250101:
        stem = TICK_ROOT / str(date) / f'close-{date}'
        codes = np.fromfile(str(stem) + '.uv2.npy', dtype='S32')
        exchange = np.char.rpartition(codes, b'.')[:, 2]
        secids = codes.astype('S6').astype(np.int64) + np.where(exchange == b'SH', 2000000,
                                                               np.where(exchange == b'SZ', 1000000, -10**9))
        values = np.fromfile(str(stem) + '.data.npy', dtype='<f8').reshape(239, len(codes))
        # 239行源缺14:58/14:59，末行238就是15:01。
        rows = (*PRICE_ROWS[:-1], 238)
        return pd.DataFrame({'secID': np.tile(secids, 9), 'timeTag': np.repeat(TAGS, len(secids)),
                             'close': values[list(rows)].reshape(-1)})
    frame = read_parquet(FEATURE_ROOT / f'{date}.parquet', ['secID', 'timeTag', 'close'])
    frame = frame.loc[frame.timeTag.isin(PRICE_TAGS)].copy()
    frame['timeTag'] = frame.timeTag.map(dict(zip(PRICE_TAGS, TAGS)))
    return frame


def load_limits(date):
    ref = read_parquet(RAW / 'reference_data' / str(date) / 'refdata_v3.parquet',
                       ['Ticker', 'Exchange', 'LimitUp', 'LimitDown'])
    ref = ref.loc[ref.Exchange.isin(['SH', 'SZ']) & ref.Ticker.str.fullmatch(r'\d{6}', na=False)].copy()
    ref['secID'] = ref.Ticker.astype(int) + ref.Exchange.map({'SH': 2000000, 'SZ': 1000000})
    return ref[['secID', 'LimitUp', 'LimitDown']]


def pearson(x, y):
    x, y = x - x.mean(), y - y.mean()
    return float(np.clip(x @ y / np.sqrt((x @ x) * (y @ y)), -1, 1))


def section_statistics(frame, column):
    x, y = (frame[name].to_numpy(float) for name in (column, 'return_1d'))
    paired = np.isfinite(x) & np.isfinite(y)
    ic = rankic = np.nan
    if paired.sum() >= 2:
        a, b = x[paired], y[paired]
        if np.ptp(a) > 0 and np.ptp(b) > 0:
            ic, rankic = pearson(a, b), pearson(rankdata(a), rankdata(b))
    finite = np.isfinite(x)
    x, y = x[finite], y[finite]
    ids = frame.secID.to_numpy()[finite]
    valid_y = y[np.isfinite(y)]
    mean = valid_y.mean() if len(valid_y) else np.nan
    groups = np.full(20, np.nan)
    if len(x) >= 20 and np.ptp(x) > 0:
        order = np.lexsort((ids, x))
        for group, selected in enumerate(np.array_split(order, 20)):
            returns = y[selected]
            returns = returns[np.isfinite(returns)]
            if len(returns):
                groups[group] = returns.mean()
    return ic, rankic, groups, mean


def evaluate_day(task):
    path, column = task
    date = int(path.stem)
    factor = read_parquet(path, KEYS + [column])
    assert factor.date.eq(date).all() and not factor.duplicated(KEYS).any()
    assert set(factor.timeTag) == set(TAGS), 'Expected nine 1day factor timeTags.'
    label = read_parquet(LABEL_ROOT / path.name, KEYS + ['return_1d'])
    frame = factor.merge(label, on=KEYS, how='left', validate='one_to_one')
    frame = frame.merge(load_prices(date), on=['secID', 'timeTag'], how='left', validate='one_to_one')
    frame = frame.merge(load_limits(date), on='secID', how='left', validate='many_to_one')
    status = stock_status(date, factor.secID.unique())
    result = []
    for tag, section in frame.groupby('timeTag', sort=True):
        keep = eligible_stocks(section, status.reindex(section.secID), decision_time(date, tag))
        ic, rankic, groups, mean = section_statistics(section.loc[keep], column)
        result.append((date, int(tag), ic, rankic, *groups, mean))
    return result


def annual_statistics(files, column, workers):
    global REFERENCE
    REFERENCE = load_reference(int(files[0].stem))
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context('fork')) as pool:
        rows = [row for day in pool.map(evaluate_day, [(file, column) for file in files], chunksize=2) for row in day]
    names = ['date', 'timeTag', 'IC', 'RankIC', *[f'G{i}' for i in range(1, 21)], 'mean']
    detail = pd.DataFrame(rows, columns=names)
    yearly = detail.groupby(detail.date // 10000)[names[2:]].mean().reindex(YEARS)
    yearly.index.name = None
    return yearly[['IC', 'RankIC']], yearly[[f'G{i}' for i in range(1, 21)]], yearly['mean']


def choose_direction(rankic):
    values = np.asarray(rankic, dtype=float)
    values = values[np.isfinite(values) & (values != 0)]
    assert len(values), 'No finite nonzero annual RankIC to determine direction.'
    positive, negative = values > 0, values < 0
    if positive.sum() != negative.sum():
        return 1 if positive.sum() > negative.sum() else -1
    ranks = rankdata(-np.abs(values), method='average')
    # 绝对值降序名次和更小者胜；名次和仍相等时固定使用+1。
    return 1 if ranks[positive].sum() <= ranks[negative].sum() else -1


def max_drawdown(returns):
    curve = np.r_[0., np.cumsum(np.asarray(returns, float))]
    return float(np.max(np.maximum.accumulate(curve) - curve))


def index_statistics(daily):
    periods = [daily.loc[daily.date // 10000 == year, 'return'].to_numpy(float) for year in (2025, 2026)]
    periods.append(daily['return'].to_numpy(float))
    return [float(values.sum()) if len(values) else np.nan for values in periods] + [
        max_drawdown(values) if len(values) else np.nan for values in periods]


def aligned_signals(files, column, codes):
    result = np.full((len(files), len(TAGS), len(codes)), np.nan)
    for row, file in enumerate(files):
        frame = read_parquet(file, KEYS + [column])
        frame['code'] = (frame.secID.astype(np.int64) % 1000000).astype(str).str.zfill(6)
        assert not frame.duplicated(['code', 'timeTag']).any()
        pivot = frame.pivot(index='timeTag', columns='code', values=column)
        result[row] = pivot.reindex(index=TAGS, columns=codes).to_numpy(float)
    result[~np.isfinite(result)] = np.nan
    return result


def ranked_signals(raw, membership, direction):
    result = np.full_like(raw, np.nan)
    for row in range(len(raw)):
        for step in range(raw.shape[1]):
            selected = membership[row] & np.isfinite(raw[row, step])
            if selected.any():
                result[row, step, selected] = rankdata(direction * raw[row, step, selected]) / selected.sum()
    return result


def run_backtests(files, column, direction, workers, work):
    sys.path.insert(0, str(PROJECT / 'backtest'))
    import group_backtest as group_engine
    import index_backtest as index_engine

    dates = [int(file.stem) for file in files]
    group_daily, index_daily = {}, {}
    first_data = group_engine.GroupData(dates[0], dates[-1], 'TOP4000')
    np.testing.assert_array_equal(first_data.dates, dates)
    codes = first_data.codes.copy()
    raw = aligned_signals(files, column, codes)
    raw_path, codes_path = work / 'raw_signals.npy', work / 'signal_codes.npy'
    np.save(raw_path, raw)
    np.save(codes_path, codes)
    for universe in GROUP_POOLS:
        output = work / ('group_' + universe)
        (output / 'logs').mkdir(parents=True)
        tasks = [dict(step=step, dates=dates, universe=universe, fee=True, halt_policy='freeze',
                      output=str(output), signal_cache_path=str(raw_path), signal_codes_path=str(codes_path))
                 for step in range(1, 9)]
        with ProcessPoolExecutor(max_workers=min(workers, 8), mp_context=multiprocessing.get_context('spawn')) as pool:
            rows = [row for account in pool.map(group_engine.run_account, tasks) for row in account]
        detail = pd.DataFrame(rows)
        assert detail.groupby(['date', 'group']).account.nunique().eq(8).all()
        group_daily[universe] = detail.groupby(['date', 'group'], sort=True)['return'].mean().reset_index()
    for universe in INDEX_POOLS:
        data = index_engine.NativeData(dates[0], dates[-1], backdays=900, benchmark=universe)
        np.testing.assert_array_equal(data.codes, codes)
        np.testing.assert_array_equal(data.research_dates, dates)
        key = POOL_NAMES[universe]
        membership = np.asarray(data[key][data.start_index:], dtype=bool)
        signals = ranked_signals(raw[:, 1:], membership, direction)
        output = work / ('index_' + universe)
        (output / 'logs').mkdir(parents=True)
        (output / 'final_state').mkdir()
        np.save(output / 'signals.npy', signals)
        np.save(output / 'signal_codes.npy', codes)
        tasks = [dict(account=step, output=str(output), dates=dates, dump_weights=False,
                      universe=universe, signal_root=str(output)) for step in range(1, 9)]
        results = index_engine.execute_accounts(tasks, min(workers, 8), data if workers == 1 else None)
        detail = pd.DataFrame([row for account in results for row in account['rows']])
        index_daily[universe] = index_engine.aggregate(detail, dates)
    return group_daily, index_daily


def plot_outputs(name, direction, groups, mean, group_daily, index_daily, output):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from matplotlib.ticker import PercentFormatter

    red, green, blue = '#ca5347', '#16877d', '#1f5f9f'
    fig, axes = plt.subplots(1, len(YEARS), figsize=(6 * len(YEARS), 5), sharey=True)
    axes = np.atleast_1d(axes)
    for ax, year in zip(axes, YEARS):
        values = groups.loc[year].to_numpy(float) * 10000
        positions = np.arange(1, 21)
        ax.bar(positions, values, color=np.where(values >= 0, red, green))
        ax.axhline(0, color='0.3', lw=.8)
        if np.isfinite(mean.loc[year]):
            ax.axhline(mean.loc[year] * 10000, color='0.5', ls='--', label='Universe mean')
            ax.legend(frameon=False)
        ax.set(title=str(year), xlabel='Factor group (ascending)', xticks=positions)
        ax.tick_params(axis='x', labelsize=8)
        ax.set_axisbelow(True)
        ax.grid(axis='y', ls=':', alpha=.35)
        ax.spines[['top', 'right']].set_visible(False)
    axes[0].set_ylabel('Mean next-day return (bp)')
    fig.suptitle(name, fontsize=18)
    fig.tight_layout()
    fig.savefig(output / 'group_return.png', dpi=150)
    plt.close(fig)

    def decorate(ax, dates):
        ax.axhline(0, color='0.4', lw=.8)
        boundary = pd.Timestamp('2026-01-01')
        if dates.min() < boundary <= dates.max():
            ax.axvline(boundary, ls='--', color='0.4', lw=.8)
            ax.text(boundary, 1., ' 2026', transform=ax.get_xaxis_transform(), va='top', color='0.35')
        ax.yaxis.set_major_formatter(PercentFormatter(1))
        ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=(1, 4, 7, 10)))
        ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))
        ax.tick_params(axis='x', rotation=30)
        ax.grid(alpha=.3)

    fig, axes = plt.subplots(1, 3, figsize=(24, 6), sharey=True)
    for ax, universe in zip(axes, INDEX_POOLS):
        daily = index_daily[universe]
        dates = pd.to_datetime(daily.date.astype(str))
        ax.plot(dates, daily['return'].cumsum(), color=blue, lw=1.5)
        metrics = index_statistics(daily)
        ax.set_title(f'{POOL_NAMES[universe]} | excess 2025 {metrics[0]:+.2%} / MDD {metrics[3]:.2%}; '
                     f'2026 {metrics[1]:+.2%} / MDD {metrics[4]:.2%}', fontsize=11)
        decorate(ax, dates)
    axes[0].set_ylabel('Simple cumulative excess return')
    period = f'{dates.min():%Y-%m-%d} to {dates.max():%Y-%m-%d}'
    fig.suptitle(f'{name} | direction {direction:+d} | index signal: rank\n{period} | 8 accounts | '
                 'simple cumulative | commission 2.5 bp; sell tax 5 bp', fontsize=14)
    fig.tight_layout(rect=(0, 0, 1, .88))
    fig.savefig(output / 'index_backtest.png', dpi=150)
    plt.close(fig)

    fig, axes = plt.subplots(2, 2, figsize=(20, 12), sharey=True)
    long_group, short_group = (10, 1) if direction == 1 else (1, 10)
    handles = {}
    for ax, universe in zip(axes.flat, GROUP_POOLS):
        wide = group_daily[universe].pivot(index='date', columns='group', values='return').cumsum()
        dates = pd.to_datetime(wide.index.astype(str))
        for group in range(1, 11):
            color = red if group == long_group else green if group == short_group else str(.83 - .05 * group)
            lw = 2.4 if group in (long_group, short_group) else .9
            label = f'G{group}'
            if group == long_group:
                label += ' (high) long' if group == 10 else ' (low) long'
            elif group == short_group:
                label += ' (high) short' if group == 10 else ' (low) short'
            handles[group], = ax.plot(dates, wide[group], color=color, lw=lw, label=label,
                                     zorder=4 if group in (long_group, short_group) else 2)
        spread = wide[long_group].iloc[-1] - wide[short_group].iloc[-1]
        ax.set_title(f'{POOL_NAMES[universe]} | long-short {spread:+.1%}', fontsize=16)
        ax.set_ylabel('Simple cumulative net return')
        decorate(ax, dates)
    order = [long_group, short_group] + [group for group in range(1, 11) if group not in (long_group, short_group)]
    fig.legend([handles[group] for group in order], [handles[group].get_label() for group in order],
               loc='lower center', ncol=5, frameon=False, bbox_to_anchor=(.5, .01))
    fig.text(.5, .10, f'Red: long group G{long_group}; green: short group G{short_group}. '
             'Grey: other groups, darker = higher factor. Group returns are not sign-reversed.', ha='center')
    fig.suptitle(f'{name} | direction {direction:+d}\n{period} | 10 groups | 8-account daily mean | after fees', fontsize=18)
    fig.subplots_adjust(left=.07, right=.98, top=.87, bottom=.18, hspace=.35, wspace=.12)
    fig.savefig(output / 'group_backtest.png', dpi=150)
    plt.close(fig)


@contextlib.contextmanager
def quiet_output():
    """同时抑制Python与原生库写到stdout/stderr的正常日志。异常在恢复后输出。"""
    sys.stdout.flush()
    sys.stderr.flush()
    saved = os.dup(1), os.dup(2)
    with open(os.devnull, 'w') as sink:
        try:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                yield
        finally:
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])


def run(args):
    global YEARS
    YEARS = tuple(range(args.ic_start // 10000, args.ic_end // 10000 + 1))
    factor = args.factor_dir.absolute()
    all_files = sorted(factor.glob('[0-9]' * 8 + '.parquet'))
    files = [file for file in all_files if args.ic_start <= int(file.stem) <= args.ic_end]
    assert files, 'No factor daily parquet files in the annual-statistics date range.'
    names = set(pq.ParquetFile(files[0]).schema.names) - set(KEYS)
    column = args.factor_col
    if column is None:
        assert len(names) == 1, 'Multiple factor columns: specify --factor-col.'
        column = names.pop()
    assert column in set(pq.ParquetFile(files[0]).schema.names)
    output = args.eval_dir.absolute() if args.eval_dir is not None else factor.parent / 'eval'
    output.mkdir(parents=True, exist_ok=True)
    work_root = DATA / 'codex/eval_pipeline'
    work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='run_', dir=work_root) as temporary:
        work = Path(temporary)
        os.environ['MPLCONFIGDIR'] = str(work / 'mplconfig')
        ic, groups, mean = annual_statistics(files, column, args.workers)
        direction = choose_direction(ic.RankIC)
        backtest_files = [file for file in all_files if int(file.stem) // 10000 in BACKTEST_YEARS]
        assert len(backtest_files) >= 2, 'Need at least two 2025--2026 factor dates.'
        group_daily, index_daily = run_backtests(backtest_files, column, direction, args.workers, work)
        # 所有计算成功后再写最终六个文件；回测明细与绘图库缓存只留临时目录。
        final = work / 'final'
        final.mkdir()
        ic.to_csv(final / 'ic.csv', float_format='%.12g')
        groups.to_csv(final / 'group_return.csv', float_format='%.12g')
        index = pd.DataFrame([index_statistics(index_daily[pool]) for pool in INDEX_POOLS],
                             index=[POOL_NAMES[pool] for pool in INDEX_POOLS],
                             columns=['2025 excess', '2026 excess', 'all excess', '2025 mdd', '2026 mdd', 'all mdd'])
        index.to_csv(final / 'index.csv', float_format='%.12g')
        plot_outputs(column, direction, groups, mean, group_daily, index_daily, final)
        assert {path.name for path in final.iterdir()} == OUTPUT_FILES
        for name in sorted(OUTPUT_FILES):
            shutil.copyfile(final / name, output / name)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('factor_dir', type=Path)
    parser.add_argument('--factor-col')
    parser.add_argument('--ic-start', type=int, default=20230101,
                        help='IC/RankIC/20分组统计起始日期，含当日，默认20230101')
    parser.add_argument('--ic-end', type=int, default=20261231,
                        help='IC/RankIC/20分组统计结束日期，含当日，默认20261231')
    parser.add_argument('--eval-dir', type=Path, help='六个评估文件的输出目录，默认factor_dir同级eval')
    parser.add_argument('-j', '--workers', type=int, default=min(8, os.cpu_count() or 2))
    args = parser.parse_args()
    assert args.workers >= 1
    assert args.ic_start <= args.ic_end, '--ic-start must not exceed --ic-end.'
    with quiet_output():
        run(args)


if __name__ == '__main__':
    main()
