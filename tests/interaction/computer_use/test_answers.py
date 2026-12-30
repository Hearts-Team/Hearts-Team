"""Stop on the page that answers the request, and only on words that the page really has.

Judgements are fixed in advance. These tests say nothing about how well a real model judges.
"""

import asyncio
import json

import pytest

from app.interaction.computer_use import agent, answers, transport

from .test_link_replay import DOCUMENTS, GOAL, ORIGINAL, TARGET, URL
from .test_preview import Script, task, tool
from .test_public_search import synthetic_worker

TITLE, TEXT = DOCUMENTS[TARGET]
COMMAND = "fixture install chromium"
MAX = agent.MAX_BROWSER_MODEL_CALLS


class Judge(Script):
    """Script the judgements as well as the actions."""

    def bind_tools(self, tools, **options):
        self.calls.append(([t["name"] for t in tools], options))
        return self

    @property
    def names(self):
        return [call[0][0] for call in self.calls if isinstance(call, tuple)]


def document(**changes):
    page = ORIGINAL.page() | {"url": URL + TARGET[1:], "title": TITLE, "text": TEXT}
    return page | {"links": ["문서 목록", "API 참조"]} | changes


def check(quote="", answer=None, item="설치 명령"):
    answer = quote if answer is None else answer
    return {"item": item, "form": "명령어", "quote": quote, "answer": answer}


def judged(*checks, complete=True):
    return tool("PageCheck", checks=list(checks), complete=complete)


FOUND = judged(check(TEXT, COMMAND))
NOT_FOUND = judged(check(), complete=False)
FOLLOW = tool("NextStep", action="follow", index=1)


def choose(planner, page):
    return asyncio.run(planner.choose(page, [page], "follow"))


def test_answered_page_ends_without_choosing_an_action():
    judge = Judge(FOUND)
    planner = agent.Planner(lambda: judge, GOAL)
    assert choose(planner, document()) == {"action": "done"}
    assert judge.names == ["PageCheck"] and planner.calls == 1


@pytest.mark.parametrize(
    "reply",
    [
        NOT_FOUND,
        judged(check(TEXT, COMMAND), complete=False),
        judged(check(TEXT, COMMAND), check(item="사용 예시")),
        judged(check("설치 명령: pip install invented", "pip install invented")),
        judged(check(TEXT, "pip install invented")),
        judged(check(TEXT, "")),
        judged(check("", COMMAND)),
        judged(),
        judged("text"),
        judged({"item": "설치 명령"}),
        judged(check(1, 1)),
        tool("PageCheck", checks="text", complete=True),
        tool("PageCheck", checks=[check(TEXT, COMMAND)], complete="true"),
        tool("Other"),
    ],
    ids=[
        "nothing-found",
        "model-says-incomplete",
        "one-item-missing",
        "invented-sentence",
        "answer-outside-quote",
        "quote-without-answer",
        "answer-without-quote",
        "no-items",
        "item-is-text",
        "missing-fields",
        "numbers",
        "checks-is-text",
        "complete-is-text",
        "wrong-tool",
    ],
)
def test_anything_less_than_a_real_answer_keeps_browsing(reply):
    judge = Judge(reply, FOLLOW)
    command = choose(agent.Planner(lambda: judge, GOAL), document())
    assert command["action"] == "follow" and judge.names == ["PageCheck", "NextStep"]


def test_judgement_sees_the_page_but_no_links_or_query():
    judge = Judge(NOT_FOUND, FOLLOW)
    page = document(url=URL + "browsers?key=private", frames=[{"url": URL, "text": "프레임 본문"}])
    choose(agent.Planner(lambda: judge, GOAL), page)
    prompt = judge.calls[1][-1].text
    assert GOAL in prompt and TEXT in prompt and "프레임 본문" in prompt
    assert "private" not in prompt and "API 참조" not in prompt


@pytest.mark.parametrize(
    "changes",
    [
        {"controls": [{"role": "searchbox", "name": "검색", "action": "fill", "filled": False}]},
        {"state": "stale"},
        {"text": ""},
    ],
    ids=["active-search-form", "stale", "no-text"],
)
def test_unsettled_pages_are_not_judged(changes):
    assert answers.can_check(document()) and not answers.can_check(document(**changes))


def test_same_page_is_judged_once():
    judge = Judge(NOT_FOUND, FOLLOW, FOLLOW)
    planner = agent.Planner(lambda: judge, GOAL)
    choose(planner, document())
    choose(planner, document())
    assert judge.names == ["PageCheck", "NextStep", "NextStep"]


def test_last_call_is_left_for_the_action():
    judge = Judge(FOLLOW)
    planner = agent.Planner(lambda: judge, GOAL)
    planner.calls = MAX - 1
    assert choose(planner, document())["action"] == "follow" and planner.calls == MAX


def test_retried_judgement_cannot_exceed_the_call_limit(monkeypatch):
    async def no_wait(*_, **__):
        pass

    monkeypatch.setattr(agent, "defer_retry", no_wait)
    judge = Judge(TimeoutError(), NOT_FOUND)
    monkeypatch.setattr(agent, "classify", lambda _: agent.Failure.THROTTLED)
    planner = agent.Planner(lambda: judge, GOAL)
    planner.calls = MAX - 2
    with pytest.raises(agent.StopBrowsing, match="model_limit"):
        choose(planner, document())
    assert planner.calls == MAX


@pytest.mark.parametrize(
    "quote, found",
    [
        ("fixture  install\nchromium", COMMAND),
        (f'"{COMMAND}"', COMMAND),
        ("fixture install firefox", None),
        ("install.*", None),
        ('""', None),
    ],
)
def test_only_spacing_and_outer_quotes_may_differ(quote, found):
    assert answers.find(quote, TEXT) == found


@pytest.mark.chromium
def test_real_page_ends_on_the_document_that_answers(monkeypatch):
    target = URL + TARGET[1:]
    link = '<a href="/">문서 목록</a>'
    pages = {URL: ORIGINAL.html(), target: ORIGINAL.html(TARGET) + link}
    judge = Judge(NOT_FOUND, FOLLOW, FOUND)

    async def scenario():
        async with synthetic_worker(monkeypatch, pages) as steps:
            browser = agent.browser_tool(
                lambda: judge,
                task().model_copy(update={"goal": GOAL}),
                lambda *_: None,
                transport.SOCKET_DIR,
            )
            return json.loads(await browser.ainvoke({"target": URL})), steps

    result, steps = asyncio.run(scenario())
    assert [command["action"] for command, _ in steps] == ["open", "follow"]
    assert result["status"] == "observed" and COMMAND in result["pages"][-1]["text"]
    assert result["pages"][-1]["url"] == target and not judge.replies
