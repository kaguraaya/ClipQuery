"""高频监控（HTTP 长连接，不依赖浏览器页面，不会因为页面卡顿/白屏而漏检）。

- 每个商品一个调度循环，按固定节拍发请求，**不等上一次返回**（同一条 HTTP/2 连接上多路复用），
  在途请求数有上限；多个商品的节拍错开，整体请求均匀分布。
- 节拍 = max(配置的 interval, 商品数 / max_rps)，保证总频率不超过 max_rps。
- 遇到 429 / 403 / Cloudflare 拦截：自动把间隔加倍并保持 60 秒（尊重限流），同时报警。
- 每个响应都带「请求发出时刻、收到时刻」，交给回调判断有货/无货，用来计算检测延迟。
"""
from __future__ import annotations

import asyncio
import random
import statistics
import time
from typing import Callable

from .common import log


class HttpMonitor:
    def __init__(self, engine, *, interval: float, idle_interval: float, max_rps: float, timeout: float,
                 max_inflight: int, on_result: Callable[[int, dict, float, float], None]):
        self.engine = engine
        self.base_interval = interval
        self.idle_interval = idle_interval
        self.max_rps = max_rps
        self.timeout = timeout
        self.max_inflight = max_inflight
        self.on_result = on_result
        self.targets: dict[int, str | None] = {}   # item_id → 店铺子域名
        self.fast = False
        self.backoff_until = 0.0
        self.backoff_factor = 1.0
        self.inflight: dict[int, int] = {}
        self.stats = {"n": 0, "err": 0, "limited": 0, "lat": [], "codes": {}, "cache": {}}
        self.tasks: list[asyncio.Task] = []
        self.reqs: set[asyncio.Task] = set()      # 在途请求（保留引用，防止被回收）
        self.stopped = False
        self._last_err_log = 0.0
        self.consec_net_err = 0
        self._resetting = False

    # 当前每个商品的请求间隔
    def interval(self) -> float:
        n = max(1, len(self.targets))
        base = max(self.base_interval, n / self.max_rps) if self.fast else self.idle_interval
        if time.monotonic() < self.backoff_until:
            base *= self.backoff_factor
        else:
            self.backoff_factor = 1.0
        return base

    def start(self, targets: dict[int, str | None]) -> None:
        self.targets = dict(targets)
        n = len(self.targets)
        for k, iid in enumerate(self.targets):
            self.tasks.append(asyncio.create_task(self._lane(iid, phase=k / max(1, n))))
        self.tasks.append(asyncio.create_task(self._heartbeat()))

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self.reqs.add(t)
        t.add_done_callback(self.reqs.discard)

    def drop(self, item_id: int) -> None:
        self.targets.pop(item_id, None)

    async def stop(self) -> None:
        self.stopped = True
        for t in self.tasks + list(self.reqs):
            t.cancel()
        await asyncio.gather(*self.tasks, *self.reqs, return_exceptions=True)

    async def _lane(self, iid: int, phase: float) -> None:
        nxt = time.perf_counter() + self.interval() * phase
        while not self.stopped and iid in self.targets:
            mode = self.fast
            # 分小段等待：低频 → 高频切换时立即按新节拍开始（错开相位，不会所有商品同时发）
            while True:
                now = time.perf_counter()
                if now >= nxt:
                    break
                if self.fast != mode:
                    nxt = now + self.interval() * phase
                    mode = self.fast
                    continue
                await asyncio.sleep(min(0.25, nxt - now))
            if self.stopped or iid not in self.targets:
                break
            if self.inflight.get(iid, 0) < self.max_inflight:
                self.inflight[iid] = self.inflight.get(iid, 0) + 1
                self._spawn(self._one(iid))
            iv = self.interval()
            nxt += iv * random.uniform(0.9, 1.1)
            if nxt < time.perf_counter() - iv:     # 落后太多（比如电脑休眠过）就不追了
                nxt = time.perf_counter()

    async def _one(self, iid: int) -> None:
        sent = time.perf_counter()
        try:
            r = await self.engine.item(iid, self.targets.get(iid), timeout=self.timeout)
            if r.get("status") not in (200, 403, 429) and not r.get("cf") and self.targets.get(iid):
                # 店铺子域名网络异常/5xx 时用 booth.pm 再试一次（被限流时不重试，免得加重）
                r2 = await self.engine.item(iid, None, timeout=self.timeout)
                if r2.get("status") == 200:
                    r = r2
        except Exception as e:
            r = {"status": 0, "error": repr(e)}
        finally:
            self.inflight[iid] = max(0, self.inflight.get(iid, 1) - 1)
        recv = time.perf_counter()
        st = self.stats
        st["n"] += 1
        code = r.get("status")
        st["codes"][code] = st["codes"].get(code, 0) + 1
        if r.get("cache"):
            st["cache"][r["cache"]] = st["cache"].get(r["cache"], 0) + 1
        if code == 0:
            self.consec_net_err += 1
            if self.consec_net_err >= 3 and not self._resetting:
                self._resetting = True
                log(f"连续 {self.consec_net_err} 次网络错误（{r.get('error', '')[:60]}）→ 重建连接", tag="monitor")
                try:
                    await self.engine.reset()
                finally:
                    self.consec_net_err = 0
                    self._resetting = False
        else:
            self.consec_net_err = 0
        if code == 200:
            st["lat"].append((recv - sent) * 1000)
            if len(st["lat"]) > 2000:
                del st["lat"][:1000]
        else:
            st["err"] += 1
            if code in (403, 429, 503) or r.get("cf"):
                st["limited"] += 1
                self.backoff_factor = min(8.0, self.backoff_factor * 2)
                self.backoff_until = time.monotonic() + 60
                log(f"⚠ 轮询被限制 status={code} cf={r.get('cf')}：间隔临时放大到 {self.interval():.2f}s（60 秒）。"
                    f"请调低 polling.max_rps / 调大 interval", tag="monitor")
            elif time.monotonic() - self._last_err_log > 10:
                self._last_err_log = time.monotonic()
                log(f"轮询失败 商品 {iid} status={code} {r.get('error', '')[:120]}", tag="monitor")
        try:
            self.on_result(iid, r, sent, recv)
        except Exception as e:
            log(f"处理轮询结果出错: {e!r}", tag="monitor")

    async def _heartbeat(self) -> None:
        last_n, last_t = 0, time.perf_counter()
        while not self.stopped:
            await asyncio.sleep(30 if self.fast else 600)
            st, now = self.stats, time.perf_counter()
            lat = sorted(st["lat"][-500:])
            p50 = statistics.median(lat) if lat else 0
            p90 = lat[int(len(lat) * 0.9) - 1] if len(lat) >= 10 else (lat[-1] if lat else 0)
            rps = (st["n"] - last_n) / (now - last_t)
            log(f"监控心跳：{len(self.targets)} 个商品 {list(self.targets)}，{rps:.1f} 次/秒，延迟 p50={p50:.0f}ms p90={p90:.0f}ms，"
                f"累计 {st['n']} 次，错误 {st['err']}，被限制 {st['limited']}，重建连接 {self.engine.resets} 次，"
                f"状态码 {st['codes']}"
                f"{'，CDN缓存 ' + str(st['cache']) if st['cache'] else ''}", tag="monitor")
            last_n, last_t = st["n"], now
