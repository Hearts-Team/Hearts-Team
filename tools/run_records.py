"""동의한 사용자의 실행 원문을 찾아 순서대로 읽고, 확인한 원인을 덧붙인다."""

import argparse
import asyncio
import json
import os
from datetime import datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from app.runtime.run_records import RecordFilter, annotate_record, read_record, search_records

SEOUL = ZoneInfo("Asia/Seoul")
FILTERS = ("text", "role", "skill", "guide", "status")


def when(value: str | datetime) -> str:
    at = datetime.fromisoformat(value) if isinstance(value, str) else value
    return at.astimezone(SEOUL).strftime("%m-%d %H:%M:%S")


def short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def listing(rows: list[dict[str, Any]]) -> str:
    lines = []
    for row in rows:
        lines.append(
            f"{when(row['started_at'])}  {row['run_id']}  {row['status'] or '끝난 기록 없음'}"
        )
        lines.append(f"  요청: {short(row['request'] or '')}")
        for label, name in (
            ("역할", "roles"),
            ("Skill", "skills"),
            ("플레이북", "guides"),
            ("도구", "tools"),
        ):
            if row[name]:
                lines.append(f"  {label}: {', '.join(row[name])}")
        if row["answer"]:
            lines.append(f"  결말: {short(row['answer'])}")
        lines.extend(f"  메모: {note}" for note in row["notes"] or ())
    return "\n".join(lines) or "조건에 맞는 기록이 없습니다."


def _asked(messages: list[Any]) -> str:
    """이 판단에 새로 들어온 마지막 입력. 앞선 대화는 --full에서 본다."""
    last = messages[-1] if messages else ""
    return short(last.get("content", last) if isinstance(last, dict) else last, 400)


def _picked(reply: Any) -> str:
    replies = [reply] if isinstance(reply, dict) else reply or []
    calls = [call for each in replies for call in each.get("tool_calls", ())]
    if calls:
        return ", ".join(f"{c['name']}({short(c['args'], 300)})" for c in calls)
    return short([each.get("content") for each in replies], 400) if replies else "답 없음"


def timeline(rows: list[dict[str, Any]]) -> str:
    lines = [f"배포: {rows[0]['release']}"]
    for row in rows:
        data, kind = row["data"], row["kind"]
        tags = " ".join(
            f"{label}={row[name]}"
            for label, name in (("역할", "role"), ("skill", "skill"), ("guide", "guide"))
            if row[name]
        )
        if kind == "model":
            code = f" {data['error_code']}" if data.get("error_code") else ""
            lines += [
                f"{when(row['at'])} 판단 {tags} {data['model']} {data['status']}{code} "
                f"{data['duration_ms']}ms",
                f"    입력: {_asked(data['messages'])}",
                f"    선택: {_picked(data['reply'])}",
            ]
        elif kind == "tool":
            lines += [
                f"{when(row['at'])} 도구 {data['name']} {data['status']} {data['outcome']}",
                f"    인자: {short(data['args'], 400)}",
                f"    결과: {short(data['result'], 400)}",
            ]
        else:
            lines.append(f"{when(row['at'])} {kind} {short(data, 400)}")
    return "\n".join(lines)


class Remote:
    def __init__(self, url: str, user: str, password: str):
        self.http = httpx.AsyncClient(
            base_url=url.rstrip("/") + "/admin/runs",
            auth=(user, password),
            headers={"Origin": url.rstrip("/")},
            timeout=30,
            trust_env=False,
        )

    async def search(self, wanted: RecordFilter):
        params = wanted.model_dump(exclude_none=True)
        return (await self.http.get("/records", params=params)).raise_for_status().json()

    async def read(self, run_id: UUID):
        response = await self.http.get(f"/records/{run_id}")
        return [] if response.status_code == 404 else response.raise_for_status().json()

    async def annotate(self, run_id: UUID, text: str) -> bool:
        response = await self.http.post(f"/records/{run_id}/note", json={"text": text})
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def close(self) -> None:
        await self.http.aclose()


class Local:
    def __init__(self, conn: AsyncConnection[dict[str, Any]]):
        self.conn = conn

    async def search(self, wanted: RecordFilter):
        return await search_records(self.conn, wanted)

    async def read(self, run_id: UUID):
        return await read_record(self.conn, run_id)

    async def annotate(self, run_id: UUID, text: str) -> bool:
        return await annotate_record(self.conn, run_id, text)

    async def close(self) -> None:
        await self.conn.close()


async def connect() -> Remote | Local:
    if url := os.getenv("RUNTIME_DATABASE_URL"):
        return Local(
            await AsyncConnection[dict[str, Any]].connect(
                url, autocommit=True, row_factory=dict_row
            )
        )
    names = ("HEARTS_URL", "HEARTS_ADMIN_USER", "HEARTS_ADMIN_PASSWORD")
    values = [os.getenv(name, "") for name in names]
    if not all(values):
        raise SystemExit(f"{', '.join(names)}를 설정하세요. 로컬 DB는 RUNTIME_DATABASE_URL입니다.")
    if not values[0].startswith("https://"):
        raise SystemExit("HEARTS_URL은 https 주소여야 합니다.")
    return Remote(*values)


async def run(args: argparse.Namespace) -> str:
    source = await connect()
    try:
        if args.command == "find":
            wanted = RecordFilter(
                days=args.days, limit=args.limit, **{name: getattr(args, name) for name in FILTERS}
            )
            rows = await source.search(wanted)
            return json.dumps(rows, ensure_ascii=False, default=str) if args.json else listing(rows)
        if args.command == "note":
            if not await source.annotate(args.run_id, args.text):
                raise SystemExit("기록이 없거나 만료되었습니다.")
            return "메모를 남겼습니다."
        rows = await source.read(args.run_id)
        if not rows:
            raise SystemExit("기록이 없거나 만료되었습니다.")
        if args.full:
            return json.dumps(rows, ensure_ascii=False, indent=2, default=str)
        return timeline(rows)
    finally:
        await source.close()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    find = commands.add_parser("find", help="조건에 맞는 실행을 최신순으로 찾기")
    find.add_argument("text", nargs="?", help="요청, 화면 글, 답에 들어 있는 말")
    find.add_argument("--role", help="mobile_plan, browser_plan, chat 등 모델 역할")
    find.add_argument("--skill", help="shopping/cart 등 업무별 Skill ID")
    find.add_argument("--guide", help="product/add 등 플레이북 ID")
    find.add_argument("--status", help="completed, failed, cancelled")
    find.add_argument("--days", type=int, default=7)
    find.add_argument("--limit", type=int, default=30)
    find.add_argument("--json", action="store_true")
    show = commands.add_parser("show", help="한 실행을 요청부터 결말까지 순서대로 읽기")
    show.add_argument("run_id", type=UUID)
    show.add_argument("--full", action="store_true", help="모델 입력을 줄이지 않고 JSON으로 출력")
    note = commands.add_parser("note", help="확인한 원인이나 고친 PR을 덧붙이기")
    note.add_argument("run_id", type=UUID)
    note.add_argument("text")
    return root


if __name__ == "__main__":
    print(asyncio.run(run(parser().parse_args())))
