"""测试用的本地代理：让测试浏览器发出的每一个请求都留在本机，永远不会连到真实网站。

为什么需要：Playwright 的 ctx.route 拦截到请求、用 route.fulfill 回一个 302 时，浏览器跟随跳转发出的下一个
**页面导航**请求不会再经过 route（实测：跳到 https://booth.pm/landed 直接去了真实的 BOOTH，拿到真实的 404 页）。
以前 mock 里「提交订单 → 302 到 coban / pixiv 支付页」「跳到 /users/sign_in」这些跳转，浏览器其实打开的是真实网站
（带着假的 token），测试只是碰巧靠网址判断通过。

做法：测试浏览器的代理指向这里。被 route 拦下的请求根本不会走到代理；漏出来的（跳转后的导航）由这里接住：
CONNECT 隧道里用自签证书解开 HTTPS（浏览器启动时加 --ignore-certificate-errors，只用于测试浏览器），
把请求交给同一个 MockBooth.handle 处理。没有设置 handler 时一律回 404（不会去真实网站）。
"""
from __future__ import annotations

import asyncio
import ssl
import subprocess
import tempfile
from pathlib import Path

_CERT: tuple[str, str] | None = None


def _cert() -> tuple[str, str]:
    global _CERT
    if _CERT is None:
        d = Path(tempfile.mkdtemp(prefix="mockproxy-"))
        crt, key = d / "c.pem", d / "k.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=mock",
                        "-days", "2", "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
        _CERT = (str(crt), str(key))
    return _CERT


class _Req:
    def __init__(self, url: str, method: str, body: bytes):
        self.url, self.method = url, method
        self.post_data = body.decode("utf-8", "replace") if body else None

    def is_navigation_request(self) -> bool:
        return True


class _Route:
    def __init__(self, req):
        self.request = req
        self.status, self.headers, self.body, self.aborted = 404, {}, b"", False

    async def fulfill(self, status=200, headers=None, content_type=None, body=""):
        self.status = status
        self.headers = dict(headers or {})
        if content_type:
            self.headers["content-type"] = content_type
        self.body = body.encode() if isinstance(body, str) else (body or b"")

    async def abort(self, *_):
        self.aborted = True

    async def continue_(self, *_, **__):
        self.status, self.body = 404, b"mock proxy: no real network"


class MockProxy:
    def __init__(self):
        self.handler = None           # async (route, request) -> None，和 ctx.route 的处理函数一样
        self.seen: list[str] = []     # 漏到代理这里的请求（= 302 之后的导航）
        self.server = None
        self.port = 0

    async def start(self) -> "MockProxy":
        crt, key = _cert()
        self.ssl = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        self.ssl.load_cert_chain(crt, key)
        self.server = await asyncio.start_server(self._conn, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    @property
    def launch_kw(self) -> dict:
        return {"proxy": {"server": f"http://127.0.0.1:{self.port}"}, "args": ["--ignore-certificate-errors"]}

    async def stop(self):
        if self.server:
            self.server.close()

    async def _read_req(self, reader):
        line = await reader.readline()
        if not line:
            return None
        parts = line.decode("latin-1").split()
        if len(parts) < 2:
            return None
        hdrs = {}
        while True:
            h = await reader.readline()
            if h in (b"\r\n", b"\n", b""):
                break
            k, _, v = h.decode("latin-1").partition(":")
            hdrs[k.strip().lower()] = v.strip()
        n = int(hdrs.get("content-length") or 0)
        body = await reader.readexactly(n) if n else b""
        return parts[0], parts[1], hdrs, body

    async def _conn(self, reader, writer):
        try:
            r = await self._read_req(reader)
            if r is None:
                return
            method, target, hdrs, body = r
            if method == "CONNECT":
                host = target.split(":")[0]
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await writer.start_tls(self.ssl)
                while True:
                    r = await self._read_req(reader)
                    if r is None:
                        break
                    m, path, h2, b2 = r
                    keep = await self._serve(writer, m, f"https://{h2.get('host', host)}{path}", b2)
                    if not keep:
                        break
            else:
                await self._serve(writer, method, target, body)
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _serve(self, writer, method, url, body) -> bool:
        self.seen.append(f"{method} {url.split('?')[0]}")
        req = _Req(url, method, body)
        route = _Route(req)
        if self.handler:
            await self.handler(route, req)
        if route.aborted:
            return False
        reason = {200: "OK", 302: "Found", 303: "See Other", 403: "Forbidden", 404: "Not Found",
                  500: "Internal Server Error"}.get(route.status, "X")
        head = [f"HTTP/1.1 {route.status} {reason}"]
        for k, v in route.headers.items():
            if k.lower() not in ("content-length", "connection"):
                head.append(f"{k}: {v}")
        head += [f"Content-Length: {len(route.body)}", "Connection: keep-alive", "", ""]
        writer.write("\r\n".join(head).encode("latin-1", "replace") + route.body)
        await writer.drain()
        return True
