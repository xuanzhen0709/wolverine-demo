"""按 list.txt 顺序逐个评估因子，用 tqdm 显示总进度。

用法：python -B evaluate_all.py list.txt -j 32

列表每行一个正整数因子编号，例如015、15或101；空行和#开头的注释忽略。
编号至少补足三位，重复编号仅保留首次，按列表原顺序执行。
因子输入目录固定为项目的 factors/<编号>/output，相对列表路径按启动目录解析。
可从任意目录调用本脚本；子进程始终使用项目根目录的 evaluate.py。

各因子串行评估，-j/--workers 传给每个 evaluate.py 控制其内部多进程数。
--factor-col 可选，原样传给所有子进程；默认由 evaluate.py 自动识别。
结果沿用 evaluate.py 的默认行为：覆盖各因子同级 eval 下的六个结果文件。
正常子进程日志不显示；失败时显示编号、退出码和输出，然后继续下一项。
进度统计已尝试的因子数，成功/失败分别显示；存在失败时脚本返回非零状态。
不额外生成日志或报告文件，父子进程均禁止生成字节码缓存。
"""
import os
import sys

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'

import argparse
from pathlib import Path
import subprocess

from tqdm import tqdm

PROJECT = Path(__file__).resolve().parent


def read_factor_ids(path, parser):
    """读取数字编号，保留原顺序并按至少三位编号去重。"""
    identifiers = []
    for line_number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
        value = line.strip()
        if not value or value.startswith('#'):
            continue
        if not value.isascii() or not value.isdigit() or int(value) < 1:
            parser.error(f'{path} 第{line_number}行：因子编号应为正整数，实际为 {value!r}')
        identifiers.append(f'{int(value):03d}')
    identifiers = list(dict.fromkeys(identifiers))
    if not identifiers:
        parser.error(f'{path} 未包含任何因子编号')
    return identifiers


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('list_path', type=Path, help='每行一个因子编号的list.txt')
    parser.add_argument('-j', '--workers', type=int, default=min(8, os.cpu_count() or 2),
                        help='每个evaluate.py使用的进程数，默认最多8')
    parser.add_argument('--factor-col', help='传给每个evaluate.py的因子列名；默认自动识别')
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error('-j/--workers 必须至少为1')
    list_path = args.list_path.absolute()
    identifiers = read_factor_ids(list_path, parser)
    environment = os.environ.copy()
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    successful = 0
    failed = []
    with tqdm(total=len(identifiers), desc='评估因子', unit='因子', dynamic_ncols=True) as progress:
        for identifier in identifiers:
            progress.set_postfix(factor=identifier, success=successful, failed=len(failed))
            command = [sys.executable, '-B', str(PROJECT / 'evaluate.py'),
                       str(PROJECT / 'factors_1' / identifier / 'output'), '-j', str(args.workers)]
            if args.factor_col is not None:
                command += ['--factor-col', args.factor_col]
            result = subprocess.run(command, cwd=PROJECT, env=environment,
                                    capture_output=True, text=True, check=False)
            if result.returncode == 0:
                successful += 1
            else:
                failed.append(identifier)
                progress.write(f'{identifier}：评估失败，退出码 {result.returncode}', file=sys.stderr)
                for output in (result.stdout, result.stderr):
                    if output.strip():
                        progress.write(output.rstrip(), file=sys.stderr)
            progress.update(1)
            progress.set_postfix(factor=identifier, success=successful, failed=len(failed))
    tqdm.write(f'评估结束：成功 {successful}，失败 {len(failed)}'
               + (f'；失败编号：{", ".join(failed)}' if failed else ''), file=sys.stderr)
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
