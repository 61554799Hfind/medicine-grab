# -*- coding: utf-8 -*-
r"""
一亩田「产地货源价格」抓取 —— 价格数据线（一亩田站）

数据从哪来
------------------------------------------------------------------
一亩田没有公开的价格接口（api.ymt.io / gw.ymt.com 只对内网开放，实测连接超时），
只有**采购详情页**里带一块「产地货源价格」：
    https://www.ymt.com/purchase/{id}
    __NUXT__ → fetch[...].trend
        today_price_split  {price:"11.13", title:"今日均价", unit:"元/斤"}
        trend_text_split   {action:"平稳|上涨|下跌", up_price, up_percentage}
        price_list         [{tem:11.13, time:"2026-11-25"}, … 近 7 天]
        spec               [{id:0, name:"通货"}]
页面上的「近 30 天 / 近 60 天」是点出来的，服务端只给近 7 天 → **历史只能自己攒**：
每天把近 7 天并进 ymt_hist.json.gz，日子久了曲线自然变长（和中香线一个套路）。

抓哪些商品
------------------------------------------------------------------
求购表里同一个品名会有很多商品 ID。按「出现次数最多的那个 ID」取一个样本页，
一品名一行（省 90% 请求）；商品ID 记在明细里，想换样本改这一个字段就行。

产物
------------------------------------------------------------------
    ymt_price.csv          一品名一行：今日均价/单位/较昨日/近7日区间 …
    ymt_hist.json.gz       {"品名|规格": {"unit":"元/斤","daily":{"2026-11-25":11.13,…}}}

用法
------------------------------------------------------------------
    .venv\Scripts\python.exe ymt_price.py                # 全量（约 700~900 个详情页）
    .venv\Scripts\python.exe ymt_price.py --limit 20     # 只抓 20 个品名（测试）
"""
import argparse
import collections
import csv
import gzip
import json
import os
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import ymt_common as Y

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PURCHASE = os.path.join(BASE_DIR, "ymt_purchase.csv")
CSV_PATH = os.path.join(BASE_DIR, "ymt_price.csv")
HIST_PATH = os.path.join(BASE_DIR, "ymt_hist.json.gz")

HEADER = ["品名", "规格", "今日均价", "单位", "较昨日", "较昨日涨跌", "较昨日幅度",
          "近7日最低", "近7日最高", "近7日均价", "最新日期", "商品ID", "详情链接",
          "历史价格", "更新时间"]
GAP = 0.1
_lock = threading.Lock()
_done = [0]


def load_purchase():
    if not os.path.exists(CSV_PURCHASE):
        raise SystemExit("没找到 %s，先跑 ymt_purchase.py" % CSV_PURCHASE)
    with open(CSV_PURCHASE, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_hist():
    if os.path.exists(HIST_PATH):
        with gzip.open(HIST_PATH, "rt", encoding="utf-8") as f:
            return json.load(f)
    j = HIST_PATH[:-3]
    if os.path.exists(j):
        return json.load(open(j, encoding="utf-8"))
    return {}


def pick_samples(rows):
    """每个品名挑一条求购详情页做样本（取出现次数最多的那一条）

    注意：**必须用求购 ID（详情链接里的数字）**，不能用「商品ID」。
    /purchase/{求购ID} 才是那条求购的页面，里面带该商品的价格块；
    拿商品 ID 去拼，站点会随便回一个别的商品（实测全部显示 0.95 元/斤）。
    """
    cnt = collections.defaultdict(collections.Counter)
    info = {}
    for r in rows:
        name = (r.get("品名") or "").strip()
        url = (r.get("详情链接") or "").strip()
        m = url.rstrip("/").split("/")[-1]
        if not (name and m.isdigit()):
            continue
        cnt[name][m] += 1
        info.setdefault((name, m), r.get("商品ID") or "")
    out = []
    for name, c in cnt.items():
        pid = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        out.append((name, pid, info[(name, pid)], c[pid]))
    out.sort(key=lambda x: x[0])
    return out


def parse_price(html):
    d = Y.nuxt(html)
    trend = Y.find_key(d, "trend")
    detail = Y.find_key(d, "purchaseDetail") or {}
    if not isinstance(trend, dict):
        return None, "无价格模块"
    tps = trend.get("today_price_split") or {}
    tts = trend.get("trend_text_split") or {}
    specs = trend.get("spec") or []
    daily = []
    for p in trend.get("price_list") or []:
        t, v = p.get("time"), p.get("tem")
        if not t or v in (None, ""):
            continue
        try:
            daily.append((str(t)[:10], round(float(v), 2)))
        except (TypeError, ValueError):
            continue
    daily.sort()
    return {
        "name": detail.get("productName") or "",
        "spec": (specs[0].get("name") if specs else "") or "",
        "price": tps.get("price") or "",
        "unit": tps.get("unit") or "",
        "action": tts.get("action") or "",
        "up_price": tts.get("up_price"),
        "up_pct": tts.get("up_percentage") or "",
        "daily": daily,
    }, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只抓前 N 个品名（测试）")
    ap.add_argument("--workers", type=int, default=3)
    a = ap.parse_args()

    t0 = time.time()
    rows = load_purchase()
    samples = pick_samples(rows)
    if a.limit:
        samples = samples[:a.limit]
    Y.log("求购 %d 条 → %d 个品名待取价" % (len(rows), len(samples)))

    hist = load_hist()
    old_n = sum(len(v.get("daily") or {}) for v in hist.values())

    def job(item):
        name, pid, product_id, freq = item
        try:
            html = Y.get("https://www.ymt.com/purchase/%s" % pid, gap=GAP)
            rec, err = parse_price(html)
        except Exception:
            return item, None, traceback.format_exc()[-140:]
        return item, rec, err

    out, bad = [], []
    stamp = time.strftime("%Y-%m-%d %H:%M")
    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        for item, rec, err in ex.map(job, samples):
            name, pid, product_id, freq = item
            with _lock:
                _done[0] += 1
                n = _done[0]
            if n % 100 == 0:
                Y.log("已取 %d/%d，用时 %.0f 秒" % (n, len(samples), time.time() - t0))
            url = "https://www.ymt.com/purchase/%s" % pid
            if not rec:
                bad.append((name, err))
                out.append([name, "", "", "", "", "", "", "", "", "", "", product_id, url, "", stamp])
                continue
            dl = rec["daily"]
            key = "%s|%s" % (name, rec["spec"] or "通货")
            h = hist.setdefault(key, {"unit": rec["unit"], "daily": {}})
            if rec["unit"]:
                h["unit"] = rec["unit"]
            h.setdefault("daily", {})
            for day, price in dl:
                h["daily"][day] = price
            prices = [p for _, p in dl]
            lo = "%.2f" % min(prices) if prices else ""
            hi = "%.2f" % max(prices) if prices else ""
            avg = "%.2f" % (sum(prices) / len(prices)) if prices else ""
            out.append([
                name, rec["spec"], rec["price"], rec["unit"], rec["action"],
                "" if rec["up_price"] in (None, "") else "%s" % rec["up_price"],
                rec["up_pct"], lo, hi, avg, dl[-1][0] if dl else "", product_id, url, "", stamp,
            ])

    if not out:
        raise SystemExit("一个价都没取到，不覆盖旧文件")

    with open(CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(out)
    with gzip.open(HIST_PATH, "wt", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, separators=(",", ":"))

    new_n = sum(len(v.get("daily") or {}) for v in hist.values())
    Y.log("写入 %s：%d 行；有今日均价 %d；历史 %d 个点（昨天 %d，新增 %d）；失败 %d"
          % (os.path.basename(CSV_PATH), len(out),
             sum(1 for r in out if r[2]), new_n, old_n, new_n - old_n, len(bad)))
    for name, err in bad[:8]:
        Y.log("  ⚠️ %s：%s" % (name, (err or "").strip().splitlines()[-1][:100] if err else ""))


if __name__ == "__main__":
    main()
