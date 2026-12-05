# -*- coding: utf-8 -*-
r"""
中药材天地网「供应」抓取 —— 供应商数据线（第 4 站）

站点：m.zyctd.com（中药材天地网移动端）
接口：POST https://m.zyctd.com/api/exchange-api/supply/getSupplyList
      body {"pageRequest":{"pageSize":50,"pageNumber":N},"selType":1}
      · selType 1/2/3 → 供应/求购 等；这里只要 1（供应）
      · pageSize 上限 50（设 200 会超时，实测返回还是 50 条）
      · 全站 **610 条 / 178 个品名**（2026-12-05 实测），13 页

为什么走接口不走 HTML
------------------------------------------------------------------
移动端列表页 /gqgy-pN.html 是服务端渲染的，一页 10 条，翻完要 61 次请求，
而且字段被截断（价格只显示「电议」、时间不显示）。接口一次 50 条，还带
完整字段（联系人、电话、店铺名、店铺资质、经纬度），610 条 13 次请求就完事。

表头（首列「更新时间」，推送时由 supplier_multi_push.py 挪到末列「更新日期」）
------------------------------------------------------------------
    更新时间 品名 规格 产地 货源所在地 数量 数量单位 库存 库存单位
    价格 联系人 电话 店铺名称 店铺资质 发布时间 最近更新 详情链接

· 价格：这个站供应列表**基本不标价**，isPrice=0 时 priceUnit 就是「电议」，
  照抄 priceUnit，不编数字。
· 库存 quantity/quantityUnit 与 数量 amount/unit 是两个字段（10 吨 vs 100 公斤），
  都留着。
· 店铺资质：userInfo.hasCertification / vipLevel / hasIntegrity 拼成「企业认证/VIP4/诚信」。

用法
------------------------------------------------------------------
    .venv\Scripts\python.exe zyctd_supply.py                 # 全量 610 条
    .venv\Scripts\python.exe zyctd_supply.py --max-pages 2   # 只抓 2 页（测试）
"""
import argparse
import csv
import json
import os
import time

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(BASE_DIR, "supplier_zyctd.csv")

URL = "https://m.zyctd.com/api/exchange-api/supply/getSupplyList"
HEADER = ["更新时间", "品名", "规格", "产地", "货源所在地",
          "数量", "数量单位", "库存", "库存单位", "价格",
          "联系人", "电话", "店铺名称", "店铺资质", "发布时间", "最近更新", "详情链接"]

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
GAP = 0.3           # 请求间隔，站点不敏感，0.3 秒足够稳


def log(msg=""):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def session():
    s = requests.Session()
    # 用户开 VPN 时系统代理会把国内站请求转出去，全超时。必须绕开环境代理。
    s.trust_env = False
    s.headers.update({
        "User-Agent": UA,
        "Referer": "https://m.zyctd.com/gqgy/",
        "Origin": "https://m.zyctd.com",
        "Accept": "application/json, text/plain, */*",
    })
    return s


def ts(v):
    """秒级时间戳 → YYYY-MM-DD（站点给的是 10 位整数）"""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(int(v)))
    except (TypeError, ValueError, OSError):
        return ""


def badge(u):
    """店铺资质：企业认证 / VIPn / 诚信档案，都有就都写上"""
    parts = []
    if u.get("hasCertification"):
        parts.append("企业认证")
    try:
        lv = int(u.get("vipLevel") or 0)
    except (TypeError, ValueError):
        lv = 0
    if lv > 0:
        parts.append("VIP%d" % lv)
    if u.get("hasIntegrity"):
        parts.append("诚信档案")
    return "·".join(parts)


def price_text(x):
    """这个站供应列表大多不标价，priceUnit 本身就是「电议」"""
    unit = (x.get("priceUnit") or "").strip()
    try:
        p = float(x.get("price") or 0)
    except (TypeError, ValueError):
        p = 0.0
    if x.get("isPrice") and p > 0:
        return ("%g %s" % (p, unit)).strip()
    return unit or "电议"


def fetch_page(s, pn, size=50, tries=3):
    body = {"pageRequest": {"pageSize": size, "pageNumber": pn}, "selType": 1}
    for i in range(tries):
        try:
            r = s.post(URL, json=body, timeout=40, verify=False)
            d = r.json()
            if d.get("code") == 0 and d.get("data"):
                return d["data"]
            log("  第 %d 页返回异常：%s" % (pn, str(d)[:120]))
        except Exception as e:
            log("  第 %d 页失败（第 %d 次）：%s: %s" % (pn, i + 1, type(e).__name__, e))
        time.sleep(2 + i * 2)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=0, help="只抓前 N 页（测试用）")
    a = ap.parse_args()

    s = session()
    day = time.strftime("%Y-%m-%d %H:%M")
    rows, seen = [], set()
    pn, total_pages, total_rows = 1, None, None

    while True:
        d = fetch_page(s, pn)
        if d is None:
            raise SystemExit("第 %d 页抓三次都失败，放弃（已抓到 %d 条）" % (pn, len(rows)))
        total_pages = d.get("totalPages") or total_pages
        total_rows = d.get("totalRows") or total_rows
        content = d.get("pageContent") or []
        if pn == 1:
            log("接口共 %s 条 / %s 页（每页 50）" % (total_rows, total_pages))
        if not content:
            break
        for x in content:
            sid = x.get("id")
            if sid in seen:          # 翻页期间新发布会导致重排，去重
                continue
            seen.add(sid)
            u = x.get("userInfo") or {}
            rows.append([
                day,
                x.get("materialsName") or "",
                x.get("standard") or "",
                x.get("productPlaceName") or "",
                x.get("inventoryPlaceName") or "",
                x.get("amount") if x.get("amount") is not None else "",
                x.get("unit") or "",
                x.get("quantity") if x.get("quantity") is not None else "",
                x.get("quantityUnit") or "",
                price_text(x),
                x.get("linkMan") or u.get("realName") or "",
                x.get("linkTel") or u.get("mobile") or "",
                u.get("shopName") or "",
                badge(u),
                ts(x.get("createTime")),
                ts(x.get("updateTime")),
                "https://m.zyctd.com/gqgy/xq%s.html" % sid,
            ])
        log("第 %d 页 %d 条，累计 %d" % (pn, len(content), len(rows)))
        if a.max_pages and pn >= a.max_pages:
            break
        if total_pages and pn >= int(total_pages):
            break
        pn += 1
        time.sleep(GAP)

    if not rows:
        raise SystemExit("一条都没抓到，不覆盖旧 CSV")

    with open(CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(rows)

    tel = sum(1 for r in rows if r[11])
    shops = sum(1 for r in rows if r[12])
    log("写入 %s：%d 行 × %d 列；有电话 %d 条；有店铺名 %d 条；品名 %d 个"
        % (os.path.basename(CSV_PATH), len(rows), len(HEADER), tel, shops,
           len({r[1] for r in rows})))
    log(json.dumps({"rows": len(rows), "with_tel": tel, "names": len({r[1] for r in rows})},
                   ensure_ascii=False))


if __name__ == "__main__":
    main()
