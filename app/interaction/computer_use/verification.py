"""Turn only settled observations into evidence for the outer agent."""

import json
from urllib.parse import urlsplit

from app.contracts import ToolOutcome
from app.contracts.interfaces import StepStop

from .actions import FORM_ACTIONS
from .transport import source

REASONS = {
    "worker_busy": "다른 웹 조회가 끝나기를 기다리다 시간이 지났어요",
    "worker_unavailable": "브라우저 연결이 끊겼어요",
    "browser_closed": "브라우저가 예기치 않게 닫혔어요",
    "invalid_target": "요청에 포함된 공개 HTTPS 주소나 짧은 검색어가 필요해요",
    "site_blocked": "사이트에서 접근을 제한했어요",
    "site_unavailable": "사이트의 오류 또는 점검 화면이 열려 결과를 확인하지 못했어요",
    "http_error": "사이트가 오류를 반환했어요",
    "navigation_timeout": "페이지를 여는 시간이 초과됐어요",
    "navigation_failed": "페이지를 열지 못했어요",
    "results_timeout": "새 검색 결과를 확인하지 못했어요",
    "timeout": "웹 조회 시간이 초과됐어요",
    "step_limit": "웹 조회 단계 한도에 도달했어요",
    "model_limit": "브라우저 판단 횟수 한도에 도달했어요",
    "model_error": "브라우저 모델이 응답하지 못했어요",
    "model_denied": "브라우저 모델 호출 권한을 확인해 주세요",
    "model_budget": "모델 비용 예산을 확보하지 못해 브라우저 판단을 중단했어요",
    "model_queue_timeout": "브라우저 모델의 전송 대기 한도를 넘겼어요",
    "model_busy": "브라우저 모델의 요청이 일시적으로 제한됐어요",
    "model_timeout": "다음 동작을 판단하는 시간이 초과됐어요",
    "invalid_action": "허용된 동작인지 확인하지 못했어요",
    "stale": "화면이 바뀌어 조작 대상을 확인하지 못했어요",
    "repeated": "같은 화면이 반복되어 탐색을 멈췄어요",
    "not_found": "읽은 화면에서 요청한 내용을 찾지 못했어요",
    "unverified": "조회 조건에 맞는 결과를 확인하지 못했어요",
    "unsupported_request": "조회 화면에서 현재 허용되지 않는 전송 방식이 감지돼 결과를 확인하지 못했어요",
    "conditions_only": "조회 조건만 확인했어요. 이 화면의 열차 조회는 POST 전송이 필요해 시간표와 잔여석을 확인하지 못했어요",
}


RESULT_CHARS = 12_000


class StopBrowsing(StepStop):
    pass


def navigation(command: dict) -> dict:
    """The part of a move that identifies it within one view. Of a form, only its action.

    Never put query values or URLs into recovery instructions. The word of a find is
    not a query: the model chose it, and it did not leave the browser.
    """
    if command["action"] in FORM_ACTIONS:
        return {"action": command["action"]}
    keys = ("action", "value") if command["action"] == "find" else ("action", "index")
    return {k: command[k] for k in keys if k in command}


class Evidence:
    def __init__(self):
        self.pages = []
        self.seen = {}
        self.attempted = []
        self.editing = False
        self.searched_again = False
        self.empty = False
        self.last_start = 0
        self.conditions_only = False

    def before(self, action: str, url: str):
        if action in FORM_ACTIONS:
            # Discard the unfiltered listing even if the next action times out.
            self.editing = True
            del self.pages[self.last_start :]
            self.pages = [p for p in self.pages if p["url"] != source(url)]

    def observe(self, page: dict, action: str):
        self.attempted = []
        state = page.get("state", "ready")
        # Naver Shopping redirects to a static error page with HTTP 200.
        url = urlsplit(page["url"])
        if (
            url.hostname == "shopv.pstatic.net"
            and url.path == "/web/maintenance/internal-error.html"
        ):
            raise StopBrowsing("site_unavailable")
        if state in {"loading", "stale"}:
            return
        if state not in {"editing", "ready", "empty"}:
            raise StopBrowsing("unverified")
        marker = (
            page["url"],
            page["title"],
            page["text"],
            state,
            json.dumps([page["links"], page.get("controls"), page.get("frames")], sort_keys=True),
            # Two matches can share one view. Only a match reached twice is a loop.
            page.get("match"),
        )
        # A return to an earlier result can legitimately lead to another link.
        # Keep its tried moves, but do not duplicate evidence or resubmit a form.
        revisiting = marker in self.seen
        self.attempted = self.seen.setdefault(marker, [])
        entry = {
            "url": source(page["url"]),
            "title": page["title"],
            "text": page["text"],
        }
        if revisiting:
            # Typing into the same box again is a new search until its results repeat.
            retyped = state == "editing" and action == "fill"
            if self.searched_again and self.editing or not (retyped or state == "ready"):
                raise StopBrowsing("repeated")
            if retyped:
                return
            if self.editing:
                # The same search showed the same page. Take back what it showed and let
                # the planner go another way, once.
                self.searched_again, self.editing = True, False
                self.attempted.append({"action": "fill"})
                if page["text"] and entry not in self.pages:
                    self.pages.append(entry)
            self.last_start = len(self.pages)
            return
        if state == "editing":
            return
        self.empty = state == "empty"
        self.conditions_only = page.get("conditions_only", False)
        self.editing = False
        self.last_start = len(self.pages)
        if (page["text"] or self.empty) and entry not in self.pages:
            self.pages.append(entry)
        if not self.empty:
            self.pages.extend(
                {"url": f["url"], "title": "iframe", "text": f["text"]}
                for f in page.get("frames", [])
            )

    def remember(self, command: dict):
        if command["action"] in FORM_ACTIONS:
            return
        # Indices are comparable only within the identical observation above.
        move = navigation(command)
        if move in self.attempted:
            raise StopBrowsing("repeated")
        self.attempted.append(move)

    def conclude(self, reason: str | None) -> str | None:
        if not reason and (self.editing or not self.pages):
            return "unverified"
        if not reason and self.conditions_only:
            return "conditions_only"
        return reason

    def result(self, reason: str | None, report) -> tuple[str, ToolOutcome]:
        reason = self.conclude(reason)
        # An answer can need two pages. Every page keeps its first 900 characters, and
        # the newest pages share what is left.
        room = RESULT_CHARS - sum(min(900, len(page["text"])) for page in self.pages)
        for page in reversed(self.pages):
            extra = min(max(0, room), max(0, len(page["text"]) - 900))
            page["text"] = page["text"][: 900 + extra]
            room -= extra
        # 명시적인 빈 결과도 조회 자체는 성공한 것이다.
        outcome = ToolOutcome.SUCCEEDED
        data = {"pages": self.pages, "status": "empty" if self.empty else "observed"}
        progress = "검색 결과가 없어요" if self.empty else "조회 결과를 정리하고 있어요"
        if reason:
            progress = REASONS[reason]
            outcome = ToolOutcome.PARTIAL if self.pages else ToolOutcome.FAILED
            data.update(
                status=outcome.value,
                reason=reason,
                notice=progress
                + ". 확인한 페이지만 근거로 답하고 미확인 항목은 확인 불가로 표시하세요.",
            )
        report(progress, None, None)
        return json.dumps(data, ensure_ascii=False), outcome
