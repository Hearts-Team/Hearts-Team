"""기간이 끝난 기억은 고르기와 저장 판단 어느 쪽에도 보내지 않는다. 실제 모델을 호출하지 않는다."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.contracts import Memory
from app.memory.conversation import FAILED_NOTE, SEOUL, use_memory
from app.memory.extraction import extract
from app.memory.retrieval import build_context
from app.memory.store import MemoryStore
from app.runtime import checkpoint
from tests.memory.test_conversation import Script, said, scope, task_for
from tools.memory_lab.request import read_memory_request

END = datetime(2026, 12, 28, tzinfo=SEOUL)
TICK = timedelta(microseconds=1)
USUAL = Memory(text="메일 요약은 9시에 해 줘", source="chat:usual", about_user=True)
WEEK = Memory(text="이번 주만 10시에 해 줘", source="chat:week", about_user=True, expires_at=END)
# 본인 기억만 있으면 고르기 요청을 보내지 않는다.
MINSU = Memory(text="민수는 메일을 안 봐", source="chat:minsu")


def requests(model):
    """단계별로 모델이 받은 기억의 번호와 글."""
    found = {"Selection": [], "Extraction": []}
    for tool, text in model.seen:
        found[tool].append([(m["id"], m["text"]) for m in read_memory_request(text)["memories"]])
    return found


async def put(store, *memories):
    """저장한 순서대로 키를 반환한다."""
    keys = []
    for memory in memories:
        before = await store.load()
        await store.remember(uuid4(), [memory])
        keys += (await store.load()).keys() - before.keys()
    return keys


def turn_at(at, *memories, model=None, goal="메일 요약해 줘"):
    model = model or Script(seen=[])
    owner = scope()

    async def scenario():
        storage = checkpoint.memory_storage()
        store = MemoryStore(storage.store, owner)
        keys = await put(store, *memories)
        turn = await use_memory(
            task_for(owner, goal), uuid4(), model, storage.store, clock=lambda: at
        )
        return turn, keys, await store.load()

    return (*asyncio.run(scenario()), requests(model))


@pytest.mark.parametrize("zone", [SEOUL, UTC])
@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (END - TICK, [USUAL, WEEK, MINSU]),
        (END, [USUAL, MINSU]),
        (END + TICK, [USUAL, MINSU]),
    ],
)
def test_exception_leaves_both_requests_at_the_boundary(at, expected, zone):
    turn, keys, left, seen = turn_at(at.astimezone(zone), USUAL, WEEK, MINSU)
    sent = [(i, m.text) for i, m in enumerate(expected, 1)]
    assert seen == {"Selection": [sent], "Extraction": [sent]}
    assert turn.context.memories == expected
    assert list(left) == keys  # 만료된 기억도 이 단계에서는 지우지 않는다.


@pytest.mark.parametrize("zone", [SEOUL, UTC])
def test_last_day_ends_at_the_next_midnight_in_seoul(zone):
    # UTC로는 아직 12월 23일이다. 날짜는 서울 기준으로 계산해야 한다.
    now = datetime(2026, 12, 24, 0, 30, tzinfo=SEOUL).astimezone(zone)
    message = "이번 주만 10시, 어제는 9시, 오늘은 8시, 늘 7시, 평생 6시"
    model = Script(
        remember=[
            said("이번 주만 10시", expires_on="2026-12-27"),
            said("어제는 9시", expires_on="2026-12-23"),
            said("오늘은 8시", expires_on="2026-12-24"),
            said("늘 7시"),
            said("평생 6시", expires_on=date.max.isoformat()),
        ],
        seen=[],
    )
    changes = asyncio.run(extract(message, [], model, source="chat:1", now=now))
    assert [m.expires_at and m.expires_at.isoformat() for m in changes.remember] == [
        "2026-12-28T00:00:00+09:00",
        "2026-12-25T00:00:00+09:00",
        None,
        None,
    ]
    assert json.loads(model.seen[0][1])["today"] == "2026-12-24 목요일"


def test_stored_times_are_compared_as_they_are():
    stored = END - TICK
    old = WEEK.model_copy(update={"expires_at": stored})
    for at, expected in ((stored - TICK, [old]), (stored, [])):
        turn, _, left, _ = turn_at(at, old)
        assert turn.context.memories == expected
        assert [m.expires_at for m in left.values()] == [stored]


@pytest.mark.parametrize(("hour", "minute"), [(5, 30), (5, 32), (6, 5), (6, 30)])
def test_repeated_hour_neither_hides_a_live_memory_nor_revives_an_expired_one(hour, minute):
    # 뉴욕의 두 01:30은 UTC로 각각 05:30, 06:30이다.
    zone = ZoneInfo("America/New_York")
    first = datetime(2026, 11, 1, 1, 30, tzinfo=zone)
    old = Memory(text="첫 번째 약속", source="chat:1", expires_at=first)
    new = Memory(text="두 번째 약속", source="chat:2", expires_at=first.replace(fold=1))
    at = datetime(2026, 11, 1, hour, minute, tzinfo=UTC).astimezone(zone)
    model = Script(seen=[])
    task = task_for(scope(), "남은 약속 알려 줘")

    context = asyncio.run(build_context(task, [old, new], model, now=at))

    if (hour, minute) == (6, 30):
        assert not model.seen and not context.memories
    else:
        assert requests(model)["Selection"] == [[(1, new.text)]]
        assert context.memories == [new]


def test_forgetting_after_an_expired_memory_deletes_the_numbered_one():
    y = Memory(text="표지-Y", source="chat:y")
    z = Memory(text="표지-Z", source="chat:z")
    model = Script(forget=[1], asked=True, seen=[])
    turn, (key_x, key_y, key_z), left, seen = turn_at(
        END, WEEK, y, z, model=model, goal="첫 번째는 잊어 줘"
    )
    assert seen["Extraction"] == [[(1, y.text), (2, z.text)]]
    assert list(left) == [key_x, key_z] and key_y not in left
    assert turn.context.memories == [z]


def test_extract_skips_expired_records_but_returns_original_positions():
    records = [WEEK, USUAL, WEEK, Memory(text="표지-Z", source="chat:z")]
    model = Script(forget=[2, 3, 0], asked=True, seen=[])
    changes = asyncio.run(extract("잊어 줘", records, model, source="chat:1", now=END))
    assert requests(model)["Extraction"] == [[(1, USUAL.text), (2, "표지-Z")]]
    assert changes.forget == [3]


def test_all_expired_skips_selection_but_still_learns():
    model = Script(remember=[said("10시에 해 줘")], seen=[])
    turn, (old,), left, seen = turn_at(END, WEEK, model=model, goal="10시에 해 줘")
    assert seen == {"Selection": [], "Extraction": [[]]}
    assert turn.context.memories == [] and turn.note == ""
    assert old in left and len(left) == 2


def test_many_expired_memories_do_not_hide_an_active_one():
    owner = scope()

    async def scenario():
        storage = checkpoint.memory_storage()
        store = MemoryStore(storage.store, owner)
        expired = [WEEK.model_copy(update={"text": f"만료 {i}"}) for i in range(500)]
        await store.remember(uuid4(), expired)
        (key,) = await put(store, USUAL)
        other = MemoryStore(storage.store, owner.model_copy(update={"account_id": uuid4()}))
        await other.remember(uuid4(), [USUAL])
        assert await store.load_active(at=END) == {key: USUAL}
        assert list(await store.load_active(at=END - TICK)) == list(await store.load())

    asyncio.run(scenario())


def test_time_without_a_zone_is_rejected():
    store = MemoryStore(checkpoint.memory_storage().store, scope())
    with pytest.raises(ValueError):
        asyncio.run(store.load_active(at=END.replace(tzinfo=None)))


@pytest.mark.parametrize("broken", ["load", "Selection"])
def test_failed_reading_or_selection_is_not_an_empty_context(monkeypatch, broken):
    if broken == "load":

        async def fail(self, **_):
            raise RuntimeError("조회 실패")

        storage = checkpoint.memory_storage()
        monkeypatch.setattr(MemoryStore, "load_active", fail)
        with pytest.raises(RuntimeError):
            asyncio.run(
                use_memory(task_for(scope(), "요약"), uuid4(), Script(seen=[]), storage.store)
            )
    else:
        with pytest.raises(RuntimeError):
            turn_at(END, USUAL, MINSU, model=Broken(broken=broken, seen=[]))


def test_failed_extraction_keeps_the_active_context():
    turn, *_ = turn_at(END, USUAL, WEEK, model=Broken(broken="Extraction", seen=[]))
    assert turn.note == FAILED_NOTE and turn.context.memories == [USUAL]


class Broken(Script):
    broken: str

    def _generate(self, *args, **kwargs):
        if self.tool == self.broken:
            raise RuntimeError("모델 실패")
        return super()._generate(*args, **kwargs)
