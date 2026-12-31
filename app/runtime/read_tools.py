"""7c 전용 서버 등록부. 기존 도구의 실행기와 권한을 유지하고 확인할 항목만 정한다."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date

from langgraph.store.base import BaseStore

from app.contracts import Scope, Task, TaskSource
from app.contracts.interfaces import ToolSpec
from app.integration.connectors import schedule
from app.interaction.computer_use import transport
from app.interaction.computer_use.agent import browser_spec, build_browser_model
from app.interaction.computer_use.title import installation_goal, title_goal

from .read_loop import ReadGoal
from .read_plan import ReadOption
from .read_session import ReadCatalog
from .read_terms import ReadTerms


@dataclass(frozen=True)
class PublicDocument:
    """서버가 업무별로 허용한 공개 출발 주소와 결과를 확인할 문서."""

    start: str
    destination: str
    revision: Callable[[], int]

    def __post_init__(self):
        if not callable(self.revision):
            raise ValueError("문서의 현재 순번을 확인할 수 있어야 합니다.")
        for address in (self.start, self.destination):
            if (
                not transport.https(address)
                or transport.source(address) != address
                or any(c.isspace() for c in address)
            ):
                raise ValueError("쿼리와 조각이 없는 공개 문서 주소를 등록하세요.")

    def current_revision(self) -> int:
        if not transport.enabled():
            raise ValueError("공개 브라우저가 비활성 상태입니다.")
        return self.revision()


@dataclass(frozen=True)
class CalendarDays:
    """접수 당시 한국 날짜를 기준으로 명시된 본인 일정만 조회한다."""

    store: BaseStore
    today: date
    days: tuple[str, ...]
    revision: Callable[[], int]

    def targets(self) -> dict[str, str]:
        if not callable(self.revision):
            raise ValueError("일정의 현재 순번을 확인할 수 있어야 합니다.")
        result = {}
        for day in self.days:
            label = f"{day} 내 일정"
            if schedule.requested_day(label) != day:
                raise ValueError("조회할 날짜를 확인하세요.")
            target = schedule.resolve_day(day, self.today).isoformat()
            if target in result.values():
                raise ValueError("같은 날짜는 한 번만 등록하세요.")
            result[label] = target
        return result


_FIELDS = {"문서 제목": title_goal, "설치 명령": installation_goal}


def _agenda_goal(task: Task, name: str, label: str, day: str) -> ReadGoal:
    def answer(text: str) -> str | None:
        # 본인 표시 전용 연결기의 확인된 날짜와 결과만 인용한다. 실패는 빈 일정이 아니다.
        if text == f"{day} Hearts에 저장된 일정이나 마감이 없습니다.":
            return text
        prefix = f"{day} Hearts 일정과 마감 (한국 시간)\n"
        return text if text.startswith(prefix) and text[len(prefix) :].strip() else None

    return ReadGoal(
        task,
        label,
        name,
        {"day": day},
        answer=answer,
        notice=lambda _: "해당 날짜의 본인 일정을 확인하지 못했습니다.",
    )


@dataclass(frozen=True, kw_only=True)
class ReadTools:
    """ReadSession의 catalog로 사용한다. 정정 시 같은 등록 범위에서 다시 구성한다."""

    owner: Scope
    document: PublicDocument | None = None
    calendar: CalendarDays | None = None
    report: Callable[[str, str | None, str | None], None] | None = None

    def __call__(self, task: Task) -> ReadCatalog:
        if task.scope != self.owner or task.source != TaskSource.USER or task.constraints:
            raise ValueError("본인 조회의 원 요청과 범위를 확인하세요.")
        targets = self.calendar.targets() if self.calendar else {}
        names = {label: (label.replace(" 내 일정", " 제 일정"),) for label in targets}
        modifiers = (
            "과",
            "와",
            "이랑",
            "랑",
            "그리고",
            "도",
            "을",
            "를",
            "만",
            "알려줘",
            "보여줘",
            "알려주세요",
            "확인해줘",
            ",",
            ".",
            "?",
            "!",
        )
        doc = self.document
        has_address = False
        if doc:
            names.update({"문서 제목": ("제목", "페이지 제목"), "설치 명령": ("설치 명령어",)})
            # 공백을 지우는 어휘 검사 전에 주소 전체를 대조한다. 쿼리·경로는 조회 항목이 아니다.
            if doc.start in task.goal.split():
                if "".join(task.goal.split()).count(doc.start) != 1:
                    raise ValueError("출발 주소를 한 번만 지정하세요.")
                has_address = True
                modifiers += (doc.start, "에서", "의")
        terms = ReadTerms(names, modifiers=modifiers)
        requested = tuple(n for n in names if terms.match(n)(task, task.goal) == "required")
        if not requested or terms.coverage(task, requested) != "complete":
            raise ValueError("등록된 조회 항목과 요청 전체를 확인하세요.")

        tools, options = [], []
        fields = [name for name in _FIELDS if name in requested]
        if not fields and has_address:
            raise ValueError("문서에서 확인할 항목을 지정하세요.")
        if doc and fields:
            if task.scope.account_id is not None or not has_address:
                raise ValueError("원 요청에 명시한 공개 문서만 조회할 수 있습니다.")
            if transport.enabled():
                # 브라우저 판단에는 본인 일정이나 복합 요청 원문을 넘기지 않는다.
                public = task.model_copy(
                    deep=True, update={"goal": f"{doc.start} {' '.join(fields)}"}
                )
                tools.append(
                    browser_spec(
                        build_browser_model,
                        public,
                        self.report or (lambda *_: None),
                        transport.SOCKET_DIR,
                    )
                )
                for label in fields:
                    goal = _FIELDS[label](public, start=doc.start, destination=doc.destination)
                    options.append(
                        ReadOption(
                            label,
                            replace(goal, task=task),
                            terms.match(label),
                            revision=doc.current_revision,
                        )
                    )
        days = [label for label in targets if label in requested]
        if self.calendar and days:
            agenda = schedule.schedule_tool(self.calendar.store, self.owner, for_user=True)
            tools.append(ToolSpec(tool=agenda, needs_approval=False, display_name="일정 조회"))
            for label in days:
                options.append(
                    ReadOption(
                        label,
                        _agenda_goal(task, agenda.name, label, targets[label]),
                        terms.match(label),
                        revision=self.calendar.revision,
                    )
                )
        if not options:
            raise ValueError("요청한 조회 도구를 사용할 수 없습니다.")

        def coverage(current: Task, labels: tuple[str, ...]):
            if current != task or set(labels) != {option.description for option in options}:
                return "unclear"
            return "complete" if set(labels) == set(requested) else "unsupported"

        return ReadCatalog(options=options, tools=tools, coverage=coverage)
