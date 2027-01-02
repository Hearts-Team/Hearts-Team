"""가상 일정 조회 예시. --openai 또는 --bedrock을 지정할 때만 실제 모델을 호출한다."""

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from langchain_core.callbacks import get_usage_metadata_callback
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from pydantic import BaseModel

from app.contracts import Scope, Task, TaskResult, TaskSource, TaskStatus, ToolOutcome
from app.contracts.interfaces import Arguments, ToolSpec
from app.core.config import ModelRoutes

from .graph import AgentRuntime

SCHEDULE = {
    "월요일": "오후 2시 면접",
    "화요일": "오전 10시 팀 회의",
}


def schedule_day(goal: str) -> str | None:
    """전체 문장이 한 요일의 가상 일정 조회와 일치할 때만 요일을 반환한다."""
    goal = re.sub(r"\s+", "", goal).rstrip("?.!")
    match = re.fullmatch(
        r"(월요일|화요일)(?:에)?(?:가상)?(?:무슨)?일정(?:이|을|은)?"
        r"(?:알려줘|보여줘|조회해줘|있어|뭐야|어떻게돼)?",
        goal,
    )
    if match:
        return match[1]
    if re.fullmatch(r"화요일(?:에)?팀회의(?:가|는)?몇시(?:야|예요)?", goal):
        return "화요일"
    return None


def schedule_answer(task: Task, args: Arguments, text: str) -> str | None:
    day = schedule_day(task.goal)
    if day is None or args != {"day": day} or text != SCHEDULE[day]:
        return None
    return f"{day} {text}"


async def main(
    question: str, *, bedrock: bool = False, openai: bool = False, read_loop: bool = False
) -> int:
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal=question,
    )
    print("사용자 요청 ", task.goal)

    if read_loop:
        if openai or bedrock:
            print("새 조회 그래프의 가상 일정 비교는 오프라인에서만 실행합니다.")
            return 1
        report = await _read_schedule(task)
        result = report.result
        if report.alternative:
            print("대안 제안 (미실행)", ", ".join(step.method for step in report.alternative.steps))
        elif report.review.action == "replan":
            print(
                "대안 조회 검토 대상",
                ", ".join(item.label for item in report.items if item.ref in report.review.targets),
            )
        print(f"최종 응답    [{result.status}] {result.message}")
        return 0 if result.status == TaskStatus.COMPLETED else 1

    model: BaseChatModel
    routes = None
    if openai:
        from app.core.config import OpenAIConfigError, openai_model_id
        from app.core.llm import create_openai_model

        try:
            model = create_openai_model()
        except OpenAIConfigError as exc:
            print(f"OpenAI 설정 오류. {exc}", file=sys.stderr)
            return 1
        routes = ModelRoutes.load("openai")
        print("① OpenAI    ", "Luna · Terra 자동 선택" if routes.automatic else openai_model_id())
    elif bedrock:
        from botocore.exceptions import BotoCoreError, ClientError

        from app.core.config import BedrockConfigError, bedrock_preset
        from app.core.llm import create_bedrock_model

        try:
            model = create_bedrock_model(preset=bedrock_preset())
        except BedrockConfigError as exc:
            print(f"Bedrock 설정 오류. {exc}", file=sys.stderr)
            return 1
        except (ValueError, BotoCoreError, ClientError):
            print("Bedrock 초기화 실패. AWS 프로필과 리전, 모델 ID를 확인하세요.", file=sys.stderr)
            return 1
        print(f"① Bedrock    {model.model_id} ({model.client.meta.region_name})")
    else:
        model = DemoModel(verbose_demo=True)

    runtime = AgentRuntime(
        model,
        routes=routes,
        tools=[
            ToolSpec(
                tool=get_schedule,
                needs_approval=False,
                direct_answer=schedule_answer if routes and routes.automatic else None,
            )
        ],
    )
    # LangChain이 원본 응답에서 usage를 꺼내므로 변환된 메시지의 사용량을 집계한다.
    with get_usage_metadata_callback() as usage:
        result = await runtime.run(task)

    print(f"최종 응답    [{result.status}] {result.message}")
    if (openai or bedrock) and not usage.usage_metadata:
        print("토큰 사용량  확인 불가")
    for tokens in usage.usage_metadata.values():
        print(
            f"토큰 사용량  입력 {tokens['input_tokens']} / 출력 {tokens['output_tokens']}"
            f" / 합계 {tokens['total_tokens']}"
        )
    return 0 if result.status == TaskStatus.COMPLETED else 1


class DemoModel(BaseChatModel):
    """요일만 인식하는 규칙 기반 대역. API 키나 네트워크를 사용하지 않는다."""

    verbose_demo: bool = False

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        last_message = messages[-1]

        if isinstance(last_message, ToolMessage) and last_message.name == "ask_user":
            day = json.loads(last_message.text)["answer"]
            reply = self._request_schedule(day)
            if not reply.tool_calls:
                reply = AIMessage(content="가상 일정은 월요일과 화요일만 조회할 수 있어요.")
        elif isinstance(last_message, ToolMessage):
            # 도구 실행 후에는 조회 결과를 사용해 답변한다.
            calls = next(m.tool_calls for m in reversed(messages) if isinstance(m, AIMessage))
            days = {c["id"]: c["args"]["day"] for c in calls}
            rows = [
                f"{days[m.tool_call_id]} {m.text}"
                for m in messages[-len(calls) :]
                if isinstance(m, ToolMessage)
            ]
            reply = AIMessage(content="조회한 일정은 다음과 같습니다.\n" + "\n".join(rows))
        else:
            reply = self._request_schedule(last_message.text)
            if (
                not reply.tool_calls
                and "일정" in last_message.text
                and any(t.name == "ask_user" for t in kwargs.get("tools", ()))
            ):
                reply = AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "ask_user",
                            "id": "demo-day",
                            "args": {
                                "question": "어느 요일의 일정을 확인할까요?",
                                "options": [] if "직접" in last_message.text else list(SCHEDULE),
                            },
                        }
                    ],
                )

        return ChatResult(generations=[ChatGeneration(message=reply)])

    def _request_schedule(self, question: str) -> AIMessage:
        calls = []
        for day in SCHEDULE:
            if day in question:
                if self.verbose_demo:
                    print(f"① 모델 판단  {day} 일정 조회 필요")
                calls.append({"name": "get_schedule", "args": {"day": day}, "id": f"demo-{day}"})
        if calls:
            return AIMessage(content="", tool_calls=calls)

        return AIMessage(content="월요일과 화요일 중 언제의 일정을 확인할까요?")

    @property
    def _llm_type(self) -> str:
        return "offline-demo"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)


_DemoDay = Literal["월요일", "화요일"]


class _ScheduleInput(BaseModel):
    day: _DemoDay


def schedule_tool(on_lookup: Callable[[str, str], None] | None = None):
    """개발 화면에서만 가상 일정의 입출력을 별도로 표시한다."""

    @tool(args_schema=_ScheduleInput, response_format="content_and_artifact")
    def get_schedule(day: _DemoDay) -> tuple[str, ToolOutcome]:
        """월요일 또는 화요일의 가상 일정을 조회한다. 다른 요일은 조회할 수 없다."""
        result = SCHEDULE[day]
        if on_lookup is not None:
            on_lookup(day, result)
        else:
            print(f"② 도구 실행  get_schedule(day={day!r})\n③ 도구 결과  {result}")
        return result, ToolOutcome.SUCCEEDED

    return get_schedule


get_schedule = schedule_tool()


# 오프라인 대역의 어휘만 여기에 둔다. 알 수 없는 조건이 섞이면 요일만 골라 실행하지 않는다.
_WEEKDAY = re.compile(r"[월화수목금토일]요일")
_SUBJECT = re.compile(r"일정|스케줄|약속|뭐가?있|무슨일이있")
_WORDS = re.compile(
    rf"{_WEEKDAY.pattern}|{_SUBJECT.pattern}|"
    r"가상|무슨|어떤|그리고|이랑|하고|랑|과|와|도|에|의|을까|을|를|이|가|은|는|엔|각각|둘다|모두|"
    r"한번에|함께|좀|부탁|알려|보여|조회|확인|정리|해|주고|주세요|줄래|줘|"
    r"어떻게돼|뭐야|궁금해|있|어|고|나요|니|지|요"
)
_ORDERED = re.compile(
    r"(?:먼저)?(월요일|화요일)(?:의)?(?:일정(?:을|은)?)?(?:먼저)?"
    r"(?:(?:알려주고|보여주고|확인하고|조회하고)(?:그다음(?:에)?)?|"
    r"(?:알려줘|보여줘|확인해줘|조회해줘)?그다음(?:에)?)"
    r"(월요일|화요일)(?:의)?(?:일정(?:을|은|도)?)?(?:알려줘|보여줘|조회해줘|확인해줘)?"
)
_AT_PLACE = re.compile(
    r"(월요일|화요일)(?:의)?(?:일정|약속|스케줄)(?:과|이랑|하고)(?:그장소|그곳|거기)(?:의)?(?:날씨|일기예보)(?:를|도)?"
    r"(?:(?:알려줘|보여줘|조회해줘|확인해줘)?|(?:확인하고|알려주고|알려줘)"
    r"(비가오면|흐리면|맑으면)근처카페(?:도|를)?(?:찾아줘|알려줘))"
)
_EVENT_WEATHER = re.compile(
    r"(월요일|화요일)(?:에)?(면접|팀회의)(?:보러가는데|가는데|있는데|하러가는데)"
    r"(?:거기|그곳|그장소)(?:의)?(?:날씨|일기예보)(?:는|가|를)?(?:어때|어떻게돼|알려줘|궁금해)"
)
_DAY_KEY = {"월요일": "mon", "화요일": "tue"}
_PLACES = {"월요일": "seoul", "화요일": "busan"}
_WEATHER = {"seoul": ("서울 날씨는 맑음", "clear"), "busan": ("부산 날씨는 흐림", "cloudy")}
_FORECAST = {"비가오면": "rain", "흐리면": "cloudy", "맑으면": "clear"}
_CAFES = {"seoul": "서울 가상 카페 한강", "busan": "부산 가상 카페 바다"}
_WEATHER_LABEL = "일정 장소의 날씨"


@dataclass(frozen=True)
class _ScheduleRequest:
    days: tuple[str, ...] = ()
    ordered: bool = False
    weather: bool = False
    cafe_if: str | None = None
    event: str | None = None

    @property
    def cafe_label(self) -> str:
        return f"{'비가 오면' if self.cafe_if == '비가오면' else self.cafe_if} 근처 카페"

    @property
    def labels(self) -> tuple[str, ...]:
        days = tuple(f"{day} 일정" for day in self.days)
        labels = (*days, _WEATHER_LABEL) if self.weather else days
        return (*labels, self.cafe_label) if self.cafe_if else labels


def _schedule_request(text: str) -> _ScheduleRequest:
    if day := schedule_day(text):
        return _ScheduleRequest((day,))
    compact = re.sub(r"[\s,·.?!]+", "", text)
    if match := _AT_PLACE.fullmatch(compact):
        return _ScheduleRequest((match[1],), weather=True, cafe_if=match[2])
    if match := _EVENT_WEATHER.fullmatch(compact):
        return _ScheduleRequest((match[1],), weather=True, event=match[2])
    if "먼저" in compact or "그다음" in compact:
        match = _ORDERED.fullmatch(compact)
        if match and match[1] != match[2] and "일정" in compact and compact.count("먼저") <= 1:
            return _ScheduleRequest((match[1], match[2]), ordered=True)
        return _ScheduleRequest()
    if not _SUBJECT.search(compact) or _WORDS.sub("", compact):
        return _ScheduleRequest()
    return _ScheduleRequest(tuple(dict.fromkeys(_WEEKDAY.findall(compact))))


@tool(args_schema=_ScheduleInput, response_format="content_and_artifact")
def get_schedule_place(day: _DemoDay) -> tuple[str, ToolOutcome]:
    """날씨를 함께 요청한 경우에만 가상 일정과 해당 장소 코드를 읽는다."""
    record = {"schedule": SCHEDULE[day], "place": _PLACES[day]}
    return json.dumps(record, ensure_ascii=False), ToolOutcome.SUCCEEDED


@tool(response_format="content_and_artifact")
def get_weather(place: Literal["seoul", "busan"]) -> tuple[str, ToolOutcome]:
    """가상 일정에서 확인한 장소의 가상 날씨를 읽는다."""
    return json.dumps(_WEATHER[place], ensure_ascii=False), ToolOutcome.SUCCEEDED


@tool(response_format="content_and_artifact")
def get_cafe(place: Literal["seoul", "busan"]) -> tuple[str, ToolOutcome]:
    """일정 장소 근처의 가상 카페 한 곳을 조회한다."""
    record = {"place": place, "cafe": _CAFES[place]}
    return json.dumps(record, ensure_ascii=False), ToolOutcome.SUCCEEDED


class _SchedulePlanner(DemoModel):
    """새 조회 데모에서만 등록된 공개 이름으로 계획을 돌려준다."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        from .read_alternative import AlternativePlan
        from .read_plan import ReadPlan

        tools = kwargs.get("tools", ())
        if len(tools) != 1 or not isinstance(tools[0], type):
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        if issubclass(tools[0], AlternativePlan):
            # 오프라인 대역은 선택지가 하나일 때만 제안 형식을 재현한다.
            args = {
                "choices": [
                    {
                        "goal": t["goal"],
                        "method": t["methods"][0] if len(t["methods"]) == 1 else None,
                    }
                    for t in json.loads(messages[-1].text)["targets"]
                ]
            }
            reply = AIMessage(
                content="",
                tool_calls=[
                    {"name": AlternativePlan.__name__, "id": "demo-alternative", "args": args}
                ],
            )
            return ChatResult(generations=[ChatGeneration(message=reply)])
        if not issubclass(tools[0], ReadPlan):
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        payload = json.loads(messages[-1].text)
        text = payload["request"]
        labels = _schedule_request(text).labels if not payload["constraints"] else ()
        choices = [label for label in labels if label in payload["options"]]
        remainder = "none" if len(choices) == len(labels) else "unsupported"
        part = {"text": text, "choices": choices, "remainder": remainder if labels else "unclear"}
        reply = AIMessage(
            content="",
            tool_calls=[{"name": ReadPlan.__name__, "id": "demo-plan", "args": {"parts": [part]}}],
        )
        return ChatResult(generations=[ChatGeneration(message=reply)])


async def _read_schedule(task: Task):
    return await read_schedule(task, routes=ModelRoutes.load("mock"))


async def read_schedule(task: Task, *, routes: ModelRoutes, model=None, trace=None, lookup=None):
    """Playground는 선택한 모델과 실행 추적을 전달한다. 도구는 가상 조회로 한정한다."""
    from .read_loop import ReadGoal, ReadReport, run_read_request
    from .read_plan import ReadCondition, ReadInput, ReadOption, ReadValue
    from .read_review import NoMatch, ReadCause, ReplanReview

    if routes.main_openai and routes.llm_gateway == "hybrid" and model is not None:
        from .demo_conflict import interview_catalog

        if catalog := interview_catalog(task):
            return await run_read_request(
                task,
                model,
                trace=trace,
                tools=catalog.tools,
                options=catalog.options,
                coverage=catalog.coverage,
                routes=routes,
            )

    scope = _schedule_request(task.goal)
    ask_day = trace is not None and bool(
        re.fullmatch(
            r"(?:가상)?(?:일정|스케줄)(?:을)?(?:알려줘|보여줘|확인해줘|조회해줘)?",
            re.sub(r"\s+", "", task.goal).rstrip("?.!"),
        )
    )
    days = tuple(SCHEDULE) if ask_day else tuple(day for day in scope.days if day in SCHEDULE)
    if task.constraints or not days:
        result = TaskResult(
            task_id=task.task_id,
            status=TaskStatus.FAILED,
            message="조회할 가상 일정과 순서를 확인해 주세요.",
        )
        return ReadReport(
            result, (), review=ReplanReview("stop", None, blocker=ReadCause.UNSUPPORTED)
        )

    def coverage(request: Task, labels: tuple[str, ...]):
        if request != task or request.constraints or _schedule_request(request.goal) != scope:
            return "unclear"
        if ask_day:
            return (
                "complete"
                if len(labels) == 1 and labels[0] in _ScheduleRequest(days).labels
                else "unclear"
            )
        if labels != _ScheduleRequest(days, weather=scope.weather, cafe_if=scope.cafe_if).labels:
            return "unclear"
        return "unsupported" if days != scope.days else "complete"

    def required(label: str):
        def match(request: Task, fragment: str):
            if ask_day:
                return "ask" if request == task and fragment == task.goal else "denied"
            if request != task or request.constraints or label not in scope.labels:
                return "denied"
            return "required" if label in _schedule_request(fragment).labels else "denied"

        return match

    schedule = (
        get_schedule_place
        if scope.weather
        else (schedule_tool(lookup) if lookup is not None else get_schedule)
    )

    def option(day: str) -> ReadOption:
        def answer(text: str):
            if not scope.weather:
                return f"{day} {text}" if text == SCHEDULE[day] else None
            record = json.loads(text)
            if record != {"schedule": SCHEDULE[day], "place": _PLACES[day]}:
                return None
            if scope.event:
                if not record["schedule"].replace(" ", "").endswith(scope.event):
                    return None
                return ReadValue(message=f"{day} 일정 장소를 확인했습니다.", value=record["place"])
            return ReadValue(message=f"{day} {record['schedule']}", value=record["place"])

        label = f"{day} 일정"
        return ReadOption(
            description=label,
            goal=ReadGoal(
                task=task,
                label=label,
                tool=schedule.name,
                arguments={"day": day},
                answer=answer,
                field="schedule",
            ),
            match=required(label),
            key=_DAY_KEY[day],
            after=(_DAY_KEY[days[0]],) if scope.ordered and day != days[0] else (),
            resource=_DAY_KEY[day],
        )

    options = [option(day) for day in days]
    tools = [ToolSpec(tool=schedule, needs_approval=False)]
    if scope.weather:

        def weather_answer(text: str):
            record = json.loads(text)
            if record != list(_WEATHER[_PLACES[days[0]]]):
                return None
            return ReadValue(message=record[0], value=record[1])

        place = ReadInput(source=_DAY_KEY[days[0]], argument="place", allowed=tuple(_WEATHER))
        options.append(
            ReadOption(
                description=_WEATHER_LABEL,
                goal=ReadGoal(
                    task=task,
                    label=_WEATHER_LABEL,
                    tool=get_weather.name,
                    arguments={},
                    answer=weather_answer,
                    field="weather",
                ),
                match=required(_WEATHER_LABEL),
                key="weather",
                inputs=(place,),
                resource="weather",
            )
        )
        tools.append(ToolSpec(tool=get_weather, needs_approval=False))
        if scope.cafe_if:
            expected = _FORECAST[scope.cafe_if]
            others = tuple(code for code in _FORECAST.values() if code != expected)

            def cafe_answer(text: str):
                city = _PLACES[days[0]]
                cafe = _CAFES[city]
                if json.loads(text) != {"place": city, "cafe": cafe}:
                    return None
                return NoMatch() if cafe is None else cafe

            options.append(
                ReadOption(
                    description=scope.cafe_label,
                    goal=ReadGoal(task, scope.cafe_label, get_cafe.name, {}, answer=cafe_answer),
                    match=required(scope.cafe_label),
                    key="cafe",
                    inputs=(place,),
                    when=ReadCondition("weather", (expected,), others),
                    resource="cafe",
                    replan_on=(ReadCause.NO_MATCH,),
                    alternative_methods=("같은 지역의 다른 카페 목록 조회",),
                )
            )
            tools.append(ToolSpec(tool=get_cafe, needs_approval=False))

    return await run_read_request(
        task,
        _SchedulePlanner() if model is None else model,
        trace=trace,
        tools=tools,
        options=options,
        coverage=coverage,
        routes=routes,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="테스트용 월요일·화요일 일정 조회")
    provider = parser.add_mutually_exclusive_group()
    provider.add_argument(
        "--read-loop",
        action="store_true",
        help="월요일·화요일의 가상 일정과 해당 장소의 날씨를 오프라인에서 확인합니다.",
    )
    provider.add_argument(
        "--openai",
        action="store_true",
        help="질문과 가상 일정을 OpenAI GPT-6.1 Terra로 전송합니다(유료).",
    )
    provider.add_argument(
        "--bedrock",
        action="store_true",
        help="질문과 가상 일정을 AWS Bedrock으로 전송합니다(유료).",
    )
    parser.add_argument("question", nargs="?", default="월요일에 무슨 일정이 있어?")
    args = parser.parse_args()
    sys.exit(
        asyncio.run(
            main(args.question, bedrock=args.bedrock, openai=args.openai, read_loop=args.read_loop)
        )
    )
