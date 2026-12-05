# -*- coding: utf-8 -*-
r"""
中药材天地网「价格」抓取 —— 价格数据线（天地网）

站点：m.zyctd.com（中药材天地网移动端）
接口（都是纯 JSON，不用登录、不用 WAF）：
  1) 今日价列表
     POST https://m.zyctd.com/api/price-api/price/getPriceWeekMonthYear
     {"mbid":0,"keyword":null,"mAreaTypeID":1,"mAreaID":0,"orderType":4,"timeType":2,
      "pageRequest":{"pageSize":50,"pageNumber":N}}
     · pageSize 上限 50（填 500 返 405「方法不被允许」）
     · 全站 **2437 行 / 775 个品名**，49 页（2026-12-05 实测）
     · pageContent 每条：MName 品名 / MSpec「规格 产地」/ MArea 市场（亳州·安国·玉林·荷花池）
       DayPrice 今日价 / WeekDiffRate 周涨跌 / MonthDiffRate 月涨跌 / YearDiffRate 年涨跌
       + DiffAmount 涨跌额 / MID / MBID / MAreaID
  2) 月价格历史
     POST https://m.zyctd.com/api/price-api/price/getSpecPrice
     {"areaId":MAreaID,"mId":MID,"mbsId":目录号,"priceType":"month"}
     · 返回 TodayPrice + ChartPriceList[{Price,CreateDate}]，2020-12 至今 73 个月
     · **mbsId 必须自己算**：mbsId = int(str(MBID) + str(MID)[-4:-2])
       例：白果 MBID=18，MID=…180200 → mbsId=1802（规格号在 MID 倒数第 4~3 位）。
       只传 mId 不传 mbsId 会返回 data:null；mbsId 传错会拿到别的规格的曲线
       （Today 对的、历史错的），所以抓完要拿「历史末值 = 今日价」自检。

产物
------------------------------------------------------------------
    zyctd_price.csv        2437 行明细（「历史价格」空列，推送时填超链接）
    zyctd_hist.json.gz     {"品名|规格产地|市场": {"monthly":[{"year","month","price"}],"today":x}}

用法
------------------------------------------------------------------
    .venv\Scripts\python.exe zyctd_price.py              # 全量（约 2437 次请求，6 并发 ~4 分钟）
    .venv\Scripts\python.exe zyctd_price.py --max-pages 2 --no-hist
"""
import argparse
import csv
import gzip
import json
import os
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(BASE_DIR, "zyctd_price.csv")
HIST_PATH = os.path.join(BASE_DIR, "zyctd_hist.json.gz")

URL_LIST = "https://m.zyctd.com/api/price-api/price/getPriceWeekMonthYear"
URL_SPEC = "https://m.zyctd.com/api/price-api/price/getSpecPrice"

HEADER = ["品名", "规格产地", "市场", "今日价", "周涨跌", "周涨跌额",
          "月涨跌", "月涨跌额", "年涨跌", "年涨跌额", "详情链接", "历史价格", "更新时间"]

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
GAP = 0.25
_tl = threading.local()
_lock = threading.Lock()
_done = [0]


def log(msg=""):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def session():
    s = requests.Session()
    s.trust_env = False          # 绕开系统代理（开 VPN 时国内站会超时）
    s.headers.update({
        "User-Agent": UA,
        "Referer": "https://m.zyctd.com/jiage/1-0-0.html",
        "Origin": "https://m.zyctd.com",
        "Accept": "application/json, text/plain, */*",
    })
    return s


def get_session():
    """每个线程一个会话（requests.Session 不保证线程安全）"""
    s = getattr(_tl, "s", None)
    if s is None:
        s = _tl.s = session()
    return s


def post(url, body, tries=3, timeout=45):
    s = get_session()
    for i in range(tries):
        try:
            r = s.post(url, json=body, timeout=timeout)
            d = r.json()
            return d
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(1.5 + i * 2)
    return None


def money(v):
    try:
        return "%.2f" % float(v)
    except (TypeError, ValueError):
        return ""


def rate(v):
    """涨跌率：接口给的是字符串 '-27.27%'，原样保留"""
    return (v or "").strip()


def amount(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return "%+.2f" % f if f else "0.00"


def mbs_of(x):
    """mbsId = MBID + 规格号（MID 倒数第 4~3 位）"""
    mid = str(x.get("MID") or "")
    spec = mid[-4:-2] if len(mid) >= 4 else "01"
    try:
        return int("%s%s" % (x.get("MBID"), spec))
    except (TypeError, ValueError):
        return 0


def hist_of(x):
    """一个 (品名, 规格产地, 市场) 的月价格序列"""
    key = "%s|%s|%s" % (x.get("MName") or "", x.get("MSpec") or "", x.get("MArea") or "")
    body = {"areaId": x.get("MAreaID"), "mId": x.get("MID"),
            "mbsId": mbs_of(x), "priceType": "month"}
    try:
        d = post(URL_SPEC, body)
    except Exception:
        return key, None, "请求失败 " + traceback.format_exc()[-120:]
    data = (d or {}).get("data") or {}
    ch = data.get("ChartPriceList") or []
    if not ch:
        return key, None, "无月价格"
    monthly = []
    for p in ch:
        cd = str(p.get("CreateDate") or "")[:7]
        if len(cd) != 7:
            continue
        try:
            y, m = int(cd[:4]), int(cd[5:7])
            monthly.append({"year": y, "month": m, "price": round(float(p["Price"]), 2)})
        except (TypeError, ValueError, KeyError):
            continue
    monthly.sort(key=lambda r: (r["year"], r["month"]))
    today = data.get("TodayPrice")
    # 自检：历史末值应当等于今日价（mbsId 传错就会对不上，宁可丢掉也不要错数据）
    warn = ""
    if monthly and today is not None:
        try:
            if abs(float(monthly[-1]["price"]) - float(today)) > 0.011:
                warn = "历史末值 %s ≠ 今日 %s" % (monthly[-1]["price"], today)
        except (TypeError, ValueError):
            pass
    return key, {"monthly": monthly, "today": today}, warn


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=0, help="只抓前 N 页（测试用）")
    ap.add_argument("--no-hist", action="store_true", help="不抓月价格历史")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()

    s = session()
    stamp = time.strftime("%Y-%m-%d %H:%M")
    rows, pn, total_pages = [], 1, None
    while True:
        d = post(URL_LIST, {"mbid": 0, "keyword": None, "mAreaTypeID": 1, "mAreaID": 0,
                            "orderType": 4, "timeType": 2,
                            "pageRequest": {"pageSize": 50, "pageNumber": pn}})
        if not d or d.get("code") != 0:
            raise SystemExit("列表第 %d 页失败：%s" % (pn, str(d)[:150]))
        data = d["data"]
        total_pages = data.get("totalPages") or total_pages
        if pn == 1:
            log("列表共 %s 行 / %s 页（每页 50）" % (data.get("totalRows"), total_pages))
        content = data.get("pageContent") or []
        if not content:
            break
        rows += content
        log("第 %d 页 %d 行，累计 %d" % (pn, len(content), len(rows)))
        if a.max_pages and pn >= a.max_pages:
            break
        if total_pages and pn >= int(total_pages):
            break
        pn += 1
        time.sleep(GAP)

    if not rows:
        raise SystemExit("列表一条都没抓到，不覆盖旧文件")

    # ---------- 月价格历史（并发，每线程独立会话） ----------
    hist, bad = {}, []
    if not a.no_hist:
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            for key, rec, warn in ex.map(hist_of, rows):
                with _lock:
                    _done[0] += 1
                    n = _done[0]
                if rec:
                    hist[key] = rec
                if warn:
                    bad.append((key, warn))
                if n % 200 == 0:
                    log("月价格 %d/%d，用时 %.0f 秒" % (n, len(rows), time.time() - t0))
        log("月价格完成：%d/%d 有数据，用时 %.0f 秒，异常 %d 条"
            % (len(hist), len(rows), time.time() - t0, len(bad)))
        for k, w in bad[:10]:
            log("  ⚠️ %s → %s" % (k, w))

    # ---------- 写 CSV ----------
    out = []
    for x in rows:
        key = "%s|%s|%s" % (x.get("MName") or "", x.get("MSpec") or "", x.get("MArea") or "")
        out.append([
            x.get("MName") or "",
            x.get("MSpec") or "",
            x.get("MArea") or "",
            money(x.get("DayPrice")),
            rate(x.get("WeekDiffRate")), amount(x.get("WeekDiffAmount")),
            rate(x.get("MonthDiffRate")), amount(x.get("MonthDiffAmount")),
            rate(x.get("YearDiffRate")), amount(x.get("YearDiffAmount")),
            "https://m.zyctd.com/jiage/xq%s.html?areaId=%s" % (x.get("MBID"), x.get("MAreaID")),
            "", stamp,
        ])
        hist.setdefault(key, {"monthly": [], "today": x.get("DayPrice")})

    with open(CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(out)
    with gzip.open(HIST_PATH, "wt", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, separators=(",", ":"))

    n_month = sum(1 for v in hist.values() if v.get("monthly"))
    log("写入 %s：%d 行 × %d 列；市场 %s；品名 %d 个；有月价格 %d 个"
        % (os.path.basename(CSV_PATH), len(out), len(HEADER),
           {m: sum(1 for r in out if r[2] == m) for m in sorted({r[2] for r in out})},
           len({r[0] for r in out}), n_month))


if __name__ == "__main__":
    main()
