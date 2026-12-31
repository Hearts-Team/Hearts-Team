"""단계형 조회 한 건의 관찰과 이미 보낸 행동. 표시 문구와 도구 인자는 기능 모듈에 둔다."""

from collections.abc import Callable, Hashable
from dataclasses import dataclass

from app.contracts.interfaces import StepDriver, StepStop


@dataclass(frozen=True, repr=False)
class ReadView:
    # 같은 범위의 재방문과, 판단 직후 화면이 바뀐 경우는 별도로 검사한다.
    section: Hashable | None
    choices: frozenset[Hashable]
    stamp: Hashable
    revision: int | None = None
    branches: frozenset[Hashable] = frozenset()


@dataclass(frozen=True)
class Navigation:
    view: Callable[[StepDriver], ReadView | None]
    selected: Callable[[StepDriver], Hashable | None]
    back: Hashable
    recovering: Callable[[StepDriver], bool]


class ReadProgress:
    """원 호출마다 새로 만든다. 새 근거가 없는 재방문에서도 미시도 후보는 유지한다."""

    def __init__(self, navigation: Navigation):
        self.navigation = navigation
        self.current: ReadView | None = None
        self.revision: int | None = None
        self.tried: dict[Hashable, set[Hashable]] = {}
        self.parents: list[ReadView] = []
        self.recovering = False

    def observe(self, driver: StepDriver) -> None:
        # 링크 오류는 새 화면을 반환하지 않는다. 강제 복귀가 끝난 뒤 관찰을 대조한다.
        self.recovering = self.navigation.recovering(driver)
        if self.recovering:
            return
        view = self.navigation.view(driver)
        if view is not None:
            version = view.revision
            if version is None:
                if self.revision is not None:
                    raise StepStop("stale")
            elif type(version) is not int or version <= (self.revision or 0):
                raise StepStop("stale")
            else:
                self.revision = version
        self.current = view

    def can_return(self) -> bool:
        # 같은 탭에서 이동했더라도 이전 화면에 읽지 않은 경로가 남아 있을 수 있다.
        view = self.current
        return (
            not self.recovering
            and view is not None
            and view.section is not None
            and self.navigation.back not in self.tried.get(view.section, ())
            and any(
                parent.section != view.section
                and parent.choices.difference(self.tried[parent.section])
                for parent in self.parents
            )
        )

    def require_remaining(self) -> None:
        view = self.current
        if self.recovering or view is None or view.section is None:
            return
        previous = self.tried.get(view.section)
        if previous and not view.choices.difference(previous) and not self.can_return():
            raise StepStop("repeated")

    def before_step(self, driver: StepDriver, *, execute: bool) -> None:
        view = self.current
        if self.navigation.view(driver) != view:
            raise StepStop("stale")
        # 첫 열기, 로딩 대기, 링크 오류 복구에는 완료한 조회 범위가 없다.
        if view is None or view.section is None:
            return
        if not execute:
            return
        move = self.navigation.selected(driver)
        if self.recovering:
            if move != self.navigation.back or not self.parents:
                raise StepStop("stale")
            self.parents.pop()
            return
        if move is not None:
            tried = self.tried.setdefault(view.section, set())
            if move in tried:
                raise StepStop("repeated")
            tried.add(move)
            if move in view.branches:
                self.parents.append(view)
            elif move == self.navigation.back and self.parents:
                self.parents.pop()
