"""桃園台崧物流「先登錄取號、再發 LINE」內網派車看板 FastAPI 主程式。"""
from __future__ import annotations

import base64
import binascii
import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from datetime import date
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import local_config

# 這台電腦自己的設定與金鑰（local_settings.env，不進 git）要先讀進環境變數，底下各模組才讀得到；已經存在的環境變數優先。
local_config.load()

from . import ai_draft, ai_jobs, ai_stats, clock, db, drivers, line_ingest, line_relay, line_send, parsers, scheduler, seed, service, settings, unassigned
from . import bot_apply  # noqa: F401  import 時註冊 AI 讀單工作的處理程式（ai_jobs.HANDLERS['order']）
from . import dispatch  # noqa: F401  import 時註冊派車配對工作的處理程式（ai_jobs.HANDLERS['dispatch']）

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def demo_mode_enabled() -> bool:
    """示範模式預設開啟；正式使用請設 TAISONG_DEMO_MODE=0，避免誤按重設清空訂單。"""
    value = os.environ.get("TAISONG_DEMO_MODE", "1").strip().lower()
    return value not in ("0", "false", "no", "off")


def background_enabled() -> bool:
    """背景執行緒（AI 工作佇列、排程）預設開啟；測試設 TAISONG_BACKGROUND=0 關掉，避免執行緒搶資料庫。"""
    value = os.environ.get("TAISONG_BACKGROUND", "1").strip().lower()
    return value not in ("0", "false", "no", "off")


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    if demo_mode_enabled():
        seed.ensure_seeded()
    # 上次關掉時還在處理的 AI 工作會卡在 running；先放回 pending。背景執行緒關掉時也要做。
    ai_jobs.reset_running()
    try:
        # 沒設定 LINE_RELAY_URL／LINE_RELAY_KEY 時不會啟動中繼站拉取。
        line_relay.start_from_env()
        if background_enabled():
            ai_jobs.start()
            scheduler.start()  # 定時提醒、快照、每日總表、自動結案、清理；放在 AI 工作佇列之後啟動
        yield
    finally:
        # 啟動的反過來停；每個 stop 都可以在沒啟動時呼叫。
        scheduler.stop()
        ai_jobs.stop()
        line_relay.stop()
        ai_draft.stop_local_bonsai()


app = FastAPI(
    title="桃園台崧物流｜內網派車看板",
    description="先登錄取號、再貼回 LINE；派車前自動核對、換車確認與草稿輔助。",
    version="1.5.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------- 區網密碼（TAISONG_WEB_PASSWORD）
# 看板預設聽 0.0.0.0，同一個網路的任何電腦都連得到。設了密碼就用瀏覽器內建的帳密視窗（HTTP Basic Auth）擋：
# 所有寫入（GET/HEAD 以外），以及看得到 LINE 原文、設定、附件、匯出檔的讀取。帳號隨便填，只比對密碼。
# 沒設密碼就跟以前一樣全部開放（本機自己用、測試）。
WEB_PASSWORD_ENV = "TAISONG_WEB_PASSWORD"
PROTECTED_READ_PREFIXES = ("/api/line/", "/api/settings", "/api/attachments", "/api/export/")


def _needs_password(request: Request) -> bool:
    return request.method not in ("GET", "HEAD") or request.url.path.startswith(PROTECTED_READ_PREFIXES)


def _password_ok(header: str, password: str) -> bool:
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return False
    try:
        _user, _, given = base64.b64decode(encoded.strip(), validate=True).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return False
    return hmac.compare_digest(given.encode("utf-8"), password.encode("utf-8"))


@app.middleware("http")
async def lan_basic_auth(request: Request, call_next):
    password = os.environ.get(WEB_PASSWORD_ENV, "")
    if password and _needs_password(request) and not _password_ok(request.headers.get("authorization", ""), password):
        return JSONResponse(
            status_code=401,
            content={"detail": "需要看板密碼", "code": "web_password_required"},
            headers={"WWW-Authenticate": 'Basic realm="taisong", charset="UTF-8"'},
        )
    return await call_next(request)


@app.exception_handler(service.VersionConflictError)
async def handle_version_conflict(_: Request, exc: service.VersionConflictError):
    return JSONResponse(
        status_code=409,
        content={"detail": exc.message, "code": exc.code, "latest": exc.latest},
    )


@app.exception_handler(db.AppError)
async def handle_app_error(_: Request, exc: db.AppError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.message, "code": exc.code},
    )


# ---------------------------------------------------------------- Pydantic Schemas
class ItemPayload(BaseModel):
    name: str = ""
    quantity: float | None = None
    unit: str = ""
    weight_kg: float | None = None
    pallet_text: str = ""
    note: str = ""


class OrderCreatePayload(BaseModel):
    customer: str = ""
    origin: str = ""
    destination: str = ""
    ship_date: str | None = None
    return_date: str | None = None
    date_text: str = ""
    fleet_type: str = "未指定"
    stated_weight: float | None = None
    stated_pieces: float | None = None
    pallet_text: str = ""
    note: str = ""
    internal_note: str = ""
    source: str = "manual"
    source_text: str = ""
    attachment_id: int | None = None
    pickup_time: str = ""
    delivery_date: str | None = None
    delivery_time: str = ""
    quantity_text: str = ""
    urgent: bool = False
    items: list[ItemPayload] = Field(default_factory=list)
    # 由 LINE 收件匣一鍵轉單時帶入；建單與標記已轉單在同一個交易完成。
    line_event_id: str | None = None
    actor: str = "內勤調度員"


class OrderUpdatePayload(BaseModel):
    version: int
    customer: str | None = None
    origin: str | None = None
    destination: str | None = None
    ship_date: str | None = None
    return_date: str | None = None
    date_text: str | None = None
    fleet_type: str | None = None
    stated_weight: float | None = None
    stated_pieces: float | None = None
    pallet_text: str | None = None
    note: str | None = None
    internal_note: str | None = None
    pickup_time: str | None = None
    delivery_date: str | None = None
    delivery_time: str | None = None
    quantity_text: str | None = None
    urgent: bool | None = None
    items: list[ItemPayload] | None = None
    actor: str = "內勤調度員"


class VerifyPayload(BaseModel):
    version: int
    resolution_note: str = ""
    actor: str = "內勤調度員"


class CompletePayload(BaseModel):
    version: int
    actor: str = "內勤調度員"


# 車次操作的 version 一律是「母單版本」；看板每次都會帶上，其他呼叫端可省略。
class TripCreatePayload(BaseModel):
    version: int | None = None
    leg_type: str = "outbound"
    truck_type: str = "26T 大車"
    fleet_type: str = "大車"
    executing_fleet: Literal["", "大車", "小車"] | None = None
    trip_date: str | None = None
    origin: str = ""
    destination: str = ""
    load_note: str = ""
    driver: str = ""
    status: str | None = None
    actor: str = "內勤調度員"


class TripUpdatePayload(BaseModel):
    version: int | None = None
    truck_type: str | None = None
    fleet_type: str | None = None
    executing_fleet: Literal["", "大車", "小車"] | None = None
    trip_date: str | None = None
    origin: str | None = None
    destination: str | None = None
    load_note: str | None = None
    driver: str | None = None
    status: str | None = None
    actor: str = "內勤調度員"


class HandoffInitiatePayload(BaseModel):
    version: int | None = None
    standby_driver: str
    reason: str = ""
    actor: str = "內勤調度員"


class HandoffConfirmPayload(BaseModel):
    version: int | None = None
    expected_previous_driver: str | None = None
    expected_standby_driver: str | None = None
    note: str = ""
    actor: str = "內勤調度員"


class LineReassignPayload(BaseModel):
    version: int | None = None
    choice: Literal["reassign", "add_truck"]
    actor: str = "內勤調度員"


class ParseTextPayload(BaseModel):
    text: str
    use_ai: bool = True


class PushRemindPayload(BaseModel):
    order_id: int
    custom_note: str = ""
    dry_run: bool = True
    actor: str = "內勤調度員"


class ActorPayload(BaseModel):
    actor: str = "內勤調度員"


class VersionedActorPayload(ActorPayload):
    version: int | None = None


class LineGroupPayload(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    role: Literal["ignored", "華碩", "專車", "客戶", "大車", "小車"] | None = None
    actor: str = "內勤調度員"


class MarkConvertedPayload(ActorPayload):
    order_id: int


class SettingsUpdatePayload(ActorPayload):
    values: dict[str, str]


class DriverCreatePayload(BaseModel):
    name: str
    aliases: str = ""
    line_user_id: str = ""
    fleet: str = ""
    area: str = ""
    active: bool = True


class DriverUpdatePayload(BaseModel):
    name: str | None = None
    aliases: str | None = None
    line_user_id: str | None = None
    fleet: str | None = None
    area: str | None = None
    active: bool | None = None


class LineSimulatePayload(ActorPayload):
    scenario: Literal["new_order", "echo_loop", "reply_change"]


# ---------------------------------------------------------------- Health & Board
@app.get("/api/sync/token")
def api_sync_token():
    return service.sync_token()


@app.get("/api/rosters/preview")
def api_roster_preview(ship_date: date, fleet: Literal["大車", "小車"]):
    return service.roster_preview(ship_date.isoformat(), fleet)


@app.get("/api/attachments/{attachment_id}")
def api_attachment(attachment_id: int, download: bool = False):
    row = service.get_attachment(attachment_id)
    disposition = "attachment" if download else "inline"
    return Response(content=row["data"], media_type=row["mime"], headers={
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(row['filename'], safe='')}",
        "Content-Security-Policy": "sandbox",
    })


@app.get("/api/health")
def health():
    orders = service.list_orders(include_archived=False, include_cancelled=False)
    snaps = service.list_snapshots()
    bonsai = ai_draft.bonsai_health()
    pending_line = service.sync_token()["pending_line_events"]
    return {
        "ok": True,
        "now": clock.now_iso(),
        "today": clock.today().isoformat(),
        "demo_mode": demo_mode_enabled(),
        "bonsai": bonsai,
        "line_relay": line_relay.status(),
        "ai_queue": ai_jobs.counts(),
        "pending_line_events": pending_line,
        "stats": {
            "line_reply_unread_orders": sum(1 for o in orders if o["line_reply_unread"] > 0),
            "total_active": len(orders),
            "pending_verify": sum(1 for o in orders if o["status"] == "pending_verify"),
            "red_alert_orders": sum(1 for o in orders if o["unresolved_red_count"] > 0),
            "ready_dispatch": sum(1 for o in orders if o["status"] == "ready_dispatch"),
            "dispatched_unacked": sum(1 for o in orders if o["status"] == "dispatched_unacked"),
            "changed_notify": sum(1 for o in orders if o["status"] == "changed_notify"),
            "in_progress": sum(1 for o in orders if o["status"] == "in_progress"),
            "completed": sum(1 for o in orders if o["status"] == "completed"),
            "post_1630_count": sum(1 for o in orders if o["post_1630"]),
            "pending_handoff_count": sum(1 for o in orders if o["has_pending_handoff"]),
        },
        "latest_snapshot": snaps[0] if snaps else None,
    }


@app.get("/api/orders")
def api_list_orders(
    q: str = Query(default=""),
    status: str = Query(default=""),
    fleet_type: str = Query(default=""),
    post_1630: bool | None = Query(default=None),
    has_return: bool | None = Query(default=None),
    include_archived: bool = Query(default=False),
):
    """看板清單：LINE 上取消的單不在其中，要「已取消」頁籤（`status=cancelled`）才列。"""
    orders = service.list_orders(
        q=q,
        status=status,
        fleet_type=fleet_type,
        post_1630=post_1630,
        has_return=has_return,
        include_archived=include_archived,
        include_cancelled=status == "cancelled",
    )
    return {"orders": orders, "count": len(orders)}


@app.get("/api/orders/{order_id}")
def api_get_order(order_id: int):
    return service.get_order_by_id(order_id, include_audit=True)


@app.get("/api/unassigned")
def api_unassigned(range_: Literal["today", "tomorrow", "upcoming", "all"] = Query(default="upcoming", alias="range")):
    """還沒派司機的單（同私訊「未派」）：today 今天（含之前漏派的）、tomorrow 明天、upcoming 今天到未來 3 天、all 全部。"""
    date_from, date_to, label = unassigned.for_range(range_, clock.today())
    with db.reading() as conn:
        groups = unassigned.list_unassigned(conn, date_from, date_to)
    return {"range": range_, "label": label, "groups": groups}


@app.post("/api/orders", status_code=201)
def api_create_order(payload: OrderCreatePayload):
    data = payload.model_dump()
    actor = data.pop("actor")
    return service.create_order(data, actor=actor)


@app.patch("/api/orders/{order_id}")
def api_update_order(order_id: int, payload: OrderUpdatePayload):
    data = payload.model_dump(exclude_unset=True)
    actor = data.pop("actor", "內勤調度員")
    return service.update_order(order_id, data, actor=actor)


@app.post("/api/orders/{order_id}/verify")
def api_verify_order(order_id: int, payload: VerifyPayload):
    return service.verify_order(
        order_id,
        expected_version=payload.version,
        resolution_note=payload.resolution_note,
        actor=payload.actor,
    )


@app.post("/api/orders/{order_id}/notified")
def api_mark_notified(order_id: int, payload: VersionedActorPayload):
    return service.mark_change_notified(order_id, actor=payload.actor, version=payload.version)


@app.post("/api/orders/{order_id}/complete")
def api_complete_order(order_id: int, payload: CompletePayload):
    return service.complete_order(order_id, expected_version=payload.version, actor=payload.actor)


# ---------------------------------------------------------------- Trips & Two-Phase Handoff
@app.post("/api/orders/{order_id}/trips", status_code=201)
def api_add_trip(order_id: int, payload: TripCreatePayload):
    data = payload.model_dump(exclude_none=True)
    actor = data.pop("actor", "內勤調度員")
    return service.add_trip(order_id, data, actor=actor)


@app.patch("/api/trips/{trip_id}")
def api_update_trip(trip_id: int, payload: TripUpdatePayload):
    data = payload.model_dump(exclude_unset=True)
    actor = data.pop("actor", "內勤調度員")
    return service.update_trip(trip_id, data, actor=actor)


@app.post("/api/trips/{trip_id}/handoff/initiate")
def api_handoff_initiate(trip_id: int, payload: HandoffInitiatePayload):
    return service.initiate_handoff(
        trip_id,
        standby_driver=payload.standby_driver,
        reason=payload.reason,
        actor=payload.actor,
        version=payload.version,
    )


@app.post("/api/trips/{trip_id}/line-reassign")
def api_resolve_line_reassign(trip_id: int, payload: LineReassignPayload):
    """LINE 另派司機的確認：是改派（拿掉原司機那趟）或是加車（兩趟都留）。"""
    return service.resolve_line_reassign(trip_id, payload.choice, actor=payload.actor, version=payload.version)


@app.post("/api/trips/{trip_id}/handoff/release")
def api_handoff_release(trip_id: int, payload: VersionedActorPayload):
    return service.release_standby_driver(trip_id, actor=payload.actor, version=payload.version)


@app.post("/api/trips/{trip_id}/handoff/confirm-cancel-ack")
def api_handoff_confirm(trip_id: int, payload: HandoffConfirmPayload):
    return service.confirm_cancel_ack(
        trip_id,
        actor=payload.actor,
        note=payload.note,
        version=payload.version,
        expected_previous_driver=payload.expected_previous_driver,
        expected_standby_driver=payload.expected_standby_driver,
    )


# ---------------------------------------------------------------- Intake Parsers & Optional Bonsai AI
@app.post("/api/ai/start")
async def api_ai_start():
    return await run_in_threadpool(ai_draft.start_local_bonsai)


@app.post("/api/ai/stop")
async def api_ai_stop():
    return await run_in_threadpool(ai_draft.stop_local_bonsai)


@app.get("/api/ai/jobs")
def api_ai_jobs(
    status: Literal["", "pending", "running", "done", "error"] = Query(default=""),
    limit: int = Query(default=50, ge=1, le=500),
):
    return {"jobs": ai_jobs.list_jobs(status, limit)}


@app.post("/api/ai/jobs/{job_id}/retry")
def api_ai_job_retry(job_id: int):
    return ai_jobs.retry(job_id)


@app.post("/api/intake/parse-text")
def api_parse_text(payload: ParseTextPayload):
    return ai_draft.parse_text_with_optional_ai(payload.text, use_ai=payload.use_ai)


@app.post("/api/intake/parse-excel")
async def api_parse_excel(file: UploadFile = File(...)):
    raw = await file.read()
    if not raw:
        raise db.AppError("上傳的 Excel 檔案為空")
    try:
        draft = await run_in_threadpool(parsers.parse_excel_bytes, raw, filename=file.filename or "upload.xlsx")
    except Exception as exc:
        raise db.AppError(f"無法解析 Excel 檔案（請確認為 .xlsx 格式）：{exc}")
    return {
        "ai_status": "deterministic_excel",
        "ai_note": "已讀取客戶 Excel，完成明細加總與派車前自動核對",
        "draft": draft,
    }


@app.post("/api/intake/parse-image")
async def api_parse_image(file: UploadFile = File(...), use_ai: bool = Form(default=True)):
    raw = await file.read()
    if not raw:
        raise db.AppError("上傳的圖片為空")
    mime = file.content_type or "image/png"
    att_id = await run_in_threadpool(service.save_attachment, file.filename or "cargo.png", mime, raw)
    result = await run_in_threadpool(ai_draft.parse_image_with_optional_ai,
        raw, filename=file.filename or "cargo.png", mime=mime, use_ai=use_ai
    )
    result["draft"]["attachment_id"] = att_id
    return result


# ---------------------------------------------------------------- LINE 收件匣（中繼站拉取 + 群組角色 + 一鍵轉單）
@app.get("/api/line/inbox")
def api_line_inbox(status: Literal["pending", "all"] = "pending"):
    return {**line_ingest.list_inbox(status), "relay_status": line_relay.status()}


@app.patch("/api/line/groups/{group_id}")
def api_line_group_update(group_id: str, payload: LineGroupPayload):
    return line_ingest.update_group(group_id, name=payload.name, role=payload.role, actor=payload.actor)


@app.post("/api/line/events/{event_id}/draft")
def api_line_event_draft(event_id: str):
    return line_ingest.build_draft_from_event(event_id)


@app.post("/api/line/events/{event_id}/ignore")
def api_line_event_ignore(event_id: str, payload: ActorPayload):
    return line_ingest.ignore_event(event_id, actor=payload.actor)


@app.post("/api/line/events/{event_id}/mark-converted")
def api_line_event_mark_converted(event_id: str, payload: MarkConvertedPayload):
    return line_ingest.mark_event_converted(event_id, payload.order_id, actor=payload.actor)


@app.get("/api/line/outbox")
def api_line_outbox(limit: int = Query(default=50, ge=1, le=500)):
    return {"outbox": line_send.list_outbox(limit)}


@app.post("/api/orders/{order_id}/clear-line-replies")
def api_clear_line_replies(order_id: int, payload: ActorPayload):
    return line_ingest.clear_order_line_replies(order_id, actor=payload.actor)


@app.post("/api/line/simulate")
def api_line_simulate(payload: LineSimulatePayload):
    if not demo_mode_enabled():
        raise db.ForbiddenError("正式使用時不提供 LINE 示範模擬。", code="DEMO_MODE_DISABLED")
    return line_ingest.simulate_scenario(payload.scenario)


# ---------------------------------------------------------------- 設定與司機名單（取代試算表「設定」「司機」分頁）
@app.get("/api/settings")
def api_settings():
    return {"settings": settings.list_all()}


@app.put("/api/settings")
def api_settings_update(payload: SettingsUpdatePayload):
    return {"settings": settings.set_many(payload.values, payload.actor)}


@app.get("/api/drivers")
def api_drivers():
    return {"drivers": drivers.list_drivers()}


@app.get("/api/drivers/board")
def api_drivers_board():
    """司機面板：每位司機今天幾趟、最後回報空車、還沒結案的車次，以及要不要提醒「請點選完成哪一趟」。"""
    return {"drivers": drivers.board_view(clock.today())}


@app.post("/api/drivers", status_code=201)
def api_driver_create(payload: DriverCreatePayload):
    return drivers.create_driver(payload.model_dump())


@app.patch("/api/drivers/{driver_id}")
def api_driver_update(driver_id: int, payload: DriverUpdatePayload):
    return drivers.update_driver(driver_id, payload.model_dump(exclude_unset=True))


# ---------------------------------------------------------------- AI 正確率（spec 5.8）
@app.get("/api/stats/ai-accuracy")
def api_ai_accuracy(days: int = Query(default=7, ge=1, le=365)):
    """最近幾天：AI 建的單核對時改了哪些欄位、機器人派的司機被看板換掉幾次。"""
    return ai_stats.accuracy(days)


# ---------------------------------------------------------------- Snapshots, Push & Export
@app.post("/api/snapshots/1630", status_code=201)
def api_capture_snapshot(payload: ActorPayload):
    return service.capture_1630_snapshot(actor=payload.actor)


@app.get("/api/snapshots")
def api_list_snapshots():
    return {"snapshots": service.list_snapshots()}


@app.post("/api/push/remind", status_code=201)
def api_push_remind(payload: PushRemindPayload):
    return service.create_push_reminder(
        payload.order_id,
        custom_note=payload.custom_note,
        dry_run=payload.dry_run,
        actor=payload.actor,
    )


@app.get("/api/push/logs")
def api_push_logs():
    return {"logs": service.list_push_logs()}


@app.get("/api/export/csv")
def api_export_csv():
    data = service.export_csv_bytes()
    return Response(
        content=data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="taisong_dispatch_backup.csv"'},
    )


@app.get("/api/export/xlsx")
def api_export_xlsx():
    data = service.export_xlsx_bytes()
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="taisong_dispatch_backup.xlsx"'},
    )


@app.get("/api/demo/sample-xlsx")
def api_demo_sample_xlsx():
    if not demo_mode_enabled():
        raise db.ForbiddenError("正式使用時不提供示範資料。", code="DEMO_MODE_DISABLED")
    data = parsers.build_sample_xlsx_bytes()
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="sample_taisong_customer_order.xlsx"'},
    )


@app.post("/api/demo/reset")
def api_demo_reset():
    if not demo_mode_enabled():
        raise db.ForbiddenError("正式使用時無法重設示範資料。", code="DEMO_MODE_DISABLED")
    return seed.seed_demo_data(backup_first=True)


# ---------------------------------------------------------------- Static LAN UI
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def root_index():
    return FileResponse(STATIC_DIR / "index.html")
