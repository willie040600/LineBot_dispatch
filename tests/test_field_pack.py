"""驗證 12 月現場試記兩張 Excel 範本產生與統計分析腳本。"""
from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook

from field_pack.analyze_field import analyze_field_pack, render_markdown
from field_pack.build_field_pack import build_all


def test_build_and_analyze_field_pack(tmp_path: Path):
    src_path, exc_path = build_all(tmp_path)
    assert src_path.exists()
    assert exc_path.exists()

    wb1 = load_workbook(src_path)
    assert "來源批次紀錄" in wb1.sheetnames
    assert "統計摘要" in wb1.sheetnames
    assert len(wb1["來源批次紀錄"].data_validations.dataValidation) >= 5

    wb2 = load_workbook(exc_path)
    assert "事件例外紀錄" in wb2.sheetnames
    assert "例外統計" in wb2.sheetnames
    assert len(wb2["事件例外紀錄"].data_validations.dataValidation) >= 4

    stats = analyze_field_pack(src_path, exc_path)
    assert stats["total_batches"] == 4
    assert stats["post_1630_count"] == 1
    assert stats["error_total"] == 2
    assert stats["total_exceptions"] == 3
    assert stats["prevented_exceptions"] == 3

    md = render_markdown(stats)
    assert "桃園台崧物流｜12 月現場試記統計摘要" in md
    assert "攔截率 **100.0%**" in md
