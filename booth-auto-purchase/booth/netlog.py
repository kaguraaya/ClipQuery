"""浏览器 ↔ 服务器的对话记录（Chrome DevTools 协议的 Network 事件）。

每个请求记录：方法、地址（只保留域名和路径；查询参数只留名字，值全部去掉）、状态码、协议（h2/h3）、
是否复用连接、连接编号、DNS / 建立连接 / TLS / 发出 / 等响应头 / 收完正文 各阶段毫秒数、是否来自缓存、
大小、跳转链，以及几个和速度有关的响应头：
  x-runtime        BOOTH（Rails）服务器自己算的处理时间 → 「等响应头」减去它 ≈ 网络往返
  server-timing    服务器分段计时（有的话）
  cf-cache-status  Cloudflare 缓存命中情况；age 缓存了多久
  cf-ray           末尾是 Cloudflare 机房代码（例如 NRT = 东京），看走的是哪个节点
  alt-svc          服务器是否支持 HTTP/3
不记录：Cookie、请求头、表单内容、令牌、查询参数的值、响应正文。

用法：
    nl = NetLog(ctx); await nl.attach_all()      # 已打开和之后新开的标签页都会自动记录
    nl.start("label")  …  nl.stop()             # 只在需要的时间段保存（避免保活请求刷屏）
    nl.dump(path); nl.summary()                 # 写 JSONL；按域名汇总「哪些可以复用 / 哪些慢」
"""
from __future__ import annotations

import json
import statistics
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

KEEP_RESP_HEADERS = ("content-type", "cache-control", "cf-cache-status", "age", "x-runtime", "server-timing",
                     "content-encoding", "alt-svc", "cf-mitigated", "retry-after", "x-cache", "via")


def clean_url(url: str) -> str:
    """去掉查询参数的值（令牌等），只保留名字；data:/blob: 只留前缀。"""
    if not url or url.startswith(("data:", "blob:")):
        return (url or "")[:16]
    u = urlparse(url)
    q = "&".join(k for k, _ in parse_qsl(u.query, keep_blank_values=True))
    return f"{u.scheme}://{u.netloc}{u.path}" + (f"?{q}" if q else "")


def _ms(a, b):
    if a is None or b is None or a < 0 or b < 0:
        return None
    return round(b - a, 1)


class NetLog:
    def __init__(self, ctx, max_entries: int = 20000):
        self.ctx = ctx
        self.entries: list[dict] = []
        self.live: dict[str, dict] = {}
        self.recording = False
        self.label = ""
        self.max_entries = max_entries
        self.sessions: dict = {}
        self.page_ids: dict = {}
        self.marks: list[dict] = []

    # ------------------------------------------------------------------ 挂载
    async def attach_all(self) -> None:
        for p in list(self.ctx.pages):
            await self.attach(p)
        self.ctx.on("page", lambda p: self._spawn_attach(p))

    def _spawn_attach(self, page) -> None:
        import asyncio
        asyncio.ensure_future(self.attach(page))

    async def attach(self, page) -> None:
        if page in self.sessions:
            return
        try:
            s = await self.ctx.new_cdp_session(page)
            pid = len(self.page_ids) + 1
            self.page_ids[page] = pid
            s.on("Network.requestWillBeSent", lambda e, pid=pid: self._req(e, pid))
            s.on("Network.responseReceived", lambda e: self._resp(e))
            s.on("Network.loadingFinished", lambda e: self._fin(e, None))
            s.on("Network.loadingFailed", lambda e: self._fin(e, e.get("errorText") or "failed"))
            s.on("Network.requestServedFromCache", lambda e: self._cached(e))
            await s.send("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0})
            self.sessions[page] = s
            # 跨站 iframe（比如 reCAPTCHA 生成令牌的 recaptcha.net 框架）在单独的进程里，页面的会话收不到它的请求：
            # iframe 跳到别的网站时单独挂一个会话（只对这种「进程外 iframe」成功，同站 iframe 本来就收得到）
            page.on("framenavigated", lambda fr, pid=pid: self._spawn_frame(fr, pid))
        except Exception:
            pass        # 页面已关闭 / 不支持：不影响主流程

    def _spawn_frame(self, frame, pid: int) -> None:
        import asyncio
        try:
            if frame.parent_frame is None or frame in self.sessions:
                return
        except Exception:
            return
        asyncio.ensure_future(self._attach_frame(frame, pid))

    async def _attach_frame(self, frame, pid: int) -> None:
        if frame in self.sessions:
            return
        try:
            s = await self.ctx.new_cdp_session(frame)
        except Exception:
            return          # 不是进程外 iframe（同进程的请求页面会话已经能收到）
        self.sessions[frame] = s
        try:
            s.on("Network.requestWillBeSent", lambda e: self._req(e, pid, frame=True))
            s.on("Network.responseReceived", lambda e: self._resp(e))
            s.on("Network.loadingFinished", lambda e: self._fin(e, None))
            s.on("Network.loadingFailed", lambda e: self._fin(e, e.get("errorText") or "failed"))
            s.on("Network.requestServedFromCache", lambda e: self._cached(e))
            await s.send("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0})
        except Exception:
            pass

    # ------------------------------------------------------------------ 记录开关
    def start(self, label: str = "") -> None:
        """可以嵌套（几个店铺同时下单）：最后一个 stop 之后才停止记录。"""
        self.active = getattr(self, "active", 0) + 1
        self.recording, self.label = True, label
        self.mark(f"开始记录 {label}")

    def stop(self, label: str = "") -> None:
        self.mark(f"停止记录 {label or self.label}")
        self.active = max(0, getattr(self, "active", 1) - 1)
        self.recording = self.active > 0

    def mark(self, what: str) -> None:
        self.marks.append({"wall": time.time(), "mark": what})

    # ------------------------------------------------------------------ 事件
    def _req(self, e: dict, pid: int, frame: bool = False) -> None:
        if not self.recording:
            return
        rid = e.get("requestId")
        r = e.get("request") or {}
        prev = self.live.get(rid)
        if prev is not None and e.get("redirectResponse"):
            # 同一个 requestId 的跳转：上一跳结束
            self._apply_resp(prev, e["redirectResponse"])
            prev["redirect_to"] = clean_url(r.get("url", ""))
            prev["end_wall"] = e.get("wallTime")
            self._close(rid, prev)
            hops = prev.get("hop", 0) + 1
        else:
            hops = 0
        ent = {"label": self.label, "page": pid, "id": rid, "hop": hops, "method": r.get("method"),
               "url": clean_url(r.get("url", "")), "type": e.get("type"),
               "initiator": (e.get("initiator") or {}).get("type"), "wall": e.get("wallTime"),
               "ts": e.get("timestamp")}
        if frame:
            ent["oopif"] = True          # 来自跨站 iframe（如 reCAPTCHA 框架）
        self.live[rid] = ent

    def _apply_resp(self, ent: dict, resp: dict) -> None:
        h = {k.lower(): v for k, v in (resp.get("headers") or {}).items()}
        tm = resp.get("timing") or {}
        ent["status"] = resp.get("status")
        ent["proto"] = resp.get("protocol")
        ent["reused"] = resp.get("connectionReused")
        ent["conn"] = resp.get("connectionId")
        ent["ip"] = resp.get("remoteIPAddress")
        ent["from_cache"] = bool(resp.get("fromDiskCache") or resp.get("fromPrefetchCache")
                                 or resp.get("fromServiceWorker") or ent.get("from_cache"))
        ent["hdr"] = {k: (clean_url(v) if k == "location" else v[:120]) for k, v in h.items()
                      if k in KEEP_RESP_HEADERS or k == "location"}
        ray = h.get("cf-ray") or ""
        if "-" in ray:
            ent["colo"] = ray.rsplit("-", 1)[-1]
        if tm:
            ent["t"] = {"dns": _ms(tm.get("dnsStart"), tm.get("dnsEnd")),
                        "connect": _ms(tm.get("connectStart"), tm.get("connectEnd")),
                        "tls": _ms(tm.get("sslStart"), tm.get("sslEnd")),
                        "before_send": _ms(0, tm.get("sendStart")) if tm.get("sendStart", -1) >= 0 else None,
                        "send": _ms(tm.get("sendStart"), tm.get("sendEnd")),
                        "wait": _ms(tm.get("sendEnd"), tm.get("receiveHeadersEnd"))}
            ent["req_time"] = tm.get("requestTime")
            if tm.get("requestTime") is not None and tm.get("receiveHeadersEnd", -1) >= 0:
                ent["head_ts"] = tm["requestTime"] + tm["receiveHeadersEnd"] / 1000
        try:
            if h.get("x-runtime"):
                ent["server_ms"] = round(float(h["x-runtime"]) * 1000, 1)
        except ValueError:
            pass

    def _resp(self, e: dict) -> None:
        ent = self.live.get(e.get("requestId"))
        if ent is not None:
            self._apply_resp(ent, e.get("response") or {})
            ent["resp_ts"] = e.get("timestamp")

    def _cached(self, e: dict) -> None:
        ent = self.live.get(e.get("requestId"))
        if ent is not None:
            ent["from_cache"] = True

    def _fin(self, e: dict, err: str | None) -> None:
        rid = e.get("requestId")
        ent = self.live.get(rid)
        if ent is None:
            return
        if err:
            ent["error"] = err
            if e.get("canceled"):
                ent["canceled"] = True
        ent["bytes"] = e.get("encodedDataLength")
        if ent.get("ts") is not None and e.get("timestamp") is not None:
            ent["total_ms"] = round((e["timestamp"] - ent["ts"]) * 1000, 1)
            h0 = ent.get("head_ts") or ent.get("resp_ts")
            if h0 is not None:
                ent["body_ms"] = round(max(0.0, e["timestamp"] - h0) * 1000, 1)
        self._close(rid, ent)

    def _close(self, rid: str, ent: dict) -> None:
        self.live.pop(rid, None)
        if len(self.entries) < self.max_entries:
            self.entries.append(ent)

    # ------------------------------------------------------------------ 输出
    def dump(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            for m in self.marks:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
            for e in sorted(self.entries, key=lambda x: x.get("wall") or 0):
                f.write(json.dumps(e, ensure_ascii=False, default=str) + "\n")
        return path

    def summary(self, entries: list[dict] | None = None) -> list[str]:
        """按域名汇总：请求数、新建连接（握手花了多少）、缓存命中、服务器处理时间（x-runtime）、最慢的请求。"""
        es = entries if entries is not None else self.entries
        hosts: dict[str, list[dict]] = {}
        for e in es:
            hosts.setdefault(urlparse(e.get("url", "")).netloc or "?", []).append(e)
        lines = []
        for h, xs in sorted(hosts.items(), key=lambda kv: -len(kv[1])):
            new = [e for e in xs if e.get("reused") is False and not e.get("from_cache")]
            hs = [e["t"]["connect"] for e in new if (e.get("t") or {}).get("connect")]
            cache = sum(1 for e in xs if e.get("from_cache"))
            srv = [e["server_ms"] for e in xs if e.get("server_ms") is not None]
            waits = [e["t"]["wait"] for e in xs if (e.get("t") or {}).get("wait") is not None and not e.get("from_cache")]
            protos = sorted({str(e.get("proto")) for e in xs if e.get("proto")})
            colos = sorted({e["colo"] for e in xs if e.get("colo")})
            errs = sum(1 for e in xs if e.get("error") and not e.get("canceled"))
            kb = sum(e.get("bytes") or 0 for e in xs) / 1024
            line = (f"{h:34} 请求 {len(xs):3}  新建连接 {len(new)}"
                    + (f"（握手中位 {statistics.median(hs):.0f}ms）" if hs else "")
                    + f"  缓存 {cache}  {kb:.0f}KB  协议 {protos}"
                    + (f"  等响应头中位 {statistics.median(waits):.0f}ms" if waits else "")
                    + (f"  服务器处理中位 {statistics.median(srv):.0f}ms" if srv else "")
                    + (f"  机房 {colos}" if colos else "") + (f"  失败 {errs}" if errs else ""))
            lines.append(line)
        slow = sorted((e for e in es if e.get("total_ms") is not None and not e.get("from_cache")),
                      key=lambda e: -e["total_ms"])[:8]
        if slow:
            lines.append("最慢的请求：")
            for e in slow:
                t = e.get("t") or {}
                lines.append(f"  {e['total_ms']:7.0f}ms  {e.get('method')} {e.get('status')} {e.get('url', '')[:90]}"
                             f"  [握手 {t.get('connect')} 等响应头 {t.get('wait')} 正文 {e.get('body_ms')}"
                             f"{' 服务器 ' + str(e['server_ms']) if e.get('server_ms') is not None else ''}]")
        return lines

    def between(self, w0: float, w1: float) -> list[dict]:
        return [e for e in self.entries if e.get("wall") and w0 <= e["wall"] <= w1]
