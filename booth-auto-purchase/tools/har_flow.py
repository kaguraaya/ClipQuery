"""把 HAR 打印成按时间排序的关键请求链路（过滤静态资源和第三方统计）。

    python tools/har_flow.py input.har
"""
import json
import re
import sys
from urllib.parse import urlparse

STATIC = re.compile(r"\.(js|css|png|jpe?g|gif|svg|webp|woff2?|ico|mp4)(\?|$)")
KEEP = re.compile(r"(booth\.pm|pixiv\.net|paypal\.com|cloudflare\.com)$")
NOISE = re.compile(r"wish_list|recommend|related_|notifications|banners|unread|_next/image|analytics|/csplog/|/api/log")

h = json.load(open(sys.argv[1], encoding="utf-8"))
for e in h["log"]["entries"]:
    r = e["request"]
    p = urlparse(r["url"])
    if not KEEP.search(p.netloc) or STATIC.search(p.path) or NOISE.search(r["url"]):
        continue
    if e.get("_resourceType") in ("image", "stylesheet", "script", "font", "media"):
        continue
    loc = next((x["value"] for x in e["response"]["headers"] if x["name"].lower() == "location"), "")
    body = ""
    if r.get("postData"):
        body = " BODY[" + re.sub(r"\s+", " ", r["postData"].get("text", "") or "")[:140] + "]"
    print(f"{e['startedDateTime'][11:23]} {int(e['time']):5d}ms {r['method']:6} {e['response']['status']} "
          f"{p.netloc}{p.path[:80]}{' -> ' + loc[:70] if loc else ''}{body}")
