"""按列表、单个编号或默认批量计算因子。

批量：python -B run_factor.py 20260101 20260131 -j 4
单个：python -B run_factor.py 20250102 20261030 -f 006 -j 32
列表：python -B run_factor.py 20250102 20261030 -l list.txt -j 32
两个日期参数均为 YYYYMMDD，包含开始和结束日期。
-j/--jobs 默认为 1，传给各因子作为按日期并行的 worker 数；因子之间串行。
--root 为因子根目录名（项目下，如 factors_1、factors_2），默认 factors_1。
-f/--factor 接受任意正整数编号，006 和 6 均可。
-l/--list 读取文本文件，每行一个正整数编号，007 和 7 均可，空行忽略。
按文件顺序计算，重复编号仅保留第一次出现；列表路径相对于启动时的工作目录。
-f 与 -l 互斥；都不指定时，root 为 factors_1 计算 001–100 中除 085 外的 99 个因子，
其他 root 计算该目录下全部含 main.py 的编号子目录。
仅 root 为 factors 时 085 的日期文件来自 feature/snapshot；其余来自 feature/mbo。
101 及以上编号、factors_2 等因子由各自 main.py 读取预热日期，本脚本只负责调用。

各因子沿用自身 main.py 的输入和 output 路径，已有的同日输出按原逻辑覆盖。
可以从任意工作目录调用；子进程使用当前 Python 解释器，并禁止生成字节码缓存。
使用一个 tqdm 总进度条，总量为各所选因子对应目录中日期范围内的日期文件数之和。
每个来源目录只扫描一次；混合 mbo 和 snapshot 时分别使用各自的日期集合。
每完成一个因子的一个日期写出，进度增加 1；历史预热日期不计入总量。
子进程的逐日路径及正常完成日志不显示。失败后继续执行其余因子，最终仅显示失败
编号、退出码和末尾少量日志；失败日期不补算为已完成，存在失败时返回非零退出状态。
单个因子在日期范围内没有特征文件时跳过启动；所有因子均无文件时显示总量 0。
依赖：tqdm，以及各因子自身依赖。
"""

import argparse
from collections import deque
from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

from tqdm import tqdm

PROJECT_ROOT = Path(__file__).resolve().parent
FEATURE_ROOT = Path("/mnt/nas-intern/homes/zxuan_output/wolverine-demo/feature/mbo")
FACTOR_IDS = tuple(f"{number:03d}" for number in range(1, 101) if number != 85)
COMPLETED_DAY = re.compile(r"^(?P<date>[0-9]{8}): [0-9]+ 只股票 -> .+")


def date_argument(value):
    """校验 YYYYMMDD，与各因子的日期参数口径一致。"""
    if len(value) != 8 or not value.isascii() or not value.isdigit():
        raise argparse.ArgumentTypeError("日期格式应为 YYYYMMDD")
    return int(datetime.strptime(value, "%Y%m%d").strftime("%Y%m%d"))


def main():
    parser = argparse.ArgumentParser(description="按列表、单个编号或默认批量计算因子")
    parser.add_argument("start_date", type=date_argument, help="开始日期 YYYYMMDD，包含")
    parser.add_argument("end_date", type=date_argument, help="结束日期 YYYYMMDD，包含")
    parser.add_argument("-j", "--jobs", type=int, default=1, help="各因子按日期并行的 worker 数，默认 1")
    parser.add_argument("--root", default="factors_1", help="项目下的因子根目录名，默认 factors_1")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("-f", "--factor", type=int, help="只计算指定因子（正整数编号，006 或 6 均可）")
    selection.add_argument("-l", "--list", dest="factor_list", type=Path, help="按文本文件中的编号顺序计算，每行一个，忽略空行和重复编号")
    args = parser.parse_args()
    if args.start_date > args.end_date:
        parser.error("开始日期不能晚于结束日期")
    if args.jobs < 1:
        parser.error("-j 必须至少为 1")
    if args.factor is not None and args.factor < 1:
        parser.error("-f 必须为正整数因子编号")
    factor_root = PROJECT_ROOT / args.root

    if args.factor_list is not None:
        requested = []
        for line_number, line in enumerate(args.factor_list.read_text(encoding="utf-8").splitlines(), start=1):
            value = line.strip()
            if not value:
                continue
            if not value.isascii() or not value.isdigit() or int(value) < 1:
                parser.error(f"{args.factor_list} 第 {line_number} 行：因子编号应为正整数，实际为 {value!r}")
            requested.append(f"{int(value):03d}")
        factor_ids = tuple(dict.fromkeys(requested))
        if not factor_ids:
            parser.error(f"{args.factor_list} 未包含任何因子编号")
    elif args.factor is not None:
        factor_ids = (f"{args.factor:03d}",)
    elif args.root == "factors_1":
        factor_ids = FACTOR_IDS
    else:
        factor_ids = tuple(sorted(path.parent.name for path in factor_root.glob("*/main.py")
                                  if path.parent.name.isascii() and path.parent.name.isdigit()))

    feature_roots = {
        factor_id: FEATURE_ROOT.parent / "snapshot" if args.root == "factors" and factor_id == "085" else FEATURE_ROOT
        for factor_id in factor_ids
    }
    dates_by_root = {}
    for feature_root in dict.fromkeys(feature_roots.values()):
        dates_by_root[feature_root] = {
            path.stem for path in feature_root.glob("*.parquet")
            if len(path.stem) == 8 and path.stem.isascii() and path.stem.isdigit()
            and args.start_date <= int(path.stem) <= args.end_date
        }
    dates_by_factor = {factor_id: dates_by_root[root] for factor_id, root in feature_roots.items()}
    total = sum(len(dates_by_factor[factor_id]) for factor_id in factor_ids)
    description = "所选因子" if args.factor_list is not None else "所有因子"
    if len(factor_ids) == 1:
        description = f"因子 {factor_ids[0]}"
    failures = []
    with tqdm(
        total=total,
        desc=description,
        unit="因子·日", dynamic_ncols=True,
    ) as progress:
        if not total:
            return 0
        for factor_id in factor_ids:
            target_dates = dates_by_factor[factor_id]
            if not target_dates:
                continue
            progress.set_postfix(factor=factor_id)
            script = factor_root / factor_id / "main.py"
            tail = deque(maxlen=5)
            completed_dates = set()
            with subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(script),
                    str(args.start_date),
                    str(args.end_date),
                    "-j",
                    str(args.jobs),
                ],
                cwd=PROJECT_ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            ) as process:
                for line in process.stdout:
                    match = COMPLETED_DAY.match(line)
                    if match and match["date"] in target_dates:
                        date = match["date"]
                        if date not in completed_dates:
                            completed_dates.add(date)
                            progress.update(1)
                    elif line.strip():
                        tail.append(line.rstrip())
                returncode = process.wait()
            if returncode != 0:
                failures.append((factor_id, returncode, tuple(tail)))

    if failures:
        details = "、".join(f"{factor_id}（退出码 {code}）" for factor_id, code, _ in failures)
        print(f"失败因子：{details}", file=sys.stderr, flush=True)
        for factor_id, _, tail in failures:
            if tail:
                print(f"{factor_id} 末尾日志：", file=sys.stderr)
                for line in tail:
                    print(line, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
