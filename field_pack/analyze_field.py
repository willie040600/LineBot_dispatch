"""解析 12 月現場試記兩張 Excel（來源批次表.xlsx、事件例外表.xlsx）並產出繁體中文檢討摘要。"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
from typing import Any

from openpyxl import load_workbook


def _read_table(path: Path, sheet_name: str, header_row: int = 4) -> list[dict[str, Any]]:
    wb = load_workbook(path, data_only=True)
    ws = wb[sheet_name]
    headers = [str(ws.cell(header_row, c).value or "").strip() for c in range(1, ws.max_column + 1)]
    rows: list[dict[str, Any]] = []
    for r in range(header_row + 1, ws.max_row + 1):
        vals = [ws.cell(r, c).value for c in range(1, len(headers) + 1)]
        if not any(v is not None and str(v).strip() != "" for v in vals):
            continue
        rows.append(dict(zip(headers, vals)))
    return rows


def analyze_field_pack(source_xlsx: Path, exception_xlsx: Path) -> dict[str, Any]:
    batches = _read_table(source_xlsx, "來源批次紀錄")
    exceptions = _read_table(exception_xlsx, "事件例外紀錄")

    total_batches = len(batches)
    post_1630 = sum(1 for r in batches if str(r.get("收單時段") or "").strip() == "16:30後")
    channel_counts = Counter(str(r.get("來源管道") or "未填").strip() for r in batches)
    error_counts = Counter(
        str(r.get("來源原始錯漏類型") or "").strip()
        for r in batches
        if str(r.get("來源原始錯漏類型") or "").strip() not in ("", "無")
    )
    multi_truck = sum(1 for r in batches if str(r.get("是否多車拆分") or "").strip() == "是")
    cross_day = sum(1 for r in batches if str(r.get("是否跨日回程") or "").strip() == "是")
    durations = [float(r["建單核對耗時(秒)"]) for r in batches if isinstance(r.get("建單核對耗時(秒)"), (int, float))]

    total_exc = len(exceptions)
    prevented = sum(1 for r in exceptions if str(r.get("是否靠看板提前攔截") or "").strip() == "是")
    exc_types = Counter(str(r.get("例外類型") or "未填").strip() for r in exceptions)
    exc_mins = [float(r["處理耗時(分鐘)"]) for r in exceptions if isinstance(r.get("處理耗時(分鐘)"), (int, float))]

    return {
        "total_batches": total_batches,
        "post_1630_count": post_1630,
        "post_1630_ratio": round(post_1630 / total_batches * 100, 1) if total_batches else 0.0,
        "channel_counts": dict(channel_counts),
        "error_total": sum(error_counts.values()),
        "error_counts": dict(error_counts),
        "multi_truck_count": multi_truck,
        "cross_day_count": cross_day,
        "avg_intake_seconds": round(sum(durations) / len(durations), 1) if durations else 0.0,
        "total_exceptions": total_exc,
        "prevented_exceptions": prevented,
        "prevented_ratio": round(prevented / total_exc * 100, 1) if total_exc else 0.0,
        "exception_types": dict(exc_types),
        "avg_exception_minutes": round(sum(exc_mins) / len(exc_mins), 1) if exc_mins else 0.0,
    }


def render_markdown(stats: dict[str, Any]) -> str:
    lines = [
        "# 桃園台崧物流｜12 月現場試記統計摘要",
        "",
        "## 一、來源批次統計",
        f"- 總收單批次：**{stats['total_batches']}** 筆",
        f"- 16:30 後新增／異動：**{stats['post_1630_count']}** 筆（佔 **{stats['post_1630_ratio']}%**）",
        f"- 多車拆分：**{stats['multi_truck_count']}** 筆｜跨日回程：**{stats['cross_day_count']}** 筆",
        f"- 平均建單核對耗時：**{stats['avg_intake_seconds']} 秒**",
        f"- 檢核護欄抓出之原始錯漏：**{stats['error_total']}** 筆（分布：{stats['error_counts'] or '無'}）",
        f"- 來源管道分布：{stats['channel_counts'] or '無'}",
        "",
        "## 二、例外事件與防漏成效",
        f"- 例外事件總數：**{stats['total_exceptions']}** 件",
        f"- 靠看板提前攔截：**{stats['prevented_exceptions']}** 件（攔截率 **{stats['prevented_ratio']}%**）",
        f"- 平均例外處理耗時：**{stats['avg_exception_minutes']} 分鐘**",
        f"- 例外類型分布：{stats['exception_types'] or '無'}",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="分析台崧物流 12 月現場試記兩張 Excel 並輸出報告")
    base = Path(__file__).resolve().parent
    parser.add_argument("--source", type=Path, default=base / "來源批次表.xlsx")
    parser.add_argument("--exception", type=Path, default=base / "事件例外表.xlsx")
    parser.add_argument("--out", type=Path, default=base / "field_summary.md")
    args = parser.parse_args()

    stats = analyze_field_pack(args.source, args.exception)
    md = render_markdown(stats)
    args.out.write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
