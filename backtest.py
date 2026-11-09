"""Run the 10:00/10:01 strategy directly on factor Parquet, without alphasim."""
import argparse
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
import json
from multiprocessing import get_context
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'

import numpy as np
import pandas as pd

class Account:
    def __init__(self, size, capital, fee_bp, tax_bp):
        self.cash = float(capital)
        self.shares = np.zeros(size)
        self.sellable = np.zeros(size)
        self.mark = np.zeros(size)
        self.fee = fee_bp / 10000.
        self.tax = tax_bp / 10000.

    def start_day(self, adjustment):
        adjustment = np.asarray(adjustment)
        held = self.shares != 0
        assert np.isfinite(adjustment[held]).all() and (adjustment[held] > 0).all()
        # alphasim adjfactor expresses today's price basis / yesterday's basis.
        # This is an adjusted-equivalent-share convention, not a corporate-action ledger.
        self.shares[held] /= adjustment[held]
        self.mark[held] *= adjustment[held]
        self.sellable[:] = self.shares

    def value(self, prices):
        prices = np.asarray(prices)
        valid = np.isfinite(prices) & (prices > 0)
        self.mark[valid] = prices[valid]
        assert (self.mark[self.shares != 0] > 0).all()
        return self.cash + float(self.shares @ self.mark)

    def target(self, weights, prices):
        """Size at execution prices, reserving fees on the actual position changes."""
        weights = np.asarray(weights)
        prices = np.asarray(prices)
        result = np.zeros_like(self.shares)
        chosen = weights > 0
        if not chosen.any():
            return result
        assert np.isfinite(prices[chosen]).all() and (prices[chosen] > 0).all()
        equity = self.value(prices)
        holdings = self.shares * self.mark
        # Solve B + fees(B * weights - current holdings) = pre-trade equity.
        # The feasible lower bound leaves at most floating-point residual cash.
        lower, upper = 0., equity
        for _ in range(64):
            budget = (lower + upper) / 2.
            delta = budget * weights - holdings
            cost = (np.maximum(delta, 0.).sum() * self.fee
                    + np.maximum(-delta, 0.).sum() * (self.fee + self.tax))
            if budget + cost <= equity:
                lower = budget
            else:
                upper = budget
        result[chosen] = lower * weights[chosen] / prices[chosen]
        return result

    def execute(self, target, prices, upper, lower, allowed):
        trades = np.zeros_like(self.shares)
        if not allowed:
            return trades, 0., 0
        prices = np.asarray(prices)
        upper, lower = np.asarray(upper), np.asarray(lower)
        valid = np.isfinite(prices) & (prices > 0) & np.isfinite(upper) & np.isfinite(lower)
        sell_ok = valid & (prices > lower + 1e-8)
        buy_ok = valid & (prices < upper - 1e-8)
        desired = target - self.shares
        sells = np.minimum(np.maximum(-desired, 0.), self.sellable)
        sells[~sell_ok] = 0.
        sell_cash = float(sells[sell_ok] @ prices[sell_ok])
        sell_cost = sell_cash * (self.fee + self.tax)
        self.cash += sell_cash - sell_cost
        self.shares -= sells
        self.sellable -= sells
        buys = np.maximum(desired, 0.)
        buys[~buy_ok] = 0.
        requested_cash = float(buys[buy_ok] @ prices[buy_ok]) * (1. + self.fee)
        if requested_cash > 0:
            buys *= min(1., max(self.cash, 0.) / requested_cash)
        buy_cash = float(buys[buy_ok] @ prices[buy_ok])
        buy_cost = buy_cash * self.fee
        self.cash -= buy_cash + buy_cost
        self.shares += buys
        trades[:] = buys - sells
        assert self.cash >= -1e-6 and (self.shares >= -1e-8).all()
        blocked = int(((desired < -1e-8) & (~sell_ok | (-desired > self.sellable + sells + 1e-8))).sum()
                      + ((desired > 1e-8) & ~buy_ok).sum())
        return trades, sell_cost + buy_cost, blocked


@dataclass
class MarketData:
    """Aligned arrays; minute_close has axes (date, 241 time slots, instrument)."""

    dates: np.ndarray
    codes: np.ndarray
    minute_close: np.ndarray
    daily_close: np.ndarray
    pool: np.ndarray
    st: np.ndarray
    upper: np.ndarray
    lower: np.ndarray
    adjustment: np.ndarray
    benchmark_close: np.ndarray
    universe: str = 'ZZ500'
    benchmark: str = 'ZZ500'


def load_market_data(cache_dir='/data/prodcache', universe='ZZ500', *,
                     instrument_file='/data/simucache/__universe/Instruments.npy',
                     holidays_file='/data/raw/holidays', benchmark='ZZ500'):
    """Read shared market caches through read-only mmap; create no local cache."""
    cache = Path(cache_dir)
    meta = (cache / 'Basedata/.meta').read_text().splitlines()
    capacity, n_codes = int(meta[1].split()[1]), int(meta[2].split()[1])
    latest = meta[0]
    end = np.datetime64(f'{latest[:4]}-{latest[4:6]}-{latest[6:]}') + 1
    holidays = np.array([
        f'{s[5:9]}-{s[9:11]}-{s[11:13]}'
        for s in Path(holidays_file).read_text().splitlines() if s.startswith('XSHG ')
    ], dtype='datetime64[D]')
    days = np.arange(np.datetime64('2006-04-26'), end)
    days = days[np.is_busday(days, holidays=holidays)]
    dates = np.char.replace(days.astype(str), '-', '').astype('<i8')
    codes = np.fromfile(instrument_file, dtype='<U32')
    assert len(dates) == capacity and len(codes) == n_codes

    def mmap(relative, shape, dtype='<f8'):
        return np.memmap(cache / relative, mode='r', dtype=dtype, shape=shape)

    shape = (capacity, n_codes)
    return MarketData(
        dates, codes,
        mmap('interval1m/interval1m.close.npy', (capacity, 241, n_codes)),
        mmap('Basedata/close.npy', shape),
        mmap(f'{universe}/{universe}.npy', shape, 'bool'),
        mmap('Basedata/st.npy', shape, 'bool'),
        mmap('PriceLimit/upper_limit.npy', shape),
        mmap('PriceLimit/lower_limit.npy', shape),
        mmap('adjfactor/adjfactor.npy', shape),
        mmap(f'index1m/index1m.{benchmark.lower()}.close.npy', (capacity, 241)), universe, benchmark,
    )


@dataclass
class BacktestResult:
    summary: dict
    periods: pd.DataFrame
    rebalances: pd.DataFrame
    trades: pd.DataFrame
    positions: pd.DataFrame
    curve: pd.DataFrame

    def save(self, directory):
        """Write reusable results only when explicitly requested by the caller."""
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        (root / 'summary.json').write_text(json.dumps(self.summary, indent=2) + '\n')
        for name in ('periods', 'rebalances', 'trades', 'positions', 'curve'):
            getattr(self, name).to_parquet(root / f'{name}.parquet', index=False)
        self.curve.to_csv(root / 'excess_curve.csv', index=False)


def _read_factor(path, factor, start=None, end=None, signal_tag=600):
    import pyarrow.parquet as pq

    filters = [('timeTag', '=', signal_tag)]
    if start is not None:
        filters.extend([('date', '>=', int(start)), ('date', '<=', int(end))])
    return pq.read_table(path, columns=['date', 'secID', 'timeTag', factor],
                         filters=filters, use_threads=False,
                         pre_buffer=False).to_pandas(use_threads=False)


def _align_factor(frame, date, factor, codes):
    assert len(frame) > 0 and frame.date.eq(date).all(), f'Missing/incorrect snapshot: {date}'
    stock_codes = frame.secID.astype('int64').mod(1000000).astype(str).str.zfill(6)
    assert not stock_codes.duplicated().any(), f'Duplicate stock at 10:00: {date}'
    values = pd.Series(frame[factor].to_numpy(), index=stock_codes).reindex(codes).to_numpy(dtype=float)
    assert not np.isinf(values).any(), f'Infinite factor value: {date}'
    return values, int((~stock_codes.isin(codes)).sum())


def _prepare_signal(di, market, source, factor, single_file, hold, direction, hold_fraction, signal_tag=600, signal_ti=30):
    """Read and select one date without accessing account state."""
    date, codes = int(market.dates[di]), market.codes
    frame = (_read_factor(source / f'{date}.parquet', factor, signal_tag=signal_tag) if single_file is None
             else single_file.get_group(date))
    factor_values, dropped = _align_factor(frame, date, factor, codes)
    score = direction * factor_values
    signal_prices = market.minute_close[di, signal_ti]
    valid = (market.pool[di] & ~market.st[di] & np.isfinite(score)
             & np.isfinite(signal_prices) & (signal_prices > 0)
             & (signal_prices < market.upper[di] - 1e-8)
             & (signal_prices > market.lower[di] + 1e-8))
    candidates = np.flatnonzero(valid)
    if hold_fraction is not None:
        hold = int(np.floor(market.pool[di].sum() * hold_fraction))
    assert hold > 0
    chosen = candidates[np.lexsort((codes[candidates], -score[candidates]))[:hold]]
    assert len(chosen) == hold, f'Fewer than {hold} eligible stocks: {date}'
    coverage = {'date': date, 'pool_count': int(market.pool[di].sum()),
                'eligible_count': int(valid.sum()), 'source_not_in_axis': dropped,
                'target_count': hold}
    return chosen, factor_values, coverage


def _initialize_signal_worker(*args):
    # Linux fork shares read-only market mmaps and an optional in-memory factor file.
    global _SIGNAL_ARGS
    _SIGNAL_ARGS = args


def _prepare_signal_worker(di):
    return _prepare_signal(di, *_SIGNAL_ARGS)


def _iter_signals(indices, args, workers):
    if workers == 1:
        for di in indices:
            yield _prepare_signal(di, *args)
        return
    workers = min(workers, len(indices))
    with ProcessPoolExecutor(max_workers=workers, mp_context=get_context('fork'),
                             initializer=_initialize_signal_worker, initargs=args) as executor:
        days = iter(indices)
        # Bound queued results while preserving chronological account processing.
        pending = deque(executor.submit(_prepare_signal_worker, di)
                        for di in islice(days, 2 * workers))
        while pending:
            signal = pending.popleft().result()
            for di in islice(days, 1):
                pending.append(executor.submit(_prepare_signal_worker, di))
            yield signal


def _mark_at(account, final_prices, intraday_prices, first, stop):
    """Preserve the last valid minute mark when the endpoint price is missing."""
    missing = (account.shares != 0) & (~np.isfinite(final_prices) | (final_prices <= 0))
    for ii in np.flatnonzero(missing):
        history = intraday_prices[first:stop, ii]
        valid = np.flatnonzero(np.isfinite(history) & (history > 0))
        if len(valid):
            account.mark[ii] = history[valid[-1]]
    return account.value(final_prices)


def backtest_parquet(factor_path, factor='idt_inst_rolling237', start=20250101, end=20260930, *,
                     universe='ZZ500', hold=100, direction=1, capital=1e7,
                     fee_bp=2.5, tax_bp=5., market=None, output_dir=None, workers=1,
                     benchmark=None, hold_fraction=None, signal_tag=600, signal_ti=30,
                     trade_ti=31, signal_time="10:00:00", trade_time="10:01:00", factor_frame=None):
    """Backtest daily Parquet files, or one multi-date Parquet file.

    Required columns: date (YYYYMMDD), secID, timeTag, and `factor`.
    By default timeTag=600 (10:00) is read; daily files are YYYYMMDD.parquet.
    signal_tag/signal_ti and trade_ti explicitly select a signal and execution
    slot. factor_frame optionally supplies already loaded, keyed signal rows.
    `start`/`end` are inclusive ACCOUNT dates, not signal dates. The last trading
    day on/before `end` is exit-only and needs no factor file. At least two
    trading days are required. Endpoints are 10:01; no trade occurs outside it.

    Selection uses 10:00 data. Quantities use the 10:01 close and post-fee equity.
    Limits, missing execution prices, T+1 and cash constraints can prevent exact
    equal weights. A missing execution price of a target stock is an input error.
    Fractional adjusted-equivalent shares follow the existing alphasim account.

    Default market data is read-only alphasim cache, without importing/running
    alphasim. Pass a MarketData instance to use other aligned arrays or to reuse
    one mmap across factors. Benchmark defaults to ZZ500 for compatibility;
    pass benchmark='HS300'/'ZZ1000' explicitly or supply it in MarketData.
    hold_fraction overrides hold with floor(current pool size * fraction),
    before exclusions for missing signals, ST or trading restrictions.
    No files are created unless `output_dir` is supplied or result.save() is used.

    `workers=1` runs serially. Larger values use Linux fork workers for daily
    factor loading, alignment and selection, with at most 2 * workers pending
    dates. Account updates always run in date order in the calling process.
    A multi-date factor file is loaded once before parallel daily selection.
    """
    assert direction in (-1, 1) and hold > 0 and capital > 0
    assert fee_bp >= 0 and tax_bp >= 0
    assert workers >= 1
    assert 0 <= signal_ti <= trade_ti < market.minute_close.shape[1] if market is not None else 0 <= signal_ti <= trade_ti < 241
    assert hold_fraction is None or 0 < hold_fraction <= 1
    if market is None:
        market = load_market_data(universe=universe, benchmark=benchmark or 'ZZ500')
    assert market.universe == universe
    assert benchmark is None or market.benchmark == benchmark
    dates, codes = market.dates, market.codes
    indices = np.flatnonzero((dates >= int(start)) & (dates <= int(end)))
    assert len(indices) >= 2, 'The account interval needs an entry day and an exit day.'
    source = Path(factor_path)
    single_file = (factor_frame.loc[factor_frame.timeTag.eq(signal_tag)].groupby('date')
                   if factor_frame is not None else
                   _read_factor(source, factor, dates[indices[0]], dates[indices[-2]], signal_tag).groupby('date')
                   if source.is_file() else None)
    account = Account(len(codes), capital, fee_bp, tax_bp)
    event_rows, period_rows, trade_rows, position_frames = [], [], [], []
    coverage = []
    anchor = None
    total_fees = 0.
    total_turnover = 0.

    signal_args = (market, source, factor, single_file, hold, direction, hold_fraction, signal_tag, signal_ti)
    with closing(_iter_signals(indices[:-1], signal_args, workers)) as signals:
        for n, di in enumerate(indices):
            date = int(dates[di])
            terminal = n == len(indices) - 1
            account.start_day(market.adjustment[di])
            prices = np.asarray(market.minute_close[di, trade_ti])
            equity_before = _mark_at(account, prices, market.minute_close[di], 1, trade_ti)
            weights = np.zeros(len(codes))
            factor_values = np.full(len(codes), np.nan)
            if not terminal:
                chosen, factor_values, day_coverage = next(signals)
                weights[chosen] = 1. / len(chosen)
                weights /= weights.sum()
                coverage.append(day_coverage)

            target = account.target(weights, prices)
            before = account.shares.copy()
            delta, fee, blocked = account.execute(target, prices, market.upper[di], market.lower[di], True)
            equity = account.value(prices)
            assert np.isclose(equity_before - equity, fee, rtol=1e-9, atol=1e-6)
            changed = np.flatnonzero(delta != 0)
            turnover = float(np.abs(delta[changed]) @ prices[changed])
            total_fees += fee
            total_turnover += turnover
            actual_weights = account.shares * account.mark / equity
            weight_error = float(np.max(np.abs(actual_weights - weights)))
            cash_weight = account.cash / equity
            equal_met = not terminal and weight_error <= 1e-12 and abs(cash_weight) <= 1e-12
            if not terminal and blocked == 0:
                assert equal_met
            benchmark_price = float(market.benchmark_close[di, trade_ti])
            assert np.isfinite(benchmark_price) and benchmark_price > 0

            if anchor is not None:
                end_equity = equity if terminal else equity_before
                net = end_equity / anchor['equity'] - 1.
                benchmark_return = benchmark_price / anchor['benchmark'] - 1.
                period_rows.append({
                    'entry_date': anchor['date'], 'exit_date': date, 'time': trade_time,
                    'equity_start': anchor['equity'], 'equity_end': end_equity,
                    'net_return': net, 'benchmark_return': benchmark_return,
                    'excess_return': net - benchmark_return,
                    'fees': anchor['fee'] + (fee if terminal else 0.), 'terminal_exit': terminal,
                })
            anchor = {'date': date, 'equity': equity_before, 'benchmark': benchmark_price, 'fee': fee}
            event_rows.append({
                'date': date, 'time': trade_time, 'ti': trade_ti, 'signal_time': signal_time,
                'target_count': int((weights > 0).sum()), 'equity_before': equity_before,
                'equity_after': equity, 'cash': account.cash, 'turnover': turnover, 'fee': fee,
                'blocked_count': blocked, 'holdings': int((account.shares > 0).sum()),
                'exit_only': terminal, 'max_weight_error': weight_error, 'cash_weight': cash_weight,
                'equal_weight_met': equal_met,
            })
            for ii in changed:
                amount = abs(delta[ii]) * prices[ii]
                trade_rows.append({
                    'date': date, 'time': trade_time, 'code': codes[ii], 'shares': delta[ii],
                    'close': prices[ii], 'amount': amount,
                    'fee': amount * (account.fee + (account.tax if delta[ii] < 0 else 0.)),
                })
            active = np.flatnonzero((before != 0) | (account.shares != 0) | (weights != 0))
            position_frames.append(pd.DataFrame({
                'date': date, 'code': codes[active], 'factor': factor_values[active],
                'before': before[active], 'after': account.shares[active],
                'target_shares': target[active], 'weights': weights[active],
                'actual_weights': actual_weights[active], 'prices': prices[active],
                'valuation_price': account.mark[active],
            }))
            if not terminal:
                # Equivalent to all non-trading minute marks, including stale-price
                # carry, without running 240 Python callbacks or reading every quote.
                _mark_at(account, market.daily_close[di], market.minute_close[di], trade_ti + 1, 240)

    periods = pd.DataFrame(period_rows)
    events = pd.DataFrame(event_rows)
    trades = pd.DataFrame(trade_rows, columns=['date', 'time', 'code', 'shares', 'close', 'amount', 'fee'])
    portfolio_nav = np.r_[1., np.cumprod(1. + periods.net_return)]
    benchmark_nav = np.r_[1., np.cumprod(1. + periods.benchmark_return)]
    relative = portfolio_nav / benchmark_nav - 1.
    np.testing.assert_allclose(portfolio_nav[-1], equity / capital, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(trades.fee.sum(), total_fees, rtol=1e-12, atol=1e-6)
    curve = pd.DataFrame({
        'datetime': pd.to_datetime(dates[indices].astype(str)) + pd.to_timedelta(trade_time),
        'portfolio_nav_after_costs': portfolio_nav,
        f'{market.benchmark.lower()}_price_index_nav': benchmark_nav,
        'relative_excess_return': relative, 'cumulative_return_difference': portfolio_nav - benchmark_nav,
    })
    signal_events = events.loc[~events.exit_only]
    summary = {
        'engine': 'direct Python; no alphasim invocation', 'factor_path': str(source.resolve()),
        'factor': factor, 'universe': universe, 'benchmark': f'{market.benchmark} price index',
        'direction': direction, 'hold': hold, 'signal_time': signal_time, 'trade_time': trade_time,
        'hold_fraction': hold_fraction,
        'target_count_range': [min(r['target_count'] for r in coverage),
                               max(r['target_count'] for r in coverage)],
        'start': int(dates[indices[0]]), 'last_signal': int(dates[indices[-2]]),
        'exit_date': int(dates[indices[-1]]), 'initial_capital': float(capital),
        'fee_bp': fee_bp, 'tax_bp': tax_bp, 'equity': equity,
        'total_fees': total_fees, 'total_turnover': total_turnover, 'complete_periods': len(periods),
        'period_compounded_net_return': float(portfolio_nav[-1] - 1.),
        'benchmark_compounded_return': float(benchmark_nav[-1] - 1.),
        'cumulative_return_difference': float(portfolio_nav[-1] - benchmark_nav[-1]),
        'relative_wealth_return': float(relative[-1]),
        'equal_weight_days': int(signal_events.equal_weight_met.sum()),
        'restricted_rebalance_days': int(signal_events.blocked_count.gt(0).sum()),
        'max_post_trade_weight_error': float(signal_events.max_weight_error.max()),
        'remaining_positions': int((account.shares > 1e-8).sum()),
        'non_scheduled_turnover': 0., 'pool_count_range': [min(r['pool_count'] for r in coverage),
                                                        max(r['pool_count'] for r in coverage)],
        'position_sizing': f'{trade_time} close; target weights relative to post-fee equity',
        'accounting': f'cash and fractional adjusted-equivalent shares; {trade_time[:5]} close fills',
        'curve_point_timing': f'{trade_time[:5]} before new-period fees; terminal point after attempted liquidation',
        'coverage': coverage,
    }
    result = BacktestResult(summary, periods, events, trades, pd.concat(position_frames, ignore_index=True), curve)
    if output_dir is not None:
        result.save(output_dir)
    return result


EIGHT_TIME_SCHEDULE = (
    # trade_time, signal_time, signal_tag, signal_ti, trade_ti
    ('10:00:00', '10:00:00', 600, 30, 30),
    ('10:30:00', '10:30:00', 1200, 60, 60),
    ('11:00:00', '11:00:00', 1800, 90, 90),
    # At 13:00 the latest minute close is 11:30 (slot 120). Execute at
    # 13:01 (slot 121), never use that future price to filter the signal.
    ('13:01:00', '13:00:00', 2401, 120, 121),
    ('13:30:00', '13:30:00', 3001, 150, 150),
    ('14:00:00', '14:00:00', 3601, 180, 180),
    ('14:30:00', '14:30:00', 4201, 210, 210),
    # User-requested end-frame signal / closing-price convention. Callers
    # must state the feature cutoff; a 15:01 frame is not known at 15:00.
    ('15:00:00', '15:01:00', 4821, 240, 240),
)


def aggregate_account_periods(account_periods):
    """Equal-weight complete eight holding-period returns on their END date.

    This defines a daily equal-weight return index, not the NAV obtained by
    simply adding eight independently drifting account balances.
    """
    expected = {s[0] for s in EIGHT_TIME_SCHEDULE}
    assert set(account_periods) == expected
    frames = []
    for time, frame in account_periods.items():
        assert frame.time.eq(time).all() and not frame.exit_date.duplicated().any()
        frames.append(frame.assign(account=time))
    detail = pd.concat(frames, ignore_index=True)
    by_date = detail.groupby('exit_date', sort=True)
    assert by_date.size().eq(8).all()
    assert by_date.entry_date.nunique().eq(1).all()
    assert np.isfinite(detail[['net_return', 'benchmark_return']]).all().all()
    daily = by_date.agg(entry_date=('entry_date', 'first'),
                        net_return=('net_return', 'mean'),
                        benchmark_return=('benchmark_return', 'mean')).reset_index()
    assert (daily.exit_date.to_numpy() > daily.entry_date.to_numpy()).all()
    assert np.array_equal(daily.entry_date.to_numpy()[1:], daily.exit_date.to_numpy()[:-1])
    dates = np.r_[daily.entry_date.iloc[0], daily.exit_date.to_numpy()]
    p = np.r_[1., np.cumprod(1. + daily.net_return.to_numpy())]
    b = np.r_[1., np.cumprod(1. + daily.benchmark_return.to_numpy())]
    q = p / b
    curve = pd.DataFrame({'date': dates, 'portfolio_nav': p, 'benchmark_nav': b,
                          'relative_excess_return': q - 1.,
                          'excess_drawdown': 1. - q / np.maximum.accumulate(q)})
    summary = {'relative_wealth_return': float(q[-1] - 1.),
               'excess_max_drawdown': float(curve.excess_drawdown.max()),
               'start': int(dates[0]), 'end': int(dates[-1]),
               'complete_days': len(daily), 'accounts': 8,
               'aggregation': 'arithmetic mean of eight returns per exit_date, then compound'}
    return daily, curve, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('factor_path', type=Path)
    parser.add_argument('--factor', default='idt_inst_rolling237')
    parser.add_argument('--start', type=int, default=20250101)
    parser.add_argument('--end', type=int, default=20260930, help='Last ACCOUNT day (exit-only).')
    parser.add_argument('--universe', choices=['ZZ500', 'ZZ1000', 'HS300', 'ALL'], default='ZZ500')
    parser.add_argument('--benchmark', choices=['ZZ500', 'ZZ1000', 'HS300'], default='ZZ500')
    parser.add_argument('--hold', type=int, default=100)
    parser.add_argument('--hold-fraction', type=float)
    parser.add_argument('--direction', type=int, choices=[-1, 1], default=1)
    parser.add_argument('--capital', type=float, default=1e7)
    parser.add_argument('--fee-bp', type=float, default=2.5)
    parser.add_argument('--tax-bp', type=float, default=5.)
    parser.add_argument('--workers', type=int, default=1,
                        help='Processes for daily factor loading and selection (default: 1).')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    result = backtest_parquet(**vars(args))
    print(json.dumps({k: v for k, v in result.summary.items() if k != 'coverage'}, indent=2))


if __name__ == '__main__':
    main()
