"""공용 앱에서 개인 키로 위젯을 읽고 원본을 변경한다."""

from datetime import datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.contracts.widget import WidgetUnavailable
from app.developer_openapi import SCHEMA_PATH
from app.integration.widget_store import NAMESPACE, owner_key
from app.playground import install_playground, scope_for
from mocks.widgets import MockWidgetProvider

from .api_helpers import HOST, issue

ROOT = "/api/widgets"
TASKS = ROOT + "/collections/today_open_tasks"
ITEM = ROOT + "/items/task_1"
ACTIONS = ROOT + "/today/actions"


def _client(proxy, provider=None):
    app = FastAPI()
    install_playground(app, shared=True, widget_provider=provider)
    return TestClient(app, base_url=f"https://{HOST}", headers=proxy)


@pytest.fixture
def widgets(proxy, engine):
    with _client(proxy, MockWidgetProvider()) as client:
        yield client


def _key(client, owner="dev1"):
    return {"X-API-Key": issue(client, owner)["api_key"]}


def _change(action, item="task_1", revision="1", **fields):
    create = action == "create"
    body = {
        "request_id": str(uuid4()),
        "action": action,
        "target": {"kind": "collection" if create else "item", "id": item},
        **fields,
    }
    if not create:
        body["expected_revision"] = revision
    return body


def _count(snapshot):
    return next(
        part["value"]
        for widget in snapshot["widgets"]
        if widget["layout"] == "day"
        for part in widget["components"]
        if part.get("target") == {"kind": "collection", "id": "today_open_tasks"}
    )


def test_widgets_require_durable_storage(proxy, engine, monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with _client(proxy) as client:
        assert client.get(ROOT, headers=_key(client)).status_code == 503
        paths = client.get(SCHEMA_PATH).raise_for_status().json()["paths"]
        assert ROOT in paths


@pytest.mark.runtime_db
def test_shared_widgets_use_postgres_and_isolate_calendar_access(
    proxy, engine, reopen, monkeypatch
):
    # reopen은 시험 DB가 없으면 건너뛰고, 있으면 공용 앱의 DB 주소도 설정한다.
    names = [uuid4().hex, uuid4().hex]
    calendar = ROOT + "/calendar"
    group = ROOT + "/collections/schedule"
    with _client(proxy) as client:
        provider = client.app.state.widget_provider
        me, other = [_key(client, name) for name in names]
        assert _count(client.get(ROOT, headers=me).raise_for_status().json()) == 0
        request = _change("create", "today_open_tasks", value={"title": "계획", "body": ""})
        assert _count(client.post(ACTIONS, headers=me, json=request).json()) == 1
        assert client.put(calendar).status_code == 401
        bad = client.put(calendar, headers=me | {"X-Calendar-Access-Token": me["X-API-Key"]})
        assert bad.status_code == 422 and me["X-API-Key"] not in bad.text

        async def google(request, **kwargs):
            assert request.url.host == "www.googleapis.com"
            assert request.headers["authorization"] == "Bearer test-only"
            return httpx.Response(200, request=request, json={"items": []})

        monkeypatch.setattr(provider.http, "send", google)
        connected = client.put(calendar, headers=me | {"X-Calendar-Access-Token": "test-only"})
        assert connected.status_code == 200 and "test-only" not in connected.text
        assert client.get(group, headers=other).json()["items"] == []
        assert client.get(group, headers=me).json()["items"] == []
        assert client.delete(calendar, headers=me).status_code == 200
        assert client.get(group, headers=me).json()["items"] == []
    with _client(proxy) as client:
        assert _count(client.post(ACTIONS, headers=me, json=request).json()) == 1
        assert _count(client.get(ROOT, headers=other).json()) == 0
        store = client.app.state.widget_provider.storage.store
        for name in names:
            client.portal.call(store.adelete, NAMESPACE, owner_key(scope_for("api", name)))


def test_widget_schema_and_authentication(widgets):
    paths = widgets.get(SCHEMA_PATH).raise_for_status().json()["paths"]
    for path in (ROOT, ROOT + "/collections/{collection_id}", ROOT + "/items/{item_id}"):
        assert "application/json" in paths[path]["get"]["responses"]["200"]["content"]
    stream = paths[ROOT + "/events"]["get"]
    assert "text/event-stream" in stream["responses"]["200"]["content"]
    post = paths[ROOT + "/{widget_id}/actions"]["post"]
    assert {"200", "401", "409", "422"} <= post["responses"].keys()
    for path in (ROOT, TASKS, ITEM, ROOT + "/events"):
        assert widgets.get(path).status_code == 401
    assert widgets.post(ACTIONS, json=_change("delete")).status_code == 401


def test_upstream_error_does_not_expire_app_credentials(widgets, monkeypatch):
    async def unavailable(scope):
        raise WidgetUnavailable("upstream-internal-error")

    key = _key(widgets)
    monkeypatch.setattr(widgets.app.state.widget_provider, "read", unavailable)
    for path in (ROOT, TASKS, ITEM, ROOT + "/events"):
        response = widgets.get(path, headers=key)
        assert response.status_code == 503
        assert "upstream-internal-error" not in response.text


def test_widget_counts_follow_edits_completion_undo_and_deletion(widgets):
    key = _key(widgets)

    def read(path):
        return widgets.get(path, headers=key).raise_for_status().json()

    snapshot = read(ROOT)
    assert snapshot["schema_version"] == 1
    assert datetime.fromisoformat(snapshot["updated_at"]).tzinfo is not None
    group = read(TASKS)
    assert "create" in group["actions"]
    assert _count(snapshot) == len(group["items"]) == 2
    assert not ({"body", "due_at", "short", "starts_at"} & group["items"][0].keys())
    assert "scope" not in snapshot and "body" not in str(snapshot)
    row = next(row for row in group["items"] if row["id"] == "task_1")
    item = read(ITEM)
    assert item["revision"] == row["revision"] == "1"
    assert item["title"] == row["title"]
    assert {"edit", "set_completed", "delete"} <= set(item["actions"])

    def change(previous, action, **fields):
        body = _change(action, revision=read(ITEM)["revision"], **fields)
        response = widgets.post(ACTIONS, headers=key, json=body)
        assert response.status_code == 200
        current = response.json()
        assert current["version"] > previous["version"]
        assert current["schema_version"] == 1 and current.get("updated_at")
        assert current["version"] == read(ROOT)["version"]
        assert _count(current) == len(read(TASKS)["items"])
        return current

    value = {"title": "회의 준비", "body": "발표 순서 확인"}
    edited = change(snapshot, "edit", value=value)
    latest = read(ITEM)
    assert latest["title"] == value["title"] and latest["body"] == value["body"]
    assert latest["revision"] != item["revision"]
    stale = _change("set_completed", value=True)
    assert widgets.post(ACTIONS, headers=key, json=stale).status_code == 409
    assert read(ITEM) == latest
    completed = change(edited, "set_completed", value=True)
    # 목록에서 사라져도 열려 있는 상세에서 완료를 취소할 수 있어야 한다.
    assert _count(completed) == 1 and read(ITEM)["completed"] is True
    undone = change(completed, "set_completed", value=False)
    assert _count(undone) == 2 and read(ITEM)["completed"] is False
    deleted = change(undone, "delete")
    assert _count(deleted) == 1
    assert widgets.get(ITEM, headers=key).status_code == 404


def test_creation_and_replay_are_scoped_to_owner_across_keys(widgets):
    phone, tablet, other = _key(widgets), _key(widgets), _key(widgets, "dev2")
    create = _change("create", "today_open_tasks", value={"title": "공유할 문서", "body": ""})
    first = widgets.post(ACTIONS, headers=phone, json=create)
    assert first.status_code == 200 and _count(first.json()) == 3
    replay = widgets.post(ACTIONS, headers=tablet, json=create)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert widgets.post(ROOT + "/next/actions", headers=tablet, json=create).status_code == 409
    conflict = create | {"value": {"title": "바뀐 요청", "body": ""}}
    assert widgets.post(ACTIONS, headers=tablet, json=conflict).status_code == 409
    rows = widgets.get(TASKS, headers=tablet).raise_for_status().json()["items"]
    assert len(rows) == 3
    (created,) = [row for row in rows if row["title"] == create["value"]["title"]]
    path = ROOT + "/items/" + created["id"]
    assert widgets.get(path, headers=other).status_code == 404
    delete = _change("delete", created["id"], created["revision"])
    assert widgets.post(ACTIONS, headers=other, json=delete).status_code in (403, 404)
    assert _count(widgets.get(ROOT, headers=other).raise_for_status().json()) == 2
    assert widgets.get(path, headers=phone).status_code == 200


def test_widget_read_only_targets_and_invalid_changes(widgets):
    key = _key(widgets)
    before = widgets.get(ROOT, headers=key).raise_for_status().json()
    meeting = widgets.get(ROOT + "/items/meeting", headers=key).raise_for_status().json()
    assert meeting["due_at"] and "starts_at" not in meeting and "short" not in meeting
    assert not meeting.get("actions")
    delete = _change("delete", "meeting", meeting["revision"])
    denied = widgets.post(ROOT + "/next/actions", headers=key, json=delete)
    assert denied.status_code in (403, 404)
    assert (
        widgets.post(ROOT + "/assigned/actions", headers=key, json=_change("delete")).status_code
        == 404
    )
    for body in (
        _change("approve"),
        _change("delete", value=True),
        _change("delete", "invalid.id"),
        _change("set_completed", value="true"),
        _change("edit", value={"title": " ", "body": ""}),
        _change("edit", value={"title": "긴 글", "body": "가" * 4001}),
        _change("delete") | {"owner": "dev2"},
    ):
        invalid = widgets.post(ACTIONS, headers=key, json=body)
        assert invalid.status_code == 422
        assert invalid.json() == {"detail": "위젯 요청을 확인하세요."}
        assert invalid.headers["Cache-Control"] == "no-store"
        assert invalid.headers["X-Frame-Options"] == "DENY"
    assert widgets.get(ROOT + "/items/invalid.id", headers=key).status_code == 422
    assert widgets.get(ROOT, headers=key).json()["version"] == before["version"]


@pytest.mark.runtime_db
def test_native_schedule_and_preferences_survive_without_external_accounts(
    proxy, engine, reopen, monkeypatch
):
    monkeypatch.delenv("HEARTS_MEMORY", raising=False)
    group = ROOT + "/collections/schedule"
    prefs = ROOT + "/preferences"
    uri = f"/api/calendar/events/{uuid4()}"
    deadline = f"/api/calendar/events/{uuid4()}"
    plan = {
        "title": "목공 수업",
        "window": {"start": "2034-04-16T13:00:00+09:00", "end": "2034-04-16T14:00:00+09:00"},
        "inquiry": {
            "destination": "테스트 수신처",
            "phone_number": "02-000-0000",
            "windows": [{"start": "2034-04-18T10:00:00+09:00", "end": "2034-04-18T12:00:00+09:00"}],
        },
    }

    def now():
        return datetime.fromisoformat("2034-04-16T09:00:00+09:00")

    with _client(proxy) as client:
        provider = client.app.state.widget_provider
        provider.clock = now
        me, other = [_key(client, uuid4().hex) for _ in range(2)]
        first = client.get(ROOT, headers=me).raise_for_status().json()
        assert first["google_calendar"] == "disconnected"
        assert client.get(group, headers=me).json()["items"] == []
        saved = client.put(uri, headers=me, json=plan).raise_for_status().json()
        rows = client.get(group, headers=me).raise_for_status().json()["items"]
        assert len(rows) == 1 and rows[0]["revision"] == saved["revision"]
        key = rows[0]["id"]
        assert client.get(ROOT + "/items/" + key, headers=other).status_code == 404
        detail = client.get(ROOT + "/items/" + key, headers=me).raise_for_status()
        assert detail.json()["subtitle"] == "13:00–14:00"
        for hidden in ("테스트 수신처", "020000000", "2034-04-18", "inquiry"):
            assert hidden not in detail.text
        due = (
            client.put(
                deadline,
                headers=me,
                json={"title": "보고서 제출", "deadline": "2034-04-16T16:00:00+09:00"},
            )
            .raise_for_status()
            .json()
        )
        snap = client.get(ROOT, headers=me).json()
        assert snap["version"] > first["version"]
        assert snap["widgets"][0]["components"][0]["short"] == "목공 수업"
        assert [row["title"] for row in client.get(group, headers=me).json()["items"]] == [
            "목공 수업",
            "보고서 제출",
        ]
        assert client.get(group, headers=other).json()["items"] == []
        initial = client.get(prefs, headers=me).json()
        assert initial == {"revision": 0, "topics": []}
        body = {"revision": 0, "topics": ["보고서"]}
        preferred = client.put(prefs, headers=me, json=body).raise_for_status().json()
        assert preferred["revision"] == 1
        assert client.put(prefs, headers=me, json=body).json() == preferred
        assert client.put(prefs, headers=me, json=initial).status_code == 409
        assert client.get(prefs, headers=other).json() == initial
        ranked = client.get(ROOT, headers=me).json()
        assert ranked["version"] > snap["version"]
        assert ranked["widgets"][0]["components"][0]["short"] == "보고서 제출"
        assert client.get(prefs).status_code == 401

        async def google(request, **kwargs):
            return httpx.Response(
                200,
                request=request,
                json={
                    "items": [
                        {
                            "id": "outside",
                            "status": "confirmed",
                            "etag": "1",
                            "summary": "회사 회의",
                            "start": {"dateTime": "2034-04-16T15:00:00+09:00"},
                            "end": {"dateTime": "2034-04-16T15:30:00+09:00"},
                        }
                    ]
                },
            )

        monkeypatch.setattr(provider.http, "send", google)
        linked = client.put(
            ROOT + "/calendar", headers=me | {"X-Calendar-Access-Token": "test-only"}
        ).json()
        assert linked["google_calendar"] == "connected"
        assert len(client.get(group, headers=me).json()["items"]) == 3
    with _client(proxy) as client:
        provider = client.app.state.widget_provider
        provider.clock = now
        restored = client.get(ROOT, headers=me).json()
        assert restored["google_calendar"] == "expired"
        assert client.get(prefs, headers=me).json() == preferred
        assert len(client.get(group, headers=me).json()["items"]) == 2
        assert (
            client.delete(ROOT + "/calendar", headers=me).json()["google_calendar"]
            == "disconnected"
        )
        assert len(client.get(group, headers=me).json()["items"]) == 2
        assert (
            client.delete(uri, headers=me, params={"revision": saved["revision"]}).status_code
            == 204
        )
        assert client.get(ROOT + "/items/" + key, headers=me).status_code == 404
        assert (
            client.delete(deadline, headers=me, params={"revision": due["revision"]}).status_code
            == 204
        )
        assert client.get(group, headers=me).json()["items"] == []
        assert client.put(prefs, headers=me, json={"revision": 1, "topics": []}).json() == {
            "revision": 2,
            "topics": [],
        }


@pytest.mark.runtime_db
def test_widget_timezone_is_owned_and_survives_google_disconnect_and_restart(
    proxy, engine, reopen, monkeypatch
):
    group = ROOT + "/collections/schedule"
    prefs = ROOT + "/preferences"
    uri = f"/api/calendar/events/{uuid4()}"
    zone = "America/Los_Angeles"

    # 현지 자정까지 1시간. 한국 달력에서는 이미 다음 날이다.
    def now():
        return datetime.fromisoformat("2034-04-16T06:00:00+00:00")

    async def google(request, **kwargs):
        assert request.url.params["timeZone"] == zone
        assert request.url.params["timeMin"] == "2034-04-15T00:00:00-07:00"
        return httpx.Response(200, request=request, json={"items": []})

    with _client(proxy) as client:
        provider = client.app.state.widget_provider
        provider.clock = now
        me, other = [_key(client, uuid4().hex) for _ in range(2)]
        plan = {"title": "새벽 마감", "deadline": "2034-04-15T05:00:00-07:00"}
        saved = client.put(uri, headers=me, json=plan).raise_for_status().json()
        assert client.get(group, headers=me).json()["items"] == []
        monkeypatch.setattr(provider.http, "send", google)
        invalid = client.put(
            ROOT + "/calendar",
            params={"timezone": "Not/AZone"},
            headers=me | {"X-Calendar-Access-Token": "offline-test"},
        )
        assert invalid.status_code == 422 and "offline-test" not in invalid.text
        client.put(
            ROOT + "/calendar",
            params={"timezone": zone},
            headers=me | {"X-Calendar-Access-Token": "offline-test"},
        ).raise_for_status()
        assert len(client.get(group, headers=me).json()["items"]) == 1
        client.delete(ROOT + "/calendar", headers=me).raise_for_status()
        assert len(client.get(group, headers=me).json()["items"]) == 1
        current = client.get(prefs, headers=me).json()
        assert current == {"topics": [], "revision": 1, "timezone": zone}
        assert client.get(prefs, headers=other).json() == {"topics": [], "revision": 0}
        assert (
            client.put(prefs, headers=me, json={"topics": ["저녁"], "revision": 1}).json()[
                "timezone"
            ]
            == zone
        )
    with _client(proxy) as client:
        provider = client.app.state.widget_provider
        provider.clock = now
        assert len(client.get(group, headers=me).json()["items"]) == 1
        current = client.get(prefs, headers=me).json()
        assert current["timezone"] == zone and current["revision"] == 2
        assert (
            client.put(prefs, headers=me, json=current | {"timezone": "Not/AZone"}).status_code
            == 422
        )
        assert (
            client.put(prefs, headers=me, json=current | {"timezone": "../timezone"}).status_code
            == 422
        )
        reset = (
            client.put(prefs, headers=me, json=current | {"timezone": None})
            .raise_for_status()
            .json()
        )
        assert reset == {"topics": ["저녁"], "revision": 3}
        assert client.get(group, headers=me).json()["items"] == []
        changed = (
            client.put(prefs, headers=me, json=reset | {"timezone": zone}).raise_for_status().json()
        )
        assert changed["timezone"] == zone and changed["revision"] == 4
        assert len(client.get(group, headers=me).json()["items"]) == 1
        assert (
            client.put(prefs, headers=me, json=reset | {"timezone": "Europe/Paris"}).status_code
            == 409
        )
        assert (
            client.delete(uri, headers=me, params={"revision": saved["revision"]}).status_code
            == 204
        )


@pytest.mark.runtime_db
def test_widget_owner_is_the_same_after_google_sign_in(proxy, engine, reopen, monkeypatch):
    from app.integration import google_login

    from .test_google_login import APP, SIGNER, id_token, login

    owner = uuid4().hex
    monkeypatch.setenv("HEARTS_GOOGLE_CLIENT_IDS", APP)
    monkeypatch.setenv("HEARTS_GOOGLE_LOGIN_ALLOW", "teammate@example.com=" + owner)
    monkeypatch.setattr(
        google_login, "google_signing_key", lambda: lambda token: SIGNER.public_key()
    )
    with _client(proxy) as client:
        key = _key(client, owner)
        other = _key(client, uuid4().hex)
        create = _change("create", "today_open_tasks", value={"title": "채점 준비", "body": ""})
        client.post(ACTIONS, headers=key, json=create).raise_for_status()
    with _client(proxy) as client:
        fresh = login(client, id_token()).raise_for_status().json()
        assert fresh["developer"] == owner
        signed = {"X-API-Key": fresh["api_key"]}
        assert _count(client.get(ROOT, headers=signed).raise_for_status().json()) == 1
        assert _count(client.get(ROOT, headers=other).raise_for_status().json()) == 0
        assert client.get(ROOT, headers={"X-API-Key": id_token()}).status_code == 401
        assert (
            client.get(ROOT + "/collections/schedule", headers=signed)
            .raise_for_status()
            .json()["items"]
            == []
        )
