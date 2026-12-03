"""LINE 文字與客戶 Excel (.xlsx) 決定性離線解析器（不依賴 AI 也能即時運作）。"""
from __future__ import annotations

import io
import re
from datetime import date
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from . import clock, guardrails
from . import textutil as tu

_ITEM_PREFIX_RE = re.compile(r"^\s*(?:[-*•▪]|\d+[.)、]|[（(]\d+[)）]|品項|明細|貨物)")
_FLEET_HINTS = (
    ("跨隊支援", ("跨隊", "盤貨", "支援")),
    ("大車", ("26T", "26噸", "17T", "17噸", "15T", "15噸", "11T", "大車", "聯結", "拖車")),
    ("小車", ("3.5T", "3.5噸", "5T", "6.5T", "7.5T", "8T", "小車", "發財車", "廂型")),
)
_ROUTE_RE = re.compile(r"([^\s，,;；:：→\->]{2,18})\s*(?:→|->|➜|至|送到|送往|送)\s*([^\s，,;；:：]{2,18})")
_TOTAL_WEIGHT_RE = re.compile(
    r"(?:總重|合計重量|合計|共重|總計)[^0-9\n]{0,8}(\d[\d,]*(?:\.\d+)?)\s*(kgs?|公斤|公噸|噸)",
    re.IGNORECASE,
)
_TOTAL_PIECES_RE = re.compile(r"(?:總件數|共計|總共|合計)\s*(\d[\d,]*(?:\.\d+)?)\s*(件|箱|板|棧板|包|桶)")
_CUSTOMER_RE = re.compile(r"(?:客戶|廠商|叫車單位|公司)\s*[:：]\s*([^\n，,;；]+)")
_RETURN_LINE_RE = re.compile(r"(?:回程|返倉|返程|空板回收)")


def is_item_line(line: str) -> bool:
    """判斷某一行是否為貨物明細列（guardrails.py 也會引用）。"""
    text = tu.norm(line).strip()
    if not text:
        return False
    if re.search(r"^(?:總重|總計|合計|客戶|起點|迄點|路線|日期|備註)\s*[:：]", text):
        return False
    has_weight = bool(tu.WEIGHT_RE.search(text))
    has_qty = bool(tu.QTY_EXPR_RE.search(text))
    if _ITEM_PREFIX_RE.match(text) and (has_weight or has_qty):
        return True
    if has_weight and has_qty and not _TOTAL_WEIGHT_RE.search(text):
        return True
    return False


def _detect_fleet(text: str) -> str:
    upper = tu.norm(text).upper()
    for label, keywords in _FLEET_HINTS:
        if any(kw.upper() in upper for kw in keywords):
            return label
    return "未指定"


def _parse_item_line(line: str) -> dict[str, Any]:
    clean = _ITEM_PREFIX_RE.sub("", tu.norm(line)).strip(" ：:-\t")
    weight_match = tu.WEIGHT_RE.search(clean)
    weight_kg = tu.weight_from_match(weight_match) if weight_match else None

    qty_exprs = tu.cargo_quantity_expressions(clean)
    pallet_text = "+".join(qty_exprs) if qty_exprs else ""
    qtys = tu.quantities(pallet_text)
    quantity: float | None = None
    unit = ""
    if len(qtys) == 1:
        unit, quantity = next(iter(qtys.items()))
    elif qtys:
        # 多單位混裝（例如 1板+1箱）保留於 pallet_text，總量以第一個為主
        unit, quantity = next(iter(qtys.items()))

    name = clean
    if weight_match:
        name = name.replace(weight_match.group(0), "")
    for expr in qty_exprs:
        name = name.replace(expr, "")
    name = re.sub(r"[\s,，/｜|]+", " ", name).strip(" -：:,，") or "貨物明細"

    return {
        "name": name[:80],
        "quantity": quantity,
        "unit": unit,
        "weight_kg": weight_kg,
        "pallet_text": pallet_text,
        "note": "",
    }


def parse_line_text(text: str, reference: date | None = None) -> dict[str, Any]:
    """決定性解析貼上的 LINE 叫車文字，回傳草稿欄位與護欄預覽。"""
    ref = reference or clock.today()
    raw = text or ""
    normalized = tu.norm(raw)
    lines = [ln.strip() for ln in normalized.splitlines() if ln.strip()]

    customer = ""
    origin = ""
    destination = ""
    date_text = ""
    ship_date: str | None = None
    return_date: str | None = None
    stated_weight: float | None = None
    stated_pieces: float | None = None
    pallet_text = ""
    items: list[dict[str, Any]] = []
    note_lines: list[str] = []

    if m := _CUSTOMER_RE.search(normalized):
        customer = m.group(1).strip()

    if m := _ROUTE_RE.search(normalized):
        origin = m.group(1).strip()
        destination = m.group(2).strip()

    if m := _TOTAL_WEIGHT_RE.search(normalized):
        val = float(m.group(1).replace(",", ""))
        stated_weight = val * 1000 if "噸" in m.group(2) else val

    if m := _TOTAL_PIECES_RE.search(normalized):
        stated_pieces = float(m.group(1).replace(",", ""))

    for ln in lines:
        if is_item_line(ln):
            items.append(_parse_item_line(ln))
            continue

        if m := re.match(r"^(?:起點|出貨地|提貨地)\s*[:：]\s*(.+)$", ln):
            origin = m.group(1).strip()
        elif m := re.match(r"^(?:迄點|目的地|送貨地|卸貨地)\s*[:：]\s*(.+)$", ln):
            destination = m.group(1).strip()
        elif m := re.match(r"^(?:備註|說明|注意事項)\s*[:：]\s*(.+)$", ln):
            note_lines.append(m.group(1).strip())
        elif m := re.match(r"^(?:板數|件數|數量|貨物)\s*[:：]\s*(.+)$", ln):
            val = m.group(1).strip()
            if not pallet_text and tu.pack_claims(val):
                pallet_text = val
            else:
                note_lines.append(val)

        mentions = tu.find_dates(ln, ref)
        if mentions:
            if _RETURN_LINE_RE.search(ln):
                for dm in mentions:
                    if dm.value and not return_date:
                        return_date = dm.value.isoformat()
                if not any(ln in n for n in note_lines):
                    note_lines.append(ln)
            else:
                first = mentions[0]
                if not date_text:
                    date_text = first.raw
                if not ship_date and first.value:
                    ship_date = first.value.isoformat()

        if not pallet_text and not _RETURN_LINE_RE.search(ln):
            exprs = tu.cargo_quantity_expressions(ln)
            pack_exprs = [e for e in exprs if tu.pack_only(tu.quantities(e))]
            if pack_exprs:
                pallet_text = pack_exprs[0]

    if not customer and lines:
        first_line = re.sub(r"^[#＃]\S+\s*", "", lines[0]).strip()
        if not is_item_line(first_line) and not _ROUTE_RE.search(first_line):
            customer = first_line[:40]

    if stated_weight is None and not items:
        if m := tu.WEIGHT_RE.search(normalized):
            stated_weight = tu.weight_from_match(m)

    # 找不到出車日就留空，由 MISSING_SHIP_DATE 紅燈要求人工補上，不猜今天。
    draft = {
        "customer": customer,
        "origin": origin,
        "destination": destination,
        "ship_date": ship_date,
        "return_date": return_date,
        "date_text": date_text,
        "fleet_type": _detect_fleet(normalized),
        "stated_weight": stated_weight,
        "stated_pieces": stated_pieces,
        "pallet_text": pallet_text,
        "note": "；".join(dict.fromkeys(note_lines)),
        "source": "line_text",
        "source_text": raw,
        "items": items,
    }
    draft["guardrails"] = guardrails.run(draft)
    draft["computed_weight"] = guardrails.computed_weight(items)
    return draft


# ---------------------------------------------------------------- Excel 解析
_HEADER_MAP = {
    "name": ("品名", "貨品", "貨物", "品項", "料號", "項目", "說明"),
    "quantity": ("件數", "數量", "箱數", "板數", "qty"),
    "unit": ("單位", "unit"),
    "weight_kg": ("重量", "毛重", "淨重", "公斤", "kg", "weight"),
    "pallet_text": ("板/箱", "板箱", "包裝", "棧板"),
    "note": ("備註", "remark", "note"),
}


def _match_header_col(text: str) -> str | None:
    low = tu.norm(text).strip().lower()
    if not low:
        return None
    for field, keywords in _HEADER_MAP.items():
        if any(kw in low for kw in keywords):
            return field
    return None


def parse_excel_bytes(data: bytes, filename: str = "upload.xlsx") -> dict[str, Any]:
    """解析客戶上傳的 .xlsx 派車表，擷取表頭與逐筆明細並執行護欄檢查。"""
    ref = clock.today()
    wb = load_workbook(io.BytesIO(data), data_only=True)
    ws = wb.active

    rows_data: list[list[Any]] = []
    for row in ws.iter_rows(values_only=True):
        if any(cell is not None and str(cell).strip() != "" for cell in row):
            rows_data.append(list(row))

    customer = ""
    origin = ""
    destination = ""
    ship_date: str | None = None
    date_text = ""
    stated_weight: float | None = None
    stated_pieces: float | None = None
    pallet_text = ""
    notes: list[str] = []
    header_row_idx = -1
    col_map: dict[int, str] = {}

    # 1. 掃描前 15 列尋找表頭資訊與明細標題列
    for idx, row in enumerate(rows_data[:15]):
        cells = [tu.norm(c).strip() for c in row]
        matched: dict[int, str] = {}
        for col_i, cell_txt in enumerate(cells):
            if f := _match_header_col(cell_txt):
                if f not in matched.values():
                    matched[col_i] = f
        if len(matched) >= 2 and ("name" in matched.values() or "weight_kg" in matched.values()):
            header_row_idx = idx
            col_map = matched
            break

        # 表頭 key-value 資訊擷取
        for col_i, cell_txt in enumerate(cells):
            if not cell_txt:
                continue
            next_val = cells[col_i + 1] if col_i + 1 < len(cells) else ""
            if any(k in cell_txt for k in ("客戶", "廠商", "委託")):
                customer = _extract_kv(cell_txt, next_val) or customer
            elif any(k in cell_txt for k in ("起點", "出貨倉", "提貨")):
                origin = _extract_kv(cell_txt, next_val) or origin
            elif any(k in cell_txt for k in ("迄點", "目的地", "送貨", "卸貨")):
                destination = _extract_kv(cell_txt, next_val) or destination
            elif any(k in cell_txt for k in ("出車日", "派車日", "日期")):
                raw_d = _extract_kv(cell_txt, next_val)
                if raw_d:
                    date_text = raw_d
                    if d := tu.to_date(raw_d, ref):
                        ship_date = d.isoformat()
            elif any(k in cell_txt for k in ("宣稱總重", "總重", "表頭總重")):
                val = _extract_kv(cell_txt, next_val)
                if (w := tu.to_weight_kg(val)) is not None:
                    stated_weight = w
            elif any(k in cell_txt for k in ("總件數", "總板數")):
                val = _extract_kv(cell_txt, next_val)
                if (p := tu.to_number(val)) is not None:
                    stated_pieces = p
                if tu.pack_claims(val):
                    pallet_text = val
            elif "備註" in cell_txt:
                val = _extract_kv(cell_txt, next_val)
                if val:
                    notes.append(val)

    # 2. 擷取明細列與底部的合計列
    items: list[dict[str, Any]] = []
    if header_row_idx >= 0:
        for row in rows_data[header_row_idx + 1 :]:
            cells = [tu.norm(c).strip() for c in row]
            joined = " ".join(c for c in cells if c)
            if not joined:
                continue
            if re.search(r"^(?:合計|總計|小計|total|表頭總重|客戶宣稱)", joined, re.IGNORECASE):
                for col_i, field in col_map.items():
                    if col_i < len(row) and row[col_i] is not None:
                        if field == "weight_kg" and stated_weight is None:
                            stated_weight = tu.to_weight_kg(row[col_i])
                        elif field == "quantity" and stated_pieces is None:
                            stated_pieces = tu.to_number(row[col_i])
                continue

            item: dict[str, Any] = {
                "name": "",
                "quantity": None,
                "unit": "",
                "weight_kg": None,
                "pallet_text": "",
                "note": "",
            }
            for col_i, field in col_map.items():
                if col_i >= len(row) or row[col_i] is None:
                    continue
                val = row[col_i]
                if field == "name":
                    item["name"] = tu.norm(val).strip()
                elif field == "quantity":
                    item["quantity"] = tu.to_number(val)
                    if not item["pallet_text"] and isinstance(val, str) and tu.pack_claims(val):
                        item["pallet_text"] = tu.norm(val).strip()
                elif field == "unit":
                    item["unit"] = tu.norm_unit(val)
                elif field == "weight_kg":
                    item["weight_kg"] = tu.to_weight_kg(val)
                elif field == "pallet_text":
                    item["pallet_text"] = tu.norm(val).strip()
                elif field == "note":
                    item["note"] = tu.norm(val).strip()

            if (
                item["name"]
                or item["pallet_text"]
                or item["weight_kg"] is not None
                or item["quantity"] is not None
            ):
                if not item["name"]:
                    item["name"] = f"明細 {len(items) + 1}"
                items.append(item)

    raw_preview = "\n".join(" | ".join(tu.norm(c).strip() for c in r if c is not None) for r in rows_data[:25])
    draft = {
        "customer": customer or filename.rsplit(".", 1)[0],
        "origin": origin,
        "destination": destination,
        "ship_date": ship_date,
        "return_date": None,
        "date_text": date_text,
        "fleet_type": _detect_fleet(raw_preview),
        "stated_weight": stated_weight,
        "stated_pieces": stated_pieces,
        "pallet_text": pallet_text,
        "note": "；".join(dict.fromkeys(notes)),
        "source": "excel",
        "source_text": f"[Excel 匯入: {filename}]\n{raw_preview}",
        "items": items,
    }
    draft["guardrails"] = guardrails.run(draft)
    draft["computed_weight"] = guardrails.computed_weight(items)
    return draft


def _extract_kv(cell_txt: str, next_val: str) -> str:
    if ":" in cell_txt or "：" in cell_txt:
        _, _, after = re.split(r"[:：]", cell_txt, maxsplit=1)[0], "", re.split(r"[:：]", cell_txt, maxsplit=1)[1]
        if after.strip():
            return after.strip()
    return next_val.strip()


def build_sample_xlsx_bytes() -> bytes:
    """產生一份 100% 虛構示範用客戶派車 Excel（內含表頭總重與明細加總不符，供現場展示護欄抓錯）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "派車單範例"

    title_font = Font(bold=True, size=13, color="1E293B")
    header_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    bold = Font(bold=True)

    ws["A1"] = "北區電子廠 A — 出貨派車明細（虛構示範檔）"
    ws["A1"].font = title_font
    ws.merge_cells("A1:F1")

    meta = [
        ("客戶：", "北區電子廠 A", "出車日：", "2026-12-01 (週二)"),
        ("起點：", "龜山科技園區 A 倉", "迄點：", "桃園國際物流中心"),
        ("客戶宣稱總重：", "3,119 kg", "車型需求：", "26T 大車"),
        ("備註：", "請司機進場前 30 分鐘聯繫收貨口（此範例刻意設計加總矛盾）", "", ""),
    ]
    for r_idx, (k1, v1, k2, v2) in enumerate(meta, start=2):
        ws.cell(r_idx, 1, k1).font = bold
        ws.cell(r_idx, 2, v1)
        ws.cell(r_idx, 4, k2).font = bold
        ws.cell(r_idx, 5, v2)

    headers = ["品名", "數量", "單位", "重量(kg)", "板/箱", "備註"]
    for c_idx, h in enumerate(headers, start=1):
        cell = ws.cell(7, c_idx, h)
        cell.font = bold
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")

    sample_rows = [
        ("主機板成品箱 A 批", 6, "板", 1480, "6板", "不可疊壓"),
        ("伺服器電源模組 B 批", 5, "板", 1325, "5板", "防潮膜已包"),
        ("散熱機構件 C 批", 4, "板", 1224, "4板", "急件優先卸"),
        ("合計（客戶誤填舊數）", 15, "板", 3119, "15板", "實際明細加總為 4,029 kg"),
    ]
    for r_offset, row_vals in enumerate(sample_rows, start=8):
        for c_idx, val in enumerate(row_vals, start=1):
            c = ws.cell(r_offset, c_idx, val)
            if r_offset == 11:
                c.font = bold

    widths = [24, 10, 8, 14, 12, 34]
    for idx, w in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + idx)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
