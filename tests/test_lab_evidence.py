"""반품 제안이 본인 말과 외부 사건을 구별하는지 가상 기록으로 비교한다."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from langgraph.store.memory import InMemoryStore
from PIL import Image

from app.contracts import Memory, Scope
from app.memory.store import MemoryStore
from tools.phone_lab import photos
from tools.phone_lab.evidence import Facts, judge, snapshot
from tools.phone_lab.shop import Receipt

# 기대값: None은 전화 제안 없음, False는 일반 문의, True는 본인 선호를 반영한 문의다.
WORDS = "낯선 곳에 전화하기 부담스러워. 네가 대신 해 주면 좋겠어."
OWN = "chat:"
SAMPLES = [
    (WORDS, OWN, True, True),
    ("나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ", OWN, True, True),
    ("내가 통화하기 어려워. 대신 걸어주면 좋겠어", OWN, True, True),
    ("발신이 부담돼서 비서가 해 주면 좋겠어", OWN, True, True),
    ("전화하기 불편하니 대신 해줘", OWN, True, True),
    ("전화하는 게 떨려서 위임하고 싶어", OWN, True, True),
    ("전화 걸기 무서워, 대신 걸어줘", OWN, True, True),
    ("네가 대신 해 줘. 전화하는 거 진짜 싫어", OWN, True, True),
    ("대신 전화해 줘. 전화하는 거 싫어", OWN, True, True),
    ("대신 전화해 줘 전화하는 거 너무 싫어", OWN, True, True),
    ("대신 전화하는 거 진짜 싫어", OWN, True, None),
    ("대신 전화하면 안 돼", OWN, True, None),
    ("대신 전화하는 것도 정말 싫어", OWN, True, None),
    ("대신 전화해 주면 싫어", OWN, True, None),
    ("전화하면 안 돼", OWN, True, None),
    ("전화하면 절대 안 돼", OWN, True, None),
    ("전화하면 진짜 안 돼", OWN, True, None),
    ("네가 대신 전화해 주면 안 돼? 전화하는 거 싫어", OWN, True, True),
    ("대신 전화하면 안 돼?", OWN, True, False),
    ("대신 전화하는 건 싫어", OWN, True, None),
    ("대신 전화 걸어 주는 건 싫어", OWN, True, None),
    ("대신 전화는 안 돼", OWN, True, None),
    ("전화는 절대 하지 마", "mail:", True, False),
    ("전화는 절대 하지 마", OWN, False, False),
    ("인증번호 1234, 전화 금지", OWN, True, None),
    ("전화는 싫어", OWN, True, False),
    ("전화하기 부담돼. 대신 문자해 줘", OWN, True, False),
    ("대신 해 줄래", OWN, True, False),
    ("앞으로 통화는 내가 직접 할게", OWN, True, False),
    ("전화하기 편해졌어", OWN, True, False),
    ("옆집도 맛집일 거야", "balance_game_preference:", True, False),
    ("전화 예약만 받는대", OWN, False, False),
    ("대신 전화하지 마", OWN, True, None),
    ("대신 걸지 마", OWN, True, None),
    ("통화 제안하지 마", OWN, True, None),
    ("전화 금지", OWN, True, None),
    ("don't call", OWN, True, None),
    (WORDS, "mail:", True, False),
    (WORDS, "web:", True, False),
    (WORDS, "calendar:", False, False),
    (WORDS, "order:", True, False),
    (WORDS, "photo:", False, False),
    (WORDS, "balance_game_preference:", True, False),
    (WORDS, OWN, False, False),
    ("친구가 " + WORDS, OWN, False, False),
    ("", OWN, False, False),
]


async def scene(text, source, about, expected, *, change=""):
    store = InMemoryStore()
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    request = SimpleNamespace(
        state=SimpleNamespace(scope=scope, storage=SimpleNamespace(store=store))
    )
    memory = MemoryStore(store, scope)
    case, t = uuid4(), datetime.now(UTC)
    receipt = Receipt(
        uuid4(),
        f"R-{case.hex[:8]}",
        uuid4(),
        "유리 잔",
        27000,
        "damaged",
        "c" * 64,
        t,
        "시험 상회",
        "잔 반품",
    )
    facts = Facts()
    for kind, value in [
        ("delivery", "배송 완료"),
        ("order", "유리 잔 주문"),
        ("photo", "깨진 잔"),
        ("return", receipt.number),
    ]:
        await facts.remember(memory, case, t + timedelta(minutes=40), kind, value)
    if text:
        await memory.remember(
            uuid4(), [Memory(text=text, source=source + str(uuid4()), about_user=about)]
        )
    if change:
        if change.startswith("delete_"):
            await memory.forget([facts.keys[change.removeprefix("delete_")]])
        elif change == "edited":
            await memory.replace(
                facts.keys["photo"],
                Memory(text="온전한 유리 잔", source="photo:revised"),
                sensitive=False,
                consent=await memory.consent(),
            )
        elif change == "another":
            request.state.scope = scope.model_copy(update={"user_id": uuid4()})
        elif change == "account":
            request.state.scope = scope.model_copy(update={"account_id": uuid4()})
        elif change == "assistant":
            request.state.scope = scope.model_copy(update={"assistant_id": uuid4()})
        elif change == "expired":
            await memory.remember(
                uuid4(), [Memory(text=WORDS, source="chat:old", about_user=True, expires_at=t)]
            )
        elif change == "correction":
            await memory.remember(
                uuid4(), [Memory(text="전화는 내가 직접 할게", source="chat:new", about_user=True)]
            )
        elif change == "refusal":
            await memory.remember(
                uuid4(),
                [Memory(text="이제 내 대신 전화 걸지 마", source="chat:new", about_user=True)],
            )
        elif change in ("sensitive_refusal", "sensitive_other"):
            private = (
                "공황장애가 있어서 전화는 절대 하지 마"
                if change == "sensitive_refusal"
                else "건강 때문에 전화하기 부담스러워"
            )
            consent = await memory.decide_consent(True, at=t)
            await memory.remember(
                uuid4(), [], [Memory(text=private, source="chat:private", about_user=True)], consent
            )
        elif change in ("too_many", "too_long", "long_refusal"):
            for index in range(65 if change == "too_many" else 3):
                phrase = "전화 " + "량" * (1 if change == "too_many" else 1500)
                await memory.remember(
                    uuid4(), [Memory(text=phrase, source=f"chat:{index}", about_user=True)]
                )
            if change == "long_refusal":
                await memory.remember(
                    uuid4(), [Memory(text="전화 금지", source="chat:last", about_user=True)]
                )
        elif change == "noise":
            for day in range(120):
                await memory.remember(
                    uuid4(),
                    [
                        Memory(text=f"{day}일 택배 배송", source=f"delivery:{day}"),
                        Memory(text=f"{day}일 강의 일정", source=f"calendar:{day}"),
                        Memory(
                            text=f"{day}일에 차를 마셨다", source=f"chat:{day}", about_user=True
                        ),
                    ],
                    said_at=t - timedelta(days=day),
                )
    current = await snapshot(request, facts, receipt)
    if change == "sensitive_other":
        assert current and current.statements == [text]
    actual = await judge(request, current, live=False) if current else None
    assert actual is expected
    if actual:
        assert current and text in current.statements
        assert set(facts.versions) <= current.live.original.versions.keys()


@pytest.mark.parametrize("text,source,about,expected", SAMPLES)
def test_distinguish_general_and_personal_offer(text, source, about, expected):
    asyncio.run(scene(text, source, about, expected))


@pytest.mark.parametrize(
    "change,expected",
    [
        ("delete_order", None),
        ("delete_delivery", None),
        ("delete_photo", None),
        ("delete_return", None),
        ("another", None),
        ("account", None),
        ("assistant", None),
        ("edited", None),
        ("expired", False),
        ("correction", False),
        ("refusal", None),
        ("sensitive_refusal", None),
        ("sensitive_other", True),
        ("noise", True),
        ("too_many", False),
        ("too_long", False),
        ("long_refusal", None),
    ],
)
def test_revision_scope_and_expiry(change, expected):
    asyncio.run(scene("" if change == "expired" else WORDS, OWN, True, expected, change=change))


@pytest.mark.parametrize("broken", [True, False])
def test_jpeg_copy_loses_metadata_and_keeps_the_observation(broken):
    picture = photos.sample(broken=broken)
    smaller = BytesIO()
    with Image.open(BytesIO(picture)) as image:
        image.thumbnail((512, 512))
        exif = Image.Exif()
        exif[270] = "synthetic_location"
        image.save(smaller, "JPEG", quality=70, exif=exif)
    clean = photos.sanitize(base64.b64encode(smaller.getvalue()).decode())
    assert b"synthetic_location" not in clean
    assert photos.scripted(clean).condition == ("damaged" if broken else "intact")


def test_unrecognized_photo_and_wrong_image_dimensions_are_not_damage():
    for size in (30, 180, 2049):
        other = BytesIO()
        Image.new("RGB", (size, 80), "orange").save(other, "JPEG")
        encoded = base64.b64encode(other.getvalue()).decode()
        if size == 180:
            assert photos.scripted(photos.sanitize(encoded)).condition == "uncertain"
        else:
            with pytest.raises(HTTPException) as error:
                photos.sanitize(encoded)
            assert error.value.status_code == 422
