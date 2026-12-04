"""Read alphasim cache files with NumPy only; no alphasim runtime imports."""
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
import numpy as np

MINUTE_SLOTS = (31, 61, 91, 121, 151, 181, 211)
REBALANCE_TIMES = ('10:01', '10:31', '11:01', '13:01', '13:31', '14:01', '14:31', 'close')
DAILY_FIELDS = {
    **{k: ('Basedata/' + k + '.npy', '<f8') for k in
       ('open', 'high', 'low', 'close', 'volume', 'amount', 'vwap', 'cap', 'negcap')},
    **{k: ('Basedata/' + k + '.npy', '<i8') for k in
       ('sector', 'industry', 'subindustry', 'exchange', 'country')},
    'st': ('Basedata/st.npy', '?'),
    'adjfactor': ('adjfactor/adjfactor.npy', '<f8'),
    'upper_limit': ('PriceLimit/upper_limit.npy', '<f8'),
    'lower_limit': ('PriceLimit/lower_limit.npy', '<f8'),
    'family': ('family/family.npy', '<i8'),
    'adv20': ('adv20/adv20.npy', '<f8'),
    'stdret20': ('stdret20/stdret20.npy', '<f8'),
    'sizeBeta.sb0': ('sizeBeta/sizeBeta.sb0.npy', '<f8'),
    'sizeBeta.mb': ('sizeBeta/sizeBeta.mb.npy', '<f8'),
    'WindBalancesheet_Q.TOT_SHRHLDR_EQY_EXCL_MIN_INT':
        ('WindBalancesheet_Q/WindBalancesheet_Q.TOT_SHRHLDR_EQY_EXCL_MIN_INT.npy', '<f8'),
    **{k: (k + '/' + k + '.npy', '?') for k in ('ALL', 'TOP2000', 'TOP3000', 'HS300', 'ZZ500')},
    'zz500Compo.compo': ('zz500Compo/zz500Compo.compo.npy', '<f8'),
}


def native_calendar(module, holidays_file, existing_dates='/data/simucache/__universe/Dates.npy'):
    lines = (Path(module) / '.meta').read_text().splitlines()
    latest = lines[0].strip()
    metadata = dict(line.split(maxsplit=1) for line in lines[1:] if line.strip())
    end = np.datetime64(latest[:4] + '-' + latest[4:6] + '-' + latest[6:8]) + 1
    holidays = np.asarray([line[5:9] + '-' + line[9:11] + '-' + line[11:13]
                           for line in Path(holidays_file).read_text().splitlines()
                           if line.startswith('XSHG ')], dtype='datetime64[D]')
    days = np.arange(np.datetime64('2006-04-26'), end)
    days = days[np.is_busday(days, holidays=holidays)]
    dates = np.char.replace(days.astype(str), '-', '').astype('<i8')
    assert len(dates) == int(metadata['dateCapacity']), str(module)
    old = np.fromfile(existing_dates, dtype='<i8')
    overlap = old[old <= dates[-1]]
    np.testing.assert_array_equal(dates[:len(overlap)], overlap)
    return dates, int(metadata['instrumentCapacity'])


class DailyView:
    """A read-only date projection preserving NumPy row/column indexing."""
    def __init__(self, raw, rows):
        self.raw, self.rows = raw, np.asarray(rows)
        self.shape = (len(rows),) + raw.shape[1:]
        self.ndim, self.dtype = len(self.shape), raw.dtype

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, key):
        if isinstance(key, tuple):
            rows, *tail = key
            selected = self.rows[rows]
            return self.raw[selected][(slice(None),) * np.ndim(selected) + tuple(tail)]
        return self.raw[self.rows[key]]

    def __array__(self, dtype=None, copy=None):
        return np.asarray(self[:], dtype=dtype)


class AdjustedCloseView:
    """Native rolling adjusted prices evaluated at the current decision day."""
    def __init__(self, data):
        self.data = data
        self.shape = (len(data.dates), len(data.codes))

    def __getitem__(self, key):
        if isinstance(key, tuple):
            key, *tail = key
        else:
            tail = []
        selected = np.arange(len(self.data.dates))[key]
        scalar = np.ndim(selected) == 0
        selected = np.atleast_1d(selected)
        if len(selected) == 0:
            values = np.empty((0, len(self.data.codes)))
        else:
            end = self.data.current_di
            lo = int(selected.min())
            assert selected.max() <= end, 'Adjusted history cannot use future observations.'
            factors = np.asarray(self.data['adjfactor'][lo+1:end+1])
            cumulative = np.concatenate((np.cumprod(factors[::-1], axis=0)[::-1],
                                         np.ones((1, len(self.data.codes)))))
            values = np.asarray(self.data['close'][selected]) * cumulative[selected-lo]
        if scalar:
            values = values[0]
        if tail:
            values = values[(Ellipsis, *tail)]
        return values


class NativeData:
    def __init__(self, start_date, end_date, backdays=800,
                 cache_path='/data/prodcache',
                 instrument_file='/data/simucache/__universe/Instruments.npy',
                 holidays_file='/data/raw/holidays', benchmark='zz500'):
        self.root = Path(cache_path)
        self.holidays_file = str(holidays_file)
        self.instrument_file = str(instrument_file)
        self.codes = np.fromfile(instrument_file, dtype='<U32').astype(str)
        self.instruments = self.codes
        assert len(np.unique(self.codes)) == len(self.codes)
        all_dates, nstocks = native_calendar(self.root / 'Basedata', holidays_file)
        lo, hi = np.searchsorted(all_dates, [int(start_date), int(end_date)])
        assert all_dates[lo] == int(start_date) and all_dates[hi] == int(end_date)
        assert lo >= backdays and nstocks == len(self.codes)
        self.dates = all_dates[lo-backdays:hi+1]
        self.Dates, self.Instruments = self.dates, self.codes
        self.start_index = int(backdays)
        self.end_index = len(self.dates) - 1
        self.current_di = self.start_index
        self.research_dates = self.dates[self.start_index:]
        self.metadata, self.fields, self.raw = {}, {}, {}
        for key, (relative, dtype) in DAILY_FIELDS.items():
            self.fields[key] = self._source(relative, dtype)
        self.fields['adj_close'] = AdjustedCloseView(self)
        self.fields['adj_volume'] = self.fields['volume']
        self.benchmark = benchmark
        self.compo_key = benchmark + 'Compo.compo'
        pool = {'hs300':'HS300','zz500':'ZZ500','zz1000':'ZZ1000'}[benchmark]
        if pool not in self.fields:
            self.fields[pool] = self._source(pool + '/' + pool + '.npy', '?')
        if self.compo_key not in self.fields:
            self.fields[self.compo_key] = self._source(benchmark + 'Compo/' + self.compo_key + '.npy')
        self.fields['index.' + benchmark] = self._source('index/index.' + benchmark + '.npy', index=True)
        self.minute_close = self._source('interval1m/interval1m.close.npy', steps=241)
        self.minute_index = self._source('index1m/index1m.' + benchmark + '.close.npy', steps=241, index=True)
        self._prices = [DailyView(self.minute_close.raw[:, slot], self.minute_close.rows)
                        for slot in MINUTE_SLOTS] + [self.fields['close']]
        self._indices = [DailyView(self.minute_index.raw[:, slot], self.minute_index.rows)
                         for slot in MINUTE_SLOTS] + [self.fields['index.' + benchmark]]

    def _source(self, relative, dtype='<f8', steps=None, index=False):
        file = self.root / relative
        dates, nstocks = native_calendar(file.parent, self.holidays_file)
        assert nstocks == len(self.codes), 'Native cache instrument axis mismatch: ' + str(file)
        rows = np.searchsorted(dates, self.dates)
        assert np.all(rows < len(dates)), 'Requested dates outside native data: ' + str(file)
        np.testing.assert_array_equal(dates[rows], self.dates,
                                      err_msg='Requested dates do not match native calendar: ' + str(file))
        declared_shape = ((len(dates), steps) if index and steps is not None else
                          (len(dates),) if index else
                          (len(dates), steps, nstocks) if steps is not None else
                          (len(dates), nstocks))
        # Current-day rows and .meta are published independently. Historical
        # rows are immutable: map only the complete prefix through our cutoff,
        # using metadata to verify dates/strides, never to infer an extra date.
        prefix_rows = int(rows[-1]) + 1
        shape = (prefix_rows,) + declared_shape[1:]
        required_bytes = int(np.prod(shape)) * np.dtype(dtype).itemsize
        declared_bytes = int(np.prod(declared_shape)) * np.dtype(dtype).itemsize
        with file.open('rb') as source:
            file_bytes = os.fstat(source.fileno()).st_size
            assert file_bytes >= required_bytes, (
                'Incomplete required native cache prefix: %s '
                '(actual_bytes=%d, required_bytes=%d, declared_bytes=%d)' %
                (file, file_bytes, required_bytes, declared_bytes))
            raw = np.memmap(source, mode='r', dtype=dtype, shape=shape)
        self.raw[relative] = raw
        self.metadata[relative] = {'path': str(file), 'shape': list(shape), 'dtype': str(raw.dtype),
                                   'first_date': int(dates[0]), 'last_date': int(dates[prefix_rows-1]),
                                   'declared_shape': list(declared_shape),
                                   'declared_last_date': int(dates[-1]),
                                   'file_bytes': file_bytes, 'required_bytes': required_bytes,
                                   'declared_bytes': declared_bytes}
        return DailyView(raw, rows)

    def __getitem__(self, key):
        return self.fields[key]

    def get(self, key):
        return self.fields[key]

    def set_day(self, di):
        self.current_di = int(di)

    def adjusted_history(self, di, lookback):
        """Return historical adj_close and unchanged volume as of day di.

        DmgrAdjprice.startDay multiplies historical prices by today's factor.
        Thus price[k] uses product(adjfactor[k+1:di+1]); volume is unchanged.
        Current-day observations are excluded, as in AlphaOpWeightAdj slices.
        """
        lo = di - lookback
        assert lo >= 0
        factors = np.asarray(self.fields['adjfactor'][lo+1:di+1])
        cumulative = np.cumprod(factors[::-1], axis=0)[::-1]
        prices = np.asarray(self.fields['close'][lo:di]) * cumulative
        return prices, np.asarray(self.fields['volume'][lo:di])

    def history(self, key, di, lookback):
        if key == 'adj_close':
            return self.adjusted_history(di, lookback)[0]
        if key == 'adj_volume':
            return np.asarray(self.fields['volume'][di-lookback:di])
        return np.asarray(self.fields[key][di-lookback:di])

    def account_prices(self, step):
        assert 1 <= step <= 8
        return self._prices[step-1]

    def account_indices(self, step):
        assert 1 <= step <= 8
        return self._indices[step-1]

    def account_price(self, step, di):
        return np.asarray(self.account_prices(step)[di])

    def account_index(self, step, di):
        return float(self.account_indices(step)[di])

    def validate(self, output_file=None):
        rows, comparisons = [], []
        for di in range(self.start_index, len(self.dates)):
            index = np.asarray(self.minute_index[di])
            unique = len(np.unique(index[np.isfinite(index)]))
            assert unique > 1, 'Native minute index is constant/missing; no alternative data substitution.'
            for step in range(1, 9):
                price = self.account_price(step, di)
                benchmark = self.account_index(step, di)
                positive = np.isfinite(price) & (price > 0)
                assert positive.any() and np.isfinite(benchmark) and benchmark > 0
                rows.append({'date': int(self.dates[di]), 'account': step,
                             'rebalance_time': REBALANCE_TIMES[step-1],
                             'slot': MINUTE_SLOTS[step-1] if step < 8 else None,
                             'positive_prices': int(positive.sum()), 'index': benchmark,
                             'same_rebalance_valuation_time': True})
            close, minute = self.fields['close'][di], self.minute_close[di, 240]
            valid = np.isfinite(close) & np.isfinite(minute) & (close > 0)
            difference = float(np.median(np.abs(close[valid] - minute[valid]) / close[valid]))
            assert difference < .001, 'Daily/minute prices indicate misaligned dates.'
            comparisons.append({'date': int(self.dates[di]), 'median_relative_difference': difference,
                                'joint_valid': int(valid.sum()), 'minute_index_unique': int(unique)})
        result = {'passed': True, 'runtime': 'ordinary Python + NumPy; alphasim never imported or called',
                  'source_root': str(self.root), 'sources': self.metadata,
                  'instruments': self.instrument_file, 'stocks': len(self.codes),
                  'calendar': {'holidays': self.holidays_file, 'start': 20060426,
                               'existing_dates': '/data/simucache/__universe/Dates.npy',
                               'method': 'Native holiday calendar; each metadata capacity and complete historical date overlap asserted'},
                  'adjusted_history': 'close[k]*product(adjfactor[k+1:di+1]); volume unchanged',
                  'accounts': rows, 'closing_comparisons': comparisons}
        if output_file is not None:
            path = Path(output_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        return result
