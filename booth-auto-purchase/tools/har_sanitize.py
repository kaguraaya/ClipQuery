"""HAR 脱敏：分享抓包前先跑一遍。

    python tools/har_sanitize.py input.har -o input.clean.har

处理内容：
- 删除与 BOOTH/pixiv/支付无关的第三方请求（统计、广告、其它网站）
- Cookie / Set-Cookie / Authorization / CSRF 头 → <REDACTED>
- 表单中的密码、账号、CSRF、reCAPTCHA、地址、姓名、电话 → <REDACTED>
- URL 里的 token/code/state 等参数 → <REDACTED>
- 先从表单里收集姓名/地址/电话等真实值，再在整个文件（包括响应 HTML）里全局替换
- 邮箱、疑似卡号、JWT 全局替换
关键链路（URL、方法、字段名、状态码、跳转）全部保留。
"""
from __future__ import annotations

import argparse
import json
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

KEEP_HOST = re.compile(r"(booth\.pm|pixiv\.net|paypal\.com|challenges\.cloudflare\.com)$")
SENSITIVE_HEADERS = {"cookie", "set-cookie", "authorization", "x-csrf-token", "x-xsrf-token"}
SENSITIVE_FIELD = re.compile(
    r"(password|login_id|authenticity_token|csrf|recaptcha|token|shipping_address|econtext|"
    r"name\]|phone|zip|address|email|card|cvc|cvv|expir|jwt|cres|threeDS)", re.I)
URL_PARAM = re.compile(r"^(token|code|state|cart_id|ba_token|paymentId|PayerID|_gl|sid|session)$", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
JWT = re.compile(r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}")
R = "<REDACTED>"


def clean_url(u: str) -> str:
    p = urlparse(u)
    q = [(k, R if URL_PARAM.match(k) or SENSITIVE_FIELD.search(k) else v)
         for k, v in parse_qsl(p.query, keep_blank_values=True)]
    return urlunparse(p._replace(query=urlencode(q, safe="<>[]")))


def collect_values(entries) -> set[str]:
    vals = set()
    for e in entries:
        pd = (e["request"].get("postData") or {}).get("text") or ""
        try:
            pairs = parse_qsl(pd, keep_blank_values=True)
        except Exception:
            pairs = []
        for k, v in pairs:
            if re.search(r"password|login_id|shipping_address\[(name|zip_code|address1|address2|phone_number)\]|"
                         r"econtext\[", k) and len(v) >= 3:
                vals.add(v)
    return vals


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("har")
    ap.add_argument("-o", "--out")
    ap.add_argument("--keep-bodies", action="store_true", help="保留响应正文（仍做全局替换）")
    a = ap.parse_args()
    h = json.load(open(a.har, encoding="utf-8"))
    entries = h["log"]["entries"]
    secrets = collect_values(entries)
    kept = []
    for e in entries:
        req, res = e["request"], e["response"]
        host = urlparse(req["url"]).netloc
        if not KEEP_HOST.search(host):
            continue
        rtype = e.get("_resourceType", "")
        if rtype in ("image", "font", "stylesheet", "media", "script"):
            continue
        req["url"] = clean_url(req["url"])
        req["queryString"] = []
        req["cookies"] = [{"name": c["name"], "value": R} for c in req.get("cookies", [])]
        res["cookies"] = [{"name": c["name"], "value": R} for c in res.get("cookies", [])]
        for part in (req, res):
            for hd in part.get("headers", []):
                if hd["name"].lower() in SENSITIVE_HEADERS:
                    hd["value"] = R
                elif hd["name"].lower() == "location":
                    hd["value"] = clean_url(hd["value"])
        pd = req.get("postData")
        if pd:
            t = pd.get("text") or ""
            if "=" in t and not t.lstrip().startswith(("{", "[")):
                pairs = parse_qsl(t, keep_blank_values=True)
                pd["text"] = urlencode([(k, R if SENSITIVE_FIELD.search(k) or len(v) > 200 else v)
                                        for k, v in pairs], safe="<>[]")
            elif len(t) > 300:
                pd["text"] = t[:300] + "...<TRUNCATED>"
            pd.pop("params", None)
        content = res.get("content", {})
        if not a.keep_bodies and "booth.pm" not in host:
            content.pop("text", None)
        kept.append(e)
    h["log"]["entries"] = kept
    s = json.dumps(h, ensure_ascii=False)
    for v in sorted(secrets, key=len, reverse=True):
        s = s.replace(json.dumps(v, ensure_ascii=False)[1:-1], R)
    s = EMAIL.sub(R, s)
    s = JWT.sub(R, s)
    s = CARD.sub(lambda m: R if len(re.sub(r"\D", "", m.group(0))) >= 13 else m.group(0), s)
    out = a.out or re.sub(r"\.har$", "", a.har) + ".clean.har"
    open(out, "w", encoding="utf-8").write(s)
    print(f"保留 {len(kept)}/{len(entries)} 条请求，全局替换 {len(secrets)} 个个人信息值 → {out}")


if __name__ == "__main__":
    main()
