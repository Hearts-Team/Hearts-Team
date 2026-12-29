"""한 실행에서 이미 보낸 동작과 다시 방문한 화면을 구별한다."""

import hashlib
import json
from collections import deque
from dataclasses import dataclass

from app.contracts.mobile_use import Screen


def _digest(parts: object) -> bytes:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).digest()


def page_key(screen: Screen) -> bytes:
    if screen.app_key.lower() == "com.apple.calculator" and screen.image_jpeg:
        # 계산 결과가 접근성 값으로만 제공되면 같은 키 목록에서 표시창만 바뀐다.
        return _digest(screen.image_jpeg)
    # 네이티브 핸들, 읽기 순서, 일시적으로 비활성화된 actions는 바뀔 수 있다.
    # 수량, 선택한 탭, 행 문구가 바뀌면 새 화면이다.
    return _digest(sorted((e.role, e.label, e.context or "") for e in screen.elements))


def controls_key(screen: Screen) -> bytes:
    return _digest(
        sorted((e.role, e.label, e.context or "") for e in screen.elements if e.role != "text")
    )


@dataclass(frozen=True)
class Step:
    page: bytes
    direction: str
    target: bytes | None
    controls: bytes | None


class Navigation:
    def __init__(self):
        self.steps: deque[Step] = deque(maxlen=8)

    def applied(self, page: bytes, previous: dict, controls: bytes | None) -> None:
        args = previous["args"]
        item = args.get("item")
        target = _digest((item["label"], item["context"] or "")) if item else None
        self.steps.append(Step(page, args.get("direction", ""), target, controls))

    def blocked(self, screen: Screen) -> tuple[set[str], set[str]]:
        """이전 화면의 원문과 핸들은 남기지 않는다. 경로는 서버 안에서만 비교한다."""
        current = page_key(screen)
        directions = set()
        tried = set()
        controls = controls_key(screen)
        repeated = set()
        for step in self.steps:
            # 배너가 바뀌어도 같은 버튼 구성에서 같은 탭을 세 번 보내지 않는다.
            if step.controls == controls and step.target is not None:
                if step.target in repeated:
                    tried.add(step.target)
                repeated.add(step.target)
            if step.page == current:
                if step.direction:
                    directions.add(step.direction)
                elif step.target is not None:
                    tried.add(step.target)
        blocked = {
            e.id
            for e in screen.elements
            if e.actions and _digest((e.label, e.context or "")) in tried
        }
        return blocked, directions
