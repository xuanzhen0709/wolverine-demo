"""通用逐日因子计算，以及筛选票池后的 IC 和分组收益评估。

run_factors() 按参数名将当天的输入数据表传给 Notebook 中的计算函数。
计算函数返回包含 date/secID/timeTag 和因子列的 DataFrame。
append_factors() 在已有日文件后追加尚不存在的因子列，保留原有行和数值。
calculate_ic() 读取指定或全部已保存的因子列，计算结果仅保留在内存中。
plot_group_returns() 读取指定因子，绘制年度分组收益，结果仅保留在内存中。
"""
import os
import sys

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
for variable in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[variable] = '1'

from concurrent.futures import ProcessPoolExecutor
from collections import deque
from itertools import repeat
from multiprocessing import get_context
from pathlib import Path
from time import perf_counter

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from tqdm.auto import tqdm

PROJECT_DIR = Path(__file__).resolve().parent
RAW_DIR = Path('/mnt/zxuan/nas-3/ProcessedData')
SW_INDUSTRY_SWITCH_DATE = 20210731  # 项目约定：当天起使用 Standard=38，之前使用24。
KEY_COLUMNS = ['date', 'secID', 'timeTag']
TIME_TAGS = (0, 600, 1200, 1800, 2400, 3001, 3601, 4201, 4741)
END_MINUTES = (30, 60, 90, 120, 150, 180, 210, 237)
MINUTE_TAGS = np.r_[np.arange(20, 2401, 20), np.arange(2421, 4742, 20)]
TIME_LABELS = dict(zip(TIME_TAGS, (
    '09:30', '10:00', '10:30', '11:00', '11:30', '13:30', '14:00', '14:30', '14:57',
)))


def read_features(path, columns=None, row_groups=None):
    """读取 Parquet 中指定的列和行组，不在读取时额外开启线程。"""
    with pq.ParquetFile(path) as file:
        if row_groups is None:
            table = file.read(columns=columns, use_threads=False)
        else:
            table = file.read_row_groups(list(row_groups), columns=columns, use_threads=False)
    return table.to_pandas(use_threads=False)


def write_factors(frame, path):
    """以 DOUBLE 类型写入，保留浮点 NaN，使用 ZSTD 压缩，每个时点一个行组。

    按 timeTag 排列行组，保留各组内部的股票顺序。
    直接写入目标路径，覆盖已有日文件。
    """
    columns = KEY_COLUMNS + frame.columns.drop(KEY_COLUMNS).tolist()
    schema = pa.schema([pa.field(name, pa.float64(), nullable=False) for name in columns])
    table = pa.Table.from_arrays([
        pa.array(frame[name].to_numpy(), type=pa.float64(), from_pandas=False)
        for name in columns
    ], schema=schema)
    with pq.ParquetWriter(
        path, schema, version='1.0', data_page_version='1.0', compression='zstd',
        compression_level=3, use_dictionary=False, write_statistics=False, store_schema=False,
    ) as writer:
        for positions in frame.groupby('timeTag', sort=True).indices.values():
            writer.write_table(table.take(positions))


def volume_ratio(numerator, denominator):
    """仅在分母为正时相除，保留缺失值。"""
    result = np.full(numerator.shape, np.nan, dtype=np.float64)
    np.divide(numerator, denominator, out=result, where=denominator > 0)
    return result


def minute_correlation(x, y):
    """按列计算完整分钟窗口的 Pearson 相关系数，保留零值分钟。"""
    result = np.full(x.shape[1], np.nan)
    positions = np.flatnonzero(np.isfinite(x).all(axis=0) & np.isfinite(y).all(axis=0))
    a, b = x[:, positions], y[:, positions]
    varying = (np.ptp(a, axis=0) != 0) & (np.ptp(b, axis=0) != 0)
    a, b = a[:, varying], b[:, varying]
    a, b = a - a.mean(axis=0), b - b.mean(axis=0)
    xx = np.einsum('ij,ij->j', a, a)
    yy = np.einsum('ij,ij->j', b, b)
    xy = np.einsum('ij,ij->j', a, b)
    result[positions[varying]] = np.clip(xy / np.sqrt(xx * yy), -1, 1)
    return result


def _initialize_factor_worker(calculate, inputs, output_dir):
    # fork 子进程直接继承 Notebook 或局部定义的计算函数，无需为每个任务序列化函数。
    global _FACTOR_CALCULATE, _FACTOR_INPUTS, _FACTOR_OUTPUT
    _FACTOR_CALCULATE = calculate
    _FACTOR_INPUTS = inputs
    _FACTOR_OUTPUT = output_dir


def _factor_day(date):
    started = perf_counter()
    data = {
        name: read_features(directory / f'{date}.parquet', columns)
        for name, (directory, columns) in _FACTOR_INPUTS.items()
    }
    result = _FACTOR_CALCULATE(**data)
    destination = _FACTOR_OUTPUT / f'{date}.parquet'
    write_factors(result, destination)
    return {
        'date': date, 'stocks': result.secID.nunique(), 'rows': len(result),
        'seconds': round(perf_counter() - started, 2), 'output': str(destination),
    }


def run_factors(calculate, inputs, output_dir, *, workers=8, start_date=None, end_date=None):
    """调用用户提供的数据表计算函数，逐日计算并保存因子。

    inputs 将计算函数的参数名映射到（目录，所需列）；columns=None 表示读取全部列。
    第一个输入目录确定日期范围，所有输入目录均需包含对应的 YYYYMMDD.parquet 文件。
    起止日期均包含端点。
    """
    inputs = {name: (Path(directory), columns) for name, (directory, columns) in inputs.items()}
    directory = next(iter(inputs.values()))[0]
    dates = [
        int(path.stem) for path in sorted(directory.glob('*.parquet'))
        if (start_date is None or int(path.stem) >= start_date)
        and (end_date is None or int(path.stem) <= end_date)
    ]
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(
        max_workers=workers, mp_context=get_context('fork'),
        initializer=_initialize_factor_worker, initargs=(calculate, inputs, output_dir),
    ) as executor:
        return pd.DataFrame(
            tqdm(executor.map(_factor_day, dates), total=len(dates), desc='factor days'),
            columns=['date', 'stocks', 'rows', 'seconds', 'output'],
        )


def load_stock_reference(start_date=20180101):
    """启动 fork 子进程前，从聚源读取历史股票映射和状态，不依赖临时文件。

    连接串使用环境变量 JYDB_DSN，未设置时读取项目 .env 中同名配置。
    停复牌记录按计算起始日截取，保留起始日之前停牌、之后复牌的区间。
    """
    from sqlalchemy import create_engine, text

    global SECURITIES, CODE_CHANGES, EVENTS, SUSPENSIONS, TRADING_DATES
    dsn = os.environ.get('JYDB_DSN')
    if dsn is None:
        dsn = next(
            line.split('=', 1)[1] for line in (PROJECT_DIR / '.env').read_text().splitlines()
            if line.startswith('JYDB_DSN=')
        )
    stocks = """
        SELECT InnerCode, CompanyCode, SecuCode, SecuMarket, SecuCategory, ListedDate
        FROM SecuMain
        WHERE SecuCategory = 1 AND SecuMarket IN (83, 90)
          AND LEN(SecuCode) = 6 AND SecuCode NOT LIKE '%[^0-9]%'
    """
    engine = create_engine(dsn)
    with engine.connect() as connection:
        SECURITIES = pd.read_sql_query(text(stocks), connection)
        CODE_CHANGES = pd.read_sql_query(text(f"""
            SELECT c.InnerCode, c.SecuCode, c.SecuMarket, c.BeginDate, c.StopDate
            FROM DZ_CodeChange c JOIN ({stocks}) s ON c.InnerCode = s.InnerCode
            WHERE c.CodeDefine = 1 AND c.SecuMarket IN (83, 90)
              AND LEN(c.SecuCode) = 6 AND c.SecuCode NOT LIKE '%[^0-9]%'
        """), connection)
        EVENTS = pd.read_sql_query(text(f"""
            SELECT e.ID, e.InnerCode, e.InfoPublDate, e.SecurityAbbr, e.SpecialTradeTime
            FROM DZ_SpecialTrade e JOIN ({stocks}) s ON e.InnerCode = s.InnerCode
        """), connection)
        SUSPENSIONS = pd.read_sql_query(text(f"""
            SELECT p.InnerCode, p.SuspendDate, p.SuspendTime, p.ResumptionDate, p.ResumptionTime
            FROM DZ_SuspendResumption p JOIN ({stocks}) s ON p.InnerCode = s.InnerCode
            WHERE p.ResumptionDate >= :start_date
        """), connection, params={'start_date': pd.Timestamp(str(start_date))})
    # 读取完成后关闭连接池，子进程只继承内存中的参考数据。
    engine.dispose()
    SECURITIES['secID'] = SECURITIES.SecuCode.astype(int) + SECURITIES.SecuMarket.map({83: 2000000, 90: 1000000})
    assert not SECURITIES.secID.duplicated().any()
    SECURITIES = SECURITIES.set_index('secID')
    TRADING_DATES = np.array((RAW_DIR / 'calendar/ChinaTradingDates.txt').read_text().split(), dtype=np.int64)
    listed = SECURITIES.ListedDate.dt.strftime('%Y%m%d').fillna('99999999').astype(int)
    SECURITIES['listing_calendar_index'] = np.searchsorted(TRADING_DATES, listed)
    CODE_CHANGES['secID'] = CODE_CHANGES.SecuCode.astype(int) + CODE_CHANGES.SecuMarket.map({83: 2000000, 90: 1000000})
    EVENTS = EVENTS.sort_values(['SpecialTradeTime', 'InfoPublDate', 'ID'])
    EVENTS['is_st'] = EVENTS.SecurityAbbr.str.contains('ST', case=False, na=False)
    assert EVENTS.groupby(['InnerCode', 'SpecialTradeTime']).is_st.nunique().max() == 1
    previous = EVENTS.groupby('InnerCode', sort=False).is_st.shift().eq(True)
    late = EVENTS.InfoPublDate.gt(EVENTS.SpecialTradeTime)
    assert EVENTS.loc[late, 'is_st'].eq(previous.loc[late]).all()
    assert SUSPENSIONS[['SuspendDate', 'SuspendTime', 'ResumptionDate', 'ResumptionTime']].notna().all().all()
    SUSPENSIONS['start'] = SUSPENSIONS.SuspendDate + pd.to_timedelta(SUSPENSIONS.SuspendTime)
    SUSPENSIONS['end'] = SUSPENSIONS.ResumptionDate + pd.to_timedelta(SUSPENSIONS.ResumptionTime)
    assert SUSPENSIONS.start.le(SUSPENSIONS.end).all()


def stock_status(date, secids):
    """解析当日的历史股票代码映射、ST 状态和上市交易日数。"""
    day = pd.Timestamp(str(date))
    aliases = CODE_CHANGES.loc[CODE_CHANGES.BeginDate.le(day) & (CODE_CHANGES.StopDate.isna() | CODE_CHANGES.StopDate.gt(day))]
    assert not aliases.secID.duplicated().any()
    alias_status = SECURITIES.reset_index().drop(columns='secID').merge(
        aliases[['secID', 'InnerCode']], on='InnerCode', how='inner', validate='one_to_many',
    ).set_index('secID')
    mapping = pd.concat([SECURITIES.loc[~SECURITIES.index.isin(alias_status.index)], alias_status])
    status = mapping.reindex(secids).copy()
    status['known_listing'] = status.ListedDate.notna()
    status['age_trading_days'] = np.searchsorted(TRADING_DATES, date) - status.listing_calendar_index
    last = EVENTS.loc[EVENTS.SpecialTradeTime.le(day)].drop_duplicates('InnerCode', keep='last')
    status['is_st'] = status.InnerCode.map(last.set_index('InnerCode').is_st).eq(True)
    return status


def load_sw_industry_reference(start_date=20180101):
    """加载申万2014/2021版三级行业历史，并复用历史股票代码映射。

    行业区间采用 InfoPublDate <= 日期 < CancelDate（空结束日表示仍有效）。
    按SW_INDUSTRY_SWITCH_DATE统一选择版本：2021-07-31前选Standard=24，当天起选38。
    fork计算子进程只继承内存数据，不继承数据库连接。
    """
    from sqlalchemy import create_engine, text

    global SW_INDUSTRY
    load_stock_reference(start_date)
    dsn = os.environ.get('JYDB_DSN')
    if dsn is None:
        dsn = next(
            line.split('=', 1)[1] for line in (PROJECT_DIR / '.env').read_text().splitlines()
            if line.startswith('JYDB_DSN=')
        )
    engine = create_engine(dsn)
    with engine.connect() as connection:
        SW_INDUSTRY = pd.read_sql_query(text('''
            SELECT CompanyCode, Standard, InfoPublDate, CancelDate,
                   FirstIndustryCode, SecondIndustryCode, ThirdIndustryCode
            FROM DZ_ExgIndustry WHERE Standard IN (24, 38)
        '''), connection)
    engine.dispose()
    SW_INDUSTRY = SW_INDUSTRY.rename(columns={
        'FirstIndustryCode': 'sw1', 'SecondIndustryCode': 'sw2', 'ThirdIndustryCode': 'sw3',
    })
    SW_INDUSTRY[['sw1', 'sw2', 'sw3']] = SW_INDUSTRY[['sw1', 'sw2', 'sw3']].apply(pd.to_numeric)
    return SW_INDUSTRY.groupby('Standard').agg(
        records=('CompanyCode', 'size'), companies=('CompanyCode', 'nunique'),
        first_date=('InfoPublDate', 'min'), last_date=('InfoPublDate', 'max'),
    )


def sw_industry_codes(date, secids):
    """返回按输入secids顺序排列的当日申万一级、二级、三级行业代码。"""
    date = int(date)
    day = pd.Timestamp(str(date))
    standard = 24 if date < SW_INDUSTRY_SWITCH_DATE else 38
    active = SW_INDUSTRY.loc[
        SW_INDUSTRY.Standard.eq(standard) & SW_INDUSTRY.InfoPublDate.le(day)
        & (SW_INDUSTRY.CancelDate.isna() | SW_INDUSTRY.CancelDate.gt(day))
    ].set_index('CompanyCode')
    companies = stock_status(date, secids).CompanyCode
    codes = active[['sw1', 'sw2', 'sw3']].reindex(companies.to_numpy())
    codes.index = pd.Index(secids, name='secID')
    return codes.where(codes > 0)


def stock_removal_masks(group, current, now):
    """根据 T 时刻已知的信息，生成股票交易状态的剔除标记。"""
    suspended = SUSPENSIONS.loc[SUSPENSIONS.start.le(now) & SUSPENSIONS.end.gt(now), 'InnerCode']
    close, up, down = [group[name].to_numpy() for name in ('close', 'LimitUp', 'LimitDown')]
    valid_price = np.isfinite(close) & (close > 0)
    valid_limits = np.isfinite(up) & np.isfinite(down) & (down > 0) & (up > down)
    return {
        'missing_listing': ~current.known_listing.to_numpy(dtype=bool),
        'non_ashare': ~current.SecuCategory.eq(1).to_numpy(),
        'st': current.is_st.to_numpy(dtype=bool),
        'under_60_trading_days': current.age_trading_days.lt(60).to_numpy(),
        'suspended': current.InnerCode.isin(suspended).to_numpy(),
        'unknown_limits': ~valid_limits,
        'unknown_price': ~valid_price,
        'outside_limits': valid_price & valid_limits & ((close > up + 1e-8) | (close < down - 1e-8)),
        'upper_limit': valid_price & valid_limits & np.isclose(close, up, rtol=0, atol=1e-8),
        'lower_limit': valid_price & valid_limits & np.isclose(close, down, rtol=0, atol=1e-8),
    }


def add_prices(data, date):
    """将分钟收盘价和官方涨跌停价格对齐到当日因子数据表。"""
    tags = np.sort(data.timeTag.unique()).astype(int)
    # 分钟特征按交易分钟排列行组，13:00 没有独立行。
    row_groups = np.where(tags <= 2400, tags // 20, 120 + (tags - 2401) // 20)
    price = read_features(
        PROJECT_DIR / 'output/feature/base' / f'{date}.parquet',
        KEY_COLUMNS + ['close'], row_groups=row_groups,
    )
    data = data.merge(price, on=KEY_COLUMNS, how='left', validate='one_to_one')
    ref = read_features(
        RAW_DIR / 'reference_data' / str(date) / 'refdata_v3.parquet',
        ['Ticker', 'Exchange', 'LimitUp', 'LimitDown'],
    )
    ref = ref.loc[ref.Exchange.isin(['SH', 'SZ']) & ref.Ticker.str.fullmatch(r'\d{6}', na=False)].copy()
    ref['secID'] = ref.Ticker.astype(int) + ref.Exchange.map({'SH': 2000000, 'SZ': 1000000})
    return data.merge(ref[['secID', 'LimitUp', 'LimitDown']], on='secID', how='left', validate='many_to_one')


def read_screened_groups(path, factor_columns=None, *, label_name='return_1d'):
    """按因子文件的实际时点返回对齐标签、完成历史股票筛选的数据表。

    factor_columns=None 表示读取所有因子；仅筛选交易状态，保留因子和标签缺失的行。
    标签从 label/<label_name> 读取，列名同 label_name。
    """
    path = Path(path)
    columns = None if factor_columns is None else KEY_COLUMNS + factor_columns
    factor = read_features(path, columns)
    result_columns = factor.columns.tolist() + [label_name]
    label = read_features(PROJECT_DIR / 'label' / label_name / path.name, KEY_COLUMNS + [label_name])
    frame = factor.merge(label, on=KEY_COLUMNS, how='left', validate='one_to_one')
    date = int(path.stem)
    frame = add_prices(frame, date)
    status = stock_status(date, factor.secID.unique())
    for tag, group in frame.groupby('timeTag', sort=True):
        # timeTag 为三秒网格标签；午后的起点为 13:00、2401。
        clock, seconds = ('09:30', tag * 3) if tag <= 2400 else ('13:00', (tag - 2401) * 3)
        now = pd.Timestamp(f'{date} {clock}') + pd.Timedelta(seconds=seconds)
        masks = stock_removal_masks(group, status.reindex(group.secID), now)
        yield tag, group.loc[~np.logical_or.reduce(list(masks.values())), result_columns]


def _ic_one_day(path, factor_names=None, label_name='return_1d'):
    records = []
    for tag, group in read_screened_groups(path, factor_names, label_name=label_name):
        x = group.drop(columns=KEY_COLUMNS + [label_name])
        label = group[label_name].to_numpy()[:, None]
        valid = np.isfinite(x) & np.isfinite(label)
        n_valid = valid.sum()
        x = x.where(valid)
        y = pd.DataFrame(np.broadcast_to(label, x.shape), index=x.index, columns=x.columns).where(valid)
        eligible = (n_valid >= 30) & x.max().gt(x.min()) & y.max().gt(y.min())
        ic = rankic = pd.Series(np.nan, index=x.columns)
        if eligible.any():
            a, b = x.loc[:, eligible], y.loc[:, eligible]
            ic = a.corrwith(b)
            # 每个因子在自身有效配对样本中排名，并列值使用平均名次。
            rankic = a.rank().corrwith(b.rank())
        for name in x.columns:
            records.append({
                'date': int(path.stem), 'timeTag': tag, 'factor': name,
                'n_valid': n_valid[name], 'ic': ic.get(name, np.nan), 'rankic': rankic.get(name, np.nan),
            })
    return records


def calculate_ic(factor_dir, factor_names=None, *, label_name='return_1d', workers=8):
    """在筛选后的股票池中，计算指定因子与标签的相关性。

    factor_names 为因子名列表，只读取和计算指定列；None 表示计算全部已保存因子。
    label_name 指定 label/ 下的标签目录及列名，默认 return_1d。
    返回（逐日明细，年度 IC 表，年度 RankIC 表），年度均值对有效的日期和时点截面等权。
    保留零值因子；有效股票不足 30 只或任一序列为常量时返回 NaN。
    结果仅保留在内存中，不保存文件。
    """
    paths = sorted(Path(factor_dir).glob('*.parquet'))
    load_stock_reference(int(paths[0].stem))
    with ProcessPoolExecutor(max_workers=workers, mp_context=get_context('fork')) as executor:
        daily = executor.map(_ic_one_day, paths, repeat(factor_names), repeat(label_name))
        detail = pd.DataFrame(
            (row for records in tqdm(daily, total=len(paths), desc='factor IC') for row in records),
            columns=['date', 'timeTag', 'factor', 'n_valid', 'ic', 'rankic'],
        )
    detail['year'] = detail['date'] // 10000
    yearly = detail.groupby(['factor', 'year'])[['ic', 'rankic']].mean()
    ic, rankic = yearly['ic'].unstack('year'), yearly['rankic'].unstack('year')
    ic.index.name, rankic.index.name = 'IC', 'RankIC'
    return detail, ic, rankic


def _group_returns_at_time(frame, factor_name, n_groups, label_name='return_1d'):
    """先按有限因子值确定分组，再在各组内取有限标签的等权收益。"""
    frame = frame.loc[np.isfinite(frame[factor_name])].sort_values([factor_name, 'secID'])
    returns = frame[label_name].where(np.isfinite(frame[label_name]))
    benchmark = returns.mean()
    # 沿用回测口径：至少 30 只股票，且因子不能为常量；每组至少分配一只股票。
    if len(frame) < max(30, n_groups) or frame[factor_name].nunique() < 2:
        splits = [np.array([], dtype=int) for _ in range(n_groups)]
    else:
        splits = np.array_split(np.arange(len(frame)), n_groups)
    rows = []
    for number, selected in enumerate(splits, start=1):
        values = frame[factor_name].iloc[selected]
        label = returns.iloc[selected]
        rows.append({
            'group': number, 'n_stocks': len(selected), 'n_valid': label.count(),
            'mean_return': label.mean(), 'benchmark_return': benchmark,
            'factor_min': values.min(), 'factor_max': values.max(),
        })
    return rows


def _group_one_day(path, factor_name, n_groups, label_name='return_1d'):
    return [
        {'date': int(path.stem), 'timeTag': tag, **row}
        for tag, group in read_screened_groups(path, [factor_name], label_name=label_name)
        for row in _group_returns_at_time(group, factor_name, n_groups, label_name)
    ]


def plot_group_returns(
    factor_dir, factor_name, *, label_name='return_1d', years=(2024, 2025, 2026), n_groups=20, workers=8,
):
    """在筛选后的票池内，逐日并行计算指定因子的年度分组收益并绘图。

    复用 IC 的筛选规则，剔除 ST、上市不足 60 个交易日、停牌、涨跌停及状态无效的股票。
    label_name 指定 label/ 下的标签目录及列名，默认 return_1d。
    每个日期、时点独立按因子升序等人数分组，第 1 组因子最小；并列值按 secID 排序。
    保留零值。有限因子不足 max(30, n_groups) 只或因子为常量时，该截面的分组收益为 NaN。
    先分组，再剔除缺失收益；组内标签收益等权，年度均值对有效日期和时点截面等权。
    虚线是同一筛选票池中因子和标签均有限的股票等权收益，再按日期和时点等权平均。

    返回（逐日分组明细，年度分组表，图对象），收益列保持小数单位，图上换算为 bp。
    年度表的 n_observations 是有效截面数；图中收益为单期均值，不累计或年化。
    仅显示图形，不自动保存数据或图片。
    """
    paths = [path for path in sorted(Path(factor_dir).glob('*.parquet')) if int(path.stem) // 10000 in years]
    load_stock_reference(int(paths[0].stem))
    with ProcessPoolExecutor(max_workers=workers, mp_context=get_context('fork')) as executor:
        daily = executor.map(_group_one_day, paths, repeat(factor_name), repeat(n_groups), repeat(label_name))
        detail = pd.DataFrame(
            row for records in tqdm(daily, total=len(paths), desc='分组收益') for row in records
        )
    detail['year'] = detail['date'] // 10000
    yearly = detail.groupby(['year', 'group']).agg(
        mean_return=('mean_return', 'mean'), n_observations=('mean_return', 'count'),
    ).reset_index()
    benchmark = detail.drop_duplicates(['date', 'timeTag']).groupby('year')['benchmark_return'].mean()
    yearly['benchmark_return'] = yearly['year'].map(benchmark)

    # 绘图缓存统一留在项目目录，计算 IC 或因子时不加载绘图库。
    os.environ['MPLCONFIGDIR'] = str(PROJECT_DIR / 'codex/auction_group_returns/mplconfig')
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, len(years), figsize=(5.3 * len(years), 4.6), sharey=True, squeeze=False)
    groups = np.arange(1, n_groups + 1)
    for ax, year in zip(axes.flat, years):
        values = yearly.loc[yearly.year.eq(year)].set_index('group')['mean_return'].reindex(groups) * 10000
        ax.bar(groups, values, color=np.where(values >= 0, '#16877d', '#ca5347'), width=0.8)
        ax.axhline(0, color='#555555', linewidth=0.8)
        ax.axhline(benchmark.get(year, np.nan) * 10000, color='#555555', linestyle='--', linewidth=1.2, label='Universe mean')
        ax.set_title(str(year), fontsize=13)
        ax.set_xlabel('Group')
        ax.set_xticks(groups)
        ax.tick_params(axis='x', labelsize=8)
        ax.set_xlim(0.3, n_groups + 0.7)
        ax.set_axisbelow(True)
        ax.grid(axis='y', linestyle=':', alpha=0.35)
        ax.spines[['top', 'right']].set_visible(False)
        ax.legend(frameon=False, fontsize=9)
    axes[0, 0].set_ylabel('Mean return (bp)')
    fig.suptitle(factor_name, fontsize=16)
    fig.tight_layout()
    plt.show()
    return detail, yearly, fig


def append_factors(calculate, inputs, factor_dir, *, workers=8, start_date=None, end_date=None):
    """逐日计算并追加新因子列，日期和股票范围取已有因子文件。

    按 date/secID/timeTag 对齐，保留已有行、列顺序和数值，仅追加尚不存在的列。
    重复运行保留已有同名列；需要重新计算已有列时使用 run_factors()。
    Parquet 不支持原地增加列，合并后仍使用原格式直接写回日文件。
    """
    def calculate_appended(saved_factors, **features):
        calculated = calculate(**features)
        new_columns = calculated.columns.difference(saved_factors.columns, sort=False).tolist()
        return saved_factors.merge(
            calculated[KEY_COLUMNS + new_columns], on=KEY_COLUMNS, how='left',
            sort=False, validate='one_to_one',
        )

    return run_factors(
        calculate_appended, {'saved_factors': (factor_dir, None), **inputs}, factor_dir,
        workers=workers, start_date=start_date, end_date=end_date,
    )


def _rolling_factor_chunk(job):
    """读取一段交易日及预热历史，按相同股票和时点计算滚动矩。"""
    factor_dir, staging_dir, source_factor, windows, history_dates, output_dates = job
    output_dates = set(output_dates)
    history = deque(maxlen=max(windows))
    records = []
    for date in history_dates:
        path = factor_dir / f'{date}.parquet'
        if not path.exists():
            # 缺少整个交易日也占据回看窗口，不能压缩成最近N个有文件日期。
            history.append(None)
            continue
        columns = None if date in output_dates else KEY_COLUMNS + [source_factor]
        frame = read_features(path, columns)
        current = frame.set_index(['secID', 'timeTag'])[source_factor]
        current = current.where(np.isfinite(current))
        history.append(current)
        if date not in output_dates:
            continue
        observations = np.stack([
            previous.reindex(current.index).to_numpy(dtype=np.float64)
            if previous is not None else np.full(len(current), np.nan)
            for previous in history
        ])
        for operation in ('mean', 'std'):
            for window in windows:
                name = f'{source_factor}_{operation}{window}'
                if len(history) < window:
                    frame[name] = np.nan
                elif operation == 'mean':
                    frame[name] = observations[-window:].mean(axis=0)
                else:
                    frame[name] = observations[-window:].std(axis=0, ddof=0)
        write_factors(frame, staging_dir / path.name)
        records.append({
            'date': int(date), 'stocks': frame.secID.nunique(), 'rows': len(frame),
            'output': str(path),
        })
    return records


def append_rolling_factors(
    factor_dir, source_factor, windows=(5, 20), *, work_dir,
    workers=8, start_date=None, end_date=None,
):
    """追加同一股票、同一时点的跨交易日均值及总体标准差。

    窗口包含当前交易日，按交易日历补齐缺日；满窗口且全部值有效时才输出。
    起止日期仅约束写入范围，仍读取起始日前最多 max(windows)-1 日的历史。
    保留原有键、行及其他列，新列按 meanN、stdN 命名；重复运行更新这些派生列。
    先把所有结果写入 work_dir/staged，计算全部完成后再替换原文件，避免并行任务
    读取另一任务正在改写的历史文件。work_dir 应位于项目 codex/<项目名>/ 下。
    """
    factor_dir = Path(factor_dir)
    staging_dir = Path(work_dir) / 'staged'
    staging_dir.mkdir(parents=True, exist_ok=True)
    dates = [
        int(path.stem) for path in sorted(factor_dir.glob('*.parquet'))
        if (start_date is None or int(path.stem) >= start_date)
        and (end_date is None or int(path.stem) <= end_date)
    ]
    calendar = np.array(
        (RAW_DIR / 'calendar/ChinaTradingDates.txt').read_text().split(), dtype=np.int64
    )
    jobs = []
    # 每个任务连续处理64个输出日，复用预热历史，减少重复读取。
    for start in range(0, len(dates), 64):
        output_dates = dates[start:start + 64]
        first = max(0, np.searchsorted(calendar, output_dates[0]) - max(windows) + 1)
        last = np.searchsorted(calendar, output_dates[-1]) + 1
        jobs.append((factor_dir, staging_dir, source_factor, windows, calendar[first:last], output_dates))
    with ProcessPoolExecutor(max_workers=workers, mp_context=get_context('fork')) as executor:
        chunks = list(tqdm(executor.map(_rolling_factor_chunk, jobs), total=len(jobs), desc='rolling factor chunks'))
    records = [record for chunk in chunks for record in chunk]
    for record in records:
        path = factor_dir / f'{record["date"]}.parquet'
        (staging_dir / path.name).replace(path)
    return pd.DataFrame(records, columns=['date', 'stocks', 'rows', 'output'])
