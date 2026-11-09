"""Compute same-day mid(T + 30 wall-clock minutes) / mid(T) - 1.

Read minute mid Parquet files and preserve their identifiers, row order and row
groups. Missing current/future prices or target timestamps produce IEEE NaN.
The 30-minute horizon includes the lunch break; it never advances to another day.
Each date file is processed independently by a worker process.
"""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing import get_context
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq


def calculate_return_30min(table: pa.Table) -> pa.Table:
    dates = table['date'].to_numpy()
    secids = table['secID'].to_numpy()
    tags = table['timeTag'].to_numpy()
    current = table['mid'].to_numpy()

    # Translate the three-second grid to wall-clock seconds before adding 30 min.
    seconds = np.where(tags <= 2400, 34200 + tags * 3, 46800 + (tags - 2401) * 3)
    keys = pd.MultiIndex.from_arrays([dates, secids, seconds])
    target_keys = pd.MultiIndex.from_arrays([dates, secids, seconds + 30 * 60])
    future = pd.Series(current, index=keys).reindex(target_keys).to_numpy()

    valid = np.isfinite(current) & (current > 0) & np.isfinite(future) & (future > 0)
    returns = np.full(len(current), np.nan)
    returns[valid] = future[valid] / current[valid] - 1
    return table.select(['date', 'secID', 'timeTag']).append_column(
        pa.field('return_30min', pa.float64(), nullable=False),
        pa.array(returns, type=pa.float64(), from_pandas=False),
    )


def calculate_file(source: Path, destination: Path) -> pa.Table:
    parquet = pq.ParquetFile(source)
    result = calculate_return_30min(parquet.read(use_threads=False))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with pq.ParquetWriter(destination, result.schema, version='1.0',
                         data_page_version='1.0', compression='zstd',
                         compression_level=3, use_dictionary=False,
                         write_statistics=False, store_schema=False) as writer:
        offset = 0
        for group in range(parquet.num_row_groups):
            count = parquet.metadata.row_group(group).num_rows
            writer.write_table(result.slice(offset, count))
            offset += count
    return result


def process_file(source: Path, destination: Path) -> str:
    result = calculate_file(source, destination)
    finite = int(np.isfinite(result['return_30min'].to_numpy()).sum())
    return f'{source.stem}: rows={result.num_rows}, finite={finite}, output={destination}'


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-dir', type=Path, default=Path('output/feature/mid'))
    parser.add_argument('--output-dir', type=Path, default=Path('label/return_30min'))
    parser.add_argument('--start', type=int, help='First date, YYYYMMDD (inclusive).')
    parser.add_argument('--end', type=int, help='Last date, YYYYMMDD (inclusive).')
    parser.add_argument('--workers', '-j', type=int, default=8,
                        help='Number of worker processes (default: 8).')
    args = parser.parse_args()

    jobs = []
    for source in sorted(args.input_dir.glob('*.parquet')):
        date = int(source.stem)
        if args.start is not None and date < args.start:
            continue
        if args.end is not None and date > args.end:
            continue
        jobs.append((source, args.output_dir / source.name))

    # Workers read and write locally; only paths and small status messages cross
    # process boundaries. Spawn avoids inheriting native-library thread state.
    with ProcessPoolExecutor(max_workers=args.workers,
                             mp_context=get_context('spawn')) as executor:
        futures = [executor.submit(process_file, source, destination)
                   for source, destination in jobs]
        for future in as_completed(futures):
            print(future.result(), flush=True)


if __name__ == '__main__':
    main()
