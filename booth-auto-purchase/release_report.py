"""把卖家那边的放货时刻（probe_release.py → logs/release-*.jsonl）和 bot 的链路时间线（logs/timeline-*.json）
合在一起，算出真实的「放货 → 发现有货 → 加购 → 提交 → pixiv 支付页 → 3D 验证页」每一段的耗时。

    python release_report.py                          # 用最新的 release 文件和它之后 3 分钟内的时间线
    python release_report.py --release logs/release-20261209-210000.jsonl --timeline logs/timeline-...json

放货时刻 = 发现有货之前、最后一个卖家写请求「收到响应」的时刻（服务器已经保存）。两边用的都是本机时钟，可以直接相减。
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
from datetime import datetime
from pathlib import Path

from booth.common import LOG_DIR

# 关键节点：时间线里第一个包含这些字样的步骤
MILESTONES = [
    ("首次「有货」轮询发出", ("「有货」轮询：发出",)),
    ("发现有货", ("发现有货",)),
    ("加购请求发出", ("加购请求发出",)),
    ("加购完成", ("加入购物车",)),
    ("订单提交发出", ("提交请求实际发出", "提交订单 create")),
    ("pixiv 支付页按钮可点", ("pixiv 支付确认按钮可点",)),
    ("点击 pixiv 确认", ("pixiv 支付确认：点击已发出", "点击 pixiv 支付确认")),
    ("3D 验证页", ("进入 3D 验证页",)),
    ("coban 支付页（过渡页）", ("打开支付页（预开的 coban 页）", "coban 支付页")),
    ("coban 付款页（/usages）", ("coban 付款页打开",)),
    ("coban「支払う」可点", ("coban「支払う」可点",)),
    ("点「支払う」（付款请求发出）", ("coban：付款请求发出",)),
    ("coban 付款返回", ("coban：付款请求返回",)),
    ("支付完成（订单确认）", ("支付完成",)),
]
# 提交前并行进行的几步：最后完成的那一步决定「可以提交」的时刻
PARALLEL = [("购物车核对", "购物车检查"), ("确认页数据", "确认页数据"), ("令牌", "reCAPTCHA 令牌")]


def wall(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3]


def load_release(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "write" and r.get("sent"):
            rows.append(r)
    return sorted(rows, key=lambda r: r["sent"])


def load_timeline(path: Path) -> dict | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not d.get("start_epoch") or not all("epoch" in m for m in d.get("marks") or []):
        return None          # 旧版时间线没有 epoch，无法和放货时刻对齐
    return d


def timeline_items(marks: list[dict]) -> list[int]:
    """时间线「结算路线」一步里记着这次买的商品 ID（这一版 bot 起才有）。"""
    for m in marks:
        if m["step"] == "结算路线":
            g = re.search(r"商品 \[([\d, ]+)\]", m.get("note") or "")
            if g:
                return [int(x) for x in g.group(1).replace(",", " ").split()]
    return []


def pick_release(writes: list[dict], t_detect: float, items: list[int] | None = None) -> dict | None:
    """放货 = 发现有货之前最后一个已经收到响应的卖家写请求；都没收到响应时取发现之前最后发出的那个。
    知道商品 ID 时只看这个商品的写请求，并优先用保存库存的 /variations（同一个商品的 PATCH 公开设置不算）：
    第 3 轮第一次你在后台改的是另一个商品，按「最后一个写请求」会对错。对齐到它可能得到负数（轮询比保存响应先到），正常。"""
    if items:
        mine = [w for w in writes if any(f"/items/{i}" in (w.get("path") or "") for i in items)]
        var = [w for w in mine if (w.get("path") or "").endswith("/variations")]
        writes = var or mine or writes
    done = [w for w in writes if (w.get("head") or w.get("end") or 0) <= t_detect and not w.get("failed")]
    if done:
        return done[-1]
    before = [w for w in writes if w["sent"] <= t_detect]
    return before[-1] if before else None


def analyze(writes: list[dict], tl: dict) -> dict:
    marks = tl["marks"]
    det = next((m for m in marks if "发现有货" in m["step"]), None)
    t_det = det["epoch"] if det else tl["start_epoch"]
    items = timeline_items(marks)
    rel = pick_release(writes, t_det, items)
    if not rel and items:                 # 这个商品在发现之前没有写请求：可能是 2 秒内先到了轮询，放宽到发现后 2 秒内
        rel = pick_release(writes, t_det + 2, items)
    route = next((m.get("note") for m in marks if m["step"] == "结算路线"), None)
    out: dict = {"name": tl["name"], "release": rel, "milestones": [], "marks": marks, "route": route}
    if not rel:
        return out
    t_rel = rel.get("head") or rel.get("end") or rel["sent"]
    out["t_release"] = t_rel
    for name, keys in MILESTONES:
        m = next((m for m in marks if any(k in m["step"] for k in keys)), None)
        if m:
            out["milestones"].append((name, round((m["epoch"] - t_rel) * 1000), m["step"]))
    par = []
    for nm, key in PARALLEL:
        m = next((m for m in marks if m["step"].startswith(key)), None)
        if m:
            par.append((round((m["epoch"] - t_rel) * 1000), nm))
    if len(par) >= 2:
        par.sort()
        out["last_step"], out["last_margin"] = par[-1][1], par[-1][0] - par[-2][0]
        k = next((i for i, x in enumerate(out["milestones"]) if x[0] == "订单提交发出"), len(out["milestones"]))
        if not any(x[0] == "订单提交发出" for x in out["milestones"]) or out["milestones"][k][1] >= par[-1][0]:
            out["milestones"].insert(k, ("可以提交（并行步骤都完成）", par[-1][0], f"最后完成：{par[-1][1]}"))
    neg = next((m for m in marks if "上一次「无货」轮询：发出" in m["step"]), None)
    if neg and neg["epoch"] > t_rel:
        # 卖家那边已经保存成功之后才发出的轮询仍然显示「无货」：商品接口比后台晚更新了至少这么久
        out["api_lag_min"] = round((neg["epoch"] - t_rel) * 1000)
    return out


def pay_split(marks: list[dict]) -> str:
    """coban：把「发现有货 → 付款完成」拆成程序耗时 / 人反应时间 / 支付处理时间（不需要放货记录）。"""
    def at(*keys):
        m = next((m for m in marks if any(k in m["step"] for k in keys)), None)
        return m["epoch"] if m else None
    det, ready = at("发现有货"), at("coban「支払う」可点")
    click, back, done = at("coban：付款请求发出"), at("coban：付款请求返回"), at("支付完成")
    if det is None or ready is None:
        return ""
    ms = lambda a, b: f"{round((b - a) * 1000)}ms" if a is not None and b is not None else "-"   # noqa: E731
    who = "程序点" if any("程序点了" in m["step"] for m in marks) else "人反应"
    return (f"  coban 分段：程序（发现有货 → 「支払う」可点）{ms(det, ready)} ｜ {who}（可点 → 点击）{ms(ready, click)} ｜ "
            f"coban 处理（点击 → 返回）{ms(click, back)} ｜ 之后到 BOOTH 订单页 {ms(back or click, done)}")


def report(results: list[dict]) -> list[str]:
    L = []
    for r in results:
        L.append(f"===== {r['name']} =====")
        split = pay_split(r.get("marks") or [])
        if split:
            L.append(split)
        rel = r.get("release")
        if not rel:
            ms = r.get("marks") or []
            det = next((m for m in ms if "发现有货" in m["step"]), None)
            if not det:
                L.append("  没找到发现有货之前的卖家写请求（probe_release 有没有在运行？时间线和 release 文件是不是同一次？）")
                continue
            L.append("  没有放货记录 → 时间线相对「发现有货」：")
            for m in ms:
                L.append(f"    {round((m['epoch'] - det['epoch']) * 1000):>+7}ms  {m['step']}  {m.get('note') or ''}"[:160])
            continue
        L.append(f"  放货：{rel['method']} {rel['host']}{rel['path']}  发出 {wall(rel['sent'])}"
                 f"  服务器响应 {wall(r['t_release'])}（HTTP {rel.get('status')}） = 起点 0ms")
        if r.get("route"):
            L.append(f"  实际结算路线：{r['route']}")
        if r.get("last_step"):
            L.append(f"  提交前最后完成的并行步骤：{r['last_step']}，比倒数第二步晚 {r['last_margin']}ms")
        if r.get("api_lag_min") is not None:
            L.append(f"  ⚠ 放货保存成功 {r['api_lag_min']}ms 之后发出的轮询仍然是「无货」：商品接口比后台晚更新（≥ 这么久）")
        prev = 0
        for name, ms, step in r["milestones"]:
            L.append(f"  {name:<18} +{ms:>6}ms  （这一段 {ms - prev:+}ms）  ← {step}")
            prev = ms
        L.append("  完整时间线（相对放货）：")
        for m in r["marks"]:
            L.append(f"    {round((m['epoch'] - r['t_release']) * 1000):>+7}ms  {m['step']}  {m.get('note') or ''}"[:160])
    ok = [r for r in results if r.get("milestones")]
    groups: dict = {}
    for r in ok:
        groups.setdefault((r.get("route") or "").split("；")[0] or "（旧版时间线没记路线）", []).append(r)
    if len(groups) >= 2:          # 交替用不同结算路线时，分路线各出一份汇总
        for g, rs in groups.items():
            if len(rs) >= 2:
                L += [x.replace("===== 汇总（多次放货）=====", f"===== 汇总：{g} =====") for x in summary(rs)]
    L += summary(ok)
    return L


def summary(ok: list[dict]) -> list[str]:
    L = []
    if len(ok) >= 2:
        L.append("===== 汇总（多次放货）=====")
        names = [n for n, _ in MILESTONES]
        names.insert(names.index("订单提交发出"), "可以提交（并行步骤都完成）")
        last = [r["last_step"] for r in ok if r.get("last_step")]
        if last:
            cnt = {x: last.count(x) for x in dict.fromkeys(last)}
            mg = sorted(r["last_margin"] for r in ok if r.get("last_step"))
            L.append(f"  提交前最后完成的并行步骤：{cnt}，比倒数第二步晚 中位 {round(statistics.median(mg))}ms")
        routes = {r.get("route") or "（旧版时间线没记）" for r in ok}
        L.append(f"  结算路线：{' / '.join(sorted(x.split('；商品')[0] for x in routes))}")
        for n in names:
            xs = [ms for r in ok for (nm, ms, _) in r["milestones"] if nm == n]
            if xs:
                xs.sort()
                p95 = xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]
                L.append(f"  放货 → {n:<16} 次数 {len(xs)}  P50 {round(statistics.median(xs))}  P95 {p95}"
                         f"  P95−P50 {p95 - round(statistics.median(xs))}ms")
    return L


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", default="", help="release-*.jsonl（默认最新的一个）")
    ap.add_argument("--timeline", nargs="*", default=[], help="timeline-*.json（默认 release 文件之后 30 分钟内的全部）")
    a = ap.parse_args()
    rp = Path(a.release) if a.release else max(LOG_DIR.glob("release-*.jsonl"), default=None, key=lambda p: p.stat().st_mtime)
    if a.timeline and not a.release:
        rp = None          # 只给了时间线（比如在别人店里买的 coban 测试，没有放货记录）：只出 coban 分段和时间线
    elif not rp or not rp.exists():
        raise SystemExit("找不到 logs/release-*.jsonl：先运行 probe_release.py，再在卖家后台放货"
                         "（只想看某次下单的分段：release_report --timeline logs/timeline-xxx.json）")
    writes = load_release(rp) if rp else []
    if rp and not writes:
        raise SystemExit(f"{rp.name} 里没有卖家写请求")
    t0, t1 = (writes[0]["sent"] - 5, writes[-1]["sent"] + 1800) if writes else (0, 9e18)
    paths = [Path(p) for p in a.timeline] or sorted(LOG_DIR.glob("timeline-*.json"))
    tls = []
    for p in paths:
        d = load_timeline(p)
        if d and (a.timeline or t0 <= d["start_epoch"] <= t1):
            tls.append(d)
    if not tls:
        raise SystemExit("没有找到同一时间段、带 epoch 的时间线（需要这一版 bot 生成的 logs/timeline-*.json）")
    lines = report([analyze(writes, d) for d in sorted(tls, key=lambda d: d["start_epoch"])])
    out = LOG_DIR / f"release-report-{datetime.now():%Y%m%d-%H%M%S}.txt"
    out.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    print(f"\n已保存 {out}")


if __name__ == "__main__":
    main()
