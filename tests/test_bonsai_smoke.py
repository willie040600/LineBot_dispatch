"""tools/bonsai_smoke.py 的判定：形狀對但沒讀到任何客戶名稱，不能算冒煙測試通過。全為虛構資料。"""
from __future__ import annotations

import json

import pytest

from tools import bonsai_smoke


@pytest.mark.parametrize(
    ("orders", "expected"),
    [
        ([], False),
        ([{"customer": ""}], False),
        ([{"customer": "   "}], False),
        ([{"pickup_place": "某地"}], False),
        (["不是物件"], False),
        ([{"customer": ""}, {"customer": "範例貿易股份有限公司"}], True),
    ],
)
def test_has_named_order(orders, expected):
    assert bonsai_smoke.has_named_order(orders) is expected


class _FakeClient:
    def __init__(self, content: str):
        self.content = content

    def post(self, url, json=None):
        payload = {"choices": [{"message": {"content": self.content}}]}
        return type("Resp", (), {"status_code": 200, "json": lambda self_: payload, "text": ""})()


def _try(content: str) -> dict:
    fmt = {"type": "json_object"}
    return bonsai_smoke.try_format(_FakeClient(content), "http://x", "t", fmt, "文字")


def test_try_format_fails_without_a_customer_and_passes_with_one():
    empty = _try(json.dumps({"orders": []}))
    assert empty["ok"] is False and "客戶名稱" in empty["error"]
    blank = _try(json.dumps({"orders": [{"customer": ""}]}))
    assert blank["ok"] is False
    good = _try(json.dumps({"orders": [{"customer": "範例貿易股份有限公司"}]}))
    assert good["ok"] is True
