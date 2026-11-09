"""Compute adjusted next-available-day returns at nine intraday timestamps.

Times: 09:30, 10:00, 10:30, 11:00, 13:00, 13:30, 14:00, 14:30, 15:01.
The next day is the next dated mid Parquet file in the input directory.
Returns match the same stock and timeTag across the two days.
Output: date, secID, timeTag, return_1d, with nine rows per current-day stock.
Return = (next_mid * next_AdjFactor) / (current_mid * current_AdjFactor) - 1.
Missing stocks, prices, adjustment factors or a following day produce NaN.
"""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing import get_context
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq


TIME_TAGS = (0, 600, 1200, 1800, 2401, 3001, 3601, 4201, 4821)
DEFAULT_REFDATA_DIR = Path('/mnt/zxuan/nas-3/ProcessedData/reference_data')


def select_times(table: pa.Table) -> pa.Table:
    return table.filter(pc.is_in(table['timeTag'], value_set=pa.array(TIME_TAGS, type=pa.float64())))


def load_adjfactor(refdata_dir: Path, date: str) -> pd.Series:
    path = refdata_dir / date / 'refdata_v3.csv'
    if not path.exists():
        return pd.Series(dtype=np.float64)
    data = pd.read_csv(path, usecols=['Ticker', 'Exchange', 'AdjFactor'],
                       dtype={'Ticker': str, 'Exchange': str})
    # Refdata also contains options and other non-stock tickers.
    data = data.loc[data['Exchange'].isin(['SH', 'SZ']) &
                    data['Ticker'].str.fullmatch(r'\d{6}')].copy()
    data['secID'] = np.where(data['Exchange'].eq('SH'), 2000000, 1000000) + data['Ticker'].astype(int)
    return data.set_index('secID')['AdjFactor']


def calculate_return_1d(current: pa.Table, following: pa.Table | None,
                        current_adj: pd.Series, following_adj: pd.Series) -> pa.Table:
    current = select_times(current)
    returns = np.full(current.num_rows, np.nan)
    if following is not None:
        following = select_times(following)
        secids = current['secID'].to_numpy()
        current_keys = pd.MultiIndex.from_arrays([secids, current['timeTag'].to_numpy()])
        following_keys = pd.MultiIndex.from_arrays([
            following['secID'].to_numpy(), following['timeTag'].to_numpy(),
        ])
        current_mid = current['mid'].to_numpy()
        next_mid = pd.Series(following['mid'].to_numpy(), index=following_keys).reindex(current_keys).to_numpy()
        current_factors = current_adj.reindex(secids).to_numpy()
        next_factors = following_adj.reindex(secids).to_numpy()
        valid = np.ones(current.num_rows, dtype=bool)
        for values in (current_mid, next_mid, current_factors, next_factors):
            valid &= np.isfinite(values) & (values > 0)
        returns[valid] = ((next_mid[valid] * next_factors[valid]) /
                          (current_mid[valid] * current_factors[valid]) - 1)
    return current.select(['date', 'secID', 'timeTag']).append_column(
        pa.field('return_1d', pa.float64(), nullable=False),
        pa.array(returns, type=pa.float64(), from_pandas=False),
    )


def calculate_file(source: Path, next_source: Path | None,
                   destination: Path, refdata_dir: Path) -> pa.Table:
    current = pq.ParquetFile(source).read(use_threads=False)
    if next_source is None:
        following = None
        current_adj = following_adj = pd.Series(dtype=np.float64)
    else:
        following = pq.ParquetFile(next_source).read(use_threads=False)
        current_adj = load_adjfactor(refdata_dir, source.stem)
        following_adj = load_adjfactor(refdata_dir, next_source.stem)
    result = calculate_return_1d(current, following, current_adj, following_adj)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with pq.ParquetWriter(destination, result.schema, version='1.0',
                         data_page_version='1.0', compression='zstd',
                         compression_level=3, use_dictionary=False,
                         write_statistics=False, store_schema=False) as writer:
        for tag in TIME_TAGS:
            writer.write_table(result.filter(pc.equal(result['timeTag'], tag)))
    return result


def process_file(source: Path, next_source: Path | None,
                 destination: Path, refdata_dir: Path) -> str:
    result = calculate_file(source, next_source, destination, refdata_dir)
    finite = int(np.isfinite(result['return_1d'].to_numpy()).sum())
    next_date = next_source.stem if next_source is not None else 'none'
    return f'{source.stem} -> {next_date}: rows={result.num_rows}, finite={finite}, output={destination}'


def build_jobs(input_dir: Path, output_dir: Path, start: int | None, end: int | None) -> list:
    sources = sorted(input_dir.glob('*.parquet'))
    jobs = []
    for index, source in enumerate(sources):
        date = int(source.stem)
        if start is not None and date < start:
            continue
        if end is not None and date > end:
            continue
        # Date filters select outputs only; the next input can be beyond --end.
        next_source = sources[index + 1] if index + 1 < len(sources) else None
        jobs.append((source, next_source, output_dir / source.name))
    return jobs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-dir', type=Path, default=Path('output/feature/mid'))
    parser.add_argument('--output-dir', type=Path, default=Path('label/return_1d'))
    parser.add_argument('--refdata-dir', type=Path, default=DEFAULT_REFDATA_DIR)
    parser.add_argument('--start', type=int, help='First output date, YYYYMMDD (inclusive).')
    parser.add_argument('--end', type=int, help='Last output date, YYYYMMDD (inclusive).')
    parser.add_argument('--workers', '-j', type=int, default=8,
                        help='Number of worker processes (default: 8).')
    args = parser.parse_args()

    jobs = build_jobs(args.input_dir, args.output_dir, args.start, args.end)
    with ProcessPoolExecutor(max_workers=args.workers,
                             mp_context=get_context('spawn')) as executor:
        futures = [executor.submit(process_file, source, next_source, destination, args.refdata_dir)
                   for source, next_source, destination in jobs]
        for future in as_completed(futures):
            print(future.result(), flush=True)


if __name__ == '__main__':
    main()
