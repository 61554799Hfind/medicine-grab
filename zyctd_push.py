# -*- coding: utf-8 -*-
r"""
把中药材天地网的价格推到 Google 表格（每天全量覆盖）

表格：sheet_id_zyctd.txt（或环境变量 SHEET_ID_ZYCTD）
    · 天地网价格   —— 第一页。2437 行明细：
                     品名 / 规格产地 / 市场 / 今日价 / 周涨跌(率·额) / 月涨跌 / 年涨跌
                     / 详情链接 / 历史价格(跳转) / 更新时间
    · 天地网走势1…N —— 每「品名+规格产地」一块（1245 块，每页 80 块 → 16 页）：
                     ① 标题「月价格走势图：品名（规格产地）」+ 右上「最新月价格」
                     ② 月价格折线图，**一个市场一条线**（亳州/安国/玉林/荷花池）
                     ③ 下方「近 12 个月月均价」表：行=年月，列=市场
    · 走势数据     —— 隐藏页，图的取数来源
明细表「历史价格」列点开就跳到对应那一块。

数据来源：zyctd_price.py / zyctd_supply.py（GitHub Actions 每天抓）
    zyctd_price.csv       2437 行
    zyctd_hist.json.gz    月价格 {"品名|规格产地|市场": {"monthly":[...]}}

和康美线的差别（刻意如此，别“统一”）
------------------------------------------------------------------
康美一味一规格一产地就是一条曲线，所以走势块是「单线 + 年×月矩阵」。
天地网同一个「品名+规格产地」会在 4 个市场各报一个价，画成 4 条线才看得出
市场间的价差；矩阵相应改成「年月 × 市场」（12 行），行数固定，版式反而整齐。

设计要点（沿用已有四条线验证过的规矩）
------------------------------------------------------------------
1. 全量覆盖：先 unmergeCells 再 clear 再写（clear 不解除合并）。
2. 普通表格：冻结表头 + 表头加粗 + 筛选器 + 列宽，**不加底色**。
3. 图表数据放隐藏表「走势数据」，图表要 hiddenDimensionStrategy=SHOW_ALL 才读得到。
4. 429 限速：全局 1.15 秒/次 + 撞 429 等 65 秒。
5. 旧页/旧图先清：deleteEmbeddedObject 清图，最后再删旧工作表（不能把可见页删光）。

用法
------------------------------------------------------------------
    .venv\Scripts\python.exe zyctd_push.py            # 推表
    .venv\Scripts\python.exe zyctd_push.py --dry-run  # 只统计不写表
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
CSV_PRICE = os.path.join(BASE_DIR, "zyctd_price.csv")
JSON_HIST = os.path.join(BASE_DIR, "zyctd_hist.json.gz")
SHEET_ID_FILE = os.path.join(BASE_DIR, "sheet_id_zyctd.txt")

TAB_PRICE = "天地网价格"
TAB_TREND = "天地网走势"          # 实际叫 天地网走势1、天地网走势2 …
TAB_POOL = "走势数据"
PER_PAGE = 80                     # 一页放多少块（一块 = 一个 品名+规格产地，最多 4 条线）
LINK_COL = "历史价格"
LINK_TEXT = "点击查看"
MATRIX_MONTHS = 12                # 矩阵表列最近 12 个月
MARKET_ORDER = ["亳州", "安国", "玉林", "荷花池"]

# 走势块排版（相对块首行的偏移，0-based）
CHART_OFF = 1
CHART_W, CHART_H = 980, 300
CHART_ROWS = 14                   # 300px 大约占 14 行
TABLE_TITLE_OFF = 16
TABLE_HEAD_OFF = 17
DATA_OFF = 18
COLS_TREND = 6                    # A 列 + 最多 5 个市场

WIDTHS = {"品名": 110, "规格产地": 130, "市场": 80, "今日价": 85, "周涨跌": 90,
          "周涨跌额": 95, "月涨跌": 90, "月涨跌额": 95, "年涨跌": 90, "年涨跌额": 95,
          "详情链接": 300, "历史价格": 105, "更新时间": 145}


def api(fn, *a, **kw):
    for i in range(4):
        try:
            return fn(*a, **kw)
        except APIError as e:
            if "429" not in str(e) or i == 3:
                raise
            log("  ⚠️ 撞到 429 限速，等 65 秒后重试（第 %d 次）" % (i + 1))
            time.sleep(65)


MIN_GAP = 1.4          # 和「中香香料价格」同一时点跑，留出配额：43 次/分钟 + 中香那 10 来次 < 60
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
    sid = os.environ.get("SHEET_ID_ZYCTD", "").strip()
    if not sid and os.path.exists(SHEET_ID_FILE):
        sid = open(SHEET_ID_FILE, encoding="utf-8").read().strip()
    if not sid:
        raise SystemExit("找不到天地网价格表 ID。把它写进 %s（一行），或设环境变量 SHEET_ID_ZYCTD。"
                         % SHEET_ID_FILE)
    return sid


def load():
    if not os.path.exists(CSV_PRICE):
        raise SystemExit("没找到 %s，先跑 zyctd_price.py" % CSV_PRICE)
    with open(CSV_PRICE, encoding="utf-8-sig", newline="") as f:
        rd = csv.reader(f)
        header = next(rd, None) or []
        rows = [r for r in rd if r and any(c.strip() for c in r)]
    hist = {}
    if os.path.exists(JSON_HIST):
        with gzip.open(JSON_HIST, "rt", encoding="utf-8") as f:
            hist = json.load(f)
    return header, rows, hist


def months_of(rec):
    ms = rec.get("monthly") or []
    out = [("%04d-%02d" % (int(m["year"]), int(m["month"])), round(float(m["price"]), 2))
           for m in ms if m.get("year") and m.get("month")]
    out.sort()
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
    """删掉表格自带的空白页（Sheet1 / Sheet 1 / 工作表1）

    必须在**所有页都写好之后**再调 —— Google 不许把可见页删光，
    所以新建表格里只剩一张空白页时不能删，等有了别的页再收拾。
    """
    meta = api(sh.fetch_sheet_metadata,
               {"fields": "sheets(properties(sheetId,title,hidden))"})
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


def write_table(sh, title, header, rows):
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
        {"setBasicFilter": {"filter": {"range": {
            "sheetId": ws.id, "startRowIndex": 0, "endRowIndex": len(rows) + 1,
            "startColumnIndex": 0, "endColumnIndex": len(header)}}}},
    ]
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


def group_items(hist):
    """{"品名|规格产地|市场": rec} → [(品名|规格产地, {市场: [(月,价)]})]，按品名排序"""
    by = collections.defaultdict(dict)
    for key, rec in hist.items():
        parts = key.split("|")
        if len(parts) != 3:
            continue
        name, spec, market = parts
        ms = months_of(rec)
        if ms:
            by["%s|%s" % (name, spec)][market] = ms
    items = []
    for gkey in sorted(by):
        markets = by[gkey]
        if not markets:
            continue
        # 市场按固定顺序排，没数据的市场不占列
        order = [m for m in MARKET_ORDER if m in markets] + \
                [m for m in sorted(markets) if m not in MARKET_ORDER]
        items.append((gkey, order, {m: markets[m] for m in order}))
    return items


def write_pool(sh, items):
    """隐藏表：每块 [月份, 市场1, 市场2 …]，首行是图例；返回 {块key: (r0, r1, 列数)}"""
    total = sum(1 + len(max(lists.values(), key=len)) for _, _, lists in items) + 20
    ws = ensure_sheet(sh, TAB_POOL, total, COLS_TREND)
    api(ws.clear)
    buf, spans = [], {}
    for gkey, order, lists in items:
        longest = max(lists[m] for m in order)
        start = len(buf)
        buf.append(["月份"] + order)
        bydate = {m: dict(lists[m]) for m in order}
        for month, _ in longest:
            buf.append([month] + [bydate[m].get(month, "") for m in order])
        spans[gkey] = (start, len(buf), len(order))
    for i in range(0, len(buf), BATCH):
        api(ws.update, buf[i:i + BATCH], "A%d" % (i + 1), value_input_option="RAW")
    api(sh.batch_update, {"requests": [{"updateSheetProperties": {
        "properties": {"sheetId": ws.id, "hidden": True}, "fields": "hidden"}}]})
    log("「%s」写入 %d 行月价格数据源（已隐藏）" % (TAB_POOL, len(buf)))
    return ws, spans


def chart_req(pool_id, trend_id, r0, r1, nseries, anchor_row, unit):
    series = [{"series": {"sourceRange": {"sources": [{
        "sheetId": pool_id, "startRowIndex": r0, "endRowIndex": r1,
        "startColumnIndex": c, "endColumnIndex": c + 1}]}},
        "targetAxis": "LEFT_AXIS"} for c in range(1, nseries + 1)]
    return {"addChart": {"chart": {
        "spec": {
            "title": "",
            "hiddenDimensionStrategy": "SHOW_ALL",
            "basicChart": {
                "chartType": "LINE",
                "legendPosition": "TOP_LEGEND",
                "axis": [{"position": "BOTTOM_AXIS", "title": "月份"},
                         {"position": "LEFT_AXIS", "title": unit}],
                "domains": [{"domain": {"sourceRange": {"sources": [{
                    "sheetId": pool_id, "startRowIndex": r0, "endRowIndex": r1,
                    "startColumnIndex": 0, "endColumnIndex": 1}]}}}],
                "series": series,
                "headerCount": 1,
            },
        },
        "position": {"overlayPosition": {
            "anchorCell": {"sheetId": trend_id, "rowIndex": anchor_row, "columnIndex": 0},
            "widthPixels": CHART_W, "heightPixels": CHART_H}},
    }}}


def write_trend_pages(sh, items, stamp):
    """按 PER_PAGE 块一页分卷；返回 {块key: (sheet_id, "A行号")} 供明细表跳转"""
    bh = DATA_OFF + MATRIX_MONTHS + 1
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
        area[0][0] = ("数据更新时间：%s（北京时间） ｜ 数据来源：中药材天地网 m.zyctd.com ｜ "
                      "单位：元/公斤 ｜ 第 %d/%d 页" % (stamp, p + 1, pages))

        reqs, bold = [], []
        for idx, (gkey, order, lists) in enumerate(chunk):
            name = gkey.replace("|", "  ")
            bs = 1 + idx * bh
            longest = max(lists[m] for m in order)
            last_prices = [(m, lists[m][-1][1]) for m in order if lists[m]]

            area[bs][0] = "月价格走势图：%s" % name
            if last_prices:
                area[bs][4] = "最新月价格：" + "  ".join("%s %.2f" % (m, v) for m, v in last_prices)
            bold.append(bs)

            area[bs + TABLE_TITLE_OFF][0] = "近 12 个月月均价：%s" % name
            bold.append(bs + TABLE_TITLE_OFF)

            head = bs + TABLE_HEAD_OFF
            area[head][0] = "年月"
            for i, m in enumerate(order, start=1):
                area[head][i] = m
            bold.append(head)

            # 取最近 12 个月（按全市场最长的序列）
            months = [mo for mo, _ in longest][-MATRIX_MONTHS:]
            for j, mo in enumerate(months):
                r = bs + DATA_OFF + j
                area[r][0] = mo
                for i, m in enumerate(order, start=1):
                    v = dict(lists[m]).get(mo)
                    area[r][i] = "—" if v is None else round(float(v), 2)

            r0, r1, nseries = spans[gkey]
            if any(lists[m] for m in order):
                reqs.append(chart_req(pool.id, ws.id, r0, r1, nseries, bs + CHART_OFF, "元/公斤")
                            )
                charts += 1
            anchors[gkey] = (ws.id, "A%d" % (bs + 1))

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
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": ws.id, "dimension": "COLUMNS",
                      "startIndex": 1, "endIndex": COLS_TREND},
            "properties": {"pixelSize": 80}, "fields": "pixelSize"}})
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
    reqs = []
    for i, name in enumerate(order):
        if name in ids:
            reqs.append({"updateSheetProperties": {
                "properties": {"sheetId": ids[name], "index": i}, "fields": "index"}})
    if reqs:
        api(sh.batch_update, {"requests": reqs})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    header, rows, hist = load()
    idx = {c: i for i, c in enumerate(header)}

    def cell(r, c):
        i = idx.get(c)
        return r[i] if i is not None and i < len(r) else ""

    stamp = (cell(rows[0], "更新时间") if rows else "") or time.strftime("%Y-%m-%d %H:%M")
    items = group_items(hist)
    pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)
    chartable = sum(1 for _, _, lists in items if any(lists.values()))
    log("明细 %d 行 × %d 列；走势 %d 块 → %d 页（每页 %d 块，图 %d 张）"
        % (len(rows), len(header), len(items), pages, PER_PAGE, chartable))
    log("市场分布：%s" % {m: sum(1 for r in rows if cell(r, "市场") == m)
                      for m in sorted({cell(r, "市场") for r in rows})})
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

    anchors = write_trend_pages(sh, items, stamp)

    links = None
    if LINK_COL in header:
        col = header.index(LINK_COL)
        links = []
        for r in rows:
            gkey = "%s|%s" % (cell(r, "品名"), cell(r, "规格产地"))
            gid, anchor = anchors.get(gkey, ("", "A1"))
            url = ("https://docs.google.com/spreadsheets/d/%s/edit#gid=%s&range=%s"
                   % (sid, gid, anchor))
            links.append(['=HYPERLINK("%s","%s")' % (url, LINK_TEXT)])

    ws_price = write_table(sh, TAB_PRICE, header, rows)
    if links:
        api(ws_price.update, links, "%s2" % col_letter(col + 1), value_input_option="USER_ENTERED")
        log("「%s」写入 %d 个历史价格跳转链接" % (TAB_PRICE, len(links)))

    reorder(sh, [TAB_PRICE] + ["%s%d" % (TAB_TREND, p + 1) for p in range(pages)] + [TAB_POOL])
    drop_blank_defaults(sh)
    log("全部完成 → https://docs.google.com/spreadsheets/d/%s/edit" % sid)


if __name__ == "__main__":
    main()
