"""개발용 공개 문서 조회. 시작 주소와 도착 문서, 확인할 항목은 서버가 지정한다."""

import json
import re
from collections.abc import Callable
from hashlib import sha256

from app.contracts import Task
from app.contracts.interfaces import StepDriver, StepStop
from app.runtime.read_loop import Observation, ReadGoal
from app.runtime.read_progress import Navigation, ReadView
from app.runtime.read_review import ReadCause

from .driver import BrowserDriver
from .transport import https, source
from .verification import REASONS


_INSTALL = re.compile(
    r"(?:(?:python3? -m )?pip3?|npm) install [A-Za-z0-9](?:[A-Za-z0-9_.-]{0,126}[A-Za-z0-9])?"
)


def _key(*values) -> bytes:
    # 원문과 검색어를 Runtime의 진행 기록에 복제하지 않는다.
    return sha256(json.dumps(values, sort_keys=True).encode()).digest()


def _links(page: dict) -> list[bytes]:
    # 순서가 바뀌어도 같은 링크를 다시 보내지 않는다. 동명 링크는 순번으로 구별한다.
    counts: dict[str, int] = {}
    links = []
    for label in page["links"]:
        label = " ".join(label.split())
        counts[label] = counts.get(label, 0) + 1
        links.append(_key("follow", label, counts[label]))
    return links


def _view(driver: StepDriver) -> ReadView | None:
    if not isinstance(driver, BrowserDriver):
        raise StepStop("unverified")
    if driver.page is None:
        return None
    page = driver.page
    state = page.get("state", "ready")
    links = _links(page)
    stamp = _key(
        page["url"],
        page["title"],
        page["text"],
        page["links"],
        state,
        page.get("at_end"),
        page.get("match"),
        page.get("frames"),
    )
    version = page.get("revision")
    if state != "ready":
        return ReadView(None, frozenset(), stamp, version)
    # 작업자 관찰 순번과 진행 범위는 다르다. 같은 문서에서 새 본문을 읽으면 계속한다.
    section = _key(page["url"], " ".join(page["text"].split()), page.get("match"))
    choices = set(links)
    if not page.get("at_end"):
        choices.add(_key("scroll"))
    if page.get("can_return_to_tab"):
        choices.add(_key("back"))
    return ReadView(section, frozenset(choices), stamp, version, frozenset(links))


def _recovering(driver: StepDriver) -> bool:
    return (
        isinstance(driver, BrowserDriver)
        and driver.pending_link_error
        and driver.forced == {"action": "back"}
    )


def _selected(driver: StepDriver) -> bytes | None:
    if not isinstance(driver, BrowserDriver):
        raise StepStop("unverified")
    command = driver.action
    kind = command["action"]
    if kind == "follow":
        index = command["index"]
        links = _links(driver.page)
        if type(index) is not int or not 0 <= index < len(links):
            raise StepStop("stale")
        return links[index]
    if kind in ("scroll", "back", "wait"):
        return _key(kind)
    if kind == "find":
        return _key(kind, command.get("value"))
    return None


def _notice(text: str) -> str | ReadCause | None:
    result = json.loads(text)
    if result.get("status") == "empty":
        return "마지막 화면이 비어 이 항목을 확인하지 못했습니다."
    if result.get("status") not in ("failed", "partial"):
        return None
    reason = result.get("reason")
    return ReadCause.NO_PROGRESS if reason == "repeated" else REASONS.get(reason)


def _installation(page: dict) -> str | None:
    # 이전 관찰은 Evidence.result에서 900자로 잘릴 수 있다. 잘린 패키지명은 쓰지 않는다.
    text = page["text"]
    if len(text) >= 900:
        return None
    # 워커는 줄 경계를 지운다. 관찰한 전체 본문이 한 명령일 때만 확인한다.
    return text.strip() if _INSTALL.fullmatch(text.strip()) else None


def _document_goal(
    task: Task,
    start: str,
    destination: str,
    field: str,
    label: str,
    extract: Callable[[dict], str | None],
) -> ReadGoal:
    if (
        task.scope.account_id is not None
        or not https(start)
        or not https(destination)
        or source(destination) != destination
    ):
        raise ValueError("공개 문서 주소와 조회 범위를 확인하세요.")
    original = task.model_copy(deep=True)

    def value(page: dict) -> str | None:
        if page["url"] != destination or page["title"] == "iframe" or not page["text"].strip():
            return None
        return extract(page)

    def observe(driver: StepDriver) -> Observation | None:
        if not isinstance(driver, BrowserDriver) or driver.task != original:
            return None
        page = driver.page
        evidence = driver.evidence
        index = evidence.last_start
        if (
            not page
            or page.get("state", "ready") != "ready"
            or driver.pending_link_error
            or evidence.editing
            or evidence.conditions_only
            or index >= len(evidence.pages)
            or not (expected := value(page))
        ):
            return None
        # 결과 URL에서는 쿼리가 제거된다. 확인 당시의 원 화면이 남아 있어야 한다.
        record = evidence.pages[index]

        def position() -> int | None:
            # 다른 화면의 기록이 제거되면 위치만 바뀔 수 있다.
            return next((i for i, saved in enumerate(evidence.pages) if saved is record), None)

        def answer(text: str, statuses: tuple[str, ...]) -> str | None:
            data = json.loads(text)
            offset = position()
            if data.get("status") not in statuses or offset is None:
                return None
            saved = data["pages"][offset]
            if saved != record or value(saved) != expected:
                return None
            return f"{label}은 ‘{expected}’입니다.\n{destination}"

        return Observation(
            current=lambda: (
                driver.task == original and position() is not None and value(record) == expected
            ),
            # 마지막 화면이 비어도 앞서 ready 상태에서 확인한 근거는 유지한다.
            answer=lambda text: answer(text, ("observed", "empty")),
            partial_answer=lambda text: answer(text, ("partial",)),
        )

    return ReadGoal(
        task=task,
        field=field,
        label=label,
        tool="browser_use",
        arguments={"target": start},
        observe=observe,
        notice=_notice,
        navigation=Navigation(_view, _selected, _key("back"), _recovering),
    )


def title_goal(task: Task, *, start: str, destination: str) -> ReadGoal:
    """제목만 확인한다. 같은 문서의 본문은 별도 항목으로 등록한다."""
    return _document_goal(
        task, start, destination, "title", "문서 제목", lambda page: page["title"].strip()
    )


def installation_goal(task: Task, *, start: str, destination: str) -> ReadGoal:
    """공개 문서 본문에 단일 패키지 설치 명령만 있을 때 확인한다. 명령은 실행하지 않는다."""
    return _document_goal(
        task, start, destination, "installation_command", "설치 명령", _installation
    )
