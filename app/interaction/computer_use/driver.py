"""One browser session. Only Runtime can request another action."""

import asyncio
import json
import re
import sys
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from app.contracts import Task, ToolOutcome
from app.core.usage import active_usage

from .actions import NextStep, explicit_filter, google_maps, requested_search, site_names
from .metrics import BrowserTimings
from .transport import MAX_MESSAGE, https, source
from .verification import REASONS, Evidence, StopBrowsing

if TYPE_CHECKING:
    from .agent import Planner


GOOGLE_MAPS = "https://www.google.com/maps"


def initial_action(target: str, question: str) -> dict:
    target = target.strip()
    if https(target):
        parts = urlsplit(target)
        # A model can return a search URL instead of a query. Rebuild known searches
        # from the single keyword field, never trust redirects or tracking parameters.
        if (
            parts.hostname in {"search.naver.com", "m.search.naver.com"}
            and parts.path == "/search.naver"
        ):
            terms = parse_qs(parts.query, max_num_fields=25).get("query", [])
            if len(terms) != 1:
                raise ValueError("expected one search term")
            target = terms[0].strip()
        elif target.rstrip("/") not in question and google_maps(target):
            return {"action": "open", "url": GOOGLE_MAPS}
        elif target.rstrip("/") not in question and (parts.path not in {"", "/"} or parts.query):
            # The user named the site, not this address. Send none of the model's path or query.
            return {"action": "open", "url": f"https://{parts.hostname}/"}
        else:
            return {"action": "open", "url": target}
    if not target or len(target) > 200 or "://" in target:
        raise ValueError("expected a public HTTPS URL or short search query")
    # A bare term normally means Naver. Preserve an explicitly requested in-site search.
    compact = "".join(question.casefold().split())
    for home in (
        "https://www.dcinside.com/",
        "https://map.naver.com/",
        "https://map.kakao.com/",
        "https://www.korail.com/",
        "https://etk.srail.kr/",
        GOOGLE_MAPS,
    ):
        if any(compact.startswith(name + "에서") for name in site_names(home)) and requested_search(
            home, question
        ):
            return {"action": "open", "url": home}
    return {"action": "search", "query": target}


def named_link(question: str, labels: list[str]) -> int | None:
    """Resolve a single explicit navigation request without an extra planning call."""
    if re.search(
        r"결제|구매|삭제|전송|취소|예약|로그인|가입|하지\s*마|지\s*말|지\s*마|don't|do not",
        question,
        re.I,
    ):
        return None
    matches = []
    for index, label in enumerate(labels):
        label = " ".join(label.split())
        if not 3 <= len(label) <= 80:
            continue
        name = re.escape(label)
        if re.search(
            rf"""(?<!\w){name}['"’”]?\s*(?:링크|버튼)(?:를|을)?\s*(?:열|연\s|따라|클릭|눌|누르|이동)"""
            rf"""|\b(?:follow|click|open)\s+(?:the\s+)?['"‘“]?{name}(?!\w)""",
            question,
            re.I,
        ):
            matches.append(index)
    return matches[0] if len(matches) == 1 else None


class BrowserDriver:
    def __init__(
        self,
        planner: "Planner",
        task: Task,
        target: str,
        report: Callable,
        directory: Path,
        steps: int,
        *,
        max_steps: int,
        max_calls: int,
    ):
        self.planner = planner
        self.task = task
        self.target = target
        self.report = report
        self.directory = directory
        self.max_steps = max_steps
        self.max_calls = max_calls
        self.timings = BrowserTimings()
        self.timings.steps = steps
        self.evidence = Evidence()
        self.reader = None
        self.writer = None
        self.session = None
        self.queued = False
        self.failed_link = None
        self.pending_link_error = False
        self.page = None
        self.url = ""
        self.action = None
        self._prepared = None
        self.forced = None
        self.reason = "cancelled"

    def _record(self, status: str, **data) -> None:
        usage = active_usage.get()
        if usage and usage.task_id == self.task.task_id and usage.record:
            usage.record("browser", status=status, step=self.timings.steps, **data)

    def _observe_worker(self, op: str, response: dict) -> None:
        # Record the worker's counts before any planner filtering, never the candidates.
        if "error" in response:
            code = response["error"]
            reason = code if isinstance(code, str) and code in REASONS else "navigation_failed"
            self._record("error", op=op, by="external", reason=reason)
            return
        state = response.get("state", "ready")
        if state not in ("ready", "empty", "editing", "loading", "stale"):
            state = "unknown"
        self._record(
            "observed",
            op=op,
            by="external",
            state=state,
            **{
                key: len(response[key]) if isinstance(response.get(key), list) else 0
                for key in ("links", "controls", "frames")
            },
        )

    @property
    def model_calls(self) -> int:
        return self.planner.calls

    async def plan_one(self) -> str | None:
        """Keep the actual command local. Only its operation goes into the checkpoint."""
        self._prepared = None
        self._chosen_by = "server"
        if self.page is None:
            try:
                self.action = initial_action(self.target, self.task.goal)
            except ValueError:
                raise StopBrowsing("invalid_target") from None
            if self.task.scope.account_id is not None:
                self.action["scope"] = self.task.scope.model_dump(mode="json")
            self.report("브라우저를 열고 있어요", None, None)
        elif self.forced:
            self.action, self.forced = self.forced, None
        else:
            self.action = await self._choose()
            kind = self.action["action"]
            if kind == "done":
                state = self.page.get("state", "ready")
                if state != "ready":
                    raise StopBrowsing("stale" if state == "stale" else "unverified")
                return None
            if kind == "scroll" and self.page.get("at_end"):
                raise StopBrowsing("repeated")
            self.evidence.remember(self.action)
        # A plan and its selected view stay local until the Runtime requests the action.
        self._prepared = (deepcopy(self.action), deepcopy(self.page))
        return self.action["action"]

    async def _choose(self) -> dict:
        page = self.page
        links = page["links"]
        if self.timings.steps == 1 and (index := named_link(self.task.goal, links)) is not None:
            return NextStep(action="follow", index=index).command(page)
        if not self.planner.pending:
            if action := explicit_filter(page, self.task.goal, self.action):
                return action
        self._chosen_by = "model"
        if self.planner.pending and (action := self.planner.resume(page)):
            return action
        # A broken link can move after back. Exclude its label at the new index too.
        if self.failed_link and self.failed_link[0] == self.url:
            for i, label in enumerate(links):
                move = {"action": "follow", "index": i}
                if label == self.failed_link[1] and move not in self.evidence.attempted:
                    self.evidence.remember(move)
        with self.timings.measure("plan"):
            return await self.planner.choose(
                page,
                self.evidence.pages,
                self.action["action"],
                tried=self.evidence.attempted,
                current=lambda: self.page,
            )

    def _queue(self, state):
        self.queued = state == "waiting"
        self.timings.queue(self.queued)
        self.report(
            "브라우저 순서를 기다리고 있어요" if self.queued else "브라우저를 열고 있어요",
            None,
            None,
        )

    async def act_one(self) -> None:
        """Send exactly one action. Queue notices are not additional commands."""
        prepared, self._prepared = self._prepared, None
        if prepared is None:
            raise StopBrowsing("stale")
        try:
            if self.session is not None:
                await self.session.ready(self.directory, self._queue)
            elif self.writer is None:
                self.reader, self.writer = await asyncio.open_unix_connection(
                    self.directory / "worker.sock", limit=MAX_MESSAGE
                )
            if prepared != (self.action, self.page):
                self.planner.pending = None
                raise StopBrowsing("stale")
            self.timings.steps += 1
            self.evidence.before(self.action["action"], self.url)
            if self.session is not None:
                self.session.send(self.action)
            else:
                self.writer.write(json.dumps(self.action, ensure_ascii=False).encode() + b"\n")
            op = self.action["action"]
            self._record("sent", op=op, by=self._chosen_by, index=self.action.get("index"))
            if self.session is not None:
                response = await self.session.observe()
            else:
                await self.writer.drain()
                while "queue" in (response := json.loads(await self.reader.readline())):
                    self._queue(response["queue"])
            self.timings.record(response)
            self._observe_worker(op, response)
            self.response = response
        except (OSError, EOFError, json.JSONDecodeError):
            raise StopBrowsing("worker_unavailable") from None

    def verify_one(self) -> bool:
        """Evaluate the new observation without issuing a second browser action."""
        page, self.response = self.response, None
        kind = self.action["action"]
        if "error" in page:
            code = page["error"]
            if (
                code == "http_error"
                and kind == "follow"
                and self.failed_link is None
                and self.timings.steps + 1 < self.max_steps
                and self.planner.calls < self.max_calls
            ):
                self.failed_link = (self.url, self.page["links"][self.action["index"]])
                self.pending_link_error = True
                self.report("링크 오류로 이전 화면에서 다른 경로를 찾고 있어요", None, None)
                self.forced = {"action": "back"}
                return False
            raise StopBrowsing(code if code in REASONS else "navigation_failed")
        self.page = page
        self.url = page["url"]
        if not https(self.url):
            raise StopBrowsing("navigation_failed")
        state = page.get("state", "ready")
        progress = {
            "loading": "검색 결과를 기다리는 중이에요",
            "stale": "바뀐 화면에서 조작 대상을 다시 확인하고 있어요",
            "editing": "검색 조건을 설정하고 있어요",
        }.get(state, f"{self.timings.steps}단계 · {urlsplit(self.url).hostname}")
        self.report(progress, page.pop("jpeg"), source(self.url))
        self.evidence.observe(page, kind)
        if kind == "follow" and state in {"ready", "empty", "loading"}:
            self.pending_link_error = False
        if state == "loading":
            self.planner.pending = None
            if kind == "wait":
                raise StopBrowsing("results_timeout")
            self.forced = {"action": "wait"}
            return False
        if state == "empty":
            return True
        finished = bool(
            state == "ready"
            and not page["links"]
            and not any(c.get("action") for c in page.get("controls", []))
            and page.get("at_end")
            and not page.get("can_return_to_tab")
        )
        if finished and page.get("controls") and kind != "wait":
            # Buttons without a single link are an app that may still be drawing its answer.
            self.forced = {"action": "wait"}
            return False
        return finished

    async def finish(self, reason: str | None) -> tuple[str, ToolOutcome]:
        if self.session is not None:
            await self.session.finish()
        if reason == "timeout" and self.queued:
            reason = "worker_busy"
        if reason is None and self.pending_link_error:
            reason = "http_error"
        if reason is None and self.task.scope.account_id is not None:
            try:
                self.writer.write(b'{"action":"finish"}\n')
                await self.writer.drain()
                if json.loads(await self.reader.readline()) != {"saved": True}:
                    reason = "worker_unavailable"
            except (OSError, EOFError, json.JSONDecodeError):
                reason = "worker_unavailable"
        self.reason = self.evidence.conclude(reason)
        return self.evidence.result(self.reason, self.report)

    async def close(self) -> None:
        # Runtime also closes the session on cancellation or an exception, without finish().
        reason = self.reason
        if reason == "cancelled" and isinstance(sys.exception(), Exception):
            reason = "driver_error"
        elif reason not in (None, "cancelled") and reason not in REASONS:
            reason = "unknown"
        self._record("stopped", by="server", reason=reason)
        if self.session is not None:
            await self.session.close()
        if self.writer:
            self.writer.close()
            with suppress(OSError):
                await self.writer.wait_closed()
        self.timings.finish(self.task.task_id, self.planner.calls, self.reason)
