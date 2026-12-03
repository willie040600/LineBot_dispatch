"""文字、數字、日期、板數與重量的共用解析工具（純規則，不依賴 AI）。"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

WEEKDAYS = "一二三四五六日"

# 全形英數與符號轉半形；中文標點「，；！？：」保留原樣。
_FULLWIDTH: dict[int, Any] = {
    code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F) if chr(code) not in "，；！？："
}
_FULLWIDTH[0x3000] = " "
_FULLWIDTH[ord("㎏")] = "kg"


def norm(value: Any) -> str:
    return "" if value is None else str(value).translate(_FULLWIDTH)


# ---------------------------------------------------------------- 數字與重量
def to_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    match = re.search(r"-?\d[\d,]*(?:\.\d+)?", norm(value))
    return float(match.group().replace(",", "")) if match else None


def fmt_number(value: Any) -> str:
    number = to_number(value)
    if number is None:
        return ""
    return f"{number:,.2f}".rstrip("0").rstrip(".")


WEIGHT_RE = re.compile(
    r"(?<![\d.])(\d[\d,]*(?:\.\d+)?)\s*(kgs?|公斤|公噸|噸)(?!\s*(?:[大中小貨拖]?車|級))",
    re.IGNORECASE,
)


def weight_from_match(match: re.Match[str]) -> float:
    number = float(match.group(1).replace(",", ""))
    return number * 1000 if "噸" in match.group(2) else number


def to_weight_kg(value: Any) -> float | None:
    """數字視為公斤；文字可寫「1,200 kg」或「1.2 噸」。"""
    match = WEIGHT_RE.search(norm(value)) if isinstance(value, str) else None
    return weight_from_match(match) if match else to_number(value)


# ---------------------------------------------------------------- 板數／箱數
_NUM = r"(?:\d[\d,]*(?:\.\d+)?|[一二兩三四五六七八九十]{1,3})"
_UNIT = (
    r"(?:(?:[個片]\s*)?棧板|板(?![車橋])|箱(?![型車])|件|包|桶|[捲卷]|袋"
    r"|台(?!\s*[大中小貨]?車)|組|支|個)"
)
QTY_EXPR_RE = re.compile(
    rf"(?<![\d.第每一二兩三四五六七八九十]){_NUM}\s*{_UNIT}"
    rf"(?:\s*(?:\+|加|及|和|與)\s*{_NUM}\s*{_UNIT})*"
)
_QTY_ONE_RE = re.compile(rf"({_NUM})\s*({_UNIT})")
_CLAUSE_RE = re.compile(r"[，；;。、\n|｜]|,(?!\d{3}(?!\d))")
# 這些片語說的是空板回收或包裝方式，不是這趟貨的板數。
_NOT_CARGO_RE = re.compile(r"空板|空棧板|回收|回程|返程|返倉|退貨|每[板箱件]")
PACK_UNITS = ("板", "箱")
_CN_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"兩": 2}


def _qty_number(text: str) -> float:
    if text[0].isdigit():
        return float(text.replace(",", ""))
    if "十" in text:
        tens, _, ones = text.partition("十")
        return float(_CN_DIGITS.get(tens, 1) * 10 + _CN_DIGITS.get(ones, 0))
    return float(_CN_DIGITS.get(text[0], 0))


def norm_unit(unit: Any) -> str:
    text = norm(unit).strip()
    return "板" if text.endswith("棧板") else text


def quantities(expression: str) -> dict[str, float]:
    """「1板+1箱」→ {"板": 1, "箱": 1}"""
    result: dict[str, float] = {}
    for number, unit in _QTY_ONE_RE.findall(norm(expression)):
        key = norm_unit(unit)
        result[key] = result.get(key, 0) + _qty_number(number)
    return result


def clauses(text: Any) -> list[str]:
    return [part.strip() for part in _CLAUSE_RE.split(norm(text)) if part.strip()]


def cargo_quantity_expressions(text: Any) -> list[str]:
    found: list[str] = []
    for clause in clauses(text):
        if not _NOT_CARGO_RE.search(clause):
            found.extend(m.group().strip() for m in QTY_EXPR_RE.finditer(clause))
    return found


def pack_only(values: dict[str, float]) -> dict[str, float]:
    return {unit: qty for unit, qty in values.items() if unit in PACK_UNITS}


def pack_claims(text: Any) -> list[dict[str, float]]:
    claims = (pack_only(quantities(expr)) for expr in cargo_quantity_expressions(text))
    return [claim for claim in claims if claim]


def merge_quantities(values: list[dict[str, float]]) -> dict[str, float]:
    merged: dict[str, float] = {}
    for value in values:
        for unit, qty in value.items():
            merged[unit] = merged.get(unit, 0) + qty
    return merged


def fmt_quantities(values: dict[str, float]) -> str:
    ordered = [u for u in PACK_UNITS if u in values] + [u for u in values if u not in PACK_UNITS]
    return "+".join(f"{fmt_number(values[unit])}{unit}" for unit in ordered)


# ---------------------------------------------------------------- 日期與星期
DATE_RE = re.compile(
    r"(?:(?:週|周|星期|禮拜)\s*(?P<w0>[一二三四五六日天])\s*)?"
    r"(?<![\d/#])"
    r"(?:(?P<y>\d{3,4})\s*[/\-.年]\s*(?P<ym>\d{1,2})\s*[/\-.月]\s*(?P<yd>\d{1,2})"
    r"|(?P<m>\d{1,2})\s*[/月]\s*(?P<d>\d{1,2}))"
    r"(?![\d/])\s*[日號]?"
    r"(?:\s*\(\s*(?P<w2>[一二三四五六日天])\s*\)"
    r"|\s*[(\[]?\s*(?:週|周|星期|禮拜)\s*(?P<w1>[一二三四五六日天])\s*[)\]]?)?"
)


@dataclass(frozen=True)
class DateMention:
    raw: str
    value: date | None  # None 代表日曆上沒有這一天
    weekday: int | None
    start: int


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def find_dates(text: Any, reference: date) -> list[DateMention]:
    """找出文字中的日期；沒寫年份時採最接近 reference 的年份，三碼年份視為民國年。"""
    mentions = []
    for match in DATE_RE.finditer(norm(text)):
        if match.group("y"):
            year = int(match.group("y"))
            year = year + 1911 if year < 1911 else year
            value = _safe_date(year, int(match.group("ym")), int(match.group("yd")))
        else:
            month, day = int(match.group("m")), int(match.group("d"))
            options = [
                candidate
                for year in (reference.year - 1, reference.year, reference.year + 1)
                if (candidate := _safe_date(year, month, day))
            ]
            value = min(options, key=lambda d: abs((d - reference).days), default=None)
        word = match.group("w1") or match.group("w2") or match.group("w0")
        weekday = WEEKDAYS.index("日" if word == "天" else word) if word else None
        mentions.append(DateMention(match.group().strip(), value, weekday, match.start()))
    return mentions


def to_date(value: Any, reference: date) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    return next((m.value for m in find_dates(value, reference) if m.value), None)


_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def parse_iso_date(value: Any) -> date | None:
    """只接受 YYYY-MM-DD 且日曆上真的存在的日期（新版 Python 的 fromisoformat 較寬鬆，故先比對格式）。"""
    text = str(value or "")
    if not _ISO_DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def fmt_date(value: Any) -> str:
    """2026-12-04 → 12/04（週五）"""
    if not value:
        return ""
    try:
        day = value if isinstance(value, date) else date.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return f"{day:%m/%d}（週{WEEKDAYS[day.weekday()]}）"
