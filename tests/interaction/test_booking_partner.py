"""설정과 응답에 동의 범위 밖의 값이 있으면 외부 작업을 하지 않는다."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from app.contracts import TimeWindow
from app.interaction.booking_partner import Binding, Partner


def example():
    return {
        "owner": {"assistant_id": str(uuid4()), "user_id": str(uuid4())},
        "source_id": str(uuid4()),
        "source_revision": str(uuid4()),
        "destination": "시험 기관",
        "origin": "https://partner.invalid",
        "clinic": "trial",
        "token": "fictional-token-only",
        "number": "020000000",
        "name": "가상인물",
        "birthday": "2000-01-01",
        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
    }


def test_partner_requires_private_file_and_explicit_allowlist(tmp_path, monkeypatch):
    path = tmp_path / "example.json"
    data = example()
    path.write_text(json.dumps(data))
    monkeypatch.setenv("HEARTS_BOOKING_PARTNER_FILE", str(path))
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", data["number"])
    path.chmod(0o644)
    with pytest.raises(ValueError):
        Partner.configured()
    path.chmod(0o600)
    assert Partner.configured() == Binding.model_validate(data)
    for number in ("", "020000001"):
        monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", number)
        with pytest.raises(ValueError):
            Partner.configured()
    monkeypatch.delenv("HEARTS_BOOKING_INQUIRY_NUMBERS")
    with pytest.raises(ValueError):
        Partner.configured()


def test_never_send_birthday_for_move():
    original = example()
    move = dict(
        original,
        original_reservation="test",
        google=dict(event_id="dental", etag="e1", account_id=str(uuid4()), token="sample"),
    )
    with pytest.raises(ValueError):
        Binding.model_validate(move)
    move.pop("birthday")
    assert Binding.model_validate(move).birthday is None


@pytest.mark.parametrize("wrong", ["window", "operation_id", "clinic", "terms", "recorded_at"])
def test_untrusted_receipt_is_not_a_confirmation(monkeypatch, wrong):
    now = datetime.now(UTC)
    slot = TimeWindow(start=now + timedelta(hours=1), end=now + timedelta(minutes=90))
    op = uuid4()
    sent = []
    b = Binding.model_validate(example())
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "020000000")

    async def handle(request):
        assert request.method == "PUT"
        sent.append(request.method)
        body = json.loads(request.content)
        receipt = dict(
            operation_id=str(op),
            receipt_id=str(uuid4()),
            window=body["window"],
            clinic=b.clinic,
            terms=body["terms"],
            status="confirmed",
            recorded_at=now.isoformat(),
        )
        receipt[wrong] = {
            "window": dict(body["window"], start=(now + timedelta(minutes=65)).isoformat()),
            "operation_id": str(uuid4()),
            "terms": "stale",
            "clinic": "another",
            "recorded_at": slot.end.isoformat(),
        }[wrong]
        return httpx.Response(200, json=receipt)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            partner = Partner(b, client)
            assert await partner.exchange(op, slot, submit=True) is None
            monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "")
            assert await partner.exchange(op, slot, submit=True) is None
        assert sent == ["PUT"]

    asyncio.run(run())
