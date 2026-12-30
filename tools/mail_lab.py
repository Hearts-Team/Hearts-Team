"""실제 Gmail의 시험 메일로 Hearts의 판단 한 번을 처음부터 끝까지 본다.

    uv run --locked python -m tools.mail_lab --mark <시험 메일 제목에 넣은 표시> --token <파일>

제목에 표시가 있는 메일만 모델에 보낸다. 나머지 메일은 건수만 세고 버린다.
모델은 실제 OpenAI를 쓰고, 일정은 시작할 때 만들고 끝나면 지우는 DB에 저장한다.
모델에 보낸 글과 고른 도구를 한 줄에 하나씩 JSON으로 출력한다. 시험 메일이 아니면 쓰지 않는다.
"""

import argparse
import asyncio
import json
import os
import tempfile
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from app.contracts import Scope, TimeWindow
from app.contracts.agenda import AgendaWrite
from app.integration.agenda import Agenda
from app.integration.collect import collect
from app.integration.connectors.gmail import GmailApi, GmailChanges
from app.integration.gmail_mail import MailJudgment, MailStep
from app.integration.oauth import Client, GoogleToken
from app.proactivity.mail_run import judge_mail
from app.runtime.checkpoint import open_storage
from tools.memory_lab import db


class Steps:
    """전송한 메시지와 받은 답을 그대로 적는다. 판단을 바꾸거나 막지 않는다."""

    def __init__(self, out):
        self.out = out
        self.sequence = 0

    def emit(self, stage: str, **fields) -> None:
        self.sequence += 1
        line = json.dumps(
            {"seq": self.sequence, "stage": stage, **fields}, ensure_ascii=False, default=str
        )
        print(line, flush=True)
        print(line, file=self.out, flush=True)

    def report(self, step: MailStep) -> None:
        self.emit(**step.model_dump(mode="json", exclude_none=True))


def window(value: str) -> tuple[str, TimeWindow]:
    title, start, end = value.split("|")
    return title, TimeWindow(start=datetime.fromisoformat(start), end=datetime.fromisoformat(end))


async def wait_for_mail(api: GmailApi, scope: Scope, mark: str, cursor: str, steps: Steps, limit):
    source, ignored, started = GmailChanges(api), 0, time.monotonic()
    while time.monotonic() - started < limit:
        events, cursor = await asyncio.to_thread(collect, source, scope, cursor)
        for event in events:
            if mark in str(event.payload["subject"]):
                steps.emit(
                    "mail_event",
                    event_id=event.event_id,
                    subject=event.payload["subject"],
                    waited_s=round(time.monotonic() - started),
                    other_mail_ignored=ignored,
                )
                return event
            ignored += 1
        await asyncio.sleep(3)
    raise SystemExit("시험 메일이 오지 않았습니다.")


async def run(args) -> None:
    client = Client(args.client.read_text().strip(), "", "", "https://oauth2.googleapis.com/token")
    token = json.loads(args.token.read_text())["refresh_token"]
    api = GmailApi(GoogleToken(client, token))
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    with args.out.open("a", encoding="utf-8") as out:
        steps = Steps(out)
        async with open_storage() as storage:
            for title, period in args.schedule:
                entry = AgendaWrite(title=title, window=period)
                await Agenda(storage.store, scope).put(uuid4(), entry)
            cursor = str(await asyncio.to_thread(api.latest_history_id))
            steps.emit("ready", scheduled=len(args.schedule))
            event = await wait_for_mail(api, scope, args.mark, cursor, steps, args.wait)
            await judge_mail(event, api.body, storage, MailJudgment(), report=steps.report)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mark", required=True)
    parser.add_argument("--token", type=Path, required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--schedule", type=window, action="append", default=[])
    parser.add_argument("--wait", type=float, default=120)
    parser.add_argument("--budget-usd", default="0.30")
    args = parser.parse_args()
    args.mark = args.mark.strip()
    if len(args.mark) < 6:
        parser.error("--mark에는 6자 이상의 시험 표시가 필요합니다.")
    with tempfile.TemporaryDirectory(prefix="hearts-mail-") as directory:
        state = Path(directory)
        try:
            os.environ.update(
                RUNTIME_DATABASE_URL=db._start_disposable(state),
                HEARTS_MAIN_MODEL="auto",
                # 메일 판단은 백그라운드 몫에서만 쓴다. 정하지 않으면 0이라 모델을 부르지 못한다.
                HEARTS_LLM_BACKGROUND_USD=args.budget_usd,
                HEARTS_LLM_DAILY_USD=str(2 * Decimal(args.budget_usd)),
                HEARTS_LLM_BUDGET_PATH=str(args.out.resolve().parent / "budget.sqlite"),
            )
            asyncio.run(run(args))
        finally:
            db._remove_all([state])


if __name__ == "__main__":
    main()
