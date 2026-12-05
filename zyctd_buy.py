# -*- coding: utf-8 -*-
r"""
中药材天地网「求购」抓取 —— 补上求购线（天地网站）

站点：m.zyctd.com
接口：POST https://m.zyctd.com/api/exchange-api/buy/getBuyList
      body {"pageRequest":{"pageSize":20,"pageNumber":N}}
      · 全站 **1792 条 / 90 页**（2026-12-05 实测）
      · ⚠️ 返回里的 totalPages 是站点按默认 pageSize=3 算的假数（598），
        不能用它做上限；实际用「本页内容为空」或「累计 ≥ totalRows」收尾。

和「供应」接口的区别
------------------------------------------------------------------
供应 = supply/getSupplyList（卖货的，进供应商表）
求购 = buy/getBuyList（买货的，进求购表）
两者字段不同：求购有「求购量/单位/票据要求/产地要求/仓储所在地」，
没有库存；用户信息里多了 enterpriseName / creditCode / legalPerson。

表头（跟着接口真实字段走，不造字段）
------------------------------------------------------------------
    品名 规格 求购量 单位 票据要求 产地要求 仓储所在地 质量要求 补充说明
    联系人 电话 店铺名称 身份 企业名称 法人 统一社会信用代码
    所在地区 地址 邮箱 浏览量 报价数 诚信分 发布时间 剩余天数 详情链接 更新日期

· 质量要求 qualityTypeName：站点只在部分记录上有值（其余是「待确定」），照抄。
· 诚信分 integrity：站点给的是 8600.0 这种，除以 100 就是「86 分」，但为了
  不编口径，原样保留数字。
· 剩余天数 lastDay：站点直接给的天数。
· 电话 linkTel：求购列表**明文给出**（供应也一样），不需要进详情页。

用法
------------------------------------------------------------------
    .venv\Scripts\python.exe zyctd_buy.py                  # 全量 1792 条
    .venv\Scripts\python.exe zyctd_buy.py --max-pages 2    # 只抓 2 页（测试）
"""
import argparse
import csv
import json
import os
import time

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(BASE_DIR, "purchase_zyctd.csv")

URL = "https://m.zyctd.com/api/exchange-api/buy/getBuyList"
HEADER = ["品名", "规格", "求购量", "单位", "票据要求", "产地要求", "仓储所在地",
          "质量要求",
          "联系人", "电话", "店铺名称", "身份", "企业名称", "法人", "统一社会信用代码",
          "所在地区", "地址", "邮箱",
          "浏览量", "报价数", "诚信分", "发布时间", "剩余天数", "详情链接", "更新日期"]

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
GAP = 0.3


def log(msg=""):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def session():
    s = requests.Session()
    s.trust_env = False          # 开 VPN 时系统代理会把国内站请求转出去而超时
    s.headers.update({
        "User-Agent": UA,
        "Referer": "https://m.zyctd.com/",
        "Origin": "https://m.zyctd.com",
        "Accept": "application/json, text/plain, */*",
    })
    return s


def ts(v):
    """秒级时间戳 → YYYY-MM-DD"""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(int(v)))
    except (TypeError, ValueError, OSError):
        return ""


def num(v):
    """数字原样，None 变空（不写 0 冒充有值）"""
    if v is None or v == "":
        return ""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def fetch_page(s, pn, size=20, tries=3):
    body = {"pageRequest": {"pageSize": size, "pageNumber": pn}}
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
    day = time.strftime("%Y-%m-%d")
    rows, seen = [], set()
    pn, total_rows = 1, None

    while True:
        d = fetch_page(s, pn)
        if d is None:
            raise SystemExit("第 %d 页抓三次都失败，放弃（已抓到 %d 条）" % (pn, len(rows)))
        if total_rows is None:
            total_rows = d.get("totalRows")
            log("接口共 %s 条（每页 20）" % total_rows)
        content = d.get("pageContent") or []
        if not content:
            break
        for x in content:
            sid = x.get("id")
            if sid in seen:            # 翻页期间新发布会导致重排，去重
                continue
            seen.add(sid)
            u = x.get("userInfo") or {}
            rows.append([
                x.get("materialsName") or "",
                x.get("standard") or "",
                num(x.get("amount")),
                x.get("unit") or "",
                x.get("billTypeName") or "",
                x.get("productPlaceName") or "",
                x.get("inventoryPlaceName") or "",
                x.get("qualityTypeName") or "",
                x.get("linkMan") or u.get("realName") or "",
                x.get("linkTel") or u.get("mobile") or "",
                u.get("shopName") or "",
                u.get("identityName") or "",
                u.get("enterpriseName") or "",
                u.get("legalPerson") or "",
                u.get("creditCode") or "",
                u.get("area") or "",
                (u.get("address") or "").replace("\r", " ").replace("\n", " ").strip(),
                u.get("email") or "",
                num(x.get("viewCount")),
                num(x.get("quotationSum")),
                num(x.get("integrity")),
                ts(x.get("createTime")),
                num(x.get("lastDay")),
                "https://m.zyctd.com/gqgy/xq%s.html" % sid,
                day,
            ])
        log("第 %d 页 %d 条，累计 %d" % (pn, len(content), len(rows)))
        if a.max_pages and pn >= a.max_pages:
            break
        if total_rows and len(rows) >= int(total_rows):
            break
        pn += 1
        time.sleep(GAP)

    if not rows:
        raise SystemExit("一条都没抓到，不覆盖旧 CSV")

    rows.sort(key=lambda r: (r[21] or "9999", r[0]))     # 按发布时间从早到晚

    with open(CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(rows)

    fill = {h: sum(1 for r in rows if str(r[i]).strip()) for i, h in enumerate(HEADER)}
    log("写入 %s：%d 行 × %d 列" % (os.path.basename(CSV_PATH), len(rows), len(HEADER)))
    log("有值统计：%s" % json.dumps(fill, ensure_ascii=False))
    log("品名 %d 个" % len({r[0] for r in rows}))


if __name__ == "__main__":
    main()
