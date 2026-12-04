"""Ten equal-weight factor groups, independent daily accounts at all nine times."""
import os
import sys
sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
for name in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[name] = '1'

import argparse
import contextlib
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import numpy as np
import pandas as pd
from native_data import NativeData, DailyView, native_calendar

TAGS = (0, 600, 1200, 1800, 2401, 3001, 3601, 4201, 4821)
SIGNAL_TIMES = ('09:30', '10:00', '10:30', '11:00', '13:00', '13:30', '14:00', '14:30', '15:01')
TRADE_TIMES = ('09:31', '10:01', '10:31', '11:01', '13:01', '13:31', '14:01', '14:31', 'close')
SLOTS = (1, 31, 61, 91, 121, 151, 181, 211)
POOLS = dict(TOP4000='TOP4000', zz1000='ZZ1000', zz500='ZZ500', hs300='HS300')
OUTPUT = Path('/mnt/nas-intern/homes/zxuan/wolverine-demo/codex/group_backtest/run')


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


class GroupData(NativeData):
    """Read only the price, adjustment and membership fields used by groups."""
    def __init__(self, start, end, universe):
        self.root = Path('/data/prodcache')
        self.holidays_file = '/data/raw/holidays'
        self.instrument_file = '/data/simucache/__universe/Instruments.npy'
        self.codes = np.fromfile(self.instrument_file, dtype='<U32').astype(str)
        dates, count = native_calendar(self.root / 'Basedata', self.holidays_file)
        lo, hi = np.searchsorted(dates, (start, end))
        assert dates[lo] == start and dates[hi] == end and count == len(self.codes)
        self.dates = dates[lo:hi+1]
        self.metadata, self.fields, self.raw = {}, {}, {}
        self.fields['close'] = self._source('Basedata/close.npy')
        self.fields['adjfactor'] = self._source('adjfactor/adjfactor.npy')
        self.fields['volume'] = self._source('Basedata/volume.npy')
        self.fields['upper_limit'] = self._source('PriceLimit/upper_limit.npy')
        self.fields['lower_limit'] = self._source('PriceLimit/lower_limit.npy')
        pool = POOLS[universe]
        self.fields['universe'] = self._source(pool + '/' + pool + '.npy', '?')
        minute = self._source('interval1m/interval1m.close.npy', steps=241)
        self.prices = [DailyView(minute.raw[:, slot], minute.rows) for slot in SLOTS]
        self.prices.append(self.fields['close'])


def equal_groups(signal, price, membership, codes):
    eligible = np.flatnonzero(membership & np.isfinite(signal) & np.isfinite(price) & (price > 0))
    assert len(eligible) >= 10, 'Each account needs at least ten eligible stocks.'
    order = np.lexsort((codes[eligible], signal[eligible]))
    weights = np.zeros((10, len(codes)))
    sizes = []
    for group, selected in enumerate(np.array_split(eligible[order], 10)):
        weights[group, selected] = 1.0 / len(selected)
        sizes.append(len(selected))
    return weights, sizes


def interval_returns(previous, previous_price, price, adjustment, target, fee,
                     first_interval=False, context='', codes=None, halted=None):
    held = previous.sum(axis=0) > 0
    valid = np.isfinite(price) & (price > 0) & np.isfinite(adjustment) & (adjustment > 0)
    missing = np.flatnonzero(held & ~valid)
    if len(missing):
        names = missing.tolist() if codes is None else codes[missing].tolist()
        raise ValueError('Missing held-stock price or adjustment: %s codes=%s' % (context, names))
    stock_return = np.zeros(len(price))
    stock_return[held] = price[held] / (previous_price[held] * adjustment[held]) - 1
    gross = previous @ stock_return
    drifted = previous * (1 + stock_return) / (1 + gross[:, None])
    base_target = target
    frozen = np.zeros_like(previous)
    if halted is not None:
        frozen = drifted * halted
        target = base_target * (1 - frozen.sum(axis=1, keepdims=True)) + frozen
    delta = target - drifted
    buys = np.maximum(delta, 0).sum(axis=1)
    sells = np.maximum(-delta, 0).sum(axis=1)
    entry_rate = .00025 if fee and first_interval else 0.
    rebalance_rate = .00025 * buys + .00075 * sells if fee else np.zeros(10)
    initial_cost = entry_rate * (1 + gross)
    rebalance_cost = (1 - entry_rate) * (1 + gross) * rebalance_rate
    net = (1 - entry_rate) * (1 + gross) * (1 - rebalance_rate) - 1 if fee else gross.copy()
    assert np.isfinite(net).all()
    result = {'gross_return': gross, 'fee': gross-net, 'return': net,
            'initial_entry_cost': initial_cost, 'rebalance_cost_return': rebalance_cost,
            'buy_turnover': buys, 'sell_turnover': sells}
    if halted is not None:
        frozen_post = frozen / (1 - rebalance_rate[:, None])
        actual = base_target * (1 - frozen_post.sum(axis=1, keepdims=True)) + frozen_post
        result.update(_actual_weights=actual, frozen_count=((previous > 0) & halted).sum(axis=1),
                      frozen_weight=frozen.sum(axis=1))
    return result


def prepare_signals(args, data, files):
    if args.signal_cache_from is not None:
        source = args.signal_cache_from
        metadata = json.loads((source / 'manifest.json').read_text())
        assert metadata['status'] == 'completed' or metadata.get('signal_cache_status') == 'ready', 'Signal cache source must be fully prepared.'
        assert Path(metadata['factor_dir']).resolve() == args.factor_dir.resolve()
        assert metadata['dates'] == [int(file.stem) for file in files]
        assert args.factor_col is None or args.factor_col == metadata['factor_column']
        np.testing.assert_array_equal(np.load(source / 'signal_codes.npy'), data.codes)
        cached = np.load(source / 'signals.npy', mmap_mode='r')
        assert cached.shape == (len(files), 9, len(data.codes)) and cached.dtype == np.float64
        del cached
        (args.output / 'factor_alignment.json').write_text((source / 'factor_alignment.json').read_text())
        return metadata['factor_column']
    signals = np.lib.format.open_memmap(args.output / 'signals.npy', mode='w+', dtype='float64',
                                       shape=(len(files), 9, len(data.codes)))
    column, audit = args.factor_col, []
    for row, filename in enumerate(files):
        frame = pd.read_parquet(filename)
        assert frame.date.eq(int(filename.stem)).all()
        assert not frame.duplicated(['secID', 'timeTag']).any()
        assert set(frame.timeTag.astype(int)) == set(TAGS)
        if column is None:
            columns = set(frame.columns) - {'date', 'secID', 'timeTag'}
            assert len(columns) == 1, 'Specify --factor-col.'
            column = columns.pop()
        frame['code'] = (frame.secID.astype('int64') % 1000000).astype(str).str.zfill(6)
        assert not frame.duplicated(['code', 'timeTag']).any()
        pivot = frame.pivot(index='timeTag', columns='code', values=column).reindex(TAGS)
        signals[row] = pivot.reindex(columns=data.codes).to_numpy(float)
        assert not np.isinf(signals[row]).any()
        audit.append(dict(date=int(filename.stem), source_stocks=len(pivot.columns),
                          matched_stocks=len(set(data.codes).intersection(pivot.columns)),
                          unmapped_codes=sorted(set(pivot.columns) - set(data.codes))))
    signals.flush()
    del signals
    write_json(args.output / 'factor_alignment.json', audit)
    return column


def run_account(task):
    step, dates = task['step'], task['dates']
    data = GroupData(dates[0], dates[-1], task['universe'])
    np.testing.assert_array_equal(data.dates, dates)
    np.testing.assert_array_equal(data.codes, np.load(task.get('signal_codes_path', Path(task['output']) / 'signal_codes.npy')))
    signals = np.load(task.get('signal_cache_path', Path(task['output']) / 'signals.npy'), mmap_mode='r')
    rows = []
    halt_audit = []
    previous = None
    with (Path(task['output']) / 'logs' / ('account_%d.log' % (step+1))).open('w') as log, contextlib.redirect_stdout(log):
        for di, date in enumerate(dates):
            price = np.asarray(data.prices[step][di]).copy()
            adjustment = np.asarray(data['adjfactor'][di])
            volume = np.asarray(data['volume'][di])
            daily_close = np.asarray(data['close'][di])
            halt = np.isfinite(volume) & (volume <= 0) & np.isfinite(daily_close) & (daily_close > 0)
            freeze = task.get('halt_policy', 'fail') == 'freeze'
            # Same rule as algorithms.StatsIndex idx_lmt: trade price at/near the daily limit
            # cannot open new positions, and existing positions stay frozen.
            upper, lower = np.asarray(data['upper_limit'][di]), np.asarray(data['lower_limit'][di])
            limit = (price >= upper - 0.01) | (price <= lower + 0.01)
            limit &= np.isfinite(upper) & np.isfinite(lower) & ~halt
            blocked = (halt | limit) if freeze else limit
            entry_price = np.where(blocked, np.nan, price)
            target, sizes = equal_groups(signals[di, step], entry_price,
                                         data['universe'][di], data.codes)
            if previous is not None:
                if freeze:
                    held_halt = halt & (previous.sum(axis=0) > 0)
                    price[held_halt] = previous_price[held_halt] * adjustment[held_halt]
                    for j in np.flatnonzero(held_halt):
                        halt_audit.append(dict(date=date, account=step+1, time=TRADE_TIMES[step], code=data.codes[j],
                                               volume=float(volume[j]), marked_price=float(price[j]),
                                               previous_mark=float(previous_price[j]), adjustment=float(adjustment[j]),
                                               rule='whole-day halt: carry adjusted prior mark; freeze position; no trade'))
                values = interval_returns(previous, previous_price, price,
                                          adjustment, target, task['fee'], di == 1,
                                          '%s %s' % (date, TRADE_TIMES[step]), data.codes,
                                          halted=blocked)
                actual = values.pop('_actual_weights', target)
                for group in range(10):
                    rows.append(dict(date=date, account=step+1, timeTag=TAGS[step],
                                     signal_time=SIGNAL_TIMES[step], rebalance_time=TRADE_TIMES[step],
                                     group=group+1, members=sizes[group], held_members=int((previous[group] > 0).sum()),
                                     **{key: float(value[group]) for key, value in values.items()}))
            else:
                actual = target
            previous, previous_price = actual, price
            print('COMPLETED_DAY', date, flush=True)
    if task.get('halt_policy') == 'freeze':
        pd.DataFrame(halt_audit, columns=['date','account','time','code','volume','marked_price','previous_mark','adjustment','rule']).to_csv(
            Path(task['output']) / ('halt_audit_account_%d.csv' % (step+1)), index=False)
    return rows


def run(args):
    args.output.mkdir(parents=True, exist_ok=True)
    assert not (args.output / 'group_daily.parquet').exists(), 'Choose a fresh --output directory.'
    files = sorted(f for f in args.factor_dir.glob('*.parquet') if args.start <= int(f.stem) <= args.end)
    assert len(files) >= 2, 'Select at least two trading days to form one-day holding returns.'
    dates = [int(f.stem) for f in files]
    data = GroupData(dates[0], dates[-1], args.universe)
    np.testing.assert_array_equal(data.dates, dates)
    args.output.joinpath('logs').mkdir(exist_ok=True)
    manifest = dict(status='running', factor_dir=str(args.factor_dir), dates=dates,
                    signal_cache_from=str(args.signal_cache_from) if args.signal_cache_from is not None else None,
                    signal_cache_path=str((args.signal_cache_from or args.output) / 'signals.npy'),
                    universe=args.universe, fee=args.fee, commission_bps=2.5 if args.fee else 0,
                    halt_policy=args.halt_policy,
                    sell_tax_bps=5 if args.fee else 0, worker=min(args.worker, 9),
                    requested_worker=args.worker, effective_worker=min(args.worker, 9),
                    groups=10, accounts=9, grouping='ascending factor; G1 lowest, G10 highest; code breaks ties',
                    compounding=False, sources=data.metadata,
                    initialization='First day builds groups; first observed holding interval includes initial purchase fee if enabled.',
                    terminal='Last day rebalances normally, with no extra liquidation; final new targets have unrealized future holding returns.',
                    missing_held_price='Confirmed whole-day halts freeze at adjusted prior mark when halt_policy=freeze; other missing prices fail.',
                    allocation='Equal weights among tradable ranked members; frozen old holdings remain in their previous group when halt_policy=freeze.',
                    limit_policy='Trade price >= upper_limit-0.01 or <= lower_limit+0.01 (PriceLimit cache, as index idx_lmt): no new entry; existing holdings frozen.',
                    fee_formula='net=(1-initial_entry_rate)*(1+gross)*(1-.00025*buy_turnover-.00075*sell_turnover)-1',
                    accounts_times=[dict(timeTag=t, signal_time=s, rebalance_time=r)
                                    for t, s, r in zip(TAGS, SIGNAL_TIMES, TRADE_TIMES)])
    write_json(args.output / 'manifest.json', manifest)
    column = prepare_signals(args, data, files)
    np.save(args.output / 'signal_codes.npy', data.codes)
    manifest.update(factor_column=column, signal_cache_status='ready')
    write_json(args.output / 'manifest.json', manifest)
    tasks = [dict(step=step, dates=dates, universe=args.universe, fee=args.fee,
                  halt_policy=args.halt_policy,
                  output=str(args.output),
                  signal_cache_path=str((args.signal_cache_from or args.output) / 'signals.npy'),
                  signal_codes_path=str((args.signal_cache_from or args.output) / 'signal_codes.npy'))
             for step in range(9)]
    if args.worker == 1:
        result = list(map(run_account, tasks))
    else:
        with ProcessPoolExecutor(max_workers=min(args.worker, 9),
                                 mp_context=multiprocessing.get_context('spawn')) as pool:
            result = list(pool.map(run_account, tasks))
    detail = pd.DataFrame([row for result_rows in result for row in result_rows])
    detail = detail.sort_values(['account', 'date', 'group']).reset_index(drop=True)
    if args.halt_policy == 'freeze':
        pd.concat([pd.read_csv(args.output / ('halt_audit_account_%d.csv' % (i+1)), dtype={'code':str})
                   for i in range(9)], ignore_index=True).to_csv(args.output / 'halt_audit.csv', index=False)
    assert len(detail) == 9 * 10 * (len(dates)-1)
    value_columns = ['gross_return', 'fee', 'return', 'initial_entry_cost',
                     'rebalance_cost_return', 'buy_turnover', 'sell_turnover']
    if args.halt_policy == 'freeze':
        value_columns += ['frozen_count', 'frozen_weight']
    assert np.isfinite(detail[value_columns].to_numpy()).all()
    grouped = detail.groupby(['date', 'group'], sort=True)
    assert grouped.size().eq(9).all() and grouped.account.nunique().eq(9).all()
    average = grouped[value_columns].mean().reset_index()
    average['cumulative_return'] = average.groupby('group')['return'].cumsum()
    detail.to_parquet(args.output / 'account_daily.parquet', index=False)
    average.to_parquet(args.output / 'group_daily.parquet', index=False)
    average.to_csv(args.output / 'group_daily.csv', index=False)
    wide = average.pivot(index='date', columns='group', values='cumulative_return')
    wide.columns = ['G%d' % g for g in wide.columns]
    wide.to_csv(args.output / 'cumulative_return.csv')
    manifest.update(status='completed', factor_column=column, output_rows=len(detail),
                    return_dates=dates[1:])
    write_json(args.output / 'manifest.json', manifest)
    print(wide.tail().to_string())


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('worker must be positive')
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--factor-dir', type=Path, required=True)
    parser.add_argument('--factor-col')
    parser.add_argument('--signal-cache-from', type=Path,
                        help='Reuse a completed group run signal cache with identical factor, dates and codes.')
    parser.add_argument('--start', type=int, default=20230103)
    parser.add_argument('--end', type=int, default=20261030)
    parser.add_argument('--universe', choices=tuple(POOLS), default='TOP4000')
    parser.add_argument('--fee', action='store_true')
    parser.add_argument('--halt-policy', choices=('fail','freeze'), default='fail')
    parser.add_argument('--worker', type=positive_int, default=1)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    try:
        run(args)
    except Exception as error:
        path = args.output / 'manifest.json'
        if path.exists():
            manifest = json.loads(path.read_text())
            if manifest.get('status') == 'running':
                manifest.update(status='failed', error=str(error))
                write_json(path, manifest)
        raise


if __name__ == '__main__':
    main()
