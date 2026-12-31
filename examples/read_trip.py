"""기능별 서버를 대신하는 가상 여행 모듈. 실행·예약·사용량은 호출한 Runtime이 관리한다."""

from collections.abc import Awaitable, Callable

from langchain_core.tools import tool

from app.contracts import Task, ToolOutcome
from app.contracts.interfaces import ToolSpec
from app.runtime.read_loop import ReadGoal, run_read_request
from app.runtime.read_plan import ReadInput, ReadOption, ReadRoute, ReadValue
from app.runtime.read_review import ReadCause
from app.runtime.read_session import ReadCatalog
from app.runtime.read_terms import ReadTerms

TRAVEL = ReadTerms(
    {
        "목적지": ("여행지", "어디로 가는지", "어디 가는지", "어디로 떠나는지", "가는 곳"),
        "일정": ("언제 가는지", "가는 날", "출발일", "스케줄"),
        "날씨": ("일기예보", "기상 예보"),
        "교통편": ("교통수단", "뭘 타고 가는지"),
    },
    modifiers=(
        "이번",
        "여행",
        "거기",
        "그곳",
        "그 지역",
        "만",
        "이랑",
        "랑",
        "와",
        "과",
        "하고",
        "그리고",
        "의",
        "을",
        "를",
        "도",
        "은",
        "는",
        "알려줘",
        "보여줘",
        "알려주세요",
        "궁금해",
        "어때",
        "좀",
        ".",
        "?",
        "!",
        ",",
        "·",
    ),
    ambiguous=("이번 여행 정보 알려줘", "여행 정보 좀 알려줘"),
)


def destination(text):
    cities = {"seoul": "서울", "busan": "부산", "jeju": "제주"}
    field, _, code = text.partition("=")
    if field == "city" and code in cities:
        return ReadValue(message=cities[code], value=code)


async def read_trip(
    task: Task,
    model,
    fetch: Callable[[str, str | None], Awaitable[tuple[str, ToolOutcome]]],
    *,
    calendar: str | None = "b",
    weather_backup: Callable[[Task], bool] | None = None,
    weather_revision: Callable[[], int] | None = None,
    trace=None,
    routes=None,
    on_event=None,
):
    """fetch는 가상 자료를 제공한다. 도구 인자와 선행 관계는 기능 모듈에서만 정한다."""
    catalog = trip_catalog(
        task,
        fetch,
        calendar=calendar,
        weather_backup=weather_backup,
        weather_revision=weather_revision,
    )
    return await run_read_request(
        task,
        model,
        options=catalog.options,
        tools=catalog.tools,
        coverage=catalog.coverage,
        trace=trace,
        routes=routes,
        on_event=on_event,
    )


def trip_catalog(
    task: Task,
    fetch: Callable[[str, str | None], Awaitable[tuple[str, ToolOutcome]]],
    *,
    calendar: str | None = "b",
    weather_backup: Callable[[Task], bool] | None = None,
    weather_revision: Callable[[], int] | None = None,
) -> ReadCatalog:
    """최초 요청과 목표 교체 모두 현재 업무에 맞는 새 조회 후보를 만든다."""

    @tool(response_format="content_and_artifact")
    async def lookup(key: str, place: str | None = None):
        """가상 여행 자료 한 항목을 조회한다."""
        return await fetch(key, place)

    def option(key, label, resource, answer, **dependencies):
        return ReadOption(
            description=label,
            goal=ReadGoal(task, label, "lookup", {"key": key}, answer=answer, field=key),
            match=TRAVEL.match(label),
            key=key,
            resource=resource,
            **dependencies,
        )

    place = ReadInput(source="a", argument="place", allowed=("seoul", "busan"))
    methods = ()
    if weather_backup is not None:
        methods = (
            ReadRoute("다른 예보 조회", "lookup", {"key": "weather_backup"}, weather_backup),
        )
    options = [
        option("a", "목적지", "a", destination),
        option("b", "일정", calendar, lambda text: text),
        option(
            "c",
            "날씨",
            "c",
            lambda text: text,
            inputs=(place,),
            revision=weather_revision,
            alternative_methods=methods,
            replan_on=(ReadCause.READ_FAILED,) if methods else (),
        ),
        option("d", "교통편", "d", lambda text: text, after=("b", "c")),
    ]
    return ReadCatalog(
        options=options,
        tools=[ToolSpec(tool=lookup, needs_approval=False)],
        coverage=TRAVEL.coverage,
    )
