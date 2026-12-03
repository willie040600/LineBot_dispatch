"""產生 12 月現場試記兩張 Excel 範本（來源批次表.xlsx、事件例外表.xlsx），含下拉選單與自動統計公式。"""
from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

OUT_DIR = Path(__file__).resolve().parent

_NAVY_FILL = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
_SUB_FILL = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
_EXAMPLE_FILL = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
_WHITE_BOLD = Font(bold=True, color="FFFFFF", size=11)
_TITLE_FONT = Font(bold=True, color="0F172A", size=13)
_BOLD = Font(bold=True, size=10)
_THIN = Side(style="thin", color="CBD5E1")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def _style_header_row(ws, row_idx: int, headers: list[str], widths: list[int]) -> None:
    for col_i, (title, width) in enumerate(zip(headers, widths), start=1):
        cell = ws.cell(row_idx, col_i, title)
        cell.fill = _NAVY_FILL
        cell.font = _WHITE_BOLD
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _BORDER
        col_letter = ws.cell(row_idx, col_i).column_letter
        ws.column_dimensions[col_letter].width = width
    ws.row_dimensions[row_idx].height = 26


def build_source_batch_xlsx(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "來源批次紀錄"

    ws["A1"] = "桃園台崧物流｜12 月現場試記：來源批次表（追蹤各類叫車來源與錯漏比例）"
    ws["A1"].font = _TITLE_FONT
    ws.merge_cells("A1:K1")
    ws["A2"] = "填寫說明：前 4 列為虛構填寫範例（開跑時可直接覆寫）；所有欄位提供下拉選單，右側「統計摘要」分頁會自動加總。"
    ws["A2"].font = Font(italic=True, color="475569", size=10)
    ws.merge_cells("A2:K2")

    headers = [
        "紀錄日期", "收單時段", "來源管道", "客戶代號(匿名)", "對應看板單號",
        "車隊別", "是否多車拆分", "是否跨日回程", "建單核對耗時(秒)",
        "來源原始錯漏類型", "現場備註",
    ]
    widths = [13, 13, 15, 16, 14, 12, 13, 13, 16, 18, 30]
    _style_header_row(ws, 4, headers, widths)
    ws.freeze_panes = "A5"

    examples = [
        ("2026-12-01", "16:30前", "客戶Excel", "北區電子廠 A", "#1201-001", "大車", "否", "否", 55, "重量加總錯", "表頭3,119kg與明細4,029kg不符，護欄即時攔截"),
        ("2026-12-01", "16:30前", "LINE文字", "中壢工業區倉 B", "#1201-002", "大車", "是", "否", 70, "無", "拆26T+17T兩台車分載"),
        ("2026-12-01", "16:30後", "LINE文字", "龜山製造廠 D", "#1201-004", "小車", "否", "是", 45, "無", "17:24 @All 改期並加掛12/07空板回程"),
        ("2026-12-01", "16:30前", "LINE圖片表格", "平鎮物流中心 E", "#1201-005", "小車", "否", "否", 65, "圖文數量不符", "文字寫1板、貨照1板+1箱且星期誤植"),
    ]
    for idx, row_vals in enumerate(examples, start=5):
        for col_i, val in enumerate(row_vals, start=1):
            c = ws.cell(idx, col_i, val)
            c.fill = _EXAMPLE_FILL
            c.border = _BORDER
            if col_i in (1, 2, 3, 5, 6, 7, 8, 9):
                c.alignment = Alignment(horizontal="center")

    # 下拉選單驗證（套用第 5 至 200 列）
    validations = [
        ("B5:B200", '"16:30前,16:30後"'),
        ("C5:C200", '"LINE文字,LINE圖片表格,客戶Excel,電話口頭"'),
        ("F5:F200", '"大車,小車,跨隊支援"'),
        ("G5:G200", '"是,否"'),
        ("H5:H200", '"是,否"'),
        ("J5:J200", '"無,重量加總錯,日期星期錯,圖文數量不符,缺必填欄位,其他"'),
    ]
    for cell_range, formula in validations:
        dv = DataValidation(type="list", formula1=formula, allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(cell_range)

    # 統計摘要分頁
    ws_sum = wb.create_sheet("統計摘要")
    ws_sum["A1"] = "來源批次表｜自動統計摘要"
    ws_sum["A1"].font = _TITLE_FONT
    summary_rows = [
        ("指標項目", "自動統計數值", "判讀用途"),
        ("總紀錄筆數", '=COUNTA(來源批次紀錄!A5:A200)', "兩週試記總樣本數"),
        ("16:30 後收單筆數", '=COUNTIF(來源批次紀錄!B5:B200,"16:30後")', "評估下班前異動壓力"),
        ("客戶 Excel 筆數", '=COUNTIF(來源批次紀錄!C5:C200,"客戶Excel")', "驗證 Excel 直讀效益"),
        ("LINE 圖片表格筆數", '=COUNTIF(來源批次紀錄!C5:C200,"LINE圖片表格")', "評估本機 Bonsai 讀圖需求量"),
        ("多車拆分筆數", '=COUNTIF(來源批次紀錄!G5:G200,"是")', "確認母子單追蹤頻率"),
        ("跨日回程筆數", '=COUNTIF(來源批次紀錄!H5:H200,"是")', "確認長程回程追蹤需求"),
        ("來源含錯漏筆數（非「無」）", '=COUNTIFS(來源批次紀錄!J5:J200,"<>無",來源批次紀錄!J5:J200,"<>")', "量化檢核護欄擋錯價值"),
        ("平均建單核對耗時（秒）", '=IFERROR(AVERAGE(來源批次紀錄!I5:I200),0)', "追蹤內勤上手速度"),
    ]
    _style_header_row(ws_sum, 3, list(summary_rows[0]), [28, 18, 36])
    for idx, (label, formula, note) in enumerate(summary_rows[1:], start=4):
        ws_sum.cell(idx, 1, label).font = _BOLD
        c_val = ws_sum.cell(idx, 2, formula)
        c_val.alignment = Alignment(horizontal="center")
        ws_sum.cell(idx, 3, note)
        for col_i in range(1, 4):
            ws_sum.cell(idx, col_i).border = _BORDER

    wb.save(path)
    return path


def build_exception_log_xlsx(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "事件例外紀錄"

    ws["A1"] = "桃園台崧物流｜12 月現場試記：事件例外表（量化漏單、換車撞單與改期處理時間）"
    ws["A1"].font = _TITLE_FONT
    ws.merge_cells("A1:I1")
    ws["A2"] = "填寫說明：只要發生改單、換車、司機未回覆或差點漏單就記一筆，兩週後可直接看出哪個環節最省老闆時間。"
    ws["A2"].font = Font(italic=True, color="475569", size=10)
    ws.merge_cells("A2:I2")

    headers = [
        "發生日期時間", "對應單號", "例外類型", "發生階段",
        "是否靠看板提前攔截", "處理耗時(分鐘)", "影響車隊",
        "實際處理方式", "系統可再優化建議",
    ]
    widths = [18, 14, 20, 14, 18, 14, 12, 30, 28]
    _style_header_row(ws, 4, headers, widths)
    ws.freeze_panes = "A5"

    examples = [
        ("2026-12-01 14:20", "#1201-001", "來源數字錯誤攔截", "收單核對", "是", 4, "大車", "紅燈提示重量少算910kg，電聯客戶修正後再派車", "可保留常用客戶歷史重量對照"),
        ("2026-12-01 15:18", "#1201-003", "換車交接防撞單", "出車前變更", "是", 6, "大車", "先鎖定待命司機，確認原司機取消後才放行新司機", "加一鍵複製換車取消確認文字"),
        ("2026-12-01 17:26", "#1201-004", "16:30後臨時改單", "出車前變更", "是", 3, "小車", "系統自動標記16:30後異動並一鍵複製新版貼回群組", "17:30小車總表可直接勾選匯出"),
    ]
    for idx, row_vals in enumerate(examples, start=5):
        for col_i, val in enumerate(row_vals, start=1):
            c = ws.cell(idx, col_i, val)
            c.fill = _EXAMPLE_FILL
            c.border = _BORDER
            if col_i in (1, 2, 4, 5, 6, 7):
                c.alignment = Alignment(horizontal="center")

    validations = [
        ("C5:C200", '"16:30後臨時改單,換車交接防撞單,來源數字錯誤攔截,司機未確認重覆提醒,跨車隊支援盤貨,多人改單衝突,差點漏單,其他"'),
        ("D5:D200", '"收單核對,派車指派,出車前變更,途中異常"'),
        ("E5:E200", '"是,否"'),
        ("G5:G200", '"大車,小車,跨隊支援"'),
    ]
    for cell_range, formula in validations:
        dv = DataValidation(type="list", formula1=formula, allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(cell_range)

    ws_sum = wb.create_sheet("例外統計")
    ws_sum["A1"] = "事件例外表｜自動統計摘要"
    ws_sum["A1"].font = _TITLE_FONT
    summary_rows = [
        ("統計指標", "自動統計數值", "說明"),
        ("例外事件總數", '=COUNTA(事件例外紀錄!A5:A200)', "兩週試記期間總異常件數"),
        ("看板提前攔截件數", '=COUNTIF(事件例外紀錄!E5:E200,"是")', "直接避免錯誤出車或漏單的次數"),
        ("16:30 後臨時改單件數", '=COUNTIF(事件例外紀錄!C5:C200,"16:30後臨時改單")', "評估收單後改期比例"),
        ("換車交接防撞單件數", '=COUNTIF(事件例外紀錄!C5:C200,"換車交接防撞單")', "評估兩階段換車實際使用率"),
        ("來源數字錯誤攔截件數", '=COUNTIF(事件例外紀錄!C5:C200,"來源數字錯誤攔截")', "評估護欄抓錯次數"),
        ("平均單件處理耗時（分）", '=IFERROR(AVERAGE(事件例外紀錄!F5:F200),0)', "檢驗看板是否縮短異常處理時間"),
    ]
    _style_header_row(ws_sum, 3, list(summary_rows[0]), [28, 18, 36])
    for idx, (label, formula, note) in enumerate(summary_rows[1:], start=4):
        ws_sum.cell(idx, 1, label).font = _BOLD
        c_val = ws_sum.cell(idx, 2, formula)
        c_val.alignment = Alignment(horizontal="center")
        ws_sum.cell(idx, 3, note)
        for col_i in range(1, 4):
            ws_sum.cell(idx, col_i).border = _BORDER

    wb.save(path)
    return path


def build_all(output_dir: Path | None = None) -> tuple[Path, Path]:
    target = output_dir or OUT_DIR
    target.mkdir(parents=True, exist_ok=True)
    p1 = build_source_batch_xlsx(target / "來源批次表.xlsx")
    p2 = build_exception_log_xlsx(target / "事件例外表.xlsx")
    return p1, p2


if __name__ == "__main__":
    a, b = build_all()
    print(f"已產生：{a}\n已產生：{b}")
