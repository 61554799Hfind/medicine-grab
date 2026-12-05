# -*- coding: utf-8 -*-
r"""
一亩田（ymt.com）公共件：过阿里云 WAF + 读页面里的 __NUXT__ / __uniSSR 数据

为什么不能“直接 requests”
------------------------------------------------------------------
www.ymt.com 前面挂着阿里云 WAF，裸请求只回一段 17KB 的挑战页：
    var arg1='XXXXXXXX...';  + 一大坨混淆 JS
浏览器跑完这段 JS 会算出 cookie `acw_sc__v2` 再刷新一次。这里用纯 Python 复现：

    unsbox(arg1) = arg1 按固定置换表 SBOX 重排（取 arg1[i-1]）
    acw_sc__v2   = 每 2 位十六进制与固定串 XOR

    SBOX = [0xf,0x23,0x1d,0x18,0x21,0x10,0x1,0x26,0xa,0x9,0x13,0x1f,0x28,0x1b,
            0x16,0x17,0x19,0xd,0x6,0xb,0x27,0x12,0x14,0x8,0xe,0x15,0x20,0x1a,
            0x2,0x1e,0x7,0x4,0x11,0x5,0x3,0x1c,0x22,0x25,0xc,0x24]
    KEY  = "3000176000856006061501533003690027800375"

（用博客上的样例自检过：arg1=274E1264… → 664c59426b8a81e8e837ca070833106ec6c19310）

为什么用 node 求值 __NUXT__
------------------------------------------------------------------
页面把 SSR 数据压成 `window.__NUXT__=(function(a,b,c,…){…}(v1,v2,…))`，标识符全被
换成位置参数别名，纯正则拆不出来。与其硬套别名表，不如让 node 真跑一遍这段表达式
（它就是个 IIFE，不需要 DOM）。node 在 GitHub 的 ubuntu runner 上是自带的。

隐私：列表页 HTML 上的采购商名是打码的（「包*其」），但 __NUXT__ 里是**未打码**的
真名，两者取真名（这是页面自己下发的数据，不是我们猜的）。
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

import requests
from urllib3.exceptions import InsecureRequestWarning

requests.packages.urllib3.disable_warnings(InsecureRequestWarning)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NODE_HELP = os.path.join(BASE_DIR, "_nuxt_eval.js")

SBOX = [0xf, 0x23, 0x1d, 0x18, 0x21, 0x10, 0x1, 0x26, 0xa, 0x9, 0x13, 0x1f, 0x28, 0x1b,
        0x16, 0x17, 0x19, 0xd, 0x6, 0xb, 0x27, 0x12, 0x14, 0x8, 0xe, 0x15, 0x20, 0x1a,
        0x2, 0x1e, 0x7, 0x4, 0x11, 0x5, 0x3, 0x1c, 0x22, 0x25, 0xc, 0x24]
XOR_KEY = "3000176000856006061501533003690027800375"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0")
_tl = threading.local()


def log(msg=""):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def acw_sc_v2(arg1):
    """arg1（40 位 hex）→ acw_sc__v2 的值（40 位 hex）"""
    uns = "".join(arg1[i - 1] for i in SBOX)
    return "".join("%02x" % (int(uns[i:i + 2], 16) ^ int(XOR_KEY[i:i + 2], 16))
                   for i in range(0, len(uns) - 1, 2))


def session():
    s = requests.Session()
    s.trust_env = False          # 用户开 VPN 时国内站会超时
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    return s


def get_session():
    s = getattr(_tl, "s", None)
    if s is None:
        s = _tl.s = session()
    return s


def get(url, tries=3, timeout=40, gap=0.0):
    """取页面，自动过 WAF；返回 HTML 文本（失败抛异常）"""
    s = get_session()
    last = ""
    for i in range(tries):
        try:
            if gap:
                time.sleep(gap)
            r = s.get(url, timeout=timeout, verify=False)
            if "acw_sc__v2" not in s.cookies or "arg1" in r.text[:4000]:
                m = re.search(r"arg1\s*=\s*'([0-9A-Fa-f]{40})'", r.text)
                if m:
                    s.cookies.set("acw_sc__v2", acw_sc_v2(m.group(1)), domain=".ymt.com")
                    r = s.get(url, timeout=timeout, verify=False)
            if r.status_code == 200 and "__NUXT__" in r.text or "__uniSSR" in r.text:
                return r.text
            last = "HTTP %s len=%d" % (r.status_code, len(r.text))
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
        time.sleep(2 + i * 3)
    raise RuntimeError("取不到 %s（%s）" % (url, last))


def node_bin():
    p = os.environ.get("NODE_BIN")
    if p and os.path.exists(p):
        return p
    p = shutil.which("node")
    if p:
        return p
    for cand in [r"C:\Users\z'y'p\.workbuddy\binaries\node\versions\22.22.2-3\node.exe",
                 r"D:\rj\node.exe",
                 r"C:\Program Files\nodejs\node.exe"]:
        if os.path.exists(cand):
            return cand
    raise RuntimeError("找不到 node，可设环境变量 NODE_BIN 指定路径")


def expr_of(html):
    m = re.search(r"window\.__NUXT__\s*=\s*(.*?)</script>", html, re.S)
    return m.group(1).strip() if m else ""


def nuxt(html):
    """页面 __NUXT__ → dict（node 求值）"""
    expr = expr_of(html)
    if not expr:
        return {}
    fd, path = tempfile.mkstemp(suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(expr)
        r = subprocess.run([node_bin(), NODE_HELP, path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
        if r.returncode != 0:
            raise RuntimeError("node 求值失败：%s" % (r.stderr or "")[:200])
        return json.loads(r.stdout)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def find_key(obj, key, depth=0):
    """在嵌套结构里找第一个同名 key 的值"""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = find_key(v, key, depth + 1)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj[:3]:
            r = find_key(v, key, depth + 1)
            if r is not None:
                return r
    return None


def check(verbose=True):
    """自检 + 连通性：跑一次列表页，报告条数与字段"""
    h = get("https://www.ymt.com/purchase-69")
    d = nuxt(h)
    pl = find_key(d, "purchaseList") or []
    if verbose:
        log("自检：__NUXT__ 求值 ok，列表 %d 条" % len(pl))
        if pl:
            log("首条字段：%s" % sorted(pl[0].keys()))
            log("首条：%s" % json.dumps(pl[0], ensure_ascii=False))
    return len(pl)


if __name__ == "__main__":
    check()
