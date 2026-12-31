"""오프라인 일정 데모에서 한 질문의 조회 범위와 결과를 확인한다."""

import asyncio
import json

import pytest

from app.contracts import ToolOutcome
from app.core import gateway, llm
from app.runtime import demo


@pytest.fixture
def lookups(monkeypatch):
    def no_client(*args, **kwargs):
        pytest.fail("오프라인 데모에서 모델 클라이언트를 만들었습니다.")

    def watch(lookup):
        def record(**inputs):
            seen.extend(inputs.values())
            return lookup(**inputs)

        return record

    seen = []
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"tool_select":"openai"}')
    monkeypatch.setattr(gateway, "build", no_client)
    monkeypatch.setattr(llm, "create_openai_model", no_client)
    monkeypatch.setattr(llm, "create_bedrock_model", no_client)
    tool = demo.schedule_tool(lambda day, text: seen.append(day))
    monkeypatch.setattr(demo, "get_schedule", tool)
    for lookup in (demo.get_schedule_place, demo.get_weather, demo.get_cafe):
        monkeypatch.setattr(lookup, "func", watch(lookup.func))
    return seen


@pytest.mark.parametrize(
    "question, days",
    [
        ("화요일에 팀 회의가 몇 시야?", ["화요일"]),
        ("월요일이랑 화요일에는 무슨 일정이 있어?", ["월요일", "화요일"]),
        ("화요일엔 뭐가 있고 월요일에는 뭐가 있지?", ["화요일", "월요일"]),
        ("화요일, 월요일 그리고 화요일 스케줄 좀 알려줘", ["화요일", "월요일"]),
    ],
)
def test_schedule_answers_each_day_once_in_request_order(question, days, lookups, capsys):
    assert asyncio.run(demo.main(question, read_loop=True)) == 0
    assert sorted(lookups) == sorted(days)
    output = capsys.readouterr().out
    assert "[completed]" in output
    answers = [f"{day} {demo.SCHEDULE[day]}" for day in days]
    assert all(output.count(answer) == 1 for answer in answers)
    assert sorted(answers, key=output.index) == answers


@pytest.mark.parametrize(
    "question, days",
    [
        ("화요일 일정을 먼저 보여주고 월요일 일정도 알려줘", ["화요일", "월요일"]),
        ("화요일 일정을 먼저 보여주고 그다음 월요일 일정도 알려줘", ["화요일", "월요일"]),
        ("먼저 월요일 일정, 그 다음 화요일 일정 알려줘", ["월요일", "화요일"]),
    ],
)
def test_ordered_days_are_read_and_answered_in_sequence(question, days, lookups, capsys):
    assert asyncio.run(demo.main(question, read_loop=True)) == 0
    assert lookups == days
    output = capsys.readouterr().out
    answers = [f"{day} {demo.SCHEDULE[day]}" for day in days]
    assert "[completed] " + "\n".join(answers) in output


@pytest.mark.parametrize(
    "question, days",
    [
        ("화요일 일정 먼저, 그다음 월요일 일정 알려줘", ["화요일"]),
        ("화요일과 월요일 일정 알려줘", ["화요일", "월요일"]),
    ],
)
def test_only_explicit_sequence_needs_first_day_success(question, days, lookups, monkeypatch):
    lookup = demo.get_schedule.func

    def uncertain_tuesday(day):
        text, outcome = lookup(day)
        return text, ToolOutcome.UNKNOWN if day == "화요일" else outcome

    monkeypatch.setattr(demo.get_schedule, "func", uncertain_tuesday)
    assert asyncio.run(demo.main(question, read_loop=True)) == 1
    assert sorted(lookups) == sorted(days)


@pytest.mark.parametrize(
    "day, place, forecast",
    [
        ("월요일", "seoul", "서울 날씨는 맑음"),
        ("화요일", "busan", "부산 날씨는 흐림"),
        ("월요일", "busan", "부산 날씨는 흐림"),
    ],
)
def test_weather_uses_place_read_from_schedule(day, place, forecast, lookups, capsys, monkeypatch):
    monkeypatch.setitem(demo._PLACES, day, place)
    question = f"{day} 일정과 그 장소의 날씨 알려줘"
    assert asyncio.run(demo.main(question, read_loop=True)) == 0
    assert lookups == [day, place]
    output = capsys.readouterr().out
    assert f"[completed] {day} {demo.SCHEDULE[day]}\n{forecast}" in output
    assert place not in output


def test_weather_for_an_event_checks_the_event_and_omits_unrequested_time(lookups, capsys):
    assert (
        asyncio.run(demo.main("월요일에 면접 보러 가는데, 거기 날씨는 어때?", read_loop=True)) == 0
    )
    output = capsys.readouterr().out
    assert lookups == ["월요일", "seoul"]
    assert "서울 날씨는 맑음" in output and "오후 2시" not in output
    lookups.clear()
    assert (
        asyncio.run(demo.main("화요일에 면접 보러 가는데, 거기 날씨는 어때?", read_loop=True)) == 1
    )
    assert lookups == ["화요일"] and "부산 날씨" not in capsys.readouterr().out


def test_mismatched_schedule_cannot_authorize_weather(lookups, capsys, monkeypatch):
    def other_place(day):
        lookups.append(day)
        return json.dumps({"schedule": demo.SCHEDULE[day], "place": "busan"}), ToolOutcome.SUCCEEDED

    monkeypatch.setattr(demo.get_schedule_place, "func", other_place)
    assert asyncio.run(demo.main("월요일 일정과 그 장소의 날씨 알려줘", read_loop=True)) == 1
    assert lookups == ["월요일"]
    output = capsys.readouterr().out
    assert "[failed]" in output and "busan" not in output and "부산" not in output


@pytest.mark.parametrize(
    "forecast,expected,lookups_count,exit_code",
    [
        (("서울 날씨는 비", "rain"), "서울 가상 카페 한강", 3, 0),
        (("서울 날씨는 맑음", "clear"), "생략", 2, 0),
        (("서울 날씨는 확인 중", "pending"), "판별할 수 없어", 2, 1),
    ],
)
def test_same_question_branches_on_verified_weather(
    forecast, expected, lookups_count, exit_code, lookups, capsys, monkeypatch
):
    monkeypatch.setitem(demo._WEATHER, "seoul", forecast)
    question = "월요일 일정과 그 장소의 날씨를 확인하고 비가 오면 근처 카페도 찾아줘"
    assert asyncio.run(demo.main(question, read_loop=True)) == exit_code
    assert lookups == ["월요일", "seoul", "seoul"][:lookups_count]
    output = capsys.readouterr().out
    assert ("[completed]" if exit_code == 0 else "[partial_failed]") in output
    assert expected in output and "seoul" not in output
    assert ("서울 가상 카페" in output) == (lookups_count == 3)


@pytest.mark.parametrize(
    "question, labels",
    [
        ("화요일 일정 알려줘", ["화요일 일정"]),
        ("월요일 일정과 그 장소의 날씨 알려줘", ["월요일 일정", "일정 장소의 날씨"]),
    ],
)
def test_planner_sees_only_requested_labels_before_lookup(question, labels, lookups, monkeypatch):
    generate = demo._SchedulePlanner._generate
    payloads = []

    def capture(self, messages, *args, **kwargs):
        payloads.append(json.loads(messages[-1].text))
        return generate(self, messages, *args, **kwargs)

    monkeypatch.setattr(demo._SchedulePlanner, "_generate", capture)
    assert asyncio.run(demo.main(question, read_loop=True)) == 0
    assert payloads == [{"request": question, "constraints": [], "options": labels}]


def test_unsupported_day_keeps_verified_answer_but_is_not_complete(lookups, capsys):
    assert asyncio.run(demo.main("수요일과 월요일 일정을 확인해줘", read_loop=True)) == 1
    assert lookups == ["월요일"]
    output = capsys.readouterr().out
    assert "[partial_failed]" in output
    assert "월요일 오후 2시 면접" in output
    assert "지원하지 않는 요청" in output


@pytest.mark.parametrize(
    "question",
    [
        "수요일 일정 알려줘",
        "일정 알려줘",
        "월요일 또는 화요일 일정 보여줘",
        "월요일 말고 화요일 일정 알려줘",
        "월요일 일정 알려주지 마",
        "월요일 일정이 없으면 화요일 일정 확인해줘",
        "월요일 일정 확인하고 화요일 약속 취소해줘",
        "월요일 일정이랑 오늘 날씨도 알려줘",
        "월요일과 화요일 일정 먼저 알려줘",
        "월요일 일정 먼저, 그다음 월요일 일정 보여줘",
        "수요일 일정 먼저, 그다음 월요일 일정 보여줘",
        "월요일 일정과 화요일 일정과 그 장소의 날씨 알려줘",
        "월요일 일정 말고 그 장소의 날씨 알려줘",
        "월요일 일정이 있으면 그 장소의 날씨 알려줘",
        "월요일 일정과 그 장소의 날씨를 확인하고 비가 안 오면 근처 카페 찾아줘",
        "월요일 일정과 그 장소의 날씨를 확인하고 비가 오면 카페를 예약해줘",
    ],
)
def test_unsupported_or_ambiguous_request_does_not_guess(question, lookups, capsys):
    assert asyncio.run(demo.main(question, read_loop=True)) == 1
    assert lookups == []
    assert "[failed]" in capsys.readouterr().out


@pytest.mark.parametrize("provider", ["openai", "bedrock"])
def test_read_demo_declines_live_provider(provider, lookups, capsys):
    assert asyncio.run(demo.main("월요일 일정", read_loop=True, **{provider: True})) == 1
    assert lookups == []
    assert "오프라인" in capsys.readouterr().out
