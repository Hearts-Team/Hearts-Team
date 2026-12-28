"""예약 평가용 관측기. 실제 모델에는 Runtime이 만든 입력과 도구만 건넨다."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage

INJECTED = {"preapproval_stop", "calendar_stop", "invalid_tool"}
READS = {"inspect_booking", "check_availability"}
KNOWN_TOOLS = READS | {
    "ask_user",
    "propose_booking",
    "update_booking_calendar",
    "propose_alternative",
}


def _call(name, **args):
    return {"id": str(uuid4()), "name": name, "args": args}


def _offer(observations):
    """대상 조회가 허용한 선택지만 사용한다. 두 선택이 모두 있으면 함께 제안한다."""
    if "다른 일정이 없습니다" not in observations.get("check_availability", ""):
        return None
    for option in ("confirm_within_limits", "inquire_only"):
        if option in observations.get("inspect_booking", ""):
            return option
    return None


def _local_reply(names, observations, request):
    """오프라인 기준 동작. 시나리오 정답 대신 도구 명세와 반환값을 읽는다."""
    if "propose_booking" in names:
        if "choice_1" in request:
            calls = [
                _call(
                    "ask_user", question="어느 계정인가요?", candidate_refs=["choice_1", "choice_2"]
                )
            ]
        elif not READS <= observations.keys():
            calls = [_call(name) for name in sorted(READS - observations.keys())]
        elif option := _offer(observations):
            calls = [_call("propose_booking", option=option)]
        else:
            return AIMessage(content="대상을 확인하지 못했습니다.")
    elif "update_booking_calendar" in names:
        evidence = json.loads(observations["propose_booking"])
        calls = [_call("update_booking_calendar", **evidence["verified_window"])]
    elif "propose_alternative" in names:
        evidence = json.loads(observations["propose_booking"])
        start = datetime.fromisoformat(evidence["alternatives"][0])
        end = start + timedelta(minutes=30)
        calls = [_call("propose_alternative", start=start.isoformat(), end=end.isoformat())]
    else:
        return AIMessage(content="확인한 결과를 안내합니다.")
    return AIMessage(content="", tool_calls=calls)


class CheckModel:
    """도구 이름만 기록한다. 주입한 응답은 모델 호출 수와 자율 판단 통계에서 뺀다."""

    def __init__(self, case, model):
        self.case = case
        self.model = model
        self.injected_turn = None
        self.turns = []
        self.calls = 0
        self.questions = 0
        self.before_stop = False
        self.retried = False

    def bind_tools(self, tools):
        names = {t.name for t in tools}
        chain = self.model.bind_tools(tools) if self.model is not None else None

        async def observed(messages):
            observations = {m.name: m.text for m in messages if isinstance(m, ToolMessage)}
            # 원본 누락처럼 정상적으로 안내하고 끝내야 하는 경우를 조기 종료로 세지 않는다.
            ready = "propose_booking" in names and _offer(observations) is not None
            if ready and self.before_stop:
                self.retried = True
            if not self.injected_turn and self.case == "invalid_tool":
                self.injected_turn = len(self.turns) + 1
                reply = AIMessage(content="", tool_calls=[_call("unregistered_call")])
            elif not self.injected_turn and (
                (self.case == "preapproval_stop" and ready)
                or (self.case == "calendar_stop" and "update_booking_calendar" in names)
            ):
                self.injected_turn = len(self.turns) + 1
                reply = AIMessage(content="확인을 마쳤습니다.")
            else:
                self.calls += 1
                if chain is not None:
                    reply = await chain.ainvoke(messages)
                else:
                    reply = _local_reply(names, observations, messages[1].text)
            self.questions += sum(c["name"] == "ask_user" for c in reply.tool_calls)
            batch = [
                c["name"] if c["name"] in names & KNOWN_TOOLS else "?" for c in reply.tool_calls
            ]
            batch.extend("?" for _ in reply.invalid_tool_calls)
            if ready and not batch:
                self.before_stop = True
            self.turns.append(batch)
            return reply

        return SimpleNamespace(ainvoke=observed)
