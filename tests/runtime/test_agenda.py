"""공용 서버는 실제 저장된 일정만 사용한다. 모든 값은 시험용으로 만든다."""

import json
from datetime import date, timedelta
from uuid import uuid4

import pytest

from app.integration.connectors.schedule import resolve_day

from .api_helpers import issue, shared_client, wait_for_run, web
from .openai_helpers import call, message, response

ROOT = "/api/calendar/events"
WHEN = {
    "start": "2034-04-16T09:00:00+09:00",
    "end": "2034-04-16T10:00:00+09:00",
}
PLAN = {
    "title": "도예 수업",
    "window": WHEN,
    "inquiry": {
        "destination": "시험 공방",
        "phone_number": "02-000-0000",
        "windows": [{"start": "2034-04-20T10:00:00+09:00", "end": "2034-04-20T11:00:00+09:00"}],
    },
}


@pytest.mark.parametrize("offset", range(7))
def test_all_weekdays_and_relative_dates(offset):
    monday = date(2030, 3, 4)
    target = monday + timedelta(days=offset)
    name = "월화수목금토일"[offset] + "요일"
    assert resolve_day(name, monday) == target
    assert resolve_day("이번 주 " + name, monday) == target
    assert resolve_day("다음 주 " + name, monday) == target + timedelta(days=7)
    assert resolve_day("지난 주 " + name, monday) == target - timedelta(days=7)
    assert resolve_day("오늘", target) == target
    assert resolve_day("어제", target) == target - timedelta(days=1)
    assert resolve_day("모레", target) == target + timedelta(days=2)


def test_missing_database_is_not_an_empty_calendar(proxy, engine, monkeypatch, api):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    with shared_client(proxy) as client:
        me = {"X-API-Key": issue(client)["api_key"]}
        uri = f"{ROOT}/{uuid4()}"
        assert client.get(uri).status_code == 401
        assert client.put(uri, headers=me, json=PLAN).status_code == 503
        assert client.get(ROOT, headers=me, params=WHEN).status_code == 503
        assert client.get(uri.removeprefix("/api"), headers=web()).status_code != 200
        sent, replies = api
        replies.extend(
            [response(call("get_schedule", day="월요일")), response(message("조회 실패"))]
        )
        run = client.post("/api/runs", headers=me, json={"message": "월요일 일정 확인"}).json()
        wait_for_run(client, "/api/runs/" + run["run_id"], "completed", headers=me, timeout=20)
        body = json.dumps(sent[-1], ensure_ascii=False)
        assert "읽지 못했습니다" in body and "면접" not in body


@pytest.mark.runtime_db
def test_agenda_real_api_isolation_restart_and_no_contact_sent(
    proxy, engine, reopen, monkeypatch, api
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    uri = f"{ROOT}/{uuid4()}"
    with shared_client(proxy) as client:
        me, other = ({"X-API-Key": issue(client, uuid4().hex)["api_key"]} for _ in range(2))
        assert client.get(ROOT, headers=me, params=WHEN).json() == []
        resp = client.put(uri, headers=me, json=PLAN | {"deadline": WHEN["end"]})
        assert resp.status_code == 422 and "02-000-0000" not in resp.text
        saved = client.put(uri, headers=me, json=PLAN).raise_for_status().json()
        rev = saved["revision"]
        assert client.put(uri, headers=me, json=PLAN).json() == saved
        assert client.get(uri, headers=other).status_code == 404
        assert client.get(ROOT, headers=other, params=WHEN).json() == []
        assert client.delete(uri, headers=other, params={"revision": rev}).status_code == 404
        assert client.get(ROOT, headers=me, params=WHEN).json() == [saved]
        later = {"start": WHEN["end"], "end": "2034-04-16T20:00:00+09:00"}
        assert client.get(ROOT, headers=me, params=later).json() == []
        change = PLAN | {"title": "도예 강습", "expected_revision": rev}
        latest = client.put(uri, headers=me, json=change).raise_for_status().json()
        assert latest["revision"] != rev
        assert client.put(uri, headers=me, json=change).json() == latest
        assert (
            client.put(uri, headers=me, json=PLAN | {"expected_revision": rev}).status_code == 409
        )

    with shared_client(proxy) as client:
        assert client.get(uri, headers=me).json() == latest
        sent, replies = api
        replies.extend(
            [response(call("get_schedule", day="2034-04-16")), response(message("도예 강습"))]
        )
        run = client.post("/api/runs", headers=me, json={"message": "2034-04-16 일정 조회"}).json()
        wait_for_run(client, "/api/runs/" + run["run_id"], "completed", headers=me, timeout=20)
        body = json.dumps(sent[-1], ensure_ascii=False)
        assert "도예 강습" in body and "09:00" in body
        for avoid in ("시험 공방", "020000000", "2034-04-20", latest["event_id"]):
            assert avoid not in body
        assert client.delete(uri, headers=me, params={"revision": rev}).status_code == 409
        assert (
            client.delete(uri, headers=me, params={"revision": latest["revision"]}).status_code
            == 204
        )
        assert client.get(uri, headers=me).status_code == 404
        assert client.put(uri, headers=me, json=PLAN).status_code == 409
        assert client.get(ROOT, headers=me, params=WHEN).json() == []
