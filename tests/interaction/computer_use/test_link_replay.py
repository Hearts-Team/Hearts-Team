"""Replay one link choice offline: synthetic page -> Planner -> NextStep checks -> score.

Every proposal below is fixed in advance. These tests show what the planner is sent, what
validation accepts, and how a choice is scored. They say nothing about how a model reasons.
"""

import asyncio
import json
import socket
from dataclasses import dataclass

import pytest

from app.interaction.computer_use import agent
from app.interaction.computer_use.actions import explicit_filter

from .test_preview import Script, tool

URL = "https://docs.example.invalid/"
GOAL = URL + " 에서 설치 명령을 설명하는 문서를 찾아 열어 줘"
INTRO = "합성 문서 목록"
TARGET = "/browsers"
# path: (link label, body). Only the target body has the requested evidence.
DOCUMENTS = {
    "/intro": ("시작하기", "문서의 구성을 소개합니다."),
    TARGET: ("브라우저 준비", "설치 명령: fixture install chromium"),
    "/api": ("API 참조", "함수 목록입니다."),
}


@dataclass(frozen=True)
class LinkCase:
    """A start page with links in a given order, usable offline or as Chromium responses."""

    name: str
    paths: tuple[str, ...]

    @property
    def labels(self) -> list[str]:
        return [DOCUMENTS[path][0] for path in self.paths]

    @property
    def target_index(self) -> int | None:
        return self.paths.index(TARGET) if TARGET in self.paths else None

    def page(self) -> dict:
        """The first observation, as the worker would return it without the image."""
        return dict(
            url=URL,
            title=INTRO,
            text=" ".join([INTRO, *self.labels]),
            links=self.labels,
            controls=[],
            frames=[],
            state="ready",
            at_end=True,
            can_go_back=False,
            revision=1,
        )

    def html(self, path: str = "/") -> str:
        """The start page or a linked document. An unlisted path raises KeyError."""
        if path == "/":
            title = INTRO
            body = "".join(
                f'<p><a href="{link}">{label}</a></p>'
                for link, label in zip(self.paths, self.labels, strict=True)
            )
        else:
            title, text = DOCUMENTS[path]
            body = f"<p>{text}</p>"
        return f'<meta charset="utf-8"><title>{title}</title><h1>{title}</h1>{body}'

    def score(self, command: dict) -> str:
        """Judge the destination. "no_link" means none was invented, not that the goal was met."""
        if command["action"] != "follow":
            return "no_link"
        return "target" if self.paths[command["index"]] == TARGET else "wrong_link"


ORIGINAL = LinkCase("original", ("/intro", TARGET, "/api"))
REORDERED = LinkCase("reordered", ("/api", "/intro", TARGET))
MISSING = LinkCase("missing", ("/intro", "/api"))
CASES = (ORIGINAL, REORDERED, MISSING)

# (case, fixed proposal, score). The same index 1 is right only on the original page.
REPLAYS = (
    (ORIGINAL, {"action": "follow", "index": 0}, "wrong_link"),
    (ORIGINAL, {"action": "follow", "index": 1}, "target"),
    (REORDERED, {"action": "follow", "index": 1}, "wrong_link"),
    (REORDERED, {"action": "follow", "index": 2}, "target"),
    (MISSING, {"action": "follow", "index": 1}, "wrong_link"),
    (MISSING, {"action": "done"}, "no_link"),
)


@pytest.fixture
def offline(monkeypatch):
    def refuse(*_):
        pytest.fail("link replay opened a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


def choose(case: LinkCase, proposal: dict) -> tuple[dict, Script]:
    # A rejected proposal is asked for once more. Repeat it to see the final refusal.
    script = Script(*[tool("NextStep", **proposal)] * 2)
    planner = agent.Planner(lambda: script, GOAL)
    page = case.page()
    return asyncio.run(planner.choose(page, [page], "open")), script


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_rules_leave_the_link_choice_to_the_planner(case):
    page = case.page()
    assert agent.named_link(GOAL, page["links"]) is None
    assert explicit_filter(page, GOAL, {"action": "open", "url": URL}) is None


@pytest.mark.parametrize(
    "case, proposal, expected",
    REPLAYS,
    ids=[f"{case.name}-{p['action']}-{p.get('index')}" for case, p, _ in REPLAYS],
)
def test_fixed_proposal_is_scored_by_destination(offline, case, proposal, expected):
    command, script = choose(case, proposal)
    # Validation accepts any listed link. Only the score knows which one meets the goal.
    assert command["action"] == proposal["action"]
    assert command.get("index") == proposal.get("index")
    score = case.score(command)
    assert score == expected
    print(f"\n{case.name} · 고정 제안 {proposal} → {case.labels} → {score}")

    prompt = script.calls[-1][-1].text
    sent = json.loads(prompt.split("조회 자료\n")[1].splitlines()[0])
    assert prompt.startswith(GOAL)
    assert sent["visited"] == [INTRO] and sent["last_action"] == "open"
    assert sent["page"]["links"] == [{"index": i, "label": s} for i, s in enumerate(case.labels)]
    if case.target_index is None:
        assert DOCUMENTS[TARGET][0] not in prompt


@pytest.mark.parametrize(
    "proposal",
    [
        {"action": "follow", "index": len(MISSING.paths)},
        {"action": "follow"},
        {"action": "follow", "index": DOCUMENTS[TARGET][0]},
        {"action": "follow", "index": 0, "value": URL + "browsers"},
        {"action": "follow", "url": URL + "browsers"},
    ],
    ids=["past-end", "no-index", "label-as-index", "url-as-value", "url-field"],
)
def test_link_that_is_not_on_the_page_is_rejected(offline, proposal):
    with pytest.raises(agent.StopBrowsing, match="invalid_action"):
        choose(MISSING, proposal)
