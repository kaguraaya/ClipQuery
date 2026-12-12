"""一键测试套件（第 19 轮）：把「还能省多少时间」的每一项优化按顺序测一遍，对照组一起跑，最后合成一份总结。

    run.bat probe_suite --target-item <目标店铺的商品> --test-item <你店里的测试商品> --payment pixivcoban
    run.bat probe_suite ... --dry            # 只列出要跑的命令和会产生多少笔未付款订单，不运行
    run.bat probe_suite ... --skip burst     # 跳过某几步（L5 / L7 / burst）

按顺序做（每一步就是一条普通的 probe_lab / probe_ratelimit 命令，日志和报告和单独运行时一样）：
  1. L5（不下单，约 12 分钟）：加购 → 可以提交。manual / early-warm（现在的正式做法）/ spec-warm（模板字段）逐轮配对
  2. L7（真实提交到 coban 付款页、不付款，每笔 15 分钟后自动取消）：同一段里交替跑这些做法，每种 --lock-reps 次，
     报告里每种都和 normal 逐轮配对，并列出分段（加购返回 / 提交发出 / 发起延迟 / create / 锁单）和理论下限：
       normal            现在的正式做法（对照组）
       specfast          不等任何东西，加购一返回就用模板提交（「购物车核对挪到付款前」省多少）
       spechedge         猜运费提交 + 同时取确认页；猜错被退回再改提交
       spechedge-wrong   同上，故意猜错 +100 円（猜错要多花多少）
       spechedge2        确认页在第二个起跳页取（「提交发起延迟」是不是同页取确认页造成的）
       spechedge2-wrong  同上故意猜错：确认页一到发现不对就在第二页提交，不等退回（省掉约 400ms 白等）
       specpipe@0 / @60  不等加购返回，加购发出 0 / 60ms 后就提交（加购还没生效会被退回，再马上改提交）
  3. 短时加密轮询（只读，约 5 分钟）：平时 8 次/秒，每分钟加密到 16 次/秒 10 秒，看会不会被限流、延迟会不会变高
最后把每一步报告里的「速度合集 / 逐轮对比 / L7 分段 / 理论下限 / 加密结果」合成 logs/suite-时间.txt。

注意：
  - L7 每一笔都会锁住测试商品 1 个库存 15 分钟（未付款自动取消）：测试商品库存要 ≥ 做法数 × --lock-reps（默认 8 × 2 = 16）。
  - 测试商品放在你自己的店里（100 円）。跑的时候不要手动点 coban 的「支払う」。
  - 全程约 40~50 分钟；可以 Ctrl+C 停，已经跑完的步骤报告照常保存。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from booth.common import LOG_DIR, done_sound, log

HERE = Path(__file__).resolve().parent
L7_VARIANTS = ["normal", "specfast", "spechedge", "spechedge-wrong", "spechedge2", "spechedge2-wrong",
               "specpipe@0", "specpipe@60"]
STEPS = ("L5", "L7", "burst")


def build_steps(a) -> list[tuple[str, list[str]]]:
    """每一步：(名字, 命令参数)。命令就是平时单独运行的那条。"""
    base = ["--target-item", str(a.target_item), "--test-item", str(a.test_item), "--payment", a.payment, "--yes"]
    steps = []
    if "L5" not in a.skip:
        steps.append(("L5", ["probe_lab.py", *base, "--only", "L5", "--blocks", "3", "--reps", str(a.l5_reps)]))
    if "L7" not in a.skip:
        steps.append(("L7", ["probe_lab.py", *base, "--only", "L7", "--lock-variants", *a.variants,
                             "--lock-reps", str(a.lock_reps), "--lock-yes"]))
    if "BURST" not in a.skip:
        steps.append(("burst", ["probe_ratelimit.py", "--item", str(a.target_item), "--burst", "16",
                                "--burst-times", str(a.burst_times)]))
    return steps


def newest(pattern: str, since: float) -> Path | None:
    xs = [p for p in LOG_DIR.glob(pattern) if p.stat().st_mtime >= since]
    return max(xs, key=lambda p: p.stat().st_mtime) if xs else None


KEEP = re.compile(r"速度合集|^\s+L\d+ |逐轮对比|L7 分段|^\s{4}\S.*（\d+ 次）$|理论下限|猜金额|被退回|⚠⚠")


def pick_lines(report: str) -> list[str]:
    out = []
    for ln in report.splitlines():
        if KEEP.search(ln):
            out.append(ln.rstrip())
    return out


def summarize_burst(p: Path) -> list[str]:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return ["  （加密结果读取失败）"]
    rows = d.get("rows") or []
    lim = any((r.get("burst") or {}).get("limited") or (r.get("after") or {}).get("limited") for r in rows)
    on = [r["burst"]["p50"] for r in rows if r.get("burst")]
    after = [r["after"]["p50"] for r in rows if r.get("after")]
    med = lambda xs: round(sorted(xs)[len(xs) // 2]) if xs else None     # noqa: E731
    return [f"  加密到 {d.get('rps'):g} 次/秒 × {len(rows)} 次：{'⚠ 被限制' if lim else '没被限制'}；"
            f"加密时 p50 {med(on)}ms，恢复 {d.get('base_rps'):g} 次/秒后 p50 {med(after)}ms"]


def main() -> None:
    ap = argparse.ArgumentParser(description="一键测试套件：按顺序测每一项优化 + 对照组，最后合成总结")
    ap.add_argument("--target-item", type=int, required=True, help="目标店铺的任意商品（读店铺信息、测轮询）")
    ap.add_argument("--test-item", type=int, required=True, help="你自己店里有货的测试商品（L5 / L7 用）")
    ap.add_argument("--payment", default="pixivcoban")
    ap.add_argument("--lock-reps", type=int, default=2, help="L7 每种做法几笔（默认 2；每笔 = 1 笔未付款订单）")
    ap.add_argument("--variants", nargs="+", default=L7_VARIANTS, help=f"L7 做法（默认 {' '.join(L7_VARIANTS)}）")
    ap.add_argument("--l5-reps", type=int, default=5)
    ap.add_argument("--burst-times", type=int, default=5)
    ap.add_argument("--skip", nargs="*", default=[], help="跳过：L5 / L7 / burst")
    ap.add_argument("--dry", action="store_true", help="只列出命令，不运行")
    ap.add_argument("--yes", action="store_true", help="不询问，直接开始")
    a = ap.parse_args()
    a.skip = [x.upper() for y in a.skip for x in y.split(",") if x]
    a.variants = [x for y in a.variants for x in y.split(",") if x]
    if "normal" in a.variants and a.variants[0] != "normal":
        a.variants.remove("normal")
        a.variants.insert(0, "normal")           # normal 放第一个 = 报告里每种做法都和它逐轮配对
    steps = build_steps(a)
    n_orders = len(a.variants) * a.lock_reps if any(s[0] == "L7" for s in steps) else 0
    print("\n================ 一键测试套件 ================")
    for i, (name, cmd) in enumerate(steps, 1):
        print(f"  {i}. {name}：run.bat {cmd[0][:-3]} {' '.join(cmd[1:])}")
    if n_orders:
        print(f"\n  ⚠ L7 会真实提交 {n_orders} 笔订单（{len(a.variants)} 种做法 × {a.lock_reps}），停在 coban 付款页不付款，"
              f"每笔 15 分钟后自动取消。\n    测试商品库存至少要 {n_orders}；跑的时候不要手动点「支払う」。")
    print("  全程约 40~50 分钟，可以 Ctrl+C 停（已经跑完的步骤报告照常保存）。")
    if a.dry:
        return
    if not a.yes and input("\n开始？(Y/n) ").strip().lower() == "n":
        return
    LOG_DIR.mkdir(exist_ok=True)
    summary = [f"===== 一键测试套件 {datetime.now():%Y-%m-%d %H:%M} =====",
               f"目标商品 {a.target_item}，测试商品 {a.test_item}，支付 {a.payment}，L7 做法 {a.variants} × {a.lock_reps}"]
    for name, cmd in steps:
        t0 = time.time()
        log(f"===== 套件：开始 {name}（{' '.join(cmd)}）=====", tag="suite")
        try:
            rc = subprocess.call([sys.executable, str(HERE / cmd[0]), *cmd[1:]], cwd=str(HERE))
        except KeyboardInterrupt:
            log(f"套件：{name} 被中止，后面的步骤不再运行", tag="suite")
            summary.append(f"\n[{name}] 被中止")
            break
        took = (time.time() - t0) / 60
        summary.append(f"\n[{name}] 用时 {took:.1f} 分钟，退出码 {rc}")
        if name in ("L5", "L7"):
            d = newest("lab-*", t0)
            rep = d / "report.txt" if d else None
            if rep and rep.exists():
                summary += pick_lines(rep.read_text(encoding="utf-8"))
                summary.append(f"  完整报告：{rep}")
            else:
                summary.append("  （没找到报告）")
        else:
            p = newest("ratelimit-burst-*.json", t0)
            summary += summarize_burst(p) if p else ["  （没找到加密结果）"]
        done_sound()
    out = LOG_DIR / f"suite-{datetime.now():%Y%m%d-%H%M%S}.txt"
    out.write_text("\n".join(summary), encoding="utf-8")
    print("\n" + "\n".join(summary))
    print(f"\n总结已保存：{out}（把整个 logs 文件夹打包发给我）")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("已停止")
