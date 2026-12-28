"""공용 앱에서 개인 키로 위젯을 읽고 원본을 변경한다."""

from datetime import datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.contracts.widget import WidgetUnavailable
from app.developer_openapi import SCHEMA_PATH
from app.playground import install_playground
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


def test_widgets_require_provider(proxy, engine):
    with _client(proxy) as client:
        assert client.get(ROOT, headers=_key(client)).status_code == 404
        paths = client.get(SCHEMA_PATH).raise_for_status().json()["paths"]
        assert ROOT in paths  # 공급자 등록 전에도 앱에서 연동 규격을 확인한다.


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
        assert widgets.post(ACTIONS, headers=key, json=body).status_code == 422
    assert widgets.get(ROOT + "/items/invalid.id", headers=key).status_code == 422
    assert widgets.get(ROOT, headers=key).json()["version"] == before["version"]
