# -*- coding: utf-8 -*-
r"""
把一亩田的求购 + 价格推到 Google 表格（每天全量覆盖）

表格：sheet_id_ymt.txt（或环境变量 SHEET_ID_YMT）
    · 一亩田求购   —— 第一页。明细：品名/采购量/收货地/详细地址/采购商/身份/采购频次
                     /补充说明/发布时间/商品ID/详情链接/更新日期
    · 一亩田求购汇总 —— 按品名聚合：条数/采购商数/最新发布/主要收货地
    · 一亩田价格   —— 一品名一行：今日均价/单位/较昨日/近7日区间 + 历史价格(跳转)
    · 一亩田走势1…N —— 每「品名+规格」一块：日价格折线图 + 最近 30 天日价表
    · 走势数据     —— 隐藏页，图的取数来源

数据来源：ymt_purchase.py / ymt_price.py（GitHub Actions 每天抓）
    ymt_purchase.csv   12040 条求购
    ymt_price.csv      一品名一行价格
    ymt_hist.json.gz   逐日价格（每天把站点给的近 7 天并进来，越跑越长 —— 站点只给 7 天）

和天地网/康美线的差别
------------------------------------------------------------------
那边是月价格（73 个点），这边是日价格（一开始只有 7 个点）。所以走势页下面那张表
是「最近 30 天日价」而不是年×月矩阵；单位按品种自己的（元/斤、元/公斤）写在图轴上。

设计要点（沿用已验证的规矩）
------------------------------------------------------------------
1. 全量覆盖：unmerge → clear → 写；普通表格只做冻结表头/加粗/筛选/列宽，不加底色。
2. 图表数据放隐藏表，图要 hiddenDimensionStrategy=SHOW_ALL。
3. 429：全局 1.15 秒/次 + 撞 429 等 65 秒。
4. 新页先建好再考虑删旧页（不能把可见页删光）。

用法
------------------------------------------------------------------
    .venv\Scripts\python.exe ymt_push.py            # 推表
    .venv\Scripts\python.exe ymt_push.py --dry-run  # 只统计不写表
"""
import argparse
import collections
import csv
import gzip
import json
import os
import re
import time

import gspread
from gspread.exceptions import APIError

from supplier_push import BATCH, connect, ensure_sheet, log

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PURCHASE = os.path.join(BASE_DIR, "ymt_purchase.csv")
CSV_PRICE = os.path.join(BASE_DIR, "ymt_price.csv")
JSON_HIST = os.path.join(BASE_DIR, "ymt_hist.json.gz")
SHEET_ID_FILE = os.path.join(BASE_DIR, "sheet_id_ymt.txt")

TAB_BUY = "一亩田求购"
TAB_SUM = "一亩田求购汇总"
TAB_PRICE = "一亩田价格"
TAB_TREND = "一亩田走势"       # 实际叫 一亩田走势1、一亩田走势2 …
TAB_POOL = "走势数据"

PER_PAGE = 80
MATRIX_DAYS = 30
LINK_COL = "历史价格"
LINK_TEXT = "点击查看"

CHART_OFF = 1
CHART_W, CHART_H = 980, 300
TABLE_TITLE_OFF = 16
TABLE_HEAD_OFF = 17
DATA_OFF = 18
COLS_TREND = 3

WIDTHS = {"品名": 110, "采购量": 100, "收货地": 110, "详细地址": 160, "采购商": 110,
          "身份": 100, "采购频次": 110, "补充说明": 260, "发布时间": 100, "商品ID": 90,
          "详情链接": 300, "更新时间": 145, "更新日期": 100, "历史价格": 105,
          "规格": 90, "今日均价": 100, "单位": 80, "较昨日": 90, "较昨日涨跌": 100,
          "较昨日幅度": 100, "近7日最低": 100, "近7日最高": 100, "近7日均价": 100,
          "最新日期": 100, "条数": 80, "采购商数": 90, "最新发布": 100, "主要收货地": 200}


def api(fn, *a, **kw):
    for i in range(4):
        try:
            return fn(*a, **kw)
        except APIError as e:
            if "429" not in str(e) or i == 3:
                raise
            log("  ⚠️ 撞到 429 限速，等 65 秒后重试（第 %d 次）" % (i + 1))
            time.sleep(65)


MIN_GAP = 1.15
_LAST = [0.0]


def throttle(gc):
    orig = gc.http_client.request

    def wrapper(*a, **kw):
        gap = MIN_GAP - (time.time() - _LAST[0])
        if gap > 0:
            time.sleep(gap)
        try:
            return orig(*a, **kw)
        finally:
            _LAST[0] = time.time()

    gc.http_client.request = wrapper
    return gc


def require_sheet_id():
    sid = os.environ.get("SHEET_ID_YMT", "").strip()
    if not sid and os.path.exists(SHEET_ID_FILE):
        sid = open(SHEET_ID_FILE, encoding="utf-8").read().strip()
    if not sid:
        raise SystemExit("找不到一亩田表格 ID。写进 %s（一行），或设环境变量 SHEET_ID_YMT。"
                         % SHEET_ID_FILE)
    return sid


def read_csv(path):
    if not os.path.exists(path):
        raise SystemExit("没找到 %s" % path)
    with open(path, encoding="utf-8-sig", newline="") as f:
        rd = csv.reader(f)
        header = next(rd, None) or []
        rows = [r for r in rd if r and any(c.strip() for c in r)]
    return header, rows


def shift_date(header, rows):
    """供应商线的老规矩：首列「更新时间」挪到末列改名「更新日期」"""
    if header and header[0] == "更新时间":
        days = [(r[0] if r else "") for r in rows]
        header = header[1:] + ["更新日期"]
        rows = [(r[1:] + [d]) for r, d in zip(rows, days)]
        n = len(header)
        rows = [(r + [""] * n)[:n] for r in rows]
    return header, rows


def summarise(header, rows):
    idx = {h: i for i, h in enumerate(header)}
    ni, bi, ci, di = idx.get("品名", 0), idx.get("采购商", None), idx.get("条数", None), \
        idx.get("发布时间", None)
    li = idx.get("收货地", None)
    by = collections.defaultdict(lambda: {"n": 0, "who": set(), "date": "", "loc": collections.Counter()})
    for r in rows:
        g = by[r[ni]]
        g["n"] += 1
        if bi is not None and r[bi]:
            g["who"].add(r[bi])
        if di is not None and r[di] > g["date"]:
            g["date"] = r[di]
        if li is not None and r[li]:
            g["loc"][r[li]] += 1
    out = []
    for name, g in by.items():
        out.append([name, str(g["n"]), str(len(g["who"])), g["date"],
                    "、".join(k for k, _ in g["loc"].most_common(3))])
    out.sort(key=lambda x: (-int(x[1]), x[0]))
    return out


def col_letter(n):
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def sheet_or_none(sh, title):
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return None


def drop_blank_defaults(sh):
    """删掉表格自带的空白页（Sheet1 / 工作表1）

    必须在**所有页都写好之后**再调 —— Google 不许把可见页删光，
    新建表格只剩一张空白页时删不掉，等有了别的页再收拾。
    """
    meta = api(sh.fetch_sheet_metadata, {"fields": "sheets(properties(title,hidden))"})
    sheets = meta.get("sheets", [])
    visible = [s["properties"]["title"] for s in sheets if not s["properties"].get("hidden")]
    for s in sheets:
        p = s["properties"]
        title = p["title"]
        if p.get("hidden") or len(visible) <= 1:
            continue
        if not re.match(r"^(Sheet\s?\d*|工作表\d*)$", title):
            continue
        ws = sheet_or_none(sh, title)
        if ws is None:
            continue
        try:
            vals = api(ws.get_all_values)
        except Exception:
            continue
        if any(any(c.strip() for c in row) for row in vals):
            continue
        try:
            api(sh.del_worksheet, ws)
            visible.remove(title)
            log("删掉空白默认工作表「%s」" % title)
        except Exception as e:
            log("跳过删除「%s」：%s" % (title, e))


def write_table(sh, title, header, rows, filter_on=True):
    ws = ensure_sheet(sh, title, len(rows) + 50, len(header))
    api(sh.batch_update, {"requests": [{"unmergeCells": {"range": {"sheetId": ws.id}}}]})
    api(ws.clear)
    api(ws.update, [header], "A1", value_input_option="RAW")
    n = 0
    for i in range(0, len(rows), BATCH):
        chunk = rows[i:i + BATCH]
        api(ws.update, chunk, "A%d" % (i + 2), value_input_option="RAW")
        n += len(chunk)
    reqs = [
        {"updateCells": {"range": {"sheetId": ws.id}, "fields": "userEnteredFormat"}},
        {"repeatCell": {"range": {"sheetId": ws.id, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                        "fields": "userEnteredFormat.textFormat"}},
        {"updateSheetProperties": {"properties": {"sheetId": ws.id,
                                                  "gridProperties": {"frozenRowCount": 1}},
                                   "fields": "gridProperties.frozenRowCount"}},
    ]
    if filter_on and rows:
        reqs.append({"setBasicFilter": {"filter": {"range": {
            "sheetId": ws.id, "startRowIndex": 0, "endRowIndex": len(rows) + 1,
            "startColumnIndex": 0, "endColumnIndex": len(header)}}}})
    for col, px in WIDTHS.items():
        if col in header:
            i = header.index(col)
            reqs.append({"updateDimensionProperties": {
                "range": {"sheetId": ws.id, "dimension": "COLUMNS",
                          "startIndex": i, "endIndex": i + 1},
                "properties": {"pixelSize": px}, "fields": "pixelSize"}})
    api(sh.batch_update, {"requests": reqs})
    log("「%s」写入 %d 行 × %d 列" % (title, n, len(header)))
    return ws


def trend_items(hist):
    """{"品名|规格": {"unit":..,"daily":{日期:价}}} → [(key, unit, [(日期,价)])]，按品名排"""
    items = []
    for key in sorted(hist):
        rec = hist[key]
        daily = rec.get("daily") or {}
        pts = []
        for d, v in daily.items():
            try:
                pts.append((str(d)[:10], round(float(v), 2)))
            except (TypeError, ValueError):
                continue
        pts.sort()
        if pts:
            items.append((key, rec.get("unit") or "", pts))
    return items


def write_pool(sh, items):
    total = sum(1 + len(pts) for _, _, pts in items) + 20
    ws = ensure_sheet(sh, TAB_POOL, total, 2)
    api(ws.clear)
    buf, spans = [], {}
    for key, unit, pts in items:
        start = len(buf)
        buf.append(["日期", key.replace("|", " ")])
        for d, v in pts:
            buf.append([d, v])
        spans[key] = (start, len(buf))
    for i in range(0, len(buf), BATCH):
        api(ws.update, buf[i:i + BATCH], "A%d" % (i + 1), value_input_option="RAW")
    api(sh.batch_update, {"requests": [{"updateSheetProperties": {
        "properties": {"sheetId": ws.id, "hidden": True}, "fields": "hidden"}}]})
    log("「%s」写入 %d 行日价格数据源（已隐藏）" % (TAB_POOL, len(buf)))
    return ws, spans


def chart_req(pool_id, trend_id, r0, r1, anchor_row, unit):
    return {"addChart": {"chart": {
        "spec": {
            "title": "",
            "hiddenDimensionStrategy": "SHOW_ALL",
            "basicChart": {
                "chartType": "LINE",
                "legendPosition": "TOP_LEGEND",
                "axis": [{"position": "BOTTOM_AXIS", "title": "日期"},
                         {"position": "LEFT_AXIS", "title": unit or "元"}],
                "domains": [{"domain": {"sourceRange": {"sources": [{
                    "sheetId": pool_id, "startRowIndex": r0, "endRowIndex": r1,
                    "startColumnIndex": 0, "endColumnIndex": 1}]}}}],
                "series": [{"series": {"sourceRange": {"sources": [{
                    "sheetId": pool_id, "startRowIndex": r0, "endRowIndex": r1,
                    "startColumnIndex": 1, "endColumnIndex": 2}]}},
                    "targetAxis": "LEFT_AXIS"}],
                "headerCount": 1,
            },
        },
        "position": {"overlayPosition": {
            "anchorCell": {"sheetId": trend_id, "rowIndex": anchor_row, "columnIndex": 0},
            "widthPixels": CHART_W, "heightPixels": CHART_H}},
    }}}


def write_trend_pages(sh, items, stamp):
    bh = DATA_OFF + MATRIX_DAYS + 1
    pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)

    meta = api(sh.fetch_sheet_metadata,
               {"fields": "sheets(properties(sheetId,title),charts(chartId))"})
    old = [ch["chartId"] for s in meta.get("sheets", []) for ch in (s.get("charts") or [])]
    if old:
        api(sh.batch_update, {"requests": [{"deleteEmbeddedObject": {"objectId": cid}}
                                           for cid in old]})
        log("  清掉旧图 %d 张" % len(old))

    pool, spans = write_pool(sh, items)
    anchors, charts = {}, 0
    for p in range(pages):
        title = "%s%d" % (TAB_TREND, p + 1)
        chunk = items[p * PER_PAGE:(p + 1) * PER_PAGE]
        total = 1 + len(chunk) * bh + 5
        ws = ensure_sheet(sh, title, total, COLS_TREND)
        api(sh.batch_update, {"requests": [{"updateCells": {
            "range": {"sheetId": ws.id}, "fields": "userEnteredFormat"}}]})
        api(ws.clear)

        area = [[""] * COLS_TREND for _ in range(total)]
        area[0][0] = ("数据更新时间：%s（北京时间） ｜ 数据来源：一亩田 ymt.com ｜ "
                      "价格为产地货源均价 ｜ 第 %d/%d 页" % (stamp, p + 1, pages))
        reqs, bold = [], []
        for idx, (key, unit, pts) in enumerate(chunk):
            name = key.replace("|", "  ")
            bs = 1 + idx * bh
            area[bs][0] = "日价格走势：%s" % name
            area[bs][1] = "最新：%.2f %s" % (pts[-1][1], unit) if pts else ""
            bold.append(bs)

            area[bs + TABLE_TITLE_OFF][0] = "最近 %d 天日价：%s" % (MATRIX_DAYS, name)
            bold.append(bs + TABLE_TITLE_OFF)
            area[bs + TABLE_HEAD_OFF][0] = "日期"
            area[bs + TABLE_HEAD_OFF][1] = "价格(%s)" % (unit or "元")
            bold.append(bs + TABLE_HEAD_OFF)
            for j, (d, v) in enumerate(pts[-MATRIX_DAYS:]):
                r = bs + DATA_OFF + j
                area[r][0] = d
                area[r][1] = v

            r0, r1 = spans[key]
            reqs.append(chart_req(pool.id, ws.id, r0, r1, bs + CHART_OFF, unit))
            charts += 1
            anchors[key] = (ws.id, "A%d" % (bs + 1))

        api(ws.update, area, "A1", value_input_option="RAW")
        reqs.append({"repeatCell": {
            "range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": total,
                      "startColumnIndex": 1, "endColumnIndex": COLS_TREND},
            "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER",
                                                           "pattern": "0.00"}}},
            "fields": "userEnteredFormat.numberFormat"}})
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": ws.id, "dimension": "COLUMNS",
                      "startIndex": 0, "endIndex": 1},
            "properties": {"pixelSize": 300}, "fields": "pixelSize"}})
        for bs in bold:
            reqs.append({"repeatCell": {
                "range": {"sheetId": ws.id, "startRowIndex": bs, "endRowIndex": bs + 1,
                          "startColumnIndex": 0, "endColumnIndex": COLS_TREND},
                "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                "fields": "userEnteredFormat.textFormat"}})

        chart_reqs = [r for r in reqs if "addChart" in r]
        fmt_reqs = [r for r in reqs if "addChart" not in r]
        for i in range(0, len(fmt_reqs), 100):
            api(sh.batch_update, {"requests": fmt_reqs[i:i + 100]})
        for i in range(0, len(chart_reqs), 40):
            api(sh.batch_update, {"requests": chart_reqs[i:i + 40]})
        log("「%s」%d 块（图 %d 张）" % (title, len(chunk), len(chart_reqs)))

    log("「%s」共 %d 页 / %d 块 / %d 张图" % (TAB_TREND, pages, len(items), charts))
    return anchors


def reorder(sh, order):
    meta = api(sh.fetch_sheet_metadata, {"fields": "sheets(properties(sheetId,title))"})
    ids = {s["properties"]["title"]: s["properties"]["sheetId"] for s in meta.get("sheets", [])}
    reqs = [{"updateSheetProperties": {"properties": {"sheetId": ids[n], "index": i},
                                       "fields": "index"}}
            for i, n in enumerate(order) if n in ids]
    if reqs:
        api(sh.batch_update, {"requests": reqs})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    h_buy, r_buy = shift_date(*read_csv(CSV_PURCHASE))
    h_pr, r_pr = read_csv(CSV_PRICE)

    hist = {}
    if os.path.exists(JSON_HIST):
        with gzip.open(JSON_HIST, "rt", encoding="utf-8") as f:
            hist = json.load(f)
    items = trend_items(hist)

    stamp = ""
    if r_buy:
        i = {c: k for k, c in enumerate(h_buy)}
        # shift_date 已经把首列「更新时间」改名「更新日期」挪到末列，这里必须按新名字取
        stamp = (r_buy[0][i.get("更新日期", len(h_buy) - 1)] or "").strip()
    if not stamp and r_pr:
        i = {c: k for k, c in enumerate(h_pr)}
        stamp = (r_pr[0][i.get("更新时间", len(h_pr) - 1)] or "").strip()

    pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)
    log("求购 %d 条；价格 %d 行；走势 %d 块 → %d 页"
        % (len(r_buy), len(r_pr), len(items), pages))
    if a.dry_run:
        log("--dry-run，不写表")
        return

    gc, sa_email = connect()
    gc = throttle(gc)
    sid = require_sheet_id()
    try:
        sh = gc.open_by_key(sid)
    except (gspread.SpreadsheetNotFound, PermissionError):
        raise SystemExit("服务账号 %s 打不开表格 %s\n→ 在 Google 表格点「共享」，"
                         "把它加成「编辑者」再重跑。" % (sa_email, sid))
    log("打开表格「%s」" % sh.title)

    # 空白默认页的清理放在最后（drop_blank_defaults），新建表格只剩一张页时是删不掉的

    anchors = write_trend_pages(sh, items, stamp) if items else {}

    if LINK_COL in h_pr:
        col = h_pr.index(LINK_COL)
        links = []
        for r in r_pr:
            name = r[0] if r else ""
            spec = r[1] if len(r) > 1 else ""
            gid, anchor = anchors.get("%s|%s" % (name, spec), ("", "A1"))
            url = ("https://docs.google.com/spreadsheets/d/%s/edit#gid=%s&range=%s"
                   % (sid, gid, anchor))
            links.append(['=HYPERLINK("%s","%s")' % (url, LINK_TEXT)])
        ws_pr = write_table(sh, TAB_PRICE, h_pr, r_pr)
        if links:
            api(ws_pr.update, links, "%s2" % col_letter(col + 1),
                value_input_option="USER_ENTERED")
            log("「%s」写入 %d 个历史价格跳转链接" % (TAB_PRICE, len(links)))

    # 求购已挪到「求购信息」表（老板 2026-12-05 指正），这张表只留价格 + 走势。
    # 旧版留在这里的「一亩田求购 / 一亩田求购汇总」两页要删掉，否则老板会看到两份求购。
    for stale in (TAB_BUY, TAB_SUM):
        ws_old = sheet_or_none(sh, stale)
        if ws_old is not None:
            try:
                api(sh.del_worksheet, ws_old)
                log("删掉已迁走的旧页「%s」（求购改放求购信息表）" % stale)
            except Exception as e:
                log("跳过删除「%s」：%s" % (stale, e))

    order = [TAB_PRICE] + \
            ["%s%d" % (TAB_TREND, p + 1) for p in range(pages)] + [TAB_POOL]
    reorder(sh, order)
    drop_blank_defaults(sh)
    log("全部完成 → https://docs.google.com/spreadsheets/d/%s/edit" % sid)


if __name__ == "__main__":
    main()
