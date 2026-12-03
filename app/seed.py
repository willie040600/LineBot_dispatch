"""內建 5 筆 100% 虛構匿名示範情境（專供蕭老闆現場體驗核心防漏機制）。"""
from __future__ import annotations

import os

from . import clock, db, service


def ensure_seeded() -> bool:
    """若資料庫尚未有任何訂單，自動載入 5 筆虛構示範情境。"""
    if os.environ.get("TAISONG_DEMO_MODE", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    with db.reading() as conn:
        row = db.one(conn, "SELECT COUNT(*) AS cnt FROM orders")
        if row and int(row["cnt"]) > 0:
            return False
    seed_demo_data(backup_first=False)
    return True


def seed_demo_data(backup_first: bool = True) -> dict:
    """重置資料庫並重建 5 筆虛構示範情境（含 16:30 收單快照與 17:24 事後異動）。"""
    if backup_first and db.db_path().exists():
        try:
            db.backup()
        except Exception as exc:
            raise db.BackupFailedError(
                f"備份失敗，已中止重設，現有資料完全未變更：{exc}"
            ) from exc

    with db.transaction() as conn:
        # LINE 收件紀錄引用訂單與附件，要先清；群組角色設定屬於系統設定，保留不動。
        for tbl in ("line_events", "order_line_messages", "push_logs", "audit_logs", "snapshots", "trips", "order_items", "orders", "attachments"):
            conn.execute(f"DELETE FROM {tbl}")
            conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (tbl,))

    # 情境一（#1201-001）：重量加總矛盾紅燈（明細加總 4,029 kg vs 客戶表頭 3,119 kg）
    with clock.at("2026-12-01T14:15:00"):
        service.create_order({
            "business_date": "2026-12-01",
            "customer": "北區電子廠 A",
            "origin": "龜山科技園區 A 倉",
            "destination": "桃園國際物流中心",
            "ship_date": "2026-12-01",
            "date_text": "12/01 (週二)",
            "fleet_type": "大車",
            "stated_weight": 3119,
            "stated_pieces": 15,
            "pallet_text": "15板",
            "note": "客戶 Excel 表頭仍沿用舊總重 3,119 kg，請電聯確認實際重量再派車",
            "source": "excel",
            "source_text": "北區電子廠 A 派車單 Excel：表頭總重 3,119 kg，明細三筆合計 4,029 kg",
            "items": [
                {"name": "主機板成品箱 A 批", "quantity": 6, "unit": "板", "weight_kg": 1480, "pallet_text": "6板", "note": "不可疊壓"},
                {"name": "伺服器電源模組 B 批", "quantity": 5, "unit": "板", "weight_kg": 1325, "pallet_text": "5板", "note": "防潮膜已包"},
                {"name": "散熱機構件 C 批", "quantity": 4, "unit": "板", "weight_kg": 1224, "pallet_text": "4板", "note": "急件優先卸"},
            ],
        }, actor="小美(內勤)")

    # 情境二（#1201-002）：多車拆分（26T 大車已出車 + 17T 副車待派車 → 母單不早關）
    with clock.at("2026-12-01T14:40:00"):
        o2 = service.create_order({
            "business_date": "2026-12-01",
            "customer": "中壢工業區倉 B",
            "origin": "中壢工業區 B 棟碼頭",
            "destination": "台北港保稅倉",
            "ship_date": "2026-12-01",
            "date_text": "12/01 (週二)",
            "fleet_type": "大車",
            "stated_weight": 18500,
            "stated_pieces": 22,
            "pallet_text": "22板",
            "note": "貨量超過單台 26T 載重上限，拆 26T 大車＋17T 中車雙車分載",
            "source": "line_text",
            "source_text": "中壢工業區倉 B 急件 22板 18,500kg，拆兩台車送台北港",
            "items": [
                {"name": "外銷棧板貨第一批（26T）", "quantity": 14, "unit": "板", "weight_kg": 12000, "pallet_text": "14板"},
                {"name": "外銷棧板貨第二批（17T）", "quantity": 8, "unit": "板", "weight_kg": 6500, "pallet_text": "8板"},
            ],
            "auto_verify_if_clean": True,
        }, actor="小美(內勤)")
        o2 = service.add_trip(o2["id"], {
            "leg_type": "outbound",
            "truck_type": "26T 大車",
            "fleet_type": "大車",
            "trip_date": "2026-12-01",
            "load_note": "第一批 14板 / 12,000 kg",
            "driver": "陳志明",
            "status": "in_transit",
        }, actor="小美(內勤)")
        service.add_trip(o2["id"], {
            "leg_type": "outbound",
            "truck_type": "17T 中車",
            "fleet_type": "跨隊支援",
            "trip_date": "2026-12-01",
            "load_note": "第二批 8板 / 6,500 kg（待指派副車司機）",
            "driver": "",
            "status": "pending",
        }, actor="小美(內勤)")

    # 情境三（#1201-003）：兩階段換車交接（原司機王大勇待確認取消，新司機林志強待命鎖定）
    with clock.at("2026-12-01T15:10:00"):
        o3 = service.create_order({
            "business_date": "2026-12-01",
            "customer": "桃園倉 C",
            "origin": "桃園大園發貨倉 C",
            "destination": "新竹科學園區南門",
            "ship_date": "2026-12-01",
            "date_text": "12/01 (週二)",
            "fleet_type": "大車",
            "stated_weight": 6200,
            "stated_pieces": 8,
            "pallet_text": "8板",
            "note": "精密包材需氣墊車廂，進場前 20 分鐘致電警衛室",
            "source": "line_text",
            "source_text": "桃園倉 C → 新竹園區 8板 6,200kg 12/01 下午場",
            "items": [
                {"name": "精密機台零組件", "quantity": 8, "unit": "板", "weight_kg": 6200, "pallet_text": "8板"},
            ],
            "auto_verify_if_clean": True,
        }, actor="阿傑(調度)")
        o3 = service.add_trip(o3["id"], {
            "leg_type": "outbound",
            "truck_type": "26T 大車",
            "fleet_type": "大車",
            "trip_date": "2026-12-01",
            "load_note": "整車 8板",
            "driver": "王大勇",
            "status": "acked",
        }, actor="阿傑(調度)")
        trip3_id = o3["trips"][0]["id"]
        service.initiate_handoff(
            trip3_id,
            standby_driver="林志強",
            reason="王大勇前趟塞車延誤，需確認取消後再由林志強接手",
            actor="阿傑(調度)",
        )

    # 情境四前段：15:50 先建好原單，16:30 拍下收單快照，17:24 發生 16:30 後臨時改期＋跨日回程
    with clock.at("2026-12-01T15:50:00"):
        o4 = service.create_order({
            "business_date": "2026-12-01",
            "customer": "龜山製造廠 D",
            "origin": "龜山工業區 D 廠",
            "destination": "林口轉運站",
            "ship_date": "2026-12-02",
            "date_text": "12/02 (週三)",
            "fleet_type": "小車",
            "stated_weight": 1850,
            "stated_pieces": 4,
            "pallet_text": "4板",
            "note": "小車 3.5T 派送，含尾門升降",
            "source": "line_text",
            "source_text": "龜山製造廠 D → 林口轉運站 4板 1,850kg 12/02",
            "items": [
                {"name": "塑膠射出成品箱", "quantity": 4, "unit": "板", "weight_kg": 1850, "pallet_text": "4板"},
            ],
            "auto_verify_if_clean": True,
        }, actor="小美(內勤)")
        service.add_trip(o4["id"], {
            "leg_type": "outbound",
            "truck_type": "3.5T 小車",
            "fleet_type": "小車",
            "trip_date": "2026-12-02",
            "load_note": "去程 4板 1,850kg",
            "driver": "黃國華",
            "status": "dispatched",
        }, actor="小美(內勤)")

    # 情境五（#1201-005）：圖文數量矛盾（1板 vs 1板+1箱）＋日期星期錯誤（12/04 週三，實為週五）
    with clock.at("2026-12-01T16:10:00"):
        service.create_order({
            "business_date": "2026-12-01",
            "customer": "平鎮物流中心 E",
            "origin": "平鎮區工業二路 E 倉",
            "destination": "觀音工業區代工廠",
            "ship_date": "2026-12-04",
            "date_text": "12/04 (週三)",
            "fleet_type": "小車",
            "stated_weight": 780,
            "stated_pieces": None,
            "pallet_text": "1板",
            "note": "現場貨照標註實為 1板+1箱，且客戶群組寫 12/04 (週三) 需再次確認日期",
            "source": "bonsai_27b_draft",
            "source_text": "平鎮物流中心 E：12/04 (週三) 送觀音 1板 780kg（照片標註 1板+1箱）",
            "items": [
                {"name": "封裝零料（依現場照）", "quantity": 1, "unit": "板", "weight_kg": 780, "pallet_text": "1板+1箱", "note": "多一箱散貨"},
            ],
        }, actor="小美(內勤)")

    # 拍攝 16:30 收單快照
    with clock.at("2026-12-01T16:30:00"):
        service.capture_1630_snapshot(actor="蕭老闆(督導)")

    # 情境四後段（17:24）：16:30 快照後客戶 @All 臨時改期＋新增 12/07 空板回收回程車次
    with clock.at("2026-12-01T17:24:00"):
        # 去程車已派給司機，改期會同步車次日期，並自動停在「異動待通知」供老闆看一鍵推播。
        latest_o4 = service.get_order_by_id(o4["id"], include_audit=False)
        service.update_order(o4["id"], {
            "version": latest_o4["version"],
            "ship_date": "2026-12-03",
            "return_date": "2026-12-07",
            "date_text": "12/03 (週四)",
            "note": "17:24 客戶群組 @All 通知改期至 12/03 出貨，並加掛 12/07 空板返倉回程",
        }, actor="小美(內勤)")
        service.add_trip(o4["id"], {
            "leg_type": "return",
            "truck_type": "3.5T 小車",
            "fleet_type": "小車",
            "trip_date": "2026-12-07",
            "origin": "林口轉運站",
            "destination": "龜山工業區 D 廠",
            "load_note": "跨日回程：回收 4 組專用塑膠棧板",
            "driver": "",
            "status": "pending",
        }, actor="小美(內勤)")

    return {"seeded": True, "order_count": 5}
