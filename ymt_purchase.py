# -*- coding: utf-8 -*-
r"""
一亩田「中药材求购」抓取 —— 供应商/采购商数据线（一亩田站）

站点：https://www.ymt.com/purchase-69（中药材求购，class 69）
    · 页面 head 写「为您找到12040条」，**但那是虚数**：列表翻到第 76 页就到底了，
      实测全站只有 **745~754 条**（2026-12-05 验：pn76 剩 4 条，pn77 空，
      pn≥80 一律回同一条占位记录 id=11138899）→ 脚本把该 id 当哨兵剔除并停止。
      老板要给「为什么只有七百多条」的说法，就用这句：站点自己限制了翻页深度。
    · 前面有阿里云 WAF，绕法见 ymt_common.py

能拿到什么（都是页面 __NUXT__ 自己下发的字段）
------------------------------------------------------------------
    productName 品名 / volume 采购量 / location 收货地（省市）/ address 详细地址
    displayName 采购商（HTML 上打码「包*其」，数据里是真名）
    identity 身份（种植大户·批发商·合作社…）/ freqName 采购频次（一次性采购…）
    additional 补充说明 / createdTime 发布时间 / productId 商品ID / id 详情ID
**网页没有电话**：点「立即联系」会跳 /app，详情页也没有号码 → 本表不做电话列，
不编空格子（要和老板说清楚：一亩田的号码只能在一亩田 App 里看）。

表头（首列「更新时间」，推送时挪到末列「更新日期」）
------------------------------------------------------------------
    更新时间 品名 采购量 收货地 详细地址 采购商 身份 采购频次 补充说明 发布时间 商品ID 详情链接

用法
------------------------------------------------------------------
    .venv\Scripts\python.exe ymt_purchase.py                # 全量 1204 页（约 20~30 分钟）
    .venv\Scripts\python.exe ymt_purchase.py --max-pages 5  # 测试
    .venv\Scripts\python.exe ymt_purchase.py --workers 3    # 并发（默认 3）
"""
import argparse
import csv
import os
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import ymt_common as Y

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(BASE_DIR, "ymt_purchase.csv")
HEADER = ["更新时间", "品名", "采购量", "收货地", "详细地址", "采购商", "身份",
          "采购频次", "补充说明", "发布时间", "商品ID", "详情链接"]
BASE = "https://www.ymt.com/purchase-69"
GAP = 0.15
PLACEHOLDER_ID = 11138899   # 翻过真实末页后站点固定回的占位记录，必须剔除
_lock = threading.Lock()
_done = [0, 0]          # [页数, 条数]


def page_url(pn):
    return BASE if pn == 1 else "%s/pn%d" % (BASE, pn)


def fetch(pn):
    html = Y.get(page_url(pn), gap=GAP)
    d = Y.nuxt(html)
    return Y.find_key(d, "purchaseList") or []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=0)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--pages", type=int, default=0, help="总页数上限（默认自动探到翻完为止）")
    a = ap.parse_args()

    t0 = time.time()
    day = time.strftime("%Y-%m-%d %H:%M")

    # 第 1 页：探总数（页面 head 里的 description 就写着「为您找到 12040 条」）
    first = Y.get(BASE, gap=0)
    m = "为您找到%d条" % 0
    mm = None
    import re
    mm = re.search(r"为您找到(\d+)条", first)
    total = int(mm.group(1)) if mm else 0
    items = Y.find_key(Y.nuxt(first), "purchaseList") or []
    Y.log("中药材求购共 %s 条；首页 %d 条" % (total or "?", len(items)))

    rows, seen = [], set()

    def add(batch):
        n = 0
        for x in batch:
            pid = x.get("id")
            if pid == PLACEHOLDER_ID or pid in seen:
                continue
            seen.add(pid)
            rows.append([
                day,
                x.get("productName") or "",
                x.get("volume") or "",
                x.get("location") or "",
                x.get("address") or "",
                x.get("displayName") or "",
                x.get("identity") or "",
                x.get("freqName") or "",
                (x.get("additional") or "").strip(),
                x.get("createdTime") or "",
                x.get("productId") or "",
                "https://www.ymt.com/purchase/%s" % pid,
            ])
            n += 1
        return n

    add(items)
    pages_total = (total + 9) // 10 if total else 0
    last_pn = a.pages or pages_total or 1300
    if a.max_pages:
        last_pn = min(last_pn, a.max_pages)
    Y.log("计划翻 %d 页，并发 %d" % (last_pn, a.workers))

    def job(pn):
        try:
            batch = fetch(pn)
        except Exception:
            Y.log("  第 %d 页失败：%s" % (pn, traceback.format_exc()[-160:]))
            return pn, None
        return pn, batch

    # 逐批并发；遇到不足 10 条的页就记下「到底了」
    stop_at = None
    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        pn = 2
        while pn <= last_pn:
            batch_pns = list(range(pn, min(pn + a.workers * 4, last_pn + 1)))
            for rpn, batch in ex.map(job, batch_pns):
                if batch is None:
                    continue
                n = add(batch)
                with _lock:
                    _done[0] += 1
                    _done[1] += n
                    done = _done[0]
                    got = _done[1]
                if len(batch) < 10 and stop_at is None:
                    stop_at = rpn
                if done % 40 == 0:
                    Y.log("已翻 %d 页 / %d 条，用时 %.0f 秒" % (done, got, time.time() - t0))
            if stop_at is not None:
                break
            pn = batch_pns[-1] + 1

    if stop_at:
        Y.log("第 %d 页只有 1 条 → 到底了" % stop_at)
    if not rows:
        raise SystemExit("一条都没抓到，不覆盖旧 CSV")

    with open(CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(rows)

    named = sum(1 for r in rows if r[5] and "游客" not in r[5])
    Y.log("写入 %s：%d 条 × %d 列；有实名采购商 %d 条；品名 %d 个；用时 %.0f 秒"
          % (os.path.basename(CSV_PATH), len(rows), len(HEADER), named,
             len({r[1] for r in rows}), time.time() - t0))

    # 停更哨兵：网页端求购自 2024-07-10 起没再更新（站点把新求购挪进 App）。
    # 这里每天把「最新帖日期 / 年份分布」打进日志——哪天出现 2025/2026，
    # 就说明站点恢复了，可以重新考虑把这页加回求购表。
    import collections
    years = collections.Counter((r[9] or "")[:4] for r in rows if r[9])
    latest = max((r[9] for r in rows if r[9]), default="-")
    Y.log("站点数据新鲜度：最新帖 %s；年份分布 %s"
          % (latest, dict(sorted(years.items()))))
    if latest[:4] >= "2025":
        Y.log("⚠️ 一亩田网页端求购又更新了（最新 %s），可以考虑恢复推送求购表" % latest)
    else:
        Y.log("提示：一亩田网页端求购仍停在 2024 年，本 CSV 仅作「是否恢复」的探针，不推求购表")


if __name__ == "__main__":
    main()
