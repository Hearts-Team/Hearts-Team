"""공개 실행·위젯 경로가 다른 인증 그룹과 겹치지 않는지 예시 설정으로 검사한다."""

import re
from pathlib import Path

import pytest
from fastapi import Request

from app.contracts.files import MAX_FILE_BYTES
from app.core import dashboard_access

CONFIG = Path(__file__).resolve().parents[2] / "deploy" / "playground.nginx.conf.example"
TEXT = CONFIG.read_text(encoding="utf-8")
DASHBOARD = CONFIG.with_name("dashboard.nginx.conf.example").read_text(encoding="utf-8")
LOCATIONS = re.findall(r'location ~ "([^"]+)" \{', TEXT)
RUN_ID = "00000000-0000-4000-8000-000000000001"


def matching(path):
    return [pattern for pattern in LOCATIONS if re.fullmatch(pattern, path)]


@pytest.mark.parametrize("prefix", ["", "/api", "/admin"])
def test_runs_share_their_own_config_auth_group(prefix):
    group = matching(prefix + "/config")
    assert len(group) == 1
    assert matching(prefix + "/runs") == group
    assert matching(prefix + "/runs/activities") == group
    assert matching(prefix + "/runs/usage") == group
    assert matching(prefix + "/runs/metrics") == group
    assert matching(prefix + "/runs/memory") == group
    assert matching(f"{prefix}/runs/memory/{RUN_ID}") == group
    assert matching(prefix + "/runs/memory/sensitive-consent") == group
    assert matching(prefix + "/runs/memory/answers") == group
    assert matching(prefix + "/runs/proposals") == group
    assert matching(f"{prefix}/runs/proposals/{RUN_ID}/accept") == group
    assert matching(f"{prefix}/runs/proposals/{RUN_ID}/dismiss") == group
    assert matching(prefix + "/runs/usage/team") == group
    assert matching(f"{prefix}/runs/activities/{RUN_ID}") == group
    run = f"{prefix}/runs/{RUN_ID}"
    for suffix in (
        "",
        "/events",
        "/cancel",
        "/decision",
        "/answer",
        "/mobile",
        "/steer",
        "/retry",
        "/steps/1",
    ):
        assert matching(run + suffix) == group

    assert not matching(prefix + "/runs-other")
    assert not matching(prefix + "/other/runs")
    assert not matching(f"{prefix}/phone-calls/{RUN_ID}/answer")
    assert matching(f"{prefix}/phone-calls/{RUN_ID}/decision") == group


def test_widgets_only_use_the_api_key_group():
    group = matching("/api/config")
    assert len(group) == 1
    for path in (
        "/widgets",
        "/widgets/events",
        "/widgets/calendar",
        "/widgets/preferences",
        "/widgets/collections/today_tasks",
        "/widgets/items/T-1",
        "/widgets/today/actions",
    ):
        assert matching("/api" + path) == group
        assert not matching(path)
        assert not matching("/admin" + path)

    for suffix in ("/", "/other", "/events/extra", "/items/T-1/actions", "/today/approve"):
        assert not matching("/api/widgets" + suffix)


@pytest.mark.parametrize("route", ["collections/{}", "items/{}", "{}/actions"])
def test_widget_ids_are_bounded_path_segments(route):
    path = "/api/widgets/" + route
    for valid in ("A", "Aa0_-" * 20):
        assert matching(path.format(valid)) == matching("/api/config")
    for invalid in ("", "a" * 101, "a.b", "a/b", "a%2Fb", "한글"):
        assert not matching(path.format(invalid))


def test_key_management_stays_in_admin_group():
    assert not matching("/api/developer/keys")
    assert (
        matching("/developer/keys") == matching("/admin/developer/keys") == matching("/admin/runs")
    )
    assert len({matching(prefix + "/runs")[0] for prefix in ("", "/api", "/admin")}) == 3


def test_booking_routes_use_only_the_api_key_group():
    group = matching("/api/config")
    for suffix in (
        "/calendar/events",
        f"/calendar/events/{RUN_ID}",
        f"/devices/{RUN_ID}",
        "/notifications",
        "/parcels/lookup",
        "/proposals",
        f"/proposals/{RUN_ID}",
        f"/proposals/{RUN_ID}/check",
        "/pending",
    ):
        assert matching("/api" + suffix) == group
        assert not matching(suffix)
        assert not matching("/admin" + suffix)
        assert not matching("/api" + suffix + "/other")
    assert not matching("/api/proposals/invalid")


def test_iris_account_and_report_roles():
    assert matching("/api/runs/live-voice") == matching("/api/config")
    assert matching("/api/runs/ai-consent") == matching("/api/config")
    for path in ("account", "answer-reports"):
        assert matching("/api/" + path) == matching("/api/config")
        assert not matching("/" + path)
    for suffix in ("", "/" + RUN_ID):
        assert matching("/admin/developer/answer-reports" + suffix) == matching("/admin/runs")
        assert not matching("/api/developer/answer-reports" + suffix)


def directives(start):
    block = TEXT.split(start, 1)[1].split("\n    }\n", 1)[0]
    return {line.strip() for line in block.splitlines()[1:]}


def test_dashboard_has_an_isolated_loopback_listener_and_no_legacy_ui():
    assert "/admin/dashboard" not in TEXT
    for prefix in ("", "/admin", "/api"):
        assert not matching(prefix + "/dashboard/index.html")

    _, default, site = DASHBOARD.split("\nserver {")
    assert "listen 127.0.0.1:8789 default_server;" in default
    assert "return 404;" in default and "proxy_pass" not in default
    assert DASHBOARD.count("listen ") == 2
    for server in (default, site):
        assert "access_log off;" in server and "error_log /dev/null crit;" in server

    settings, locations = site.split("    location", 1)
    host = dashboard_access.HOST
    assert {
        "listen 127.0.0.1:8789;",
        f"server_name {host};",
        f"if ($http_host != {host}) {{ return 404; }}",
        "client_max_body_size 64k;",
        f"proxy_set_header Host {host};",
        "proxy_set_header X-Forwarded-Proto https;",
        "include /etc/nginx/hearts-proxy-key.conf;",
        'proxy_set_header Cf-Access-Authenticated-User-Email "";',
        'proxy_set_header X-Hearts-User "";',
        'proxy_set_header X-API-Key "";',
        'proxy_set_header Cookie "";',
        'proxy_set_header Authorization "";',
    } <= {line.strip() for line in settings.splitlines()}
    # 브라우저가 보낸 인증 헤더를 지우고 Access JWT는 원본 그대로 서버가 검증한다.
    assert "proxy_set_header" not in locations
    assert "proxy_pass_request_headers off" not in site
    assert "proxy_set_header cf-access-jwt-assertion" not in site.lower()
    assert "auth_basic" not in site
    assert "location / { return 404; }" in site


def test_dashboard_proxy_only_allows_the_servers_dashboard_paths():
    blocks = re.findall(r'    location (?:= (/\S*)|~ "([^"]+)") \{\n(.*?)\n    \}', DASHBOARD, re.S)
    assert len(blocks) == DASHBOARD.count("proxy_pass ") == 5
    assets = CONFIG.parents[1] / "app" / "web" / "dashboard"
    files = [p.name for p in assets.iterdir() if not p.name.startswith(".") and p.is_file()]
    read = {
        "/": "/dashboard/index.html",
        **{f"/{name}": f"/dashboard/{name}" for name in files},
        **{
            "/admin" + path: path
            for path in (
                "/runs/dashboard",
                "/runs/dashboard/inspect",
                "/runs/dashboard/aws",
                "/runs/dashboard/usage",
                "/runs/dashboard/accounts",
                "/runs/metrics",
                f"/runs/records/{RUN_ID}",
                "/developer/answer-reports",
            )
        },
    }
    write = [
        "/runs/dashboard/inspect",
        "/runs/records/search",
        f"/runs/records/{RUN_ID}/note",
        f"/runs/records/{RUN_ID}/review",
    ]
    for path, upstream in read.items() | {("/admin" + path, path) for path in write}:
        [body] = [b for literal, regex, b in blocks if path == literal or re.fullmatch(regex, path)]
        if path == "/":
            assert "proxy_pass http://127.0.0.1:8000/dashboard/index.html;" in body
        else:
            assert "proxy_pass http://127.0.0.1:8000;" in body
            rewrite = "^/admin(/.*)$ $1" if path.startswith("/admin/") else "^/(.*)$ /dashboard/$1"
            assert f"rewrite {rewrite} break;" in body
        allow = (
            "GET POST" if path in read and upstream in write else "GET" if path in read else "POST"
        )
        assert f"limit_except {allow} {{ deny all; }}" in body
        for method in ("GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"):
            request = Request({"type": "http", "method": method, "path": upstream})
            # Nginx에서 GET을 허용하면 HEAD도 허용된다.
            assert dashboard_access.permitted(request) == (
                method in allow.split() or (method == "HEAD" and "GET" in allow.split())
            )
    for path in (
        "/admin/",
        "/admin/dashboard/",
        "/admin/dashboard/index.html",
        "/dashboard/",
        "/api/runs/dashboard",
        "/runs/dashboard",
        "/admin/developer/keys",
        "/admin/runs/usage/team",
        "/admin/runs/records",
        "/admin/runs/records/invalid/review",
        f"/admin/runs/records/{RUN_ID}/delete",
        "/admin/runs/dashboard/aws/extra",
        "/admin/runs/dashboard/inspect/extra",
        "/admin/runs/dashboard/accounts/extra",
        "/runs/dashboard/accounts",
        "/api/runs/dashboard/accounts",
        "/dashboard/accounts.js",
        "/accounts.js.map",
        "/runs/dashboard/inspect",
        "/api/runs/dashboard/inspect",
        "/demo.js",
        "/dashboard.js.map",
        "/playground.js",
        "/.env",
        "/nested/cloud.js",
    ):
        assert not any(path == literal or re.fullmatch(regex, path) for literal, regex, _ in blocks)


def test_only_file_uploads_may_exceed_the_shared_body_limit():
    upload = directives("location = /api/runs/files {")
    # 10MB를 조금 넘은 파일은 FastAPI까지 보내 한국어 안내를 돌려준다.
    (limit,) = [d for d in upload if d.startswith("client_max_body_size")]
    megabytes = int(re.fullmatch(r"client_max_body_size (\d+)m;", limit)[1])
    assert MAX_FILE_BYTES < megabytes * 1024 * 1024 <= MAX_FILE_BYTES + 1024 * 1024
    assert re.findall(r"client_max_body_size (\w+);", TEXT) == ["64k", f"{megabytes}m"]

    # 인증 헤더와 요청 제한은 일반 API와 같다.
    api = directives('location ~ "^/api/')
    assert api <= upload
    assert upload - api == {
        "limit_except POST { deny all; }",
        limit,
        "client_body_timeout 30s;",
        "proxy_request_buffering off;",
        "proxy_send_timeout 180s;",
    }


def test_deleting_an_uploaded_file_uses_the_api_key_group():
    group = matching("/api/config")
    assert matching(f"/api/runs/files/{RUN_ID}") == group
    assert not matching(f"/api/files/{RUN_ID}")


def test_only_the_android_and_two_playground_sockets_forward_upgrade():
    assert TEXT.count("proxy_set_header Upgrade") == 3
    android = directives("location = /api/runs/ws {")
    api = directives('location ~ "^/api/')
    assert 'proxy_set_header Connection "";' not in android
    assert android - (api - {'proxy_set_header Connection "";'}) == {
        'if ($http_upgrade !~* "^websocket$") { return 404; }',
        "if ($is_args) { return 404; }",
        "proxy_set_header Upgrade $http_upgrade;",
        'proxy_set_header Connection "upgrade";',
    }
    assert api - android == {'proxy_set_header Connection "";'}
    assert matching(f"/api/runs/{RUN_ID}/timeline") == matching("/api/config")
    assert "proxy_http_version 1.1;" in TEXT
    for prefix in ("", "/admin"):
        block = TEXT.split(f"location = {prefix}/runs/ws {{", 1)[1].split("\n    }", 1)[0]
        assert 'if ($http_upgrade !~* "^websocket$") { return 404; }' in block
        assert "if ($is_args) { return 404; }" in block
        assert "proxy_set_header Upgrade $http_upgrade;" in block
        assert 'proxy_set_header Connection "upgrade";' in block
        assert "include /etc/nginx/hearts-proxy-key.conf;" in block
        assert 'proxy_set_header X-API-Key "";' in block
        assert 'proxy_set_header Authorization "";' in block
        assert matching(f"{prefix}/runs/{RUN_ID}/timeline") == matching(prefix + "/runs")
        if prefix:
            assert 'auth_basic "Iris dev";' in block
            assert block.index("if ($http_upgrade") < block.index("rewrite ^/admin(/.*)$ $1 break;")
            assert "proxy_set_header X-Hearts-User $remote_user;" in block
            assert 'proxy_set_header Cookie "";' in block
        else:
            assert "auth_basic off;" in block
            assert 'proxy_set_header X-Hearts-User "";' in block
            assert "proxy_set_header Cookie" not in block
