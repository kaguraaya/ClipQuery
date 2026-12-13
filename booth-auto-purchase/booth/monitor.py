"""高频监控（HTTP 长连接，不依赖浏览器页面，不会因为页面卡顿/白屏而漏检）。

- 每个商品一个调度循环，按固定节拍发请求，**不等上一次返回**（同一条 HTTP/2 连接上多路复用），
  在途请求数有上限；多个商品的节拍错开，整体请求均匀分布。
- 节拍 = max(配置的 interval, 商品数 / max_rps)，保证总频率不超过 max_rps。
- 两条独立连接轮流发请求：网络丢包/节点断流时一条连接上的 HTTP/2 请求会一起卡住，另一条照常工作；
  超时/网络错误的那条立即单独重建（不等连续 3 次）。
- 遇到 429 / 403 / Cloudflare 拦截：自动把间隔加倍并保持 60 秒（尊重限流），同时报警。
  503/5xx（开售瞬间服务器繁忙）不算限流，照常轮询。404 = 商品未公开/已删除，继续等待。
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
        self.paused: set[int] = set()              # 正在购买的商品：暂停轮询，额度让给其它商品
        self._limited_at = 0.0
        self.pause_until = 0.0                     # 服务器用 Retry-After 要求等待：到这个时刻前不发轮询
        self.retry_after_cap = 10.0                # 最多遵从多少秒（开售窗口里停太久等于放弃）
        self._backups: list[float] = []            # 最近 1 秒内的补发时刻（补发也受总请求预算限制）
        self.fast = False
        self.rps_override: float | None = None     # 第 21 轮：卖完后降频（None = 用 max_rps）
        self.backoff_until = 0.0
        self.backoff_factor = 1.0
        self.inflight: dict[tuple[int, int], int] = {}    # (商品, 连接) → 在途请求数
        self.seq = 0
        self.lane_stats = [{"n": 0, "err": 0, "reset": 0}, {"n": 0, "err": 0, "reset": 0}]
        self.net_errs: list[tuple[float, int, str]] = []   # (本机时间, 连接, 错误)：运行结束时单独汇总
        self._lane_reset_at = [0.0, 0.0]
        self._seen_404: set[int] = set()
        self.stats = {"n": 0, "err": 0, "limited": 0, "lat": [], "codes": {}, "cache": {}}
        self.tasks: list[asyncio.Task] = []
        self.reqs: set[asyncio.Task] = set()      # 在途请求（保留引用，防止被回收）
        self.stopped = False
        self._last_err_log = 0.0
        self.consec_net_err = 0
        self._resetting = False

    # 当前每个商品的请求间隔
    def interval(self) -> float:
        n = max(1, len([i for i in self.targets if i not in self.paused]))
        base = max(self.base_interval, n / (self.rps_override or self.max_rps)) if self.fast else self.idle_interval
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

    def pause(self, ids) -> None:
        self.paused |= set(ids)

    def resume(self, ids) -> None:
        self.paused -= set(ids)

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
            if iid in self.paused:
                nxt = time.perf_counter() + 0.05
                continue
            if time.monotonic() < self.pause_until:      # 遵从 Retry-After
                nxt = time.perf_counter() + min(0.25, self.pause_until - time.monotonic())
                continue
            lane = self.seq % 2
            self.seq += 1
            if self.inflight.get((iid, lane), 0) >= self.max_inflight:
                lane = 1 - lane          # 这条连接上积压了（可能卡住），用另一条
            if self.inflight.get((iid, lane), 0) < self.max_inflight:
                self.inflight[(iid, lane)] = self.inflight.get((iid, lane), 0) + 1
                self._spawn(self._one(iid, lane))
            iv = self.interval()
            nxt += iv * random.uniform(0.9, 1.1)
            if nxt < time.perf_counter() - iv:     # 落后太多（比如电脑休眠过）就不追了
                nxt = time.perf_counter()

    async def _reset_lane(self, lane: int, why: str) -> None:
        now = time.monotonic()
        if now - self._lane_reset_at[lane] < 2.0:      # 刚重建过，不要反复重建
            return
        self._lane_reset_at[lane] = now
        self.lane_stats[lane]["reset"] += 1
        log(f"连接 {lane + 1} 网络错误（{why[:60]}）→ 单独重建这条连接，另一条继续轮询", tag="monitor")
        await self.engine.reset(lane)

    def _backup_ok(self, iid: int, lane: int) -> bool:
        now = time.perf_counter()
        self._backups = [t for t in self._backups if now - t < 1.0]
        if len(self._backups) >= max(1, int(self.max_rps / 4)) or self.inflight.get((iid, lane), 0) >= self.max_inflight:
            return False
        self._backups.append(now)
        return True

    async def _one(self, iid: int, lane: int = 0) -> None:
        sent = time.perf_counter()
        try:
            r = await self.engine.item(iid, self.targets.get(iid), timeout=self.timeout, lane=lane)
            if r.get("status") == 0:
                self.lane_stats[lane]["err"] += 1
                if len(self.net_errs) < 5000:
                    self.net_errs.append((time.time(), lane, (r.get("error") or "")[:40]))
                self._spawn(self._reset_lane(lane, r.get("error", "")))
                # 立即在另一条连接上补发一次（不必等下一个节拍）。补发也计入在途上限和总请求预算：
                # 服务器越慢越不该堆积请求
                if self._backup_ok(iid, 1 - lane):
                    self.inflight[(iid, 1 - lane)] = self.inflight.get((iid, 1 - lane), 0) + 1
                    try:
                        r2 = await self.engine.item(iid, self.targets.get(iid), timeout=self.timeout, lane=1 - lane)
                    finally:
                        self.inflight[(iid, 1 - lane)] = max(0, self.inflight.get((iid, 1 - lane), 1) - 1)
                    if r2.get("status"):
                        r = r2
            elif r.get("status") not in (200, 403, 404, 429) and not r.get("cf") and self.targets.get(iid):
                # 店铺子域名 5xx 时用 booth.pm 再试一次（被限流时不重试，免得加重）
                if self._backup_ok(iid, 1 - lane):
                    self.inflight[(iid, 1 - lane)] = self.inflight.get((iid, 1 - lane), 0) + 1   # 同样计入在途上限
                    try:
                        r2 = await self.engine.item(iid, None, timeout=self.timeout, lane=1 - lane)
                    finally:
                        self.inflight[(iid, 1 - lane)] = max(0, self.inflight.get((iid, 1 - lane), 1) - 1)
                    if r2.get("status") == 200:
                        r = r2
        except Exception as e:
            r = {"status": 0, "error": repr(e)}
        finally:
            self.inflight[(iid, lane)] = max(0, self.inflight.get((iid, lane), 1) - 1)
        recv = time.perf_counter()
        st = self.stats
        st["n"] += 1
        self.lane_stats[lane]["n"] += 1
        code = r.get("status")
        st["codes"][code] = st["codes"].get(code, 0) + 1
        if r.get("cache"):
            st["cache"][r["cache"]] = st["cache"].get(r["cache"], 0) + 1
        if code == 0:
            self.consec_net_err += 1
            if self.consec_net_err >= 6 and not self._resetting:   # 两条连接都在出错：整体重建
                self._resetting = True
                log(f"两条连接连续 {self.consec_net_err} 次网络错误（{r.get('error', '')[:60]}）→ 全部重建；"
                    f"请检查网络/代理节点", tag="monitor")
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
            if code == 404:
                if iid not in self._seen_404:
                    self._seen_404.add(iid)
                    log(f"商品 {iid} 返回 404（还没公开/已删除/链接填错）→ 继续监控，公开后立即处理", tag="monitor")
            elif code in (403, 429) or r.get("cf"):
                st["limited"] += 1
                now = time.monotonic()
                if now - self._limited_at > 1.0:     # 同一波并发里的多个 429 只算一次，不叠加放大
                    self._limited_at = now
                    if code == 429 and not r.get("cf"):   # 单纯限流：遵从 Retry-After，之后温和放慢 1.5 倍 20 秒
                        ra = _retry_after(r.get("retry_after"))
                        if ra:
                            self.pause_until = now + min(ra, self.retry_after_cap)
                        self.backoff_factor = min(4.0, self.backoff_factor * 1.5)
                        self.backoff_until = now + 20 + (ra or 0)
                    else:                                 # Cloudflare 拦截 / 403：放慢 2 倍、60 秒
                        self.backoff_factor = min(8.0, self.backoff_factor * 2)
                        self.backoff_until = now + 60
                    log(f"⚠ 轮询被限制 status={code} cf={r.get('cf')}：间隔临时放大到 {self.interval():.2f}s"
                        f"（{self.backoff_until - now:.0f} 秒）。经常出现请调低 polling.max_rps", tag="monitor")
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
                f"累计 {st['n']} 次，错误 {st['err']}，被限制 {st['limited']}，重建连接 {self.engine.resets} 次"
                f"（连接1 {self.lane_stats[0]}，连接2 {self.lane_stats[1]}），"
                f"状态码 {st['codes']}"
                f"{'，CDN缓存 ' + str(st['cache']) if st['cache'] else ''}", tag="monitor")
            last_n, last_t = st["n"], now


def _retry_after(v) -> float:
    """Retry-After 头：秒数，或 HTTP 日期（日期形式忽略，按普通 429 处理）。"""
    try:
        return max(0.0, float(v))
    except (TypeError, ValueError):
        return 0.0


def stall_summary(errs: list[tuple[float, int, str]], gap: float = 3.0) -> dict:
    """把轮询的网络错误（超时等）按时间聚成「卡顿」：相邻错误间隔 < gap 秒算同一次。
    一次卡顿里两条连接都出错 = 本机代理 / 线路整体卡住（两条连接是各自独立的 TCP 连接）；只有一条 = 那条连接自己的问题。"""
    errs = sorted(errs)
    groups: list[list] = []
    for e in errs:
        if groups and e[0] - groups[-1][-1][0] < gap:
            groups[-1].append(e)
        else:
            groups.append([e])
    both = [g for g in groups if len({x[1] for x in g}) >= 2]
    kinds: dict = {}
    for e in errs:
        k = e[2].split("(")[0] or "?"
        kinds[k] = kinds.get(k, 0) + 1
    return {"errors": len(errs), "stalls": len(groups), "both_lanes": len(both), "kinds": kinds,
            "longest_s": round(max((g[-1][0] - g[0][0] for g in groups), default=0.0), 1),
            "times": [g[0][0] for g in groups]}

