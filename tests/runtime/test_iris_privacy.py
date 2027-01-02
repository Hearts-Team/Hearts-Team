"""실명과 실제 대화 없이 인증·격리·원자적 삭제를 검증한다."""

import os
from collections import deque
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import create_engine

from app.core.developer_keys import issue
from app.integration import login_email
from app.integration.gmail_mail import GmailMail, RecentMail
from app.interaction import ai_consent
from app.playground import scope_for

from .api_helpers import login, shared_client, web

REPORT = "/api/answer-reports"
ADMIN = "/developer/answer-reports"
DELETE = "/api/account"
CONFIRM = {"X-Confirm-Deletion": "delete"}


def key(value):
    return {"X-API-Key": value.api_key}


def body():
    return dict(message_id=str(uuid4()), reason="unsafe", answer="synthetic sample", details="test")


def test_private_routes(proxy, engine):
    access = key(issue(engine, "google:" + "b" * 64))
    team = key(issue(engine, "example"))
    with shared_client(proxy) as client:
        assert client.post(REPORT, json=body()).status_code == 401
        assert client.delete(DELETE, headers=CONFIRM).status_code == 401
        assert client.delete(DELETE, headers=access).status_code == 422
        assert client.delete(DELETE, headers=team | CONFIRM).status_code == 403
        assert client.get(ADMIN, headers=web("dev2")).status_code == 403
        for invalid in [
            {"reason": "bad"},
            {"details": "a" * 501},
            {"answer": "  "},
            {"owner": "fake"},
        ]:
            r = client.post(REPORT, headers=access, json=body() | invalid)
            assert r.status_code == 422 and "synthetic sample" not in r.text
        assert client.post(REPORT, headers=access, json=body()).status_code == 503
        assert client.delete(DELETE, headers=access | CONFIRM).status_code == 503
        assert client.get("/api/config", headers=access).status_code == 200


@pytest.mark.skipif(
    not os.getenv("IRIS_DISPOSABLE_PG"), reason="전용 빈 DB에서 마이그레이션 후 실행"
)
def test_erasure_and_reports(proxy, monkeypatch):
    url = os.environ["IRIS_DISPOSABLE_PG"]
    assert "host=/" in url
    monkeypatch.setenv("RUNTIME_DATABASE_URL", url)
    dsn = url.replace("postgresql:", "postgresql+psycopg:")
    monkeypatch.setenv("DEVELOPER_KEYS_DATABASE_URL", dsn)
    db = create_engine(dsn)
    one = "apple:" + uuid4().hex + uuid4().hex
    two = "kakao:" + uuid4().hex + uuid4().hex
    a, b, other = issue(db, one), issue(db, one), issue(db, two)
    message = body()
    with shared_client(proxy) as client:
        login(client, {"api_key": b.api_key})
        for token in (a, other):
            client.portal.call(
                login_email.remember_email,
                client.app_state["storage"],
                db,
                token,
                "verified@example.invalid",
            )
            response = client.put(
                "/api/runs/ai-consent",
                headers=key(token),
                json={"agreed": True, "version": ai_consent.VERSION, "revision": 0},
            )
            assert response.raise_for_status().json()["agreed"]
        first = client.post(REPORT, headers=key(a), json=message)
        assert first.status_code == 200, first.text
        assert client.post(REPORT, headers=key(b), json=message).json() == first.json()
        assert (
            client.post(REPORT, headers=key(a), json=message | {"reason": "privacy"}).status_code
            == 409
        )
        second = client.post(REPORT, headers=key(other), json=message)
        assert second.status_code == 200 and second.json() != first.json()
    with shared_client(proxy) as client, psycopg.connect(url, autocommit=True) as conn:
        login(client, {"api_key": b.api_key})
        rows = client.get(ADMIN, headers=web()).json()
        assert len(rows) == 2 and "user_id" not in rows[0]
        assert (
            client.delete(ADMIN + "/" + first.json()["report_id"], headers=web("dev2")).status_code
            == 403
        )
        kept_prefixes = set()
        for person in (one, two):
            for kind in ("api", "session"):
                scope = scope_for(kind, person)
                for table in ("memories", "ws_commands_v1", "match_v1"):
                    prefix = f"{table}.{scope.user_id}.{scope.assistant_id}.none"
                    if person == two:
                        kept_prefixes.add(prefix)
                    conn.execute(
                        "insert into runtime.store(prefix,key,value) values(%s,'fake-private','{}')",
                        (prefix,),
                    )
        assert not conn.execute("select public.erase_iris_keys(%s,'wrong')", (two,)).fetchone()[0]
        # 메일 기록은 DB가 아니라 서버 메모리에 있다. 탈퇴 응답을 받았으면 이미 없어야 한다.
        mail = GmailMail(SimpleNamespace(store=None), "", "", "", None, httpx.Client())
        for person in (one, two):
            scope = scope_for("api", person)
            item = RecentMail(subject="fake", sender="fake", received_at=datetime.now(UTC))
            mail._recent[scope.user_id, scope.assistant_id] = deque([item])
        client.app.state.gmail_mail = mail
        storage = client.app_state["storage"]
        assert set(client.portal.call(login_email.load_emails, storage, [one, two])) == {one, two}
        assert client.delete(DELETE, headers=key(a) | CONFIRM).status_code == 204
        client.portal.call(login_email.remember_email, storage, db, a, "late@example.invalid")
        assert client.portal.call(login_email.load_emails, storage, [one, two]) == {
            two: "verified@example.invalid"
        }
        kept = scope_for("api", two)
        assert conn.execute(
            "SELECT prefix FROM runtime.store WHERE prefix LIKE 'ai_consent.%'"
        ).fetchall() == [(ai_consent.prefix(kept),)]
        assert client.get("/api/runs/ai-consent", headers=key(other)).json()["agreed"]
        assert list(mail._recent) == [(kept.user_id, kept.assistant_id)]
        assert client.get("/api/config", headers=key(a)).status_code == 401
        assert client.get("/api/config", headers=key(b)).status_code == 401
        assert client.get("/config").status_code == 401
        assert client.get("/api/config", headers=key(other)).status_code == 200
        retained = conn.execute(
            "select prefix from runtime.store where key='fake-private'"
        ).fetchall()
        assert {row[0] for row in retained} == kept_prefixes
        rows = client.get(ADMIN, headers=web()).json()
        assert [r["report_id"] for r in rows] == [second.json()["report_id"]]
        assert client.delete(ADMIN + "/" + rows[0]["report_id"], headers=web()).status_code == 204
        assert client.get(ADMIN, headers=web()).json() == []
        assert client.delete(DELETE, headers=key(other) | CONFIRM).status_code == 204
        assert conn.execute(
            "select count(*) from runtime.store where key='fake-private'"
        ).fetchone() == (0,)
