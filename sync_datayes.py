#!/usr/bin/env python3
"""把 datayes 期货五档快照及必需的辅助数据单向同步到阿里云 OSS。

只同步单腿期货：上期所（含上期能源）、大商所、郑商所、广期所的全部期货合约，以及中金所的股指期货
IF/IH/IC/IM 和国债期货 TS/TF/T/TL。不同步期权，也不同步以点开头的残留文件。行情文件原样从 NAS 上传，不做转换。
辅助数据复用 sync_futures.py 的逻辑，覆盖 2010 年起的全部历史，先生成到暂存目录再上传。

OSS 目录结构，默认前缀为 oss://zxuan-quant/futures：
    datayes/<交易日>/<合约>.<交易所>.bin.zst   原样复制
    refdata/refdata_<年>.parquet              合约规格、保证金、涨跌停、手续费、交易时段和日线
    mapping_cta/mapping_cta_<年>.parquet      主力映射，前一交易日成交量最大的合约
    mapping_hft/mapping_hft_<年>.parquet      主力映射，品种更全
    calendar/ChinaTradingDates.txt            交易日历

续传：每个交易日上传成功后，把所选文件的名称、大小和修改时间的摘要记到 .state/ 下。重新运行时，
摘要没变的交易日直接跳过，源文件有变化的交易日整日重传。上传使用 ~/.ossutilconfig 中的凭据。
"""

import sys

sys.dont_write_bytecode = True

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from tqdm import tqdm

import sync_drive
import sync_futures


SNAPSHOT = sync_futures.WOLVERINE / "datayes" / "snapshot"
STAGING = Path("/mnt/nas-intern/homes/zxuan_output/wolverine-demo/sync_datayes")
STATE_DIR = Path(__file__).absolute().parent / ".state"
OSSUTIL = str(Path.home() / ".local" / "bin" / "ossutil")
AUX = ["calendar", *sync_futures.YEARLY]
CFFEX_PRODUCTS = "IF|IH|IC|IM|TS|TF|TL|T"
CFFEX_FUTURES = rf"^(?:{CFFEX_PRODUCTS})\d{{4}}$"
KEEP = re.compile(rf"(?:{CFFEX_PRODUCTS})\d{{4}}\.CFFEX\.bin\.zst|[A-Za-z]+\d{{3,4}}\.(?:SHFE|DCE|CZCE|GFEX)\.bin\.zst")


def ossutil(*args):
    return subprocess.run([OSSUTIL, *args], capture_output=True, text=True)


def tail(result):
    return "\n".join((result.stdout + result.stderr).strip().splitlines()[-5:])


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data))
    os.replace(temporary, path)


def scan(day):
    with os.scandir(SNAPSHOT / day) as it:
        entries = list(it)
    if not any(e.name == "DataReadyFlag.txt" for e in entries):
        return day, None
    files = []
    for entry in entries:
        if KEEP.fullmatch(entry.name):
            stat = entry.stat()
            files.append((entry.name, stat.st_size, stat.st_mtime_ns))
    files.sort()
    digest = hashlib.sha1(json.dumps(files).encode()).hexdigest()
    return day, {"digest": digest, "names": [f[0] for f in files], "bytes": sum(f[1] for f in files)}


def build_aux(end):
    scratch = STAGING / ".tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    for leftover in scratch.iterdir():
        leftover.unlink()
    for name in sync_futures.YEARLY:
        sync_futures.build_yearly(name, "00000000", end, STAGING, CFFEX_FUTURES)
    sync_futures.copy_calendar(STAGING)


def upload_aux(destination):
    for name in tqdm(AUX, desc="上传辅助数据", unit="目录"):
        result = ossutil("cp", "-r", "-f", "-u", "--no-progress", str(STAGING / name), f"{destination}/{name}/")
        if result.returncode:
            sys.exit(f"辅助数据 {name} 上传失败：\n{tail(result)}")


def upload_day(day, names, destination, jobs):
    with tempfile.NamedTemporaryFile("w", prefix="sync_datayes.", suffix=".txt") as listing:
        listing.write("\n".join(names) + "\n")
        listing.flush()
        return ossutil("cp", "-r", "-f", "--no-progress", "-j", str(jobs), "--files-from", listing.name,
                       str(SNAPSHOT / day), f"{destination}/datayes/{day}/")


def upload_days(pending, scanned, state, state_path, destination, args):
    failed = {}
    bar = tqdm(total=sum(scanned[d]["bytes"] for d in pending), desc="上传 datayes",
               unit="B", unit_scale=True, unit_divisor=1024)
    pool = ThreadPoolExecutor(args.days_parallel)
    futures = {pool.submit(upload_day, d, scanned[d]["names"], destination, args.jobs): d for d in pending}
    try:
        for done, future in enumerate(as_completed(futures), 1):
            day = futures[future]
            result = future.result()
            if result.returncode:
                failed[day] = tail(result)
                tqdm.write(f"{day} 上传失败：\n{failed[day]}", file=sys.stderr)
            else:
                info = scanned[day]
                state["days"][day] = {"digest": info["digest"], "files": len(info["names"]), "bytes": info["bytes"]}
                save(state_path, state)
            bar.update(scanned[day]["bytes"])
            bar.set_postfix_str(f"{done}/{len(pending)} 天，失败 {len(failed)}")
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()
    bar.close()
    return failed


def run(args, destination):
    days = sorted(d for d in os.listdir(SNAPSHOT) if d.isdigit() and args.start <= d <= args.end)
    with ThreadPoolExecutor(32) as pool:
        scanned = dict(tqdm(pool.map(scan, days), total=len(days), desc="扫描 datayes", unit="天"))
    key = hashlib.sha256(destination.encode()).hexdigest()[:16]
    state_path = STATE_DIR / f"sync_datayes.{key}.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"destination": destination, "days": {}}
    waiting = [d for d, s in scanned.items() if s is None]
    pending = [d for d, s in scanned.items() if s and state["days"].get(d, {}).get("digest") != s["digest"]]
    total = sum(scanned[d]["bytes"] for d in pending)
    print(f"datayes {args.start}-{args.end}：共 {len(days)} 个交易日；已同步 {len(days) - len(waiting) - len(pending)} 天；"
          f"未就绪 {len(waiting)} 天；待上传 {len(pending)} 天，{sum(len(scanned[d]['names']) for d in pending):,} 个文件，"
          f"{sync_drive.size_text(total)}。", file=sys.stderr)
    if waiting:
        print("未就绪（缺 DataReadyFlag.txt）：" + "、".join(waiting[:10]) + (" 等" if len(waiting) > 10 else ""), file=sys.stderr)

    if args.dry_run:
        years = {}
        for d in pending:
            count, size = years.get(d[:4], (0, 0))
            years[d[:4]] = (count + 1, size + scanned[d]["bytes"])
        for year, (count, size) in sorted(years.items()):
            print(f"  {year}：{count} 天，{sync_drive.size_text(size)}", file=sys.stderr)
        return 0

    check = ossutil("ls", destination + "/", "--limited-num", "1")
    if check.returncode:
        sys.exit(f"无法访问 {destination}：\n{tail(check)}")
    build_aux(args.end)
    upload_aux(destination)
    failed = upload_days(pending, scanned, state, state_path, destination, args) if pending else {}
    if failed:
        print(f"有 {len(failed)} 个交易日上传失败：{'、'.join(sorted(failed))}。重新运行同一命令会重试这些交易日。",
              file=sys.stderr)
        return 1
    print(f"同步完成：上传 {len(pending)} 个交易日，{sync_drive.size_text(total)}；辅助数据已更新。", file=sys.stderr)
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="把 datayes 期货五档快照和必需的辅助数据单向同步到阿里云 OSS，含股指和国债期货，不含期权。")
    parser.add_argument("--oss-path", default="oss://zxuan-quant/futures", help="OSS 目标前缀，默认 oss://zxuan-quant/futures")
    parser.add_argument("--start", default="20220101", help="起始交易日 YYYYMMDD，默认 20220101")
    parser.add_argument("--end", default="20261130", help="结束交易日 YYYYMMDD，默认 20261130")
    parser.add_argument("--days-parallel", type=int, default=4, help="同时上传的交易日数，默认 4")
    parser.add_argument("--jobs", type=int, default=16, help="每个交易日内并发上传的文件数，默认 16")
    parser.add_argument("--dry-run", action="store_true", help="只扫描并按年报告待上传的数据，不生成辅助数据，也不上传")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{8}", args.start) or not re.fullmatch(r"\d{8}", args.end):
        parser.error("--start 和 --end 使用 YYYYMMDD 格式")
    if not args.oss_path.startswith("oss://"):
        parser.error("--oss-path 使用 oss://bucket/prefix 这样的地址")
    destination = args.oss_path.rstrip("/")

    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(STATE_DIR / "sync_datayes.lock", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("已有 sync_datayes.py 进程运行。")
        try:
            return run(args, destination)
        except KeyboardInterrupt:
            print("\n已中断。重新运行同一命令可继续，已完成的交易日会跳过。", file=sys.stderr)
            return 130


if __name__ == "__main__":
    sys.exit(main())
