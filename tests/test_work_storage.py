"""작업 기록 저장소가 동시 쓰기, 재시도, 손상, 위험한 경로에서 자료를 지키는지 확인한다."""

import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from tools.work_log import records, storage

START = 1_800_000_000_000_000
OPENING = {
    "issue": 7,
    "group": "maintenance",
    "case": "p1",
    "revision": "rev-a",
    "conditions_hash": "a" * 64,
}
CHECK = {"event": 1, "kind": "check", "name": "quality", "passed": True}
REFUSED = (OSError, ValueError)


@pytest.fixture
def root(tmp_path):
    return tmp_path / "state" / "work-log"


@pytest.fixture
def ledger(root):
    storage.record(root, 1, OPENING | {"started_us": START})
    return root / "ledger.json"


def set_clock(monkeypatch, micros):
    monkeypatch.setattr(storage.time, "time_ns", lambda: micros * 1000)


def test_missing_store_reads_empty_without_creating_it(root):
    assert storage.read(root) == []
    assert not root.parent.exists()


def test_size_is_the_whole_ledger_and_unknown_without_one(root):
    assert storage.size(root) is None
    assert not root.parent.exists()
    storage.record(root, 1, OPENING)
    ledger = root / "ledger.json"
    assert storage.size(root) == len(ledger.read_bytes())
    ledger.chmod(0o640)
    with pytest.raises(OSError):
        storage.size(root)
    ledger.unlink()
    assert storage.size(root) is None


def test_signal_totals_out_of_range_are_refused_before_saving(root):
    def run(number):
        role = dict.fromkeys(
            ("retries", "output_tokens", "cache_read_tokens", "cache_write_tokens", "wait_us"), 0
        )
        role |= {"requests": 1, "input_tokens": 2**62, "sdk_us": None}
        return {
            "event": number,
            "kind": "run",
            "run": number,
            "total_requests": 1,
            "ledger_requests": 1,
            "retries": 0,
            "input_tokens": 2**62,
            "output_tokens": 0,
            "estimated_nano_usd": None,
            "duration_us": None,
            "signals": {"roles": {"main": role}, "stages": {}, "counters": {}},
        }

    storage.record(root, 1, OPENING | {"group": "development"})
    assert storage.record(root, 1, run(1))
    before = (root / "ledger.json").read_bytes()
    with pytest.raises(ValueError):
        storage.record(root, 1, run(2))
    assert (root / "ledger.json").read_bytes() == before
    (item,) = storage.read(root)
    roles = records.summarize(item)["facts"]["signals"]["roles"]
    assert roles["main"]["input_tokens"] == 2**62


def test_new_store_is_private(root, ledger):
    storage.record(root, 1, CHECK)
    assert root.stat().st_mode & 0o777 == 0o700
    assert {path.name: path.stat().st_mode & 0o777 for path in root.iterdir()} == {
        "ledger.json": 0o600,
        "ledger.lock": 0o600,
    }
    assert storage.read(root)[0]["events"] == [CHECK]


def test_concurrent_writers_lose_nothing(root):
    def write(work):
        storage.record(root, work, OPENING | {"case": f"p{work}", "started_us": START})
        for event in range(1, 4):
            storage.record(root, work, CHECK | {"event": event})

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(write, range(1, 9)))
    found = {item["work"]: [e["event"] for e in item["events"]] for item in storage.read(root)}
    assert {work: sorted(events) for work, events in found.items()} == {
        work: [1, 2, 3] for work in range(1, 9)
    }


def test_concurrent_retries_add_once(root):
    with ThreadPoolExecutor(8) as pool:
        added = list(pool.map(lambda _: storage.record(root, 1, OPENING), range(8)))
    assert sorted(added) == [False] * 7 + [True]


def test_retry_with_automatic_time_keeps_the_first_time(root, monkeypatch):
    finish = {"event": 2, "kind": "finish"}
    set_clock(monkeypatch, START)
    assert storage.record(root, 1, OPENING)
    set_clock(monkeypatch, START + 50)
    assert not storage.record(root, 1, OPENING)
    assert storage.record(root, 1, finish)
    set_clock(monkeypatch, START + 90)
    assert not storage.record(root, 1, finish)
    assert not storage.record(root, 1, finish | {"ended_us": START + 50})

    before = storage.read(root)
    assert before[0]["started_us"] == START
    assert before[0]["events"] == [finish | {"ended_us": START + 50}]
    for data in (
        OPENING | {"started_us": START + 1},
        OPENING | {"revision": "rev-b"},
        finish | {"ended_us": START + 51},
        CHECK | {"event": 2},
    ):
        with pytest.raises(ValueError):
            storage.record(root, 1, data)
    assert storage.read(root) == before


def test_timer_retry_keeps_the_first_automatic_times(root, ledger, monkeypatch):
    focus = {"event": 1, "kind": "focus", "activity": "edit"}
    pause = {"event": 2, "kind": "pause", "span": 1}
    confirm = {"event": 3, "kind": "confirm", "span": 1, "minutes": None, "phase": None}
    set_clock(monkeypatch, START + 10)
    assert storage.record(root, 1, focus)
    set_clock(monkeypatch, START + 50)
    assert not storage.record(root, 1, focus)
    assert storage.record_many(root, 1, [focus, pause])
    set_clock(monkeypatch, START + 90)
    assert not storage.record_many(root, 1, [pause, focus])
    assert not storage.record(root, 1, focus | {"at_us": START + 10})
    assert storage.record(root, 1, confirm)
    assert not storage.record(root, 1, confirm)

    assert storage.read(root)[0]["events"] == [
        focus | {"at_us": START + 10},
        pause | {"at_us": START + 50},
        confirm,
    ]
    before = ledger.read_bytes()
    for data in (
        focus | {"at_us": START + 11},
        focus | {"activity": "fix"},
        focus | {"at_us": None},
        pause | {"at_us": START + 90},
        confirm | {"minutes": 1},
        {"event": 4, "kind": "confirm", "span": 1, "minutes": 1, "phase": None},
        {"event": 4, "kind": ["focus"], "activity": "edit"},
    ):
        with pytest.raises(ValueError):
            storage.record(root, 1, data)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("changed", [{"passed": False}, {"passed": 1}, {"event": True}])
def test_event_retry_must_match_exactly(root, ledger, changed):
    assert storage.record(root, 1, CHECK)
    assert not storage.record(root, 1, dict(reversed(CHECK.items())))
    before = ledger.read_bytes()
    with pytest.raises(ValueError):
        storage.record(root, 1, CHECK | changed)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize(
    ("work", "data"),
    [
        (2, CHECK),
        (True, CHECK),
        (1, {"kind": "check", "name": "quality", "passed": True}),
        (1, CHECK | {"event": [1]}),
        (1, CHECK | {"note": "x"}),
        (2, OPENING),
        (2, OPENING | {"case": "p2", "events": []}),
        (2, OPENING | {"case": "p2", "work": 3}),
    ],
)
def test_invalid_input_leaves_the_ledger_unchanged(root, ledger, work, data):
    before = ledger.read_bytes()
    with pytest.raises(ValueError):
        storage.record(root, work, data)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize(
    "damage",
    [
        lambda raw: b"",
        lambda raw: raw[:-5],
        lambda raw: b"\xff" + raw,
        lambda raw: b"[]",
        lambda raw: raw.replace(b'"version":1', b'"version":2'),
        lambda raw: raw.replace(b'"version":1', b'"version":true'),
        lambda raw: raw.replace(b'"version":1', b'"version":1,"version":1'),
        lambda raw: raw.replace(b'"version":1', b'"version":1,"extra":1'),
        lambda raw: raw.replace(b'"issue":7', b'"issue":7,"extra":1'),
    ],
)
def test_damaged_ledger_is_refused_and_kept(root, ledger, damage):
    raw = ledger.read_bytes()
    damaged = damage(raw)
    assert damaged != raw
    ledger.write_bytes(damaged)
    with pytest.raises(ValueError):
        storage.read(root)
    with pytest.raises(ValueError):
        storage.record(root, 1, CHECK)
    assert ledger.read_bytes() == damaged


def test_failed_replace_keeps_the_previous_ledger(root, ledger, monkeypatch):
    before = ledger.read_bytes()

    def fail(*args, **kwargs):
        raise OSError(28, "full", str(root))

    with monkeypatch.context() as patch:
        patch.setattr(storage.os, "replace", fail)
        with pytest.raises(OSError) as caught:
            storage.record(root, 1, CHECK)
    assert str(root) not in str(caught.value)
    assert ledger.read_bytes() == before
    assert {path.name for path in root.iterdir()} == {"ledger.json", "ledger.lock"}


def test_existing_temporary_files_are_kept(root, monkeypatch):
    root.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(storage.secrets, "token_hex", lambda size: "taken")
    unrelated = root / "ledger.json.tmp"
    unrelated.write_bytes(b"mine")
    assert storage.record(root, 1, OPENING)
    assert storage.record(root, 1, CHECK)

    # 이름이 겹치면 덮어쓰거나 지우지 않고 실패한다.
    taken = root / "ledger.json.taken.tmp"
    taken.write_bytes(b"mine too")
    with pytest.raises(OSError):
        storage.record(root, 1, CHECK | {"event": 2})
    assert unrelated.read_bytes() == b"mine"
    assert taken.read_bytes() == b"mine too"
    assert storage.read(root)[0]["events"] == [CHECK]


def test_batch_replays_old_events_and_adds_new_ones(root, ledger, monkeypatch):
    finish, third = {"event": 2, "kind": "finish"}, CHECK | {"event": 3}
    set_clock(monkeypatch, START + 50)
    assert storage.record_many(root, 1, [CHECK, finish])
    set_clock(monkeypatch, START + 90)
    assert not storage.record_many(root, 1, [finish, CHECK])
    assert storage.record_many(root, 1, [CHECK, third, finish])
    assert storage.read(root)[0]["events"] == [CHECK, finish | {"ended_us": START + 50}, third]

    # 재시도와 새 사건 뒤에 충돌이 있어도 전부 거부한다.
    before = ledger.read_bytes()
    with pytest.raises(ValueError):
        storage.record_many(root, 1, [CHECK, CHECK | {"event": 4}, third | {"passed": False}])
    assert ledger.read_bytes() == before


@pytest.mark.parametrize(
    "events",
    [
        [],
        [CHECK | {"event": 2}, CHECK | {"event": 2}],
        [CHECK | {"event": 2}, CHECK | {"passed": False}],
        [CHECK | {"event": 2}, CHECK | {"event": 3, "note": "x"}],
        [CHECK | {"event": 2}, CHECK | {"event": True}],
        [CHECK | {"event": 2}, OPENING],
        [CHECK | {"event": 2}, None],
    ],
)
def test_refused_batch_adds_nothing(root, ledger, events):
    storage.record(root, 1, CHECK)
    before = ledger.read_bytes()
    with pytest.raises(ValueError):
        storage.record_many(root, 1, events)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("name", [".", "ledger.json", "ledger.lock"])
def test_shared_permissions_are_refused_not_changed(root, ledger, name):
    path = root / name
    mode = path.stat().st_mode & 0o777 | 0o040
    path.chmod(mode)
    before = ledger.read_bytes()
    with pytest.raises(OSError):
        storage.record(root, 1, CHECK)
    assert path.stat().st_mode & 0o777 == mode
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("worktree", [False, True])
def test_repository_is_refused_before_anything_is_created(tmp_path, worktree):
    git = tmp_path / ".git"
    git.write_text("gitdir: elsewhere\n") if worktree else git.mkdir()
    root = tmp_path / "deep" / "work-log"
    with pytest.raises(ValueError):
        storage.record(root, 1, OPENING)
    with pytest.raises(ValueError):
        storage.read(root)
    assert not root.parent.exists()


def test_relative_and_parent_paths_are_refused(tmp_path):
    for root in (tmp_path / ".." / "work-log", type(tmp_path)("work-log")):
        with pytest.raises(ValueError):
            storage.record(root, 1, OPENING)


def test_linked_directories_are_refused(tmp_path, root, ledger):
    before = ledger.read_bytes()
    (tmp_path / "link").symlink_to(root.parent)
    (tmp_path / "direct").symlink_to(root)
    for linked in (tmp_path / "link" / root.name, tmp_path / "direct"):
        with pytest.raises(REFUSED):
            storage.read(linked)
        with pytest.raises(REFUSED):
            storage.record(linked, 1, CHECK)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("name", ["ledger.json", "ledger.lock"])
@pytest.mark.parametrize(
    "place", [os.symlink, os.link, lambda target, path: os.mkfifo(path, 0o600)]
)
def test_linked_and_special_files_are_refused(tmp_path, root, ledger, name, place):
    target = tmp_path / "mine"
    target.write_bytes(ledger.read_bytes())
    target.chmod(0o600)
    before = target.read_bytes()
    path = root / name
    path.unlink()
    place(target, path)
    with pytest.raises(OSError):
        storage.record(root, 1, CHECK)
    if name == "ledger.json":
        with pytest.raises(OSError):
            storage.read(root)
    assert target.read_bytes() == before
    assert os.path.lexists(path)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "1",
        '{"a":1,"a":1}',
        '{"a":{"b":1,"b":2}}',
        '{"a":NaN}',
        '{"a":1e999}',
        '{"a":1} x',
    ],
)
def test_loads_refuses_ambiguous_json(text):
    with pytest.raises(ValueError):
        storage.loads(text)


def test_loads_hides_input_and_survives_deep_nesting():
    with pytest.raises(ValueError) as caught:
        storage.loads('{"private-word": oops}')
    assert "private-word" not in str(caught.value)
    with pytest.raises(ValueError):
        storage.loads('{"a":' + "[" * 200_000)
    value = {"a": [1, 2.5, None, True]}
    assert storage.loads(json.dumps(value)) == value
