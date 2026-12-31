"""7c 혼합 모드의 가상 면접 자료. 읽기 후보와 자료별 검증만 제공한다."""

import json
import re
from typing import Literal

from langchain_core.tools import tool

from app.contracts import Task, ToolOutcome
from app.contracts.interfaces import ToolSpec

from . import demo
from .read_loop import ReadGoal
from .read_plan import ReadOption, ReadRoute
from .read_review import ConflictingEvidence, ReadCause
from .read_session import ReadCatalog

_FIELDS = {"time": "면접 시간", "place": "면접 장소"}
_INVITATION = {"time": "오후 3시", "place": "부산"}
_CONFIRMATIONS = {
    "notice": {"source": "notice", "time": "오후 2시", "place": "서울"},
    "portal": {"source": "portal", "time": "오후 2시", "place": "서울"},
}


def _schedule() -> dict[str, str]:
    time, event = demo.SCHEDULE["월요일"].rsplit(" ", 1)
    if event != "면접" or not time:
        raise ValueError("월요일 면접 일정을 확인할 수 없습니다.")
    place = {"seoul": "서울", "busan": "부산"}[demo._PLACES["월요일"]]
    return {"time": time, "place": place}


@tool(response_format="content_and_artifact")
def get_interview_sources() -> tuple[str, ToolOutcome]:
    """월요일 가상 면접의 일정과 초대장을 함께 읽는다."""
    record = {"schedule": _schedule(), "invitation": _INVITATION}
    return json.dumps(record, ensure_ascii=False), ToolOutcome.SUCCEEDED


@tool(response_format="content_and_artifact")
def get_interview_confirmation(source: Literal["notice", "portal"]) -> tuple[str, ToolOutcome]:
    """지정한 가상 안내문 또는 채용 포털에서 월요일 면접 확정 내역을 읽는다."""
    return json.dumps(_CONFIRMATIONS[source], ensure_ascii=False), ToolOutcome.SUCCEEDED


def _answer(field: str):
    # 기존 ReadGoal 검증기는 대안 조회에도 유지된다. 충돌을 확인한 항목에만
    # 확정 자료를 허용하고, 두 자료의 값을 다시 비교해 확정하지 않는다.
    conflicting = False

    def verify(text: str):
        nonlocal conflicting
        record = json.loads(text)
        if conflicting:
            if record not in _CONFIRMATIONS.values():
                raise ValueError("등록한 면접 확정 내역과 다릅니다.")
            value = record[field]
        else:
            value = record["schedule"][field]
            invited = record["invitation"][field]
            if value != _schedule()[field] or invited != _INVITATION[field] or not invited:
                raise ValueError("등록한 면접 일정이나 초대장과 다릅니다.")
            if value != invited:
                conflicting = True
                return ConflictingEvidence()
        particle = "은" if field == "time" else "는"
        return f"월요일 {_FIELDS[field]}{particle} {value}입니다."

    return verify


def interview_catalog(task: Task) -> ReadCatalog | None:
    goal = re.sub(r"\s+", "", task.goal).rstrip("?.!")
    if task.constraints or not re.fullmatch(
        r"월요일면접시간과장소를?교차확인해(?:줘|주세요)", goal
    ):
        return None

    def allowed(request: Task) -> bool:
        return request == task and not request.constraints

    def match(request: Task, fragment: str):
        return "required" if allowed(request) and fragment == task.goal else "denied"

    def coverage(request: Task, labels: tuple[str, ...]):
        return "complete" if allowed(request) and labels == tuple(_FIELDS.values()) else "unclear"

    confirm = get_interview_confirmation
    methods = (
        ReadRoute("최종 안내문 조회", confirm.name, {"source": "notice"}, allowed),
        ReadRoute("채용 포털 확정 내역 조회", confirm.name, {"source": "portal"}, allowed),
    )
    # 두 필드가 같은 자료를 택하면 한 번만 읽고 각자의 결과를 검증한다.
    options = [
        ReadOption(
            description=label,
            goal=ReadGoal(
                task, label, get_interview_sources.name, {}, field=field, answer=_answer(field)
            ),
            match=match,
            replan_on=(ReadCause.INSUFFICIENT_EVIDENCE,),
            alternative_methods=methods,
        )
        for field, label in _FIELDS.items()
    ]
    tools = [
        ToolSpec(
            tool=get_interview_sources, needs_approval=False, display_name="가상 일정과 초대장 대조"
        ),
        ToolSpec(tool=confirm, needs_approval=False, display_name="가상 면접 확정 내역 조회"),
    ]
    return ReadCatalog(options=options, tools=tools, coverage=coverage)
