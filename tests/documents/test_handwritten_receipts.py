"""Invented receipts; the model is scripted, image loading runs for real."""
import json
from types import SimpleNamespace

import httpx
from openai import APITimeoutError, RateLimitError
import pytest

from team_agent.contracts import ModelProtocolError
from team_agent.documents import handwritten_receipts as receipts
from team_agent.documents.handwritten_receipts import money_from_words, read_handwritten_receipts

from .builders import png

GOOD = {"so_phieu": "0007", "ngay": "05/03/2026", "nguoi_nop": "Lý Văn A", "tien_so": "21.000.000",
        "tien_chu": "Mười hai triệu đồng", "ly_do": "Thu tiền thuê kho"}


class Model:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    async def complete(self, messages, **kwargs):
        assert kwargs == {"purpose": "vision", "json_response": True, "temperature": 0}
        self.calls.append(messages[0]["content"])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(message={"content": json.dumps(reply, ensure_ascii=False)})


@pytest.fixture
def photo(task):
    pytest.importorskip("PIL")
    return task.add("phieu.png", png(200, 100))


@pytest.mark.parametrize(("words", "amount"), [
    ("Một trăm mười nghìn đồng", 110_000), ("hai mươi mốt triệu không trăm linh năm nghìn đồng chẵn", 21_005_000),
    ("ba tỷ hai trăm triệu đồng", 3_200_000_000), ("bốn trăm ba mươi lăm nghìn", 435_000),
    ("mười lăm nghìn năm trăm đồng", 15_500), ("một nghìn không trăm hai mươi tư đồng", 1_024),
])
def test_amount_in_words_is_computed_by_code(words, amount):
    assert money_from_words(words) == amount


@pytest.mark.parametrize("words", [None, "", "đồng", "trăm nghìn", "hai ba nghìn", "hai nghìn ba triệu",
                                   "hai mươi tiệu đồng", 500])
def test_unclear_amount_is_rejected_instead_of_guessed(words):
    assert money_from_words(words) is None


async def test_amount_in_words_wins_and_agreeing_views_need_no_extra_call(task, photo):
    model = Model(GOOD, GOOD, GOOD)
    [row] = await read_handwritten_receipts(task, model, [photo])
    assert row == {"so_phieu": "0007", "ngay": "05/03/2026", "nguoi_nop": "Lý Văn A",
                   "so_tien": 12_000_000, "ly_do": "Thu tiền thuê kho"}
    assert len(model.calls) == 3


async def test_majority_corrects_one_misread_field(task, photo):
    wrong = {**GOOD, "nguoi_nop": "Lý Vân A", "ngay": "35/03/2026"}
    [row] = await read_handwritten_receipts(task, Model(wrong, GOOD, GOOD), [photo])
    assert (row["nguoi_nop"], row["ngay"]) == ("Lý Văn A", "05/03/2026")


async def test_disagreeing_reason_is_settled_without_the_photo(task, photo):
    model = Model({**GOOD, "ly_do": "Thu biên thuê kho"}, GOOD, {**GOOD, "ly_do": "Thu tiền thuê khô"},
                  {"chon": "Thu tiền thuê kho"})
    [row] = await read_handwritten_receipts(task, model, [photo])
    assert row["ly_do"] == "Thu tiền thuê kho"
    assert [part["type"] for part in model.calls[-1]] == ["text"]


async def test_settling_cannot_introduce_words_nobody_read(task, photo):
    model = Model({**GOOD, "ly_do": "Thu biên thuê kho"}, GOOD, GOOD, {"chon": "Thu tiền thuê nhà"})
    [row] = await read_handwritten_receipts(task, model, [photo])
    assert row["ly_do"] == "Thu tiền thuê kho"


def limited():
    request = httpx.Request("POST", "https://example.test")
    return RateLimitError("slow down", response=httpx.Response(429, request=request), body=None)


async def test_failed_reading_is_retried_once_after_the_others(task, photo):
    wrong = {**GOOD, "nguoi_nop": "Lý Vân A"}
    model = Model(limited(), wrong, GOOD, GOOD)
    [row] = await read_handwritten_receipts(task, model, [photo])
    assert row["nguoi_nop"] == "Lý Văn A" and len(model.calls) == 4


async def test_one_good_reading_survives_gateway_failures(task, photo):
    timeout = APITimeoutError(request=httpx.Request("POST", "https://example.test"))
    model = Model(GOOD, timeout, ModelProtocolError("bad"), limited(), limited())
    [row] = await read_handwritten_receipts(task, model, [photo])
    assert row["so_phieu"] == "0007"


async def test_photo_never_read_raises_the_gateway_error_for_the_kit_to_rerun(task, photo):
    with pytest.raises(RateLimitError):
        await read_handwritten_receipts(task, Model(*[limited() for _ in range(6)]), [photo])


async def test_short_time_reads_every_photo_once(task, photo):
    task.remaining = receipts.EXTRA_READ_MIN_REMAINING_SEC - 1
    model = Model(GOOD, {**GOOD, "so_phieu": "0008"})
    rows = await read_handwritten_receipts(task, model, [photo, photo])
    assert [row["so_phieu"] for row in rows] == ["0007", "0008"] and len(model.calls) == 2


async def test_field_without_a_usable_reading_is_an_error(task, photo):
    with pytest.raises(ValueError, match="tien_chu"):
        await read_handwritten_receipts(task, Model(*[{**GOOD, "tien_chu": None}] * 3), [photo])
