#!/usr/bin/env python3
"""把 alphasim 的 prodcache 股票数据用 zstd 压缩后单向同步到阿里云 OSS。

同步范围：日频（日期 × 股票，含每天多个值的财务字段）、interval1m、指数日频和分钟（index、index1m、
index5m、index30m），以及辅助数据。不同步 .backups、interval1m_new、interval5m、interval30m、
interval30m935。当前账号没有读权限的模块（CFI_* 等）会跳过，并在辅助数据目录中列出。

OSS 目录结构，默认前缀为 oss://zxuan-quant/stocks：
    aux/catalog.json                  辅助数据的完成标记：各模块的 .meta、每个按日期切分文件的行字节数、记录表清单
    aux/universe/Instruments.npy.zst  股票代码轴，来自 /data/simucache/__universe
    aux/universe/Dates.npy.zst
    aux/holidays.zst                  /data/raw/holidays，用来推出交易日历
    aux/records/<模块>/<文件>.zst     没有日期轴的记录表，整个文件压缩
    <年>/manifest.json                该年的完成标记：交易日列表、在完整日期轴上的起始行、每个对象的字节数
    <年>/<模块>/<文件>.zst            该年各交易日的行，字节与 prodcache 完全一致
    <年>/<模块>/<目录>.tar.zst        该年按日期命名的文件（如 a_share_quote/csv/<日期>），打包成 tar

prodcache 的 .npy 没有文件头，按日期在前的 C 序存放：日频为 (日期, 股票)，分钟为 (日期, 241, 股票)，
指数为 (日期,) 或 (日期, 241)。日期轴从 2006-04-26 起，按 holidays 推出的交易日排列，第 i 个交易日
的行位于字节 [i × 行字节数, (i + 1) × 行字节数)。脚本只截取某一年的行，不改变字节；文件里不记录 dtype，
读取时沿用 backtest/native_data.py 的约定。

默认同步 2019 年至 2026-11-30；指定 --year 时只同步那一年。每次运行都先检查 OSS 上有没有
aux/catalog.json：没有就先同步辅助数据，有就直接同步年份数据。辅助数据只同步一次，是首次同步时的快照。

续传：一年的对象全部上传后才写 <年>/manifest.json，再次运行时跳过已有 manifest 的年份；未完成的年份
按对象续传，已上传的对象记在 .state/ 下。压缩文件先写到暂存目录，上传成功后删除。上传使用
~/.ossutilconfig 中的凭据。
"""

import sys

sys.dont_write_bytecode = True

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile

import numpy as np
from tqdm import tqdm
import zstandard

ROOT = Path(__file__).absolute().parent
sys.path.insert(0, str(ROOT / "backtest"))
from native_data import native_calendar  # noqa: E402

PRODCACHE = Path("/data/prodcache")
UNIVERSE = Path("/data/simucache/__universe")
HOLIDAYS = Path("/data/raw/holidays")
STAGING = Path("/mnt/nas-intern/homes/zxuan_output/wolverine-demo/sync_prodcache")
STATE_DIR = ROOT / ".state"
OSSUTIL = str(Path.home() / ".local" / "bin" / "ossutil")
# prodcache/__universe 无读权限，股票轴和日历改用回测同样使用的 simucache 副本。
EXCLUDE = {".backups", "__universe", "interval1m_new", "interval5m", "interval30m", "interval30m935"}
FIRST_YEAR, END = 2019, 20261130
DATED = re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])([0-3]\d)(?!\d)")
BLOCK = 64 << 20


def ossutil(*args):
    return subprocess.run([OSSUTIL, *args], capture_output=True, text=True)


def tail(result):
    return "\n".join((result.stdout + result.stderr).strip().splitlines()[-5:])


def exists(url):
    result = ossutil("ls", "--short-format", url)
    if result.returncode:
        sys.exit(f"无法访问 {url}：\n{tail(result)}")
    return url in result.stdout.splitlines()


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(temporary, path)


def size_text(n):
    return f"{n / 2**30:,.1f} GiB" if n >= 2**30 else f"{n / 2**20:,.1f} MiB"


def scan():
    """按文件大小和路径把每个模块的文件分成三类：按日期切分的行文件、按日期命名的文件、记录表。"""
    calendar, instruments = native_calendar(PRODCACHE / "Basedata", HOLIDAYS)
    modules, unreadable = {}, []
    for name in sorted(os.listdir(PRODCACHE)):
        path = PRODCACHE / name
        if name in EXCLUDE or path.is_symlink() or not path.is_dir():
            continue
        if not os.access(path, os.R_OK | os.X_OK):
            unreadable.append(name)
            continue
        meta = (path / ".meta").read_text()
        capacity = int(dict(line.split(maxsplit=1) for line in meta.splitlines()[1:] if line.strip())["dateCapacity"])
        rows, dated, records = {}, {}, {}
        for directory, _, files in os.walk(path):
            for file in sorted(files):
                full = Path(directory) / file
                if file.startswith(".") or full.is_symlink():
                    continue
                relative = str(full.relative_to(path))
                size = full.stat().st_size
                match = DATED.search(relative)
                if full.parent == path and size and size % capacity == 0:
                    rows[relative] = size // capacity
                elif match:
                    dated[relative] = int("".join(match.groups()))
                else:
                    records[relative] = size
        modules[name] = {"meta": meta, "date_capacity": capacity, "rows": rows, "dated": dated, "records": records}
    return calendar, instruments, modules, unreadable


def year_rows(calendar, year):
    lo = int(np.searchsorted(calendar, year * 10000 + 101))
    hi = int(np.searchsorted(calendar, min(year * 10000 + 1231, END), side="right"))
    return lo, hi


def year_tasks(year, calendar, modules):
    lo, hi = year_rows(calendar, year)
    last = min(year * 10000 + 1231, END)
    tasks = []
    for name, module in modules.items():
        assert module["date_capacity"] >= hi, f"{name} 的日期轴不足 {last}"
        for file, row_bytes in module["rows"].items():
            tasks.append({"key": f"{name}/{file}.zst", "kind": "rows", "source": f"{name}/{file}",
                          "row_bytes": row_bytes, "offset": lo * row_bytes, "raw_bytes": (hi - lo) * row_bytes})
        groups = {}
        for file, day in module["dated"].items():
            if year * 10000 < day <= last:
                groups.setdefault(str(Path(file).parent), []).append(file)
        for parent, files in groups.items():
            files.sort()
            tasks.append({"key": f"{name}/{parent}.tar.zst", "kind": "tar", "source": f"{name}/{parent}",
                          "files": files, "raw_bytes": sum((PRODCACHE / name / f).stat().st_size for f in files)})
    return sorted(tasks, key=lambda t: -t["raw_bytes"])


def aux_tasks(modules):
    tasks = [{"key": f"universe/{f}.zst", "kind": "file", "path": str(UNIVERSE / f),
              "raw_bytes": (UNIVERSE / f).stat().st_size} for f in ("Instruments.npy", "Dates.npy")]
    tasks.append({"key": "holidays.zst", "kind": "file", "path": str(HOLIDAYS), "raw_bytes": HOLIDAYS.stat().st_size})
    for name, module in modules.items():
        for file, size in module["records"].items():
            tasks.append({"key": f"records/{name}/{file}.zst", "kind": "file",
                          "path": str(PRODCACHE / name / file), "raw_bytes": size})
    return sorted(tasks, key=lambda t: -t["raw_bytes"])


def build(task, target, level):
    """压缩一个对象到 target，先写临时文件再改名，存在的 target 一定完整。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    compressor = zstandard.ZstdCompressor(level=level, threads=4, write_checksum=True)
    with open(temporary, "wb") as out:
        if task["kind"] == "tar":
            module = PRODCACHE / task["source"].split("/")[0]
            with compressor.stream_writer(out, closefd=False) as writer, tarfile.open(fileobj=writer, mode="w|") as archive:
                for file in task["files"]:
                    archive.add(module / file, arcname=file)
        else:
            source = task["path"] if task["kind"] == "file" else PRODCACHE / task["source"]
            offset = task.get("offset", 0)
            with open(source, "rb") as reader, compressor.stream_writer(out, size=task["raw_bytes"], closefd=False) as writer:
                reader.seek(offset)
                remaining = task["raw_bytes"]
                while remaining:
                    block = reader.read(min(BLOCK, remaining))
                    assert block, f"{source} 在偏移 {offset} 之后不足 {task['raw_bytes']} 字节"
                    writer.write(block)
                    remaining -= len(block)
    os.replace(temporary, target)


def build_and_upload(task, staging, url, level):
    target = staging / task["key"]
    if not target.exists():
        build(task, target, level)
    result = ossutil("cp", "-f", "--no-progress", str(target), f"{url}/{task['key']}")
    size = target.stat().st_size
    if not result.returncode:
        target.unlink()
    return result, size


def run_tasks(tasks, staging, url, state_path, args, desc):
    """并行压缩并上传；返回 state 中所有已上传对象的压缩后字节数，以及失败的对象。"""
    state = json.loads(state_path.read_text()) if state_path.exists() else {"url": url, "objects": {}}
    pending = [t for t in tasks if t["key"] not in state["objects"]]
    failed = {}
    bar = tqdm(total=sum(t["raw_bytes"] for t in pending), desc=desc, unit="B", unit_scale=True, unit_divisor=1024)
    pool = ThreadPoolExecutor(args.workers)
    futures = {pool.submit(build_and_upload, t, staging, url, args.level): t for t in pending}
    try:
        for future in as_completed(futures):
            task = futures[future]
            result, size = future.result()
            if result.returncode:
                failed[task["key"]] = tail(result)
                tqdm.write(f"{task['key']} 上传失败：\n{failed[task['key']]}", file=sys.stderr)
            else:
                state["objects"][task["key"]] = size
                save(state_path, state)
            bar.update(task["raw_bytes"])
            bar.set_postfix_str(f"失败 {len(failed)}")
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()
    bar.close()
    return state["objects"], failed


def describe(tasks, compressed):
    objects = {}
    for task in tasks:
        entry = {k: v for k, v in task.items() if k not in ("key", "path", "offset")}
        if task["kind"] == "file":
            entry["source"] = task["path"]
        entry["zst_bytes"] = compressed[task["key"]]
        objects[task["key"]] = entry
    return objects


def finish(data, staging, url, name):
    staging.mkdir(parents=True, exist_ok=True)
    path = staging / name
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    result = ossutil("cp", "-f", "--no-progress", str(path), f"{url}/{name}")
    if result.returncode:
        sys.exit(f"{url}/{name} 上传失败：\n{tail(result)}")
    shutil.rmtree(staging)


def sync_aux(destination, scanned, args, key):
    calendar, instruments, modules, unreadable = scanned
    url = f"{destination}/aux"
    tasks = aux_tasks(modules)
    staging = STAGING / key / "aux"
    print(f"辅助数据：{len(tasks):,} 个对象，原始 {size_text(sum(t['raw_bytes'] for t in tasks))}。", file=sys.stderr)
    compressed, failed = run_tasks(tasks, staging, url, STATE_DIR / f"sync_prodcache.{key}.aux.json", args, "辅助数据")
    if failed:
        return failed
    catalog = {
        "created": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": str(PRODCACHE),
        "calendar": {"first": int(calendar[0]), "holidays": str(HOLIDAYS),
                     "rule": "从 2006-04-26 起，numpy.is_busday 剔除 holidays 中 XSHG 的假日，与 native_data.native_calendar 一致"},
        "instrument_capacity": instruments,
        "universe_meta": (UNIVERSE / ".meta").read_text(),
        "layout": "按日期切分的文件：第 i 个交易日的行位于字节 [i*row_bytes, (i+1)*row_bytes)；各年 manifest.json 给出起始行",
        "excluded": sorted(EXCLUDE),
        "unreadable": unreadable,
        "modules": {name: {"meta": m["meta"], "date_capacity": m["date_capacity"], "row_bytes": m["rows"],
                           "dated_dirs": sorted({str(Path(f).parent) for f in m["dated"]}), "records": sorted(m["records"])}
                    for name, m in modules.items()},
        "objects": describe(tasks, compressed),
    }
    finish(catalog, staging, url, "catalog.json")
    print(f"辅助数据完成：压缩后 {size_text(sum(compressed.values()))}。", file=sys.stderr)
    return {}


def sync_year(year, destination, scanned, args, key):
    calendar, instruments, modules, _ = scanned
    url = f"{destination}/{year}"
    if exists(f"{url}/manifest.json"):
        print(f"{year} 年已同步，跳过。", file=sys.stderr)
        return {}
    lo, hi = year_rows(calendar, year)
    tasks = year_tasks(year, calendar, modules)
    staging = STAGING / key / str(year)
    print(f"{year} 年：{calendar[lo]}–{calendar[hi - 1]}，{hi - lo} 个交易日；{len(tasks):,} 个对象，"
          f"原始 {size_text(sum(t['raw_bytes'] for t in tasks))}。", file=sys.stderr)
    compressed, failed = run_tasks(tasks, staging, url, STATE_DIR / f"sync_prodcache.{key}.{year}.json", args, str(year))
    if failed:
        return failed
    manifest = {"year": year, "first_row": lo, "rows": hi - lo, "dates": calendar[lo:hi].tolist(),
                "instrument_capacity": instruments, "level": args.level, "objects": describe(tasks, compressed)}
    finish(manifest, staging, url, "manifest.json")
    print(f"{year} 年完成：压缩后 {size_text(sum(compressed.values()))}。", file=sys.stderr)
    return {}


def run(args, destination):
    scanned = scan()
    calendar, _, modules, unreadable = scanned
    years = [args.year] if args.year else list(range(FIRST_YEAR, END // 10000 + 1))
    key = hashlib.sha256(destination.encode()).hexdigest()[:16]
    if unreadable:
        print(f"无读权限，跳过 {len(unreadable)} 个模块：{'、'.join(unreadable)}。", file=sys.stderr)

    if args.dry_run:
        aux = aux_tasks(modules)
        print(f"辅助数据：{len(aux):,} 个对象，原始 {size_text(sum(t['raw_bytes'] for t in aux))}。", file=sys.stderr)
        for year in years:
            lo, hi = year_rows(calendar, year)
            tasks = year_tasks(year, calendar, modules)
            print(f"{year} 年：{calendar[lo]}–{calendar[hi - 1]}，{hi - lo} 个交易日；{len(tasks):,} 个对象，"
                  f"原始 {size_text(sum(t['raw_bytes'] for t in tasks))}。", file=sys.stderr)
        return 0

    failed = {}
    if not exists(f"{destination}/aux/catalog.json"):
        failed = sync_aux(destination, scanned, args, key)
    if not failed:
        for year in years:
            failed = sync_year(year, destination, scanned, args, key)
            if failed:
                break
    if failed:
        print(f"有 {len(failed)} 个对象上传失败。重新运行同一命令会续传。", file=sys.stderr)
        return 1
    print("同步完成。", file=sys.stderr)
    return 0


def main():
    parser = argparse.ArgumentParser(description="把 alphasim prodcache 的股票数据用 zstd 压缩后单向同步到阿里云 OSS。")
    parser.add_argument("--year", type=int, choices=range(2006, END // 10000 + 1), metavar="YYYY",
                        help=f"只同步这一年；默认同步 {FIRST_YEAR} 年至 {END}")
    parser.add_argument("--oss-path", default="oss://zxuan-quant/stocks", help="OSS 目标前缀，默认 oss://zxuan-quant/stocks")
    parser.add_argument("--workers", type=int, default=8, help="同时压缩并上传的对象数，默认 8；每个对象用 4 个压缩线程")
    parser.add_argument("--level", type=int, default=9, help="zstd 压缩级别，默认 9")
    parser.add_argument("--dry-run", action="store_true", help="只扫描并报告各年要上传的对象和原始大小，不压缩，也不上传")
    args = parser.parse_args()
    if not args.oss_path.startswith("oss://"):
        parser.error("--oss-path 使用 oss://bucket/prefix 这样的地址")
    destination = args.oss_path.rstrip("/")

    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(STATE_DIR / "sync_prodcache.lock", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("已有 sync_prodcache.py 进程运行。")
        try:
            return run(args, destination)
        except KeyboardInterrupt:
            print("\n已中断。重新运行同一命令可继续，已上传的对象会跳过。", file=sys.stderr)
            return 130


if __name__ == "__main__":
    sys.exit(main())
