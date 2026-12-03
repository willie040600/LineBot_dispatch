"""全系統唯一的時間來源（固定台灣時間 UTC+8）。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone

TAIPEI = timezone(timedelta(hours=8))
_override: ContextVar[datetime | None] = ContextVar("clock_override", default=None)


def _system_now() -> datetime:
    return datetime.now(TAIPEI)


def now() -> datetime:
    return _override.get() or _system_now()


def now_iso() -> str:
    return now().isoformat(timespec="seconds")


def today() -> date:
    return now().date()


def next_workday(day: date) -> date:
    """下一個工作日：至少往後一天，再跳過週六日（不含國定假日；同舊機器人 nextWorkday_）。"""
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


@contextmanager
def at(value: str):
    """載入示範資料時，讓每個步驟帶有指定的時間。"""
    token = _override.set(datetime.fromisoformat(value).replace(tzinfo=TAIPEI))
    try:
        yield
    finally:
        _override.reset(token)
