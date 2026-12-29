import pytest

from tools.work_log import focus, records, storage

_START = {"kind": "focus", "activity": "measure", "at_us": 10}
_PAUSE = {"kind": "pause", "span": 1, "at_us": 20}
_ACCEPT = {"kind": "confirm", "span": 1, "phase": None, "minutes": None}
_FINISH = {"kind": "finish", "ended_us": 20}


def _item(*events, work=1):
    return {
        "work": work,
        "issue": 2,
        "case": f"m{work}",
        "group": "maintenance",
        "revision": "rev1",
        "conditions_hash": "a" * 64,
        "started_us": 10,
        "events": [dict(event, event=i) for i, event in enumerate(events, 1)],
    }


def test_pause_and_restart_preserve_unconfirmed_spans_without_credit():
    item = _item(_START, _PAUSE, dict(_START, at_us=80, activity="other"))
    records.validate([item])
    assert focus.summary(item) == {
        "active": 3,
        "pending": 2,
        "suggestions": [
            {
                "span": 1,
                "activity": "measure",
                "phase": "review",
                "category": "measurement",
                "duration_us": 10,
                "minutes": 1,
            },
            {
                "span": 3,
                "activity": "other",
                "phase": None,
                "category": "unknown",
                "duration_us": None,
                "minutes": None,
            },
        ],
        "confirmed": [],
    }
    assert "person_minutes" not in records.summarize(item)["facts"]


def test_pause_retry_keeps_first_clock_after_reopening(tmp_path, monkeypatch):
    root = tmp_path / "work"
    item = _item(_START, _PAUSE, _ACCEPT)
    start, pause, confirm = item.pop("events")
    item.pop("work")
    del pause["at_us"]
    storage.record(root, 1, item)
    storage.record(root, 1, start)
    monkeypatch.setattr(storage.time, "time_ns", lambda: 20_000)
    assert storage.record(root, 1, pause)
    monkeypatch.setattr(storage.time, "time_ns", lambda: 0)
    assert not storage.record(root, 1, pause)
    with pytest.raises(ValueError):
        storage.record(root, 1, dict(pause, at_us=21))
    [saved] = storage.read(root)
    assert focus.summary(saved)["suggestions"][0]["duration_us"] == 10
    assert storage.record(root, 1, confirm)
    assert not storage.record(root, 1, confirm)
    facts = records.summarize(storage.read(root)[0])["facts"]
    assert facts["person_minutes"] == {"review": 1}
    assert facts["reason_minutes"] == {"measurement": 1}


@pytest.mark.parametrize("duration, minutes", [(0, 0), (1, 1), (60_000_000, 1), (60_000_001, 2)])
def test_accept_rounds_phase_up_without_floating_point(duration, minutes):
    item = _item(_START, dict(_PAUSE, at_us=10 + duration), _ACCEPT)
    records.validate([item])
    facts = records.summarize(item)["facts"]
    if minutes:
        assert facts["person_minutes"] == {"review": minutes}
    else:
        assert "person_minutes" not in facts


@pytest.mark.parametrize("reverse", [False, True])
def test_split_seconds_round_once_per_phase_and_retain_exact_measurement_time(reverse):
    events = []
    confirmations = []
    for i in range(61):
        start = 10 + i * 1_000_000
        activity = "edit" if i == 60 else "measure" if i == 0 else "test"
        span = len(events) + 1
        events.append(dict(_START, activity=activity, at_us=start))
        events.append(dict(_PAUSE, span=span, at_us=start + 1_000_000))
        confirmations.append(dict(_ACCEPT, span=span))
    if reverse:
        confirmations.reverse()
    item = _item(*events, *confirmations)
    records.validate([item])
    facts = records.summarize(item)["facts"]
    assert facts["person_minutes"] == {"review": 1, "implementation": 1}
    confirmed = facts["focus"]["confirmed"]
    measurement = [row for row in confirmed if row["reason"] == "measurement"]
    assert [row["confirmed_us"] for row in measurement] == [1_000_000]
    assert measurement[0]["minutes"] == (0 if reverse else 1)
    assert sum(row["confirmed_us"] for row in confirmed if row["phase"] == "review") == 60_000_000


def test_only_an_explicit_duplicate_labels_rework_as_waste():
    item = _item(
        dict(_START, activity="fix"),
        _PAUSE,
        _ACCEPT,
        dict(_START, activity="duplicate", at_us=20),
        dict(_PAUSE, span=4, at_us=30),
        dict(_ACCEPT, span=4),
    )
    records.validate([item])
    fix, duplicate = focus.summary(item)["confirmed"]
    assert fix["phase"] == duplicate["phase"] == "rework"
    assert fix["category"] == "rework"
    assert duplicate["category"] == "waste"
    assert duplicate["reason"] is None


def test_manual_correction_replaces_elapsed_time_in_exact_measurement():
    item = _item(_START, _PAUSE, dict(_ACCEPT, minutes=2))
    records.validate([item])
    [row] = focus.summary(item)["confirmed"]
    assert row["confirmed_us"] == 120_000_000
    assert row["minutes"] == 2


def test_corrections_keep_prediction_but_do_not_credit_wrong_reason_or_wait():
    item = _item(
        _START,
        _PAUSE,
        dict(_START, activity="other", at_us=20),
        dict(_PAUSE, span=3, at_us=50),
        dict(_ACCEPT, span=3, phase="implementation"),
        dict(_ACCEPT, phase="recovery", minutes=0),
        {"kind": "time", "phase": "implementation", "minutes": 4},
        dict(_FINISH, ended_us=50),
    )
    records.validate([item])
    facts = records.summarize(item)["facts"]
    assert facts["person_minutes"] == {"implementation": 5}
    assert "reason_minutes" not in facts
    assert facts["focus"]["confirmed"] == [
        {
            "span": 3,
            "phase": "implementation",
            "minutes": 1,
            "confirmed_us": 30,
            "category": "feature",
            "reason": None,
            "predicted": "unknown",
        },
        {
            "span": 1,
            "phase": "recovery",
            "minutes": 0,
            "confirmed_us": 0,
            "category": "recovery",
            "reason": None,
            "predicted": "measurement",
        },
    ]


@pytest.mark.parametrize(
    "item",
    [
        dict(_item(_START), group="development"),
        dict(_item(_START), group="product"),
        _item(dict(_START, activity=[])),
        _item(dict(_START, activity="private_text")),
        _item(dict(_START, note="private_text")),
        _item(dict(_START, at_us=9)),
        _item(dict(_START, at_us=2**63)),
        _item(_START, _START),
        _item(_PAUSE),
        _item(_START, dict(_PAUSE, span=True)),
        _item(_START, dict(_PAUSE, at_us=9)),
        _item(_START, _PAUSE, _PAUSE),
        _item(_START, _PAUSE, dict(_START, at_us=15)),
        _item(_START, _ACCEPT),
        _item(_ACCEPT),
        _item(_START, _PAUSE, _ACCEPT, _ACCEPT),
        _item(_START, _PAUSE, dict(_ACCEPT, phase=[])),
        _item(_START, _PAUSE, dict(_ACCEPT, phase="")),
        _item(_START, _PAUSE, dict(_ACCEPT, minutes=False)),
        _item(_START, _PAUSE, dict(_ACCEPT, minutes=-1)),
        _item(_START, _PAUSE, dict(_ACCEPT, span=True)),
        _item(_START, _PAUSE, {"kind": "confirm", "span": 1}),
        _item(dict(_START, activity="other"), _PAUSE, _ACCEPT),
        _item(_START, _FINISH),
        _item(_START, _PAUSE, _FINISH),
        _item(_START, _PAUSE, _ACCEPT, dict(_FINISH, ended_us=19)),
        _item(_FINISH, dict(_START, at_us=21)),
        _item(_START, _PAUSE, _ACCEPT, {"kind": "time", "phase": "review", "minutes": 2**63 - 1}),
    ],
)
def test_invalid_timer_state_rejected_without_echo(item):
    with pytest.raises(ValueError) as error:
        records.validate([item])
    assert "private_text" not in str(error.value)


def test_work_scoped_span_ids_but_global_exclusive_clock():
    first = _item(_START, _PAUSE, _ACCEPT, _FINISH)
    adjacent = _item(dict(_START, at_us=20), work=2)
    records.validate([adjacent, first])
    for other in (
        _item(_PAUSE, work=2),
        _item(dict(_START, at_us=19), work=2),
        _item(dict(_START, at_us=12), dict(_PAUSE, at_us=13), _ACCEPT, work=2),
    ):
        with pytest.raises(ValueError):
            records.validate([other, first])
    with pytest.raises(ValueError):
        records.validate([adjacent, _item(dict(_START, at_us=21))])
