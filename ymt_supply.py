# -*- coding: utf-8 -*-
r"""
一亩田「找货源」中药材供应商抓取（供应商线第 5 站）

站点：https://www.ymt.com/supplylist/zhongyaocai
    前面挂阿里云 WAF → 走 ymt_common 的 acw_sc__v2 绕过。

站点真实情况（2026-12-05 实测，务必按这个口径跟老板解释）
------------------------------------------------------------------
· 页面写「共 500 页、每页 100 条」= 5 万条，**这是虚数**。
  实测翻完 pn 7→500 共 494 页，按 supply_id 去重只有 **1391 条**，
  其中 1080 条带店铺信息 —— 其余是同一条反复出现在不同页（推荐位轮播）。
· pn 1~6 是老后端，只给 5 条推荐位，拿不到真实列表；真实数据从 pn=7 开始。
  所以站点最新那 600 条我们拿不到（占不到 0.5%，可忽略）。
· 列表数据里**直接带 seller_info（店铺名 + 店铺 ID）**，不用逐条进详情页 ——
  这是能全量跑完的关键。
· 列表**没有品名**，只有 product_id；品名靠 product_id → 详情页 product_name
  建映射表（只对去重后的 468 个 product_id 各取一次），缓存在 ymt_product_map.json。
· 店铺的公司名/负责人/身份/认证在 /shop/{customer_id}，只对去重后的 250 家各取一次，
  缓存在 ymt_shop_map.json。
· **网页端不公开电话**（按钮是「查看名片」，跳一亩田 App），所以这张表没有电话列，
  不编空格子。

表头（跟着站点真实字段走）
------------------------------------------------------------------
    品名 品种 规格 供应标题 价格 单位 起售量
    店铺名称 公司名称 负责人 店铺身份 认证
    货源所在地 标签 买过人数 成交 更新提示 详情链接 更新日期

· 一条「供货」一行；同一店铺挂多条供货会重复出现（和其他四站一致，不做合并）。
· 规格 = sku_name（如「老陈皮50斤起」），不用详情页的 supplies_sku 列表。
· 价格 = price（元），单位 = unit_name（斤/公斤）。
· 认证 = 店铺主页 is_auth（1 = 已认证）。

用法
------------------------------------------------------------------
    .venv\Scripts\python.exe ymt_supply.py                # 全量
    .venv\Scripts\python.exe ymt_supply.py --max-pages 30 # 只翻 30 页（测试）
    .venv\Scripts\python.exe ymt_supply.py --refresh-shop # 强制刷新店铺缓存
"""
import argparse
import collections
import csv
import gzip
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ymt_common as Y

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(BASE_DIR, "supplier_ymt.csv")
PMAP_PATH = os.path.join(BASE_DIR, "ymt_product_map.json")
SMAP_PATH = os.path.join(BASE_DIR, "ymt_shop_map.json")
RAW_PATH = os.path.join(BASE_DIR, "supplier_ymt_raw.json.gz")

LIST_URL = "https://www.ymt.com/supplylist/zhongyaocai/pn%d"
DETAIL_URL = "https://www.ymt.com/supply/%d"
SHOP_URL = "https://www.ymt.com/shop/%s"
FIRST_PN = 7          # pn<7 是老后端（5 条推荐位），拿不到真实列表

HEADER = ["更新时间", "品名", "规格", "供应标题", "价格", "单位", "起售量",
          "店铺名称", "公司名称", "负责人", "店铺身份", "认证",
          "货源所在地", "标签", "买过人数", "成交", "更新提示",
          "详情链接"]

WORKERS = 4
GAP = 0.0
_lock = threading.Lock()


def log(msg=""):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def blk_of(d, key):
    f = d.get("fetch") or {}
    for b in (f if isinstance(f, list) else [f]):
        if isinstance(b, dict):
            for k, v in b.items():
                if k.startswith("data-v-") and isinstance(v, dict) and key in v:
                    return v
    return {}


# ---------------------------------------------------------------- 列表
def list_page(pn):
    for i in range(3):
        try:
            return blk_of(Y.nuxt(Y.get(LIST_URL % pn, timeout=50)), "supplylist").get("supplylist") or []
        except Exception as e:
            log("  列表第 %d 页失败(%d/3) %s" % (pn, i + 1, type(e).__name__))
            time.sleep(1 + i)
    return []


def crawl_list(max_pages=0, workers=WORKERS, day=""):
    first = list_page(FIRST_PN)
    if not first:
        raise SystemExit("第 %d 页为空，WAF 或站点结构又变了，先跑 ymt_common.py 自检" % FIRST_PN)
    total = int(blk_of(Y.nuxt(Y.get(LIST_URL % FIRST_PN, timeout=50)), "supplylist").get("pageTotal") or 0)
    pages = list(range(FIRST_PN, (total or FIRST_PN + 1) + 1))
    if max_pages:
        pages = pages[:max_pages]
    log("标称 %s 页 × 100 条；本次翻 pn %d..%d 共 %d 页" % (total, pages[0], pages[-1], len(pages)))

    raw, seen = [], set()
    for x in first:
        if x.get("supply_id") not in seen:
            seen.add(x["supply_id"])
            raw.append(x)

    t0, done = time.time(), 1
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(list_page, pn): pn for pn in pages[1:]}
        for fu in as_completed(futs):
            arr = fu.result()
            done += 1
            with _lock:
                for x in arr:
                    sid = x.get("supply_id")
                    if sid and sid not in seen:
                        seen.add(sid)
                        raw.append(x)
            if done % 100 == 0 or done == len(pages):
                log("  列表 %d/%d 页，唯一 %d 条，%.0fs" % (done, len(pages), len(raw), time.time() - t0))

    with gzip.open(RAW_PATH, "wt", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False)
    log("列表阶段：翻 %d 页 → 唯一 %d 条（站点标称 %s × 100 = %s 条，是虚数）"
        % (len(pages), len(raw), total, (total or 0) * 100))
    return raw


# ---------------------------------------------------------------- 品名映射
def load_json(path):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def build_product_map(items, workers=WORKERS):
    pm = load_json(PMAP_PATH)
    rep = {}
    for x in items:
        pid = x.get("product_id")
        if pid and str(pid) not in pm and pid not in rep:
            rep[pid] = x["supply_id"]
    if rep:
        log("品名映射：%d 个新品种要查（已有 %d 个缓存）" % (len(rep), len(pm)))

    def one(pid):
        sid = rep[pid]
        for _ in range(2):
            try:
                r = blk_of(Y.nuxt(Y.get(DETAIL_URL % sid, timeout=40)), "resp").get("resp") or {}
                if r.get("product_name"):
                    return pid, {"品名": r["product_name"], "品种": r.get("breed_name") or ""}
            except Exception:
                time.sleep(1)
        return pid, None

    if rep:
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for i, fu in enumerate(as_completed([ex.submit(one, p) for p in rep]), 1):
                pid, v = fu.result()
                if v:
                    pm[str(pid)] = v
                if i % 100 == 0:
                    log("  品类 %d/%d，%.0fs" % (i, len(rep), time.time() - t0))
        with open(PMAP_PATH, "w", encoding="utf-8") as f:
            json.dump(pm, f, ensure_ascii=False, indent=0, sort_keys=True)
        log("品名映射：缓存 %d 个 → %s" % (len(pm), os.path.basename(PMAP_PATH)))
    return pm


# ---------------------------------------------------------------- 店铺映射
def build_shop_map(items, refresh=False, workers=WORKERS):
    sm = {} if refresh else load_json(SMAP_PATH)
    cids = sorted({str(x["seller_info"]["customer_id"]) for x in items
                   if (x.get("seller_info") or {}).get("customer_id")})
    todo = [c for c in cids if c not in sm]
    log("店铺 %d 家，其中 %d 家要查（缓存 %d）" % (len(cids), len(todo), len(sm)))

    def one(cid):
        for _ in range(2):
            try:
                ui = Y.find_key(Y.nuxt(Y.get(SHOP_URL % cid, timeout=40)), "userInfo") or {}
                if ui:
                    return cid, {
                        "公司名称": ui.get("company") or "",
                        "负责人": ui.get("real_name") or ui.get("p_name") or "",
                        "店铺身份": ui.get("identity") or ui.get("user_type") or "",
                        "认证": "已认证" if str(ui.get("is_auth")) == "1" else "",
                        "地址": ui.get("address") or "",
                    }
            except Exception:
                time.sleep(1)
        return cid, None

    if todo:
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for i, fu in enumerate(as_completed([ex.submit(one, c) for c in todo]), 1):
                cid, v = fu.result()
                if v:
                    sm[cid] = v
                if i % 100 == 0:
                    log("  店铺 %d/%d，%.0fs" % (i, len(todo), time.time() - t0))
        with open(SMAP_PATH, "w", encoding="utf-8") as f:
            json.dump(sm, f, ensure_ascii=False, indent=0, sort_keys=True)
        log("店铺缓存 %d 家 → %s" % (len(sm), os.path.basename(SMAP_PATH)))
    return sm


# ---------------------------------------------------------------- 组表
def tags_of(x):
    return "·".join(t.get("text") for t in (x.get("txt_4") or []) if t.get("text"))


def build_rows(items, pm, sm):
    rows, no_shop = [], 0
    stamp = time.strftime("%Y-%m-%d %H:%M")
    for x in items:
        si = x.get("seller_info") or {}
        if not si.get("seller_name"):
            no_shop += 1          # 广告/推荐位，没有卖家，不进表
            continue
        cid = str(si.get("customer_id") or "")
        p = pm.get(str(x.get("product_id")), {}) or {}
        s = sm.get(cid, {}) or {}
        rows.append([
            stamp,
            p.get("品名") or "",
            x.get("sku_name") or "",
            x.get("supply_name") or "",
            x.get("price") or "",
            x.get("unit_name") or "",
            x.get("supply_batch") or "",
            si.get("seller_name") or "",
            s.get("公司名称") or "",
            si.get("seller_position") or s.get("负责人") or "",
            s.get("店铺身份") or "",
            s.get("认证") or "",
            x.get("supply_address") or s.get("地址") or "",
            tags_of(x),
            x.get("effect") or "",
            x.get("supply_activity") or "",
            x.get("rec_reason") or "",
            DETAIL_URL % x.get("supply_id"),
        ])
    return rows, no_shop


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=0, help="只翻前 N 页（测试用）")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--refresh-shop", action="store_true", help="强制刷新店铺缓存")
    ap.add_argument("--from-raw", action="store_true", help="复用上次翻页结果，只重装 CSV")
    a = ap.parse_args()

    if a.from_raw and os.path.exists(RAW_PATH):
        with gzip.open(RAW_PATH, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        log("复用 %s：%d 条原始记录" % (os.path.basename(RAW_PATH), len(raw)))
    else:
        raw = crawl_list(max_pages=a.max_pages, workers=a.workers)
    items = [x for x in raw if (x.get("seller_info") or {}).get("seller_name")]
    pm = build_product_map(items, workers=a.workers)
    sm = build_shop_map(items, refresh=a.refresh_shop, workers=a.workers)
    rows, no_shop = build_rows(raw, pm, sm)
    if not rows:
        raise SystemExit("一条都没组装出来，不覆盖旧 CSV")

    rows.sort(key=lambda r: (r[HEADER.index("品名")] or "~",
                             r[HEADER.index("店铺名称")] or ""))   # 按品名、店铺名

    with open(CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(rows)

    fill = {h: sum(1 for r in rows if str(r[i]).strip()) for i, h in enumerate(HEADER)}
    log("写入 %s：%d 行 × %d 列" % (os.path.basename(CSV_PATH), len(rows), len(HEADER)))
    log("有值统计：%s" % json.dumps(fill, ensure_ascii=False))
    i_name = HEADER.index("店铺名称")
    i_prod = HEADER.index("品名")
    log("店铺 %d 家；品名 %d 个；无店铺广告位已剔除 %d 条"
        % (len({r[i_name] for r in rows if r[i_name]}),
           len({r[i_prod] for r in rows if r[i_prod]}), no_shop))


if __name__ == "__main__":
    main()
