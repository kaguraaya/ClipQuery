"""时间同步（思路参考 biliTickerBuy 的 TimeUtil）：
向多个 NTP 服务器查询，取延迟最低的几个样本的偏移中位数；NTP 不通时退回 HTTP Date 头（精度 1 秒）。
offset = 本机时间 - 标准时间；校正后的当前时间 = time.time() - offset。
"""
from __future__ import annotations

import socket
import statistics
import struct
import time
from email.utils import parsedate_to_datetime

NTP_SERVERS = ["ntp.nict.jp", "time.cloudflare.com", "time.google.com", "ntp.aliyun.com", "pool.ntp.org"]
_EPOCH = 2208988800


def _sntp(server: str, timeout: float = 1.2) -> tuple[float, float] | None:
    """返回 (offset秒, 往返延迟秒)。"""
    pkt = b"\x1b" + 47 * b"\0"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            t1 = time.time()
            s.sendto(pkt, (server, 123))
            data, _ = s.recvfrom(512)
            t4 = time.time()
    except Exception:
        return None
    if len(data) < 48:
        return None

    def ts(off: int) -> float:
        sec, frac = struct.unpack("!II", data[off:off + 8])
        return sec - _EPOCH + frac / 2 ** 32
    t2, t3 = ts(32), ts(40)
    server_offset = ((t2 - t1) + (t3 - t4)) / 2      # 服务器 - 本机
    delay = (t4 - t1) - (t3 - t2)
    return -server_offset, delay


def ntp_offset(servers: list[str] | None = None) -> dict:
    samples = []
    for sv in servers or NTP_SERVERS:
        r = _sntp(sv)
        if r:
            samples.append((r[1], r[0], sv))
            if r[1] < 0.05 and len(samples) >= 1:
                break
    if not samples:
        return {"ok": False}
    samples.sort()
    best = samples[:3]
    return {"ok": True, "offset": statistics.median(o for _, o, _ in best),
            "delay": best[0][0], "server": best[0][2], "n": len(samples)}


def date_offset(samples: list[tuple[float, float, str]]) -> dict:
    """NTP 不通时的退路：用 HTTP 响应的 Date 头估计偏差（Date 只精确到秒）。
    samples: [(请求发出 time.time(), 收到 time.time(), Date 头)]。只有偏差超过 1.5 秒才校正。"""
    offs = []
    for t1, t2, d in samples:
        try:
            ref = parsedate_to_datetime(d).timestamp() + 0.5      # Date 被截断到整秒，取中间值
        except Exception:
            continue
        offs.append((t1 + t2) / 2 - ref)
    if not offs:
        return {"ok": False}
    o = statistics.median(offs)
    return {"ok": True, "offset": o if abs(o) > 1.5 else 0.0, "raw": o, "server": "HTTP Date", "delay": 0.0,
            "n": len(offs), "coarse": True}


def describe(off: dict) -> str:
    if off.get("coarse"):
        return (f"NTP 不可用，用 BOOTH 响应的 Date 头估计：本机约{'快' if off['raw'] > 0 else '慢'} "
                f"{abs(off['raw']):.1f}s（精度约 ±0.5s，{'已校正' if off['offset'] else '偏差小于 1.5s，不校正'}）")
    if not off.get("ok"):
        return "NTP 不可用（UDP 123 可能被网络/代理拦截），使用本机时间"
    o = off["offset"]
    return (f"本机时钟比标准时间{'快' if o > 0 else '慢'} {abs(o) * 1000:.0f}ms"
            f"（{off['server']}，往返 {off['delay'] * 1000:.0f}ms）")


class Clock:
    def __init__(self, offset: float = 0.0):
        self.offset = offset

    def now(self) -> float:
        return time.time() - self.offset
