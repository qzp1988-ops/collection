"""把 Google News 的 JS 跳转链接换成发布方真实地址。

/rss/articles/CBMi... 这类链接打开是 JS 应用，页面里带 data-n-a-sg（签名）和
data-n-a-ts（时间戳），拿它们调 batchexecute 才能换出真实地址。拿不到就返回 None。
"""
import json
import re
import time
from urllib.parse import quote, urlparse

import requests

BATCH = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
DELAY = 3.0

_s = requests.Session()
_s.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
_last = [0.0]


def _wait():
    gap = DELAY - (time.time() - _last[0])
    if gap > 0:
        time.sleep(gap)


def _get(url, **kw):
    _wait()
    try:
        return _s.get(url, timeout=25, **kw)
    finally:
        _last[0] = time.time()


def _post(url, **kw):
    _wait()
    try:
        return _s.post(url, timeout=25, **kw)
    finally:
        _last[0] = time.time()


def resolve(link):
    if "news.google.com" not in urlparse(link).netloc:
        return link
    try:
        html = _get(link).text or ""
        sg = re.search(r'data-n-a-sg="([^"]+)"', html)
        ts = re.search(r'data-n-a-ts="([^"]+)"', html)
        if not (sg and ts):
            return None
        aid = link.split("/articles/")[1].split("?")[0]
        inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,'
                 'null,null,null,null,null,0,1],"X","X",1,[1,1,1],1,1,null,0,0,null,0],'
                 '"' + aid + '",' + ts.group(1) + ',"' + sg.group(1) + '"]')
        body = "f.req=" + quote(json.dumps([[["Fbv4je", inner]]]))
        resp = _post(BATCH, data=body, headers={
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-Same-Domain": "1",
        })
        idx = resp.text.find("garturlres")
        if idx < 0:
            return None
        seg = resp.text[idx:idx + 800].replace("\\/", "/")
        m = re.search(r'https?://[^"\\\]]+', seg)
        if not m:
            return None
        real = m.group(0)
        if "news.google.com" in urlparse(real).netloc:
            return None
        return real
    except Exception:
        return None
