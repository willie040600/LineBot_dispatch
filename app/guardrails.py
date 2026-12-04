"""派車前檢核：同樣的資料永遠得到同樣的結果，不經過 AI。

紅燈：必須修正，或由人工填寫覆核理由後才能派車。
    overridable=False 的紅燈（缺客戶、起訖地、出車日、日期欄位無效、日期先後顛倒）只能修正。
黃燈：提醒，不擋派車。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from . import clock
from . import textutil as tu

WEIGHT_TOLERANCE_KG = 0.5


def _finding(
    code: str, level: str, title: str, message: str, field: str, overridable: bool = True
) -> dict[str, Any]:
    return {
        "code": code,
        "level": level,
        "title": title,
        "message": message,
        "field": field,
        "overridable": overridable,
        "resolved": False,
        "resolution_note": "",
    }


def run(order: dict[str, Any]) -> list[dict[str, Any]]:
    items = order.get("items") or []
    trips = order.get("trips") or []
    return [
        *_check_required(order),
        *_check_weight(order, items),
        *_check_pieces(order, items),
        *_check_quantity_text(order, items),
        *_check_item_quantity_text(items),
        *_check_date_fields(order, trips),
        *_check_dates(order, trips),
    ]


def unresolved_reds(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in findings if f["level"] == "red" and not f["resolved"]]


def computed_weight(items: list[dict[str, Any]]) -> float | None:
    weights = [w for i in items if (w := tu.to_number(i.get("weight_kg"))) is not None]
    return round(sum(weights), 3) if weights else None


# ---------------------------------------------------------------- 必填欄位
def _check_required(order: dict[str, Any]) -> list[dict[str, Any]]:
    required = (
        ("customer", "客戶"),
        ("origin", "起點"),
        ("destination", "迄點"),
        ("ship_date", "出車日"),
    )
    return [
        _finding(
            f"MISSING_{field.upper()}", "red", f"缺少{label}",
            f"「{label}」未填，補上後才能派車。", field, overridable=False,
        )
        for field, label in required
        if not str(order.get(field) or "").strip()
    ]


# ---------------------------------------------------------------- 重量
def _check_weight(order: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found = []
    stated = tu.to_number(order.get("stated_weight"))
    weights = [tu.to_number(item.get("weight_kg")) for item in items]
    invalid = [n for n, w in enumerate(weights, 1) if w is not None and w <= 0]
    missing = [n for n, w in enumerate(weights, 1) if w is None]
    total = computed_weight(items)

    if stated is not None and stated <= 0:
        found.append(_finding(
            "NON_POSITIVE_WEIGHT", "red", "總重不合理",
            f"客戶總重為 {tu.fmt_number(stated)} kg，必須大於 0。", "stated_weight",
        ))
    if invalid:
        found.append(_finding(
            "ITEM_NON_POSITIVE_WEIGHT", "red", "明細重量不合理",
            f"第 {'、'.join(map(str, invalid))} 筆明細重量小於或等於 0。", "items",
        ))
    if stated is None and total is None:
        found.append(_finding(
            "MISSING_WEIGHT", "red", "缺少重量",
            "總重與明細重量都沒有填，無法判斷該派多大的車。", "stated_weight",
        ))
    elif stated is None:
        found.append(_finding(
            "MISSING_STATED_WEIGHT", "yellow", "客戶未提供總重",
            f"目前只有明細加總 {tu.fmt_number(total)} kg，請向客戶確認。", "stated_weight",
        ))
    if missing and (total is not None or stated is None):
        found.append(_finding(
            "ITEM_MISSING_WEIGHT", "yellow", "部分明細沒有重量",
            f"第 {'、'.join(map(str, missing))} 筆明細沒有重量，加總無法完整核對。", "items",
        ))
    if stated is not None and stated > 0 and total is not None:
        difference = total - stated
        # 有明細缺重量時，加總偏低屬正常；加總反而超過總重就一定有誤。
        comparable = not missing or difference > 0
        if comparable and abs(difference) > WEIGHT_TOLERANCE_KG:
            found.append(_finding(
                "WEIGHT_SUM_MISMATCH", "red", "重量加總不符",
                f"明細 {len(items) - len(missing)} 筆加總 {tu.fmt_number(total)} kg，"
                f"客戶總重寫 {tu.fmt_number(stated)} kg，"
                f"相差 {tu.fmt_number(abs(difference))} kg。",
                "stated_weight",
            ))
    return found


# ---------------------------------------------------------------- 件數
def _check_pieces(order: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found = []
    stated = tu.to_number(order.get("stated_pieces"))
    amounts = [tu.to_number(item.get("quantity")) for item in items]
    invalid = [n for n, q in enumerate(amounts, 1) if q is not None and q <= 0]
    missing = [
        n for n, (item, q) in enumerate(zip(items, amounts), 1)
        if q is None and not tu.quantities(item.get("pallet_text") or "")
    ]

    if stated is not None and stated <= 0:
        found.append(_finding(
            "NON_POSITIVE_PIECES", "red", "總件數不合理",
            f"總件數為 {tu.fmt_number(stated)}，必須大於 0。", "stated_pieces",
        ))
    if invalid:
        found.append(_finding(
            "ITEM_NON_POSITIVE_QUANTITY", "red", "明細數量不合理",
            f"第 {'、'.join(map(str, invalid))} 筆明細數量小於或等於 0。", "items",
        ))
    if missing:
        found.append(_finding(
            "ITEM_MISSING_QUANTITY", "yellow", "部分明細沒有數量",
            f"第 {'、'.join(map(str, missing))} 筆明細沒有數量。", "items",
        ))
    if stated is None and not items and not tu.quantities(order.get("pallet_text") or ""):
        found.append(_finding(
            "MISSING_PIECES", "yellow", "沒有件數或板數",
            "總件數、板數與貨物明細都沒有填，請補上。", "stated_pieces",
        ))

    # 板、箱混裝時單位不同，不能直接相加比對。
    units = {tu.norm_unit(item.get("unit")) for item in items}
    if (
        stated is not None and stated > 0 and items and len(units) == 1
        and all(q is not None and q > 0 for q in amounts)
    ):
        total = sum(q for q in amounts if q is not None)
        if abs(total - stated) > 1e-6:
            found.append(_finding(
                "PIECES_SUM_MISMATCH", "red", "件數加總不符",
                f"明細數量加總 {tu.fmt_number(total)}，"
                f"客戶總件數寫 {tu.fmt_number(stated)}。",
                "stated_pieces",
            ))
    return found


# ---------------------------------------------------------------- 板數／箱數
def _item_pack_quantities(items: list[dict[str, Any]]) -> dict[str, float]:
    """只有每一筆明細都寫得出板或箱時，才能代表整張單的板箱數。"""
    values = []
    for item in items:
        value = tu.pack_only(tu.quantities(item.get("pallet_text") or ""))
        quantity = tu.to_number(item.get("quantity"))
        unit = tu.norm_unit(item.get("unit"))
        if not value and quantity is not None and quantity > 0 and unit in tu.PACK_UNITS:
            value = {unit: quantity}
        if not value:
            return {}
        values.append(value)
    return tu.merge_quantities(values)


def _claims_conflict(left: list[dict[str, float]], right: list[dict[str, float]]) -> bool:
    """比較兩個來源；一個來源分開寫多段時，也接受各段相加後相符。"""
    def options(claims: list[dict[str, float]]) -> list[dict[str, float]]:
        merged = tu.merge_quantities(claims)
        same = all(claim == claims[0] for claim in claims)
        return [claims[0], merged] if same else [merged]

    pairs = [(a, b) for a in options(left) for b in options(right)]
    # 例如「3板」與「60箱」可能只是包裝層級不同，沒有共同單位就不判定矛盾。
    if not any(set(a) & set(b) for a, b in pairs):
        return False
    return all(a != b for a, b in pairs)


def _check_quantity_text(
    order: dict[str, Any], items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    sources: list[tuple[str, list[dict[str, float]]]] = []
    declared = tu.pack_claims(order.get("pallet_text"))
    # Excel 的 source_text 是明細列的預覽，不是客戶另外宣稱的總數，不能拿單一列跟加總比。
    if (
        not declared
        and order.get("source") != "excel"
        and not str(order.get("pallet_text") or "").strip()
    ):
        declared = _declared_in_source_text(order.get("source_text"))
    if declared:
        sources.append(("客戶訊息", declared))
    if note_claims := tu.pack_claims(order.get("note")):
        sources.append(("備註", note_claims))
    if item_values := _item_pack_quantities(items):
        sources.append(("貨物明細", [item_values]))
    item_notes = [tu.pack_claims(item.get("note")) for item in items]
    if item_notes and all(item_notes):
        flat = [claim for claims in item_notes for claim in claims]
        sources.append(("明細備註", flat))

    conflict = any(
        _claims_conflict(sources[i][1], sources[j][1])
        for i in range(len(sources))
        for j in range(i + 1, len(sources))
    )
    if not conflict:
        return []
    described = "；".join(
        f"{name}寫「{'、'.join(tu.fmt_quantities(c) for c in claims)}」"
        for name, claims in sources
    )
    return [_finding(
        "QTY_TEXT_CONTRADICTION", "red", "板數／箱數不一致",
        f"{described}，請向客戶確認實際數量。", "pallet_text",
    )]


def _check_item_quantity_text(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一筆明細的「數量＋單位」必須與自己的板箱文字一致（只比較相同單位）。"""
    conflicts = []
    for line_no, item in enumerate(items, 1):
        quantity = tu.to_number(item.get("quantity"))
        unit = tu.norm_unit(item.get("unit"))
        pallet_text = str(item.get("pallet_text") or "").strip()
        if quantity is None or not unit:
            continue
        values = [tu.quantities(expr) for expr in tu.cargo_quantity_expressions(pallet_text)]
        claims = [{unit: value[unit]} for value in values if unit in value]
        if claims and _claims_conflict([{unit: quantity}], claims):
            conflicts.append(
                f"第 {line_no} 筆數量為 {tu.fmt_number(quantity)}{unit}，板箱欄寫「{pallet_text}」"
            )
    if not conflicts:
        return []
    return [_finding(
        "QTY_TEXT_CONTRADICTION", "red", "明細數量與板箱文字不一致",
        f"{'；'.join(conflicts)}，請向客戶確認實際數量。", "items",
    )]


def _declared_in_source_text(text: Any) -> list[dict[str, float]]:
    from .parsers import is_item_line  # parsers 也會用到檢核，避免循環匯入

    for line in str(text or "").splitlines():
        if not is_item_line(line):
            if claims := tu.pack_claims(line):
                return [claims[0]]
    return []


# ---------------------------------------------------------------- 日期
def _reference_date(order: dict[str, Any]) -> date:
    for field in ("ship_date", "business_date"):
        try:
            return date.fromisoformat(str(order.get(field)))
        except ValueError:
            continue
    return clock.today()


def _check_date_fields(
    order: dict[str, Any], trips: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """系統日期欄位必須是真實存在的 YYYY-MM-DD；無效時只能修正，不能用覆核說明放行。"""
    fields = [
        ("出車日", order.get("ship_date"), "ship_date"),
        ("回程日", order.get("return_date"), "return_date"),
        *(
            (f"車次 #{trip.get('seq') or n} 日期", trip.get("trip_date"), "trips")
            for n, trip in enumerate(trips, 1)
        ),
    ]
    return [
        _finding(
            "INVALID_DATE", "red", "日期欄位無效",
            f"{label}「{value}」不是有效的 YYYY-MM-DD 日期，請修正。", field, overridable=False,
        )
        for label, value, field in fields
        if str(value or "").strip() and tu.parse_iso_date(value) is None
    ]


def _check_dates(order: dict[str, Any], trips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found = []
    reference = _reference_date(order)
    date_text = order.get("date_text") or ""
    # 原始訊息會永久保留，所以只有在「原文日期」空白時才拿它檢查，修正後紅燈才能解除。
    primary = date_text or order.get("source_text") or ""

    seen: set[tuple[Any, ...]] = set()
    for text in (primary, order.get("note") or ""):
        for mention in tu.find_dates(text, reference):
            key = (mention.value, mention.weekday, mention.raw if not mention.value else "")
            if key in seen:
                continue
            seen.add(key)
            if mention.value is None:
                found.append(_finding(
                    "INVALID_DATE", "red", "日期不存在",
                    f"「{mention.raw}」不是有效日期，請向客戶確認。", "date_text",
                ))
            elif mention.weekday is not None and mention.weekday != mention.value.weekday():
                actual = tu.WEEKDAYS[mention.value.weekday()]
                found.append(_finding(
                    "DATE_WEEKDAY_MISMATCH", "red", "日期與星期不符",
                    f"寫的是「{mention.raw}」，但 {mention.value.isoformat()} "
                    f"是週{actual}，請確認正確日期。",
                    "date_text",
                ))

    ship_date = str(order.get("ship_date") or "")
    return_date = str(order.get("return_date") or "")
    mentioned = {m.value.isoformat() for m in tu.find_dates(date_text, reference) if m.value}
    if ship_date and mentioned and not mentioned & {ship_date, return_date}:
        found.append(_finding(
            "DATE_TEXT_DIFFERS", "yellow", "原文日期與出車日不同",
            f"客戶原文寫「{date_text}」，目前出車日是 {tu.fmt_date(ship_date)}。", "ship_date",
        ))

    # 無效日期已由 _check_date_fields 擋下，這裡只比較有效日期的先後。
    outbound_values = [ship_date, *(t.get("trip_date") for t in trips if t.get("leg_type") != "return")]
    return_values = [return_date, *(t.get("trip_date") for t in trips if t.get("leg_type") == "return")]
    outbound = [day for value in outbound_values if (day := tu.parse_iso_date(value))]
    returns = [day for value in return_values if (day := tu.parse_iso_date(value))]
    if outbound and returns and min(returns) < min(outbound):
        found.append(_finding(
            "RETURN_BEFORE_OUTBOUND", "red", "回程早於去程",
            f"回程 {tu.fmt_date(min(returns))} 早於去程 {tu.fmt_date(min(outbound))}。",
            "return_date", overridable=False,
        ))

    # 交貨日早於取貨日（例如「提貨延後一天」之後交貨日沒跟著動）：只提醒，不自動改日期
    pickup, delivery = tu.parse_iso_date(ship_date), tu.parse_iso_date(order.get("delivery_date"))
    if pickup and delivery and delivery < pickup:
        found.append(_finding(
            "DELIVERY_BEFORE_PICKUP", "yellow", "交貨日早於取貨日",
            f"交貨日 {tu.fmt_date(delivery)} 早於取貨日 {tu.fmt_date(pickup)}，請確認日期。",
            "delivery_date",
        ))
    return found
