"""공개 실행·위젯 경로가 다른 인증 그룹과 겹치지 않는지 예시 설정으로 검사한다."""

import re
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[2] / "deploy" / "playground.nginx.conf.example"
LOCATIONS = re.findall(r'location ~ "([^"]+)" \{', CONFIG.read_text())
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
    for path in ("account", "answer-reports"):
        assert matching("/api/" + path) == matching("/api/config")
        assert not matching("/" + path)
    for suffix in ("", "/" + RUN_ID):
        assert matching("/admin/developer/answer-reports" + suffix) == matching("/admin/runs")
        assert not matching("/api/developer/answer-reports" + suffix)
