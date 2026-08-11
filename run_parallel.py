#!/usr/bin/env python3
"""
按交易日拆成子任务，用固定数量的进程并行跑 wl-sim。

做法：
  1. 从 dates.txt 取出 [start, end] 内的真实交易日；
  2. 每个交易日生成一份辅助 yml（只改顶层 start/end，其余原样保留），
     即「一天一个子任务」；
  3. 起 --jobs（默认 = CPU 核数）个进程从任务队列里不断取任务，
     跑完一个立刻补下一个，直到队列清空；
  4. 全部成功后删除本次运行的临时目录（有失败或中断则保留日志）。

临时目录默认是 tmp/<因子名>_<pid>，每次运行独占一份：同时跑两个因子时，先结束的
那个才不会把另一个正在用的 yml / 日志删掉。

一天一个任务的好处：进度就是「已跑完的交易日数」，精确、不必探测输出目录；
个别慢日期也不会拖住一整段区间，天然负载均衡。
输出按日期写入各自子目录（output/<signal>/<date>/...），互不冲突。

用法：
  # 从仓库根目录运行（保证 yml 里相对 output_dir 落到 ./output）
  # 省略 start/end 时，默认跑 dates.txt 内的全部交易日
  python3 run_parallel.py wlsim.yml
  python3 run_parallel.py wlsim.yml 20250102 20250630
  python3 run_parallel.py wlsim.yml --jobs 16
  python3 run_parallel.py wlsim.yml 20250102 20250630 --dry-run

前置：先 ./run_build.sh -i 把因子 .so 安装到运行时目录。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time

TERM_WAIT = 10.0      # 收尾时等子进程自行退出的秒数，超时改用 SIGKILL
POLL_INTERVAL = 0.2   # 轮询子进程 / 重绘进度条的间隔
MAX_LIST = 20         # 失败日期、dry-run 清单最多打印几行
CLR_EOL = "\033[K" if sys.stdout.isatty() else ""   # 重定向到文件时别写控制码


def read_trading_days(dates_path: str, start: str | None, end: str | None) -> list[str]:
    """读取 dates_path 内的交易日；start/end 为 None 时不设该侧边界（即取全部）。"""
    if not os.path.isfile(dates_path):
        sys.exit(f"找不到交易日历: {dates_path}")
    lo = start or "00000000"
    hi = end or "99999999"
    days = []
    with open(dates_path) as f:
        for line in f:
            d = line.strip()
            if len(d) == 8 and d.isdigit() and lo <= d <= hi:
                days.append(d)
    days.sort()
    return days


def make_day_yml(base_text: str, day: str) -> str:
    """复制原 yml，仅把顶层 start/end 两行都改成 day，其余（含注释）原样保留。"""
    text = re.sub(r"(?m)^start:.*$", f"start: {day}", base_text)
    text = re.sub(r"(?m)^end:.*$", f"end: {day}", text)
    return text


def parse_signal_output(base_text: str) -> tuple[str | None, str]:
    """从 yml 文本解析 signal.name 与 output_dir（环境无 PyYAML，用正则近似）。

    只在顶层 `signal:` 块内取 name / output_dir，避免误匹配 marketdata / features。
    仅用于打印一行输出目录提示，解析不到不影响运行。
    """
    m = re.search(r"(?ms)^signal:\s*$(.*?)(?=^\S|\Z)", base_text)
    block = m.group(1) if m else base_text
    m_name = re.search(r"(?m)^\s+name:\s*([^\s#]+)", block)
    m_out = re.search(r"(?m)^\s+output_dir:\s*([^\s#]+)", block)
    return (m_name.group(1) if m_name else None,
            m_out.group(1) if m_out else "output")


def print_list(lines: list[str]):
    """行数多时只打印头尾，避免几百天的清单刷满屏幕。"""
    if len(lines) <= MAX_LIST:
        for s in lines:
            print(s)
        return
    half = MAX_LIST // 2
    for s in lines[:half]:
        print(s)
    print(f"  ... 中间省略 {len(lines) - 2 * half} 行 ...")
    for s in lines[-half:]:
        print(s)


def draw_bar(done: int, total: int, running: int, failed: int, elapsed: float,
             width: int = 30):
    """单行原地刷新的进度条。

    主进度 = 已跑完的交易日数（含失败的），所以跑完一定是满格，不会因为有失败
    就永远停在 95%；成功/失败的拆分放在括号里和收尾汇总里。
    """
    frac = done / total if total else 1.0
    fill = int(width * frac)
    bar = "█" * fill + "░" * (width - fill)
    note = []
    if running:
        note.append(f"{running} 运行中")
    if failed:
        note.append(f"{failed} 失败")
    tail = f"  ({', '.join(note)})" if note else ""
    sys.stdout.write(
        f"\r  [{bar}] {done}/{total} 天{tail}  {elapsed:5.1f}s{CLR_EOL}")
    sys.stdout.flush()


class Interrupted(Exception):
    """收到 SIGTERM / SIGHUP，走和 Ctrl-C 完全相同的清理路径。"""


def install_signal_handlers():
    """把 SIGTERM / SIGHUP 也翻译成异常，好让 finally 里的清理有机会跑。

    否则被 kill（或 ssh 掉线的 SIGHUP）时进程直接死掉，finally 不执行，
    在跑的 wl-sim 全部变孤儿。
    已经是 SIG_IGN 的不去覆盖：nohup 起的任务本来就该无视 SIGHUP。
    """
    def raise_interrupted(sig, _frame):
        raise Interrupted(signal.Signals(sig).name)

    for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if sig is not None and signal.getsignal(sig) is not signal.SIG_IGN:
            signal.signal(sig, raise_interrupted)


def signal_group(proc: subprocess.Popen, sig: int):
    """给子进程所在的整个进程组发信号。

    子进程是用 start_new_session=True 起的，自己就是组长，所以按组发信号能把它
    fork 出来的子孙一起带走；只 kill 直接子进程会把孙子进程漏成孤儿。
    """
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError):
        pass  # 已经退出了


def cleanup_tmp(tmp: str, tasks: list[dict], ours: bool) -> str:
    """删掉本次运行产生的临时文件，返回一句给用户看的说明。

    只有目录是本次新建的才整体删；已存在的目录只删自己写出的 yml / 日志，
    免得 --tmp . / --tmp output 这类写法把目录里原有的内容一起带走。
    删除失败要如实报出来，不能像 ignore_errors=True 那样吞掉后照样说「已清除」。
    """
    if ours:
        shutil.rmtree(tmp, ignore_errors=True)
        if os.path.isdir(tmp):
            return f"{tmp}/ 未能完全删除，请手动检查"
        parent = os.path.dirname(tmp)
        if parent:
            try:
                os.rmdir(parent)   # 默认布局下顺手收掉空的 tmp/，非空则原样留着
            except OSError:
                pass
        return f"已清除 {tmp}/"

    bad = []
    for t in tasks:
        for p in (t["yml"], t["log"]):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
            except OSError:
                bad.append(p)
    try:
        os.rmdir(tmp)              # 本来就空的目录才删得掉
    except OSError:
        pass
    if bad:
        return f"{tmp}/ 内有 {len(bad)} 个文件未能删除，请手动检查"
    return f"已清理 {tmp}/ 内本次产生的文件（该目录原有内容保留）"


def main():
    ap = argparse.ArgumentParser(
        description="按交易日拆成子任务并行跑 wl-sim",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("config", help="因子的 wlsim.yml 路径")
    ap.add_argument("start", nargs="?", default=None,
                    help="起始日期 YYYYMMDD (含)，缺省=dates 文件最早日期")
    ap.add_argument("end", nargs="?", default=None,
                    help="结束日期 YYYYMMDD (含)，缺省=dates 文件最晚日期")
    ap.add_argument("--jobs", "-j", type=int, default=os.cpu_count() or 1,
                    help="并行进程数，默认 = CPU 核数")
    ap.add_argument("--dates", default="dates.txt", help="交易日历文件")
    ap.add_argument("--workdir", default=".",
                    help="wl-sim 的工作目录（相对 output_dir 以此为基准）")
    ap.add_argument("--tmp", default=None,
                    help="辅助 yml / 日志的临时目录，缺省 tmp/<因子名>_<pid>")
    ap.add_argument("--wl-sim", default="wl-sim", help="wl-sim 可执行文件")
    ap.add_argument("--keep-tmp", action="store_true", help="结束后保留 tmp 目录")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印子任务与将生成的 yml，不实际运行")
    args = ap.parse_args()

    if not os.path.isfile(args.config):
        sys.exit(f"找不到配置文件: {args.config}")

    days = read_trading_days(args.dates, args.start, args.end)
    if not days:
        rng = f"[{args.start or '最早'}, {args.end or '最晚'}]"
        sys.exit(f"{rng} 内在 {args.dates} 里没有交易日")

    label = os.path.basename(os.path.dirname(os.path.abspath(args.config))) or "job"

    # 每次运行独占一个临时目录。共用一个 tmp/ 时，先跑完的那个 run 会 rmtree 掉
    # 另一个还在用的 yml / 日志，让它在下次开日志文件时 FileNotFoundError 崩掉。
    tmp = args.tmp or os.path.join("tmp", f"{label}_{os.getpid()}")

    with open(args.config) as f:
        base_text = f.read()

    signal_name, output_dir = parse_signal_output(base_text)
    out_hint = os.path.join(args.workdir, output_dir,
                            signal_name or "<signal>", "<date>") + "/"
    if not signal_name:
        out_hint += "   (未能解析 signal.name)"

    total = len(days)
    print(f"配置       : {args.config}")
    print(f"区间       : {days[0]} ~ {days[-1]}  共 {total} 个交易日")
    print(f"子任务     : {total} 个（一个交易日一个）")
    print(f"并行度     : {min(args.jobs, total)} 个进程 "
          f"(jobs={args.jobs}, cores={os.cpu_count()})")
    print(f"工作目录   : {os.path.abspath(args.workdir)}")
    print(f"输出目录   : {out_hint}")
    print(f"日志目录   : {tmp}/")
    print("-" * 60)

    # 逐日生成辅助 yml（静默，不逐个打印）
    try:
        os.makedirs(tmp)
        tmp_is_ours = True      # 只有自己新建的目录，结束时才敢整体删
    except FileExistsError:
        tmp_is_ours = False
        if not os.path.isdir(tmp):
            sys.exit(f"--tmp 指向的不是目录: {tmp}")
    tasks = []
    for day in days:
        yml_path = os.path.join(tmp, f"{label}_{day}.yml")
        with open(yml_path, "w") as f:
            f.write(make_day_yml(base_text, day))
        tasks.append({"day": day, "yml": yml_path,
                      "log": os.path.join(tmp, f"{label}_{day}.log")})

    if args.dry_run:
        # dry-run 专门用来检查拆分，这里才列出子任务
        print_list([f"  {t['day']}  -> {t['yml']}" for t in tasks])
        print(f"\n[dry-run] 未运行；{total} 份辅助 yml 已生成在 {tmp}/，可自行检查。")
        return

    t0 = time.time()
    pending = list(tasks)   # 待取的子任务，按日期先后
    running = []            # [{"task", "proc", "fh"}]
    results = []            # [(task, returncode)]，只记真正跑完的
    exit_code = None        # 非 None 表示异常收尾（中断 / 出错）

    def reap():
        """回收已退出的子进程，登记退出码。"""
        for r in running[:]:
            rc = r["proc"].poll()
            if rc is not None:
                r["fh"].close()
                running.remove(r)
                results.append((r["task"], rc))

    def shutdown():
        """收尾：terminate → wait(timeout) → kill → wait，确保不留孤儿/僵尸进程。

        - 一进来先屏蔽信号：清理期间再按 Ctrl-C（或再被 kill）不会把流程打断在
          一半、留下孤儿；
        - 再 reap() 一次：中断前最后 0.2s 里自然跑完的那些天，退出码要记下来，
          不能连同 running 一起丢掉（否则明明跑完了却报「未跑完」，
          失败的那天更会被静默吞掉）；
        - 两段 wait 都用「共享截止时间」，所以哪怕 192 个子进程也最多总共等
          TERM_WAIT，不会退化成 jobs × TERM_WAIT。
        """
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
            if sig is not None:
                signal.signal(sig, signal.SIG_IGN)
        reap()
        alive = list(running)          # reap() 之后剩下的都还活着，要强行带走
        for r in alive:
            signal_group(r["proc"], signal.SIGTERM)
        deadline = time.time() + TERM_WAIT
        for r in alive:
            try:
                r["proc"].wait(timeout=max(0.0, deadline - time.time()))
            except subprocess.TimeoutExpired:
                pass
        for r in alive:
            if r["proc"].poll() is None:
                signal_group(r["proc"], signal.SIGKILL)
        deadline = time.time() + TERM_WAIT
        for r in alive:
            try:
                r["proc"].wait(timeout=max(0.0, deadline - time.time()))
            except subprocess.TimeoutExpired:
                print(f"\n警告: {r['task']['day']} 的进程 "
                      f"pid={r['proc'].pid} 仍未退出，请手动检查")
            r["fh"].close()
        running.clear()

    install_signal_handlers()
    try:
        draw_bar(0, total, 0, 0, 0.0)
        while pending or running:
            # 先回收退出的进程，再立刻用空出的槽位补新任务（不必等下一轮轮询）
            reap()
            while pending and len(running) < args.jobs:
                task = pending.pop(0)
                fh = open(task["log"], "w")
                try:
                    proc = subprocess.Popen(
                        [args.wl_sim, os.path.abspath(task["yml"])],
                        cwd=args.workdir, stdout=fh, stderr=subprocess.STDOUT,
                        start_new_session=True)  # 独立进程组，收尾时整组带走
                except BaseException:
                    fh.close()
                    raise
                running.append({"task": task, "proc": proc, "fh": fh})
            n_bad = sum(1 for _, rc in results if rc != 0)
            draw_bar(len(results), total, len(running), n_bad, time.time() - t0)
            if pending or running:
                time.sleep(POLL_INTERVAL)
    except (KeyboardInterrupt, Interrupted) as e:
        exit_code = 130
        why = "中断" if isinstance(e, KeyboardInterrupt) else f"收到 {e}"
        print(f"\n{why}，正在终止子进程...")
    except Exception as e:
        exit_code = 1
        print(f"\n出错: {type(e).__name__}: {e}\n正在终止子进程...")
    finally:
        # 无论正常结束、中断还是出错，都在这里把子进程收干净
        shutdown()

    elapsed = time.time() - t0
    ok = [t for t, rc in results if rc == 0]
    failed = sorted((t for t, rc in results if rc != 0), key=lambda t: t["day"])
    draw_bar(len(results), total, 0, len(failed), elapsed)
    print()  # 收尾换行
    print("-" * 60)

    if exit_code is not None:
        print(f"用时 {elapsed:.1f}s，已跑完 {len(results)}/{total} 天"
              f"（{len(ok)} 成功、{len(failed)} 失败），"
              f"{total - len(results)} 天未跑；日志保留在 {tmp}/")
        if failed:
            print_list([f"  失败 {t['day']}  日志: {t['log']}" for t in failed])
        sys.exit(exit_code)

    print(f"用时 {elapsed:.1f}s，{len(ok)}/{total} 个交易日成功"
          + (f"、{len(failed)} 个失败" if failed else ""))

    if failed:
        print(f"失败的交易日（日志保留在 {tmp}/）:")
        print_list([f"  {t['day']}  日志: {t['log']}" for t in failed])
        sys.exit(1)

    if args.keep_tmp:
        print(f"全部成功；--keep-tmp 已保留 {tmp}/")
    else:
        print(f"全部成功；{cleanup_tmp(tmp, tasks, tmp_is_ours)}")


if __name__ == "__main__":
    main()
