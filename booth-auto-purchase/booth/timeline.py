"""全链路计时：每一步记录绝对时刻（毫秒）、距起点的时间、本步自身耗时，最后输出表格。

- 起点（0ms）一般是「收到有货的轮询响应」那一刻，之前的事件（上一次无货的轮询等）是负数。
- 并行的步骤各自记录开始时间，「耗时」列是这一步自己的耗时，不是和上一行的差。
"""
from __future__ import annotations

import json
import time
from datetime import datetime

from .common import LOG_DIR, log, redact


def wall(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3]


class Timeline:
    def __init__(self, name: str, *, t0_perf: float | None = None):
        self.name = name
        now_p, now_w = time.perf_counter(), time.time()
        self.t0_perf = t0_perf if t0_perf is not None else now_p
        self.t0_wall = now_w - (now_p - self.t0_perf)
        self.marks: list[dict] = []

    def at_wall(self, perf: float) -> str:
        return wall(self.t0_wall + (perf - self.t0_perf))

    def rel(self, perf: float) -> float:
        return (perf - self.t0_perf) * 1000

    def mark(self, label: str, note: str = "", *, start: float | None = None, at: float | None = None,
             quiet: bool = False) -> float:
        """记录一步。at = 结束时刻（默认现在），start = 这一步开始的时刻（用于算本步耗时）。"""
        t = at if at is not None else time.perf_counter()
        note = redact(note) if isinstance(note, str) else note
        self.marks.append({"label": label, "t": t, "start": start, "note": note})
        if not quiet:
            dur = f" 耗时 {(t - start) * 1000:.0f}ms" if start is not None else ""
            log(f"{self.rel(t):+8.0f}ms  {label}{dur}  {note}".rstrip(), tag=self.name)
        return self.rel(t)

    def table(self) -> str:
        rows = sorted(self.marks, key=lambda m: m["t"])
        out = [f"===== 链路耗时：{self.name}（起点 {wall(self.t0_wall)}） =====",
               f"{'时刻':<14}{'距起点':>10}{'耗时':>9}  步骤"]
        prev = None
        for m in rows:
            if m["start"] is not None:
                dur = f"{(m['t'] - m['start']) * 1000:>7.0f}ms"
            elif prev is not None:
                dur = f"{'(+' + format((m['t'] - prev) * 1000, '.0f') + ')':>9}"
            else:
                dur = f"{'':>9}"
            out.append(f"{self.at_wall(m['t']):<14}{self.rel(m['t']):>8.0f}ms{dur}  {m['label']}"
                       f"{('  ' + m['note']) if m['note'] else ''}")
            prev = m["t"]
        return "\n".join(out)

    def print_table(self) -> None:
        for line in self.table().splitlines():
            log(line, tag=self.name)

    def as_dict(self) -> dict:
        # epoch = 本机 time.time()（秒）：和 probe_release.py 记录的「卖家放货时刻」用同一个时钟，可以直接相减
        return {"name": self.name, "start": wall(self.t0_wall), "start_epoch": round(self.t0_wall, 3),
                "marks": [{"step": m["label"], "at": self.at_wall(m["t"]), "since_start_ms": round(self.rel(m["t"])),
                           "epoch": round(self.t0_wall + (m["t"] - self.t0_perf), 4),
                           "duration_ms": None if m["start"] is None else round((m["t"] - m["start"]) * 1000),
                           "note": m["note"]} for m in sorted(self.marks, key=lambda m: m["t"])]}

    def save(self, prefix: str = "timeline") -> str:
        """第一次保存时定下文件名；之后再保存（比如支付结果出来后补记一步）覆盖同一个文件。"""
        p = getattr(self, "_saved", None) or \
            LOG_DIR / f"{prefix}-{datetime.now():%Y%m%d-%H%M%S}-{self.name.replace(':', '_')}.json"
        self._saved = p
        try:
            p.write_text(json.dumps(self.as_dict(), ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass
        return p.name
