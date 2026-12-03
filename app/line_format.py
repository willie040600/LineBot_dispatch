"""標準化 LINE 群組訊息格式化與單向 LINE Push 推播模組（免公開網址／免 Webhook）。"""
from __future__ import annotations

import os
from typing import Any

import httpx

from . import http_tls
from . import textutil as tu

STATUS_LABELS = {
    "pending_verify": "待核對",
    "ready_dispatch": "待派車",
    "dispatched_unacked": "已派未確認",
    "changed_notify": "異動待通知",
    "in_progress": "出車中",
    "completed": "已完成",
    "archived": "已封存",
    "cancelled": "已取消",
}

TRIP_STATUS_LABELS = {
    "pending": "待派車",
    "dispatched": "已派未確認",
    "acked": "司機已確認",
    "in_transit": "運送中",
    "completed": "已完成",
}


def _weight_text(order: dict[str, Any]) -> str:
    """只有每筆明細都有重量時，明細加總才能當總重；否則用客戶總重，或標明是部分小計。"""
    items = order.get("items") or []
    complete = bool(items) and all(tu.to_number(i.get("weight_kg")) is not None for i in items)
    computed = order.get("computed_weight")
    stated = order.get("stated_weight")
    if computed and complete:
        return f"{tu.fmt_number(computed)} kg"
    if stated is not None:
        return f"{tu.fmt_number(stated)} kg"
    if computed:
        return f"明細部分小計 {tu.fmt_number(computed)} kg（尚有明細未填重量）"
    return ""


def format_line_message(order: dict[str, Any]) -> str:
    """產生一鍵複製回 LINE 群組的標準化派車訊息（含唯一單號與版本號）。"""
    tags = []
    if order.get("post_1630"):
        tags.append("16:30後異動")
    if order.get("status") == "changed_notify":
        tags.append("請留意最新版")
    tag_str = f" [{'｜'.join(tags)}]" if tags else ""

    reds = [g for g in order.get("guardrails", []) if g.get("level") == "red" and not g.get("resolved")]
    pending_verify = (not order.get("verified") or order.get("unresolved_red_count", 0) > 0
                      or bool(reds) or order.get("status") == "pending_verify")
    dispatched = [t for t in order.get("trips", [])
                  if t.get("status") in ("dispatched", "acked", "in_transit", "completed")]
    official = not pending_verify and bool(dispatched)
    title = ("【已收單・待核對・尚未派車】" if pending_verify else
             "【台崧派單】" if official else "【已收單・已核對・尚未派車】")
    header = f"{order['order_no']} v{order['version']}{tag_str}"
    lines = [
        f"{title}{header}",
        f"客戶：{order.get('customer') or '（未填）'}",
        f"路線：{order.get('origin') or '（未填）'} → {order.get('destination') or '（未填）'}",
        f"出車日：{tu.fmt_date(order.get('ship_date')) or '（未填）'}",
    ]
    if order.get("return_date"):
        lines.append(f"回程日：{tu.fmt_date(order['return_date'])}")

    qty_parts = []
    if order.get("pallet_text"):
        qty_parts.append(order["pallet_text"])
    if order.get("stated_pieces") is not None:
        qty_parts.append(f"{tu.fmt_number(order['stated_pieces'])}件")
    if weight_text := _weight_text(order):
        qty_parts.append(weight_text)
    if qty_parts:
        lines.append(f"貨量：{' ／ '.join(qty_parts)}")

    if pending_verify:
        lines.append("待核對事項：")
        lines.extend(f"  ⛔ {g['title']}：{g['message']}" for g in reds)
        if not reds:
            lines.append("  尚待內勤確認訂單內容及紅燈處理情形。")

    trips = dispatched if official else []
    if trips:
        lines.append("車次安排：")
        for idx, t in enumerate(trips, 1):
            leg = "回程" if t.get("leg_type") == "return" else "去程"
            truck = t.get("truck_type") or t.get("fleet_type") or "未定車型"
            drv = t.get("driver") or "尚未指派司機"
            st = TRIP_STATUS_LABELS.get(t.get("status", ""), t.get("status", ""))
            extra = ""
            if t.get("handoff_status") == "handoff_pending_cancel_ack":
                extra = "（換車待原司機確認取消，新司機尚未放行）"
            lines.append(
                f"  {idx}. [{leg}] {truck}｜{tu.fmt_date(t.get('trip_date'))}｜司機：{drv}（{st}）{extra}"
            )

    if order.get("note"):
        lines.append(f"備註：{order['note']}")

    lines.append("※ 請司機收到後回覆「+1 / 收到」以利內勤登錄確認。" if official else
                 "※ 本訊息僅確認收單，尚未安排車輛，請勿據此出車。")
    return "\n".join(lines)


def build_reminder_message(order: dict[str, Any], custom_note: str = "") -> str:
    """產生單向 LINE 提醒推播文字。"""
    prefix = "【台崧異動通知】" if order.get("status") == "changed_notify" else "【台崧派單】"
    base = format_line_message(order).replace("【台崧派單】", prefix, 1)
    if custom_note.strip():
        body, ending = base.rsplit("\n", 1)
        return f"{body}\n補充提醒：{custom_note.strip()}\n{ending}"
    return base


def format_roster(roster: dict[str, Any]) -> str:
    """可直接貼回 LINE；支援參照與待辦都不計入本隊執行車次。"""
    counts = roster["counts"]
    lines = [f"【{roster['roster_time']} {roster['fleet']}總表】{roster['ship_date']}",
             f"本隊執行 {counts['execution_trips']} 趟／{counts['drivers']} 位司機｜"
             f"他隊支援參照 {counts['support_references']} 趟｜待處理 {counts['pending']} 筆"]

    def trip_text(row: dict[str, Any]) -> str:
        leg = "回程" if row["leg_type"] == "return" else "去程"
        load = row["load_note"] or "本趟貨量待補"
        total = " ／ ".join(v for v in (row["cargo"], row["order_weight"]) if v)
        return (f"{row['order_no']} v{row['version']} 車次{row['seq'] or '待安排'} [{leg}] "
                f"{row['origin']} → {row['destination']}｜{load}"
                + (f"（母單總量：{total}）" if total else "")
                + f"｜{row['truck_type']}｜{row['status_label']}")

    lines.append("\n一、本隊執行車次")
    for group in roster["execution_groups"]:
        lines.append(f"司機：{group['driver']}（{len(group['trips'])} 趟）")
        for row in group["trips"]:
            lines.append("  • " + trip_text(row) + (" [支援他隊]" if row["support_other_fleet"] else ""))
    if not roster["execution_groups"]:
        lines.append("目前無已派車次")
    lines.append("\n二、他隊支援參照列（不計入本隊執行車次）")
    for row in roster["support_references"]:
        lines.append(f"• {trip_text(row)}｜{row['reference_label']}")
    if not roster["support_references"]:
        lines.append("無")
    lines.append("\n三、待派／待核對／換車待確認清單【尚未可出車】")
    for row in roster["pending"]:
        lines.append(f"• {trip_text(row)}｜{'、'.join(row['reasons'])}｜尚未可出車")
    if not roster["pending"]:
        lines.append("無")
    lines.append("\n四、相關跨日回程提醒（不計入當日執行車次）")
    for row in roster["future_returns"]:
        lines.append(f"• {row['order_no']} v{row['version']}｜{row['trip_date']} "
                     f"{row['origin']} → {row['destination']}｜"
                     f"{row['executing_fleet'] or '車隊待確認'}｜{row['status_label']}")
    if not roster["future_returns"]:
        lines.append("無")
    return "\n".join(lines)


def dispatch_one_way_push(message: str, dry_run: bool = True) -> tuple[str, str]:
    """單向 LINE Push（只送出、不接收 Webhook）；預設 dry_run=True 安全預覽。"""
    if dry_run:
        return "preview", "已產生提醒預覽並留存紀錄，尚未發送至 LINE"

    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    target = os.environ.get("LINE_DEFAULT_TO", "").strip()
    if not token or not target:
        return (
            "not_configured",
            "尚未設定 LINE 發送帳號與收件群組，已留存紀錄，可複製文字貼回群組",
        )

    try:
        # verify 用系統憑證清單（防毒攔截 HTTPS 時才連得上），仍然完整驗證憑證。
        with httpx.Client(timeout=10.0, verify=http_tls.system_ssl_context()) as client:
            resp = client.post(
                "https://api.line.me/v2/bot/message/push",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"to": target, "messages": [{"type": "text", "text": message[:4900]}]},
            )
            if resp.status_code == 200:
                return "sent", "已發送 LINE 提醒"
            return "failed", "LINE 未接受本次提醒，請檢查發送設定後再試。"
    except Exception as exc:
        return "failed", "暫時無法連線至 LINE，請稍後再試。"
