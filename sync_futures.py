#!/usr/bin/env python3
"""抽取商品期货、股指期货行情及合约规格，单向同步到 Google Drive。

只保留单腿期货：期权、套利组合合约、期转现等特殊合约，以及其他交易所夹带的合约都不保留。
中金所只保留股指期货 IF/IH/IC/IM。数据先写入 nas-intern 暂存目录，再逐个目录调用
sync_drive.py 的同步逻辑上传，沿用其断点续传和大小及 MD5 校验。

暂存及 Drive 目录结构（每个目录都是平铺的普通文件）：
    cffex/ shfe/ dce/ czce/ gfex/   <日期>_<交易所>_futures.feather，与原 feather 同结构
    refdata/                         refdata_<年>.parquet，refdata_v3 的期货行，新增 TradingDay 列
    mapping_cta/                     mapping_cta_<年>.parquet，mapping.CTA 的期货行，新增 TradingDay 列
    mapping_hft/                     mapping_hft_<年>.parquet，mapping.HFT 的期货行，新增 TradingDay 列
    calendar/                        ChinaTradingDates.txt

两份主力映射都从 2015-09-21 开始：
    mapping.CTA  主力为前一交易日成交量最大的合约，但缺广期所及 SH、PX、ao、br、ec 等较新品种。
    mapping.HFT  品种齐全，含广期所和上期能源，但选取规则未公开，股指期货会更久地保留近月合约。
需要其他规则时，可用 refdata 中每日的 Volume 和 OpenInt 自行确定主力。
"""

import sys

sys.dont_write_bytecode = True

import argparse
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import re

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.feather as feather
import pyarrow.ipc as ipc
import pyarrow.parquet as pq

import sync_drive


NAS = Path("/mnt/zxuan/nas-3/ProcessedData")
WOLVERINE = NAS / "wolverine"
REFERENCE = NAS / "reference_data"
CALENDAR = NAS / "calendar" / "ChinaTradingDates.txt"
STAGING = Path("/mnt/nas-intern/homes/zxuan_output/wolverine-demo/sync_futures")
SCRATCH = STAGING / ".tmp"
STATE_DIR = Path(sync_drive.__file__).absolute().parent / ".state"
EXCHANGES = ("cffex", "shfe", "dce", "czce", "gfex")
COMMODITY = ("SHFE", "INE", "DCE", "CZCE", "GFEX")
INDEX_FUTURES = r"^(IF|IH|IC|IM)\d{4}$"
BATCH = 65536


def signature(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def futures_mask(exchange, instrument, cffex=INDEX_FUTURES):
    commodity = pc.is_in(exchange, value_set=pa.array(COMMODITY))
    financial = pc.and_(pc.equal(exchange, "CFFEX"), pc.match_substring_regex(instrument, cffex))
    return pc.or_(commodity, financial)


def replace(table, target, write, scratch=SCRATCH):
    temporary = scratch / target.name
    write(table, temporary)
    os.replace(temporary, target)


# ---------- 逐日行情 ----------

def feather_source(exchange, day):
    return WOLVERINE / exchange / "feather" / day / f"{day}_{exchange}.feather"


def feather_target(exchange, day):
    return STAGING / exchange / f"{day}_{exchange}_futures.feather"


def contracts(exchange, day):
    table = pq.read_table(REFERENCE / day / "refdata_v3.parquet", columns=["Exchange", "Instrument"])
    table = table.filter(futures_mask(table["Exchange"], table["Instrument"]))
    return table.filter(pc.equal(table["Exchange"], exchange.upper()))["Instrument"].combine_chunks()


def extract(exchange, day):
    source = feather_source(exchange, day)
    current = signature(source)
    allowed = contracts(exchange, day)
    reader = ipc.open_file(pa.memory_map(str(source)))
    batches = []
    for i in range(reader.num_record_batches):
        batch = reader.get_batch(i)
        batches.append(batch.filter(pc.is_in(batch["instrument"], value_set=allowed)))
    table = pa.Table.from_batches(batches, reader.schema).combine_chunks()
    table = table.replace_schema_metadata({"source": str(source), "source_signature": json.dumps(current)})
    target = feather_target(exchange, day)
    replace(table, target, lambda t, p: feather.write_feather(t, p, compression="zstd", chunksize=BATCH))
    return table.num_rows, target.stat().st_size


def stored_feather(target):
    metadata = ipc.open_file(pa.memory_map(str(target))).schema.metadata
    return json.loads(metadata[b"source_signature"])


def scan(exchange, day):
    root = WOLVERINE / exchange / "feather" / day
    source, target = feather_source(exchange, day), feather_target(exchange, day)
    if not (root / "DataReadyFlag.txt").exists() or not (REFERENCE / day / "refdata_v3.parquet").exists():
        return "waiting", 0
    current = signature(source)
    if target.exists() and stored_feather(target) == current:
        return "current", 0
    return "pending", current[0]


def extract_ticks(exchanges, start, end, jobs):
    candidates = []
    for exchange in exchanges:
        (STAGING / exchange).mkdir(exist_ok=True)
        days = sorted(d for d in os.listdir(WOLVERINE / exchange / "feather") if d.isdigit() and start <= d <= end)
        candidates.extend((exchange, day) for day in days)
    with ThreadPoolExecutor(32) as pool:
        states = list(pool.map(lambda c: scan(*c), candidates))
    pending = [(c, size) for c, (state, size) in zip(candidates, states) if state == "pending"]
    waiting = [c for c, (state, _) in zip(candidates, states) if state == "waiting"]
    current = sum(state == "current" for state, _ in states)
    print(f"行情：共 {len(candidates)} 个交易所日；已是最新 {current} 个；未就绪 {len(waiting)} 个；"
          f"待抽取 {len(pending)} 个，读取 {sync_drive.size_text(sum(s for _, s in pending))}。", file=sys.stderr)
    if waiting:
        print("未就绪（缺 DataReadyFlag 或当日 refdata_v3）：" + "、".join(f"{e} {d}" for e, d in waiting[:10])
              + (" 等" if len(waiting) > 10 else ""), file=sys.stderr)
    if not pending:
        return
    progress = sync_drive.Progress("抽取", sum(s for _, s in pending), len(pending))
    rows = written = 0
    with ProcessPoolExecutor(jobs) as pool:
        futures = {pool.submit(extract, *c): (c, size) for c, size in pending}
        for future in as_completed(futures):
            (exchange, day), size = futures[future]
            count, nbytes = future.result()
            rows += count
            written += nbytes
            progress.done += size
            progress.measured += size
            progress.files += 1
            progress.show(f"{exchange} {day}")
    progress.show(force=True)
    progress.note(f"行情抽取完成：{len(pending)} 个文件，{rows:,} 行，写出 {sync_drive.size_text(written)}。")


# ---------- 按年合并的合约规格和主力映射 ----------

def refdata_source(day):
    path = REFERENCE / day / "refdata_v3.parquet"
    return path if path.exists() else None


def mapping_source(name):
    def locate(day):
        path = REFERENCE / day / name
        return path if path.exists() else None
    return locate


def read_refdata(path, cffex):
    table = pq.read_table(path)
    return table.filter(futures_mask(table["Exchange"], table["Instrument"], cffex))


def read_mapping(path, cffex):
    table = pq.read_table(path, columns=["Ticker", "Exchange", "Contract"])
    return table.filter(futures_mask(table["Exchange"], table["Contract"], cffex))


YEARLY = {
    "refdata": (refdata_source, read_refdata),
    "mapping_cta": (mapping_source("mapping.CTA.parquet"), read_mapping),
    "mapping_hft": (mapping_source("mapping.HFT.parquet"), read_mapping),
}


def load_day(name, day, path, cffex):
    table = YEARLY[name][1](path, cffex)
    return table.add_column(0, "TradingDay", pa.array([int(day)] * table.num_rows, pa.int32()))


def build_yearly(name, start, end, root=STAGING, cffex=INDEX_FUTURES):
    locate = YEARLY[name][0]
    folder = root / name
    folder.mkdir(exist_ok=True)
    trading = [line.strip() for line in CALENDAR.read_text().splitlines() if line.strip()]
    available = set(os.listdir(REFERENCE))
    days = [d for d in trading if start <= d <= end and d in available]
    with ThreadPoolExecutor(32) as pool:
        paths = dict(zip(days, pool.map(locate, days)))
    paths = {d: p for d, p in paths.items() if p is not None}
    with ThreadPoolExecutor(32) as pool:
        current = dict(zip(paths, pool.map(signature, paths.values())))
    years = sorted({d[:4] for d in current})
    for year in years:
        target = folder / f"{name}_{year}.parquet"
        wanted = {d: s for d, s in current.items() if d.startswith(year)}
        metadata = pq.read_schema(target).metadata if target.exists() else {}
        stored = json.loads(metadata[b"sources"]) if metadata.get(b"cffex") == cffex.encode() else {}
        keep = [d for d, s in stored.items() if wanted.get(d, s) == s]
        read = [d for d, s in wanted.items() if stored.get(d) != s]
        if not read:
            continue
        parts = []
        if keep:
            old = pq.read_table(target)
            parts.append(old.filter(pc.is_in(old["TradingDay"], value_set=pa.array([int(d) for d in keep], pa.int32()))))
        with ThreadPoolExecutor(16) as pool:
            parts.extend(pool.map(lambda d: load_day(name, d, paths[d], cffex), read))
        table = pa.concat_tables(parts, promote_options="permissive")
        table = table.take(pc.sort_indices(table, [("TradingDay", "ascending")]))
        sources = {d: stored[d] for d in keep} | {d: wanted[d] for d in read}
        table = table.replace_schema_metadata({"sources": json.dumps(dict(sorted(sources.items()))), "cffex": cffex})
        replace(table, target, lambda t, p: pq.write_table(t, p, compression="zstd"), root / ".tmp")
        print(f"{name} {year}：读取 {len(read)} 天，沿用 {len(keep)} 天，共 {table.num_rows:,} 行。", file=sys.stderr)
    print(f"{name}：覆盖 {len(current)} 个交易日，{len(years)} 个年度文件。", file=sys.stderr)


def copy_calendar(root=STAGING):
    folder = root / "calendar"
    folder.mkdir(exist_ok=True)
    target = folder / CALENDAR.name
    data = CALENDAR.read_bytes()
    if not target.exists() or target.read_bytes() != data:
        replace(data, target, lambda d, p: p.write_bytes(d), root / ".tmp")
        print("calendar：已更新交易日历。", file=sys.stderr)


# ---------- 上传 ----------

def upload(folders, drive_path, oauth_config):
    if oauth_config is None and not os.environ.get("GOOGLE_DRIVE_ACCESS_TOKEN"):
        os.environ["GOOGLE_DRIVE_ACCESS_TOKEN"] = getpass.getpass("Google access_token（输入隐藏）：").strip()
    for name in folders:
        source = (STAGING / name).resolve()
        destination = f"{drive_path}/{name}"
        print(f"===== 同步 {source} -> My Drive{destination} =====", file=sys.stderr)
        key = hashlib.sha256(f"{source}\n{destination}".encode()).hexdigest()[:24]
        fd = os.open(STATE_DIR / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit(f"{name}：同一本地目录和 Drive 路径已有同步进程运行。")
            sync_drive.sync(source, destination, sync_drive.State(STATE_DIR / f"{key}.json"), oauth_config)


def main():
    parser = argparse.ArgumentParser(
        description="抽取商品期货和股指期货的行情（不含期权）及合约规格、主力映射、交易日历，单向同步到 Google Drive。")
    parser.add_argument("--drive-path", help="相对 My Drive 根目录的目标路径，例如 /data/futures；--extract-only 时可省略")
    parser.add_argument("--oauth-config", type=Path, help="自动续期凭据 JSON：client_id、client_secret、refresh_token")
    parser.add_argument("--start", default="00000000", help="起始交易日 YYYYMMDD，默认最早")
    parser.add_argument("--end", default="99999999", help="结束交易日 YYYYMMDD，默认最新")
    parser.add_argument("--exchanges", nargs="+", choices=EXCHANGES, default=list(EXCHANGES), help="要同步行情的交易所")
    parser.add_argument("--jobs", type=int, default=8, help="并行抽取的进程数，默认 8")
    parser.add_argument("--extract-only", action="store_true", help="只更新暂存目录，不上传")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{8}", args.start) or not re.fullmatch(r"\d{8}", args.end):
        parser.error("--start 和 --end 使用 YYYYMMDD 格式")
    destination = None
    if not args.extract_only:
        if not args.drive_path:
            parser.error("上传时需要 --drive-path；只更新暂存目录请加 --extract-only")
        if ":" in args.drive_path or any(p in (".", "..") for p in args.drive_path.split("/")):
            parser.error("--drive-path 使用 /data/futures 这样的路径，不是网址、gs:// 地址或文件夹 ID")
        destination = "/" + "/".join(p for p in args.drive_path.split("/") if p)
    oauth_config = args.oauth_config.absolute() if args.oauth_config else None

    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    STAGING.mkdir(exist_ok=True)
    SCRATCH.mkdir(exist_ok=True)
    fd = os.open(STATE_DIR / "sync_futures.lock", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("已有 sync_futures.py 进程运行。")
        for leftover in SCRATCH.iterdir():
            leftover.unlink()
        try:
            extract_ticks(args.exchanges, args.start, args.end, args.jobs)
            for name in YEARLY:
                build_yearly(name, args.start, args.end)
            copy_calendar()
            if destination:
                upload(["calendar", *YEARLY, *args.exchanges], destination, oauth_config)
        except KeyboardInterrupt:
            print("\n已中断。重新运行同一命令可继续：已写完的暂存文件会跳过，上传以 Drive 返回的断点为准。", file=sys.stderr)
            return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
