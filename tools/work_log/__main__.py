"""이슈별 작업 근거를 이 컴퓨터에만 기록하고 다음 조치와 전후 비교를 보여 준다."""

import argparse
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn
from unicodedata import east_asian_width

from tools.ci_reuse import SHA
from tools.work_log import (
    agent_usage,
    audit,
    capture,
    focus,
    inputs,
    insights,
    memory,
    report,
    runtime,
    sources,
    storage,
)

_GROUPS = {"product": "제품", "development": "개발", "maintenance": "유지보수"}
_PHASES = {
    "setup": "준비",
    "migration": "이전",
    "implementation": "구현",
    "review": "검수",
    "rework": "재작업",
    "recovery": "복구",
    "operations": "운영",
}
_REASONS = ("design", "defect", "review", "incident", "measurement")
# 실행 수치와 CI 결과는 원본을 읽는 전용 명령으로만 받는다.
_MANUAL = ("check", "time", "bill", "zero_requests")
_LABELS = {
    "safety": "안전",
    "approval": "승인",
    "privacy": "개인정보",
    "effect": "실제 결과",
    "quality": "품질",
    "ux": "사용성",
    "regression": "회귀",
    "recovery": "복구",
    "ci": "CI",
    "complete": "종료",
    "wall_us": "경과 시간",
    "requests": "전송 대조",
    "retries": "재시도",
    "tokens": "토큰",
    "billed.setup": "준비 청구액",
    "billed.migration": "이전 청구액",
    "billed.model": "모델 청구액",
    "billed.other": "기타 청구액",
    "focus": "측정한 시간 확인",
    "memory": "Memory 판정",
    **{f"minutes.{phase}": f"{label} 공수" for phase, label in _PHASES.items()},
}
_ADD_HELP = """\
표준 입력으로 사건 하나를 JSON 객체로 받습니다. kind는 넣고 event는 --event로 지정합니다.

  {"kind": "check", "name": "quality", "passed": true}
  {"kind": "bill", "part": "model", "nano_usd": 800}
  {"kind": "zero_requests"}

check의 name: safety approval privacy effect quality ux regression recovery
bill의 part: setup migration model other
공수는 time, 실행 수치와 CI 결과는 agent, omp, product, benchmark, pr 명령을 씁니다.
직접 확인한 값만 넣습니다. 대화, 계정, 청구 원문은 넣지 않습니다."""
_BATCH_HELP = """\
표준 입력으로 add와 같은 종류의 사건을 한꺼번에 받습니다. 하나라도 잘못되면 모두 저장하지 않습니다.

  {"events": [{"event": 1, "kind": "check", "name": "quality", "passed": true},
              {"event": 2, "kind": "bill", "part": "model", "nano_usd": 800}]}

사건마다 겹치지 않는 event 번호를 넣습니다. 재시도할 때는 같은 번호와 내용을 씁니다."""


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    """기본 오류 문구에는 입력한 인자가 그대로 들어가므로 쓰지 않는다."""

    def error(self, message: str) -> NoReturn:
        raise _UsageError


def _count(value: str) -> int:
    if not (value.isascii() and value.isdecimal()):
        raise ValueError
    return int(value)


def _positive(value: str) -> int:
    number = _count(value)
    if number < 1:
        raise ValueError
    return number


def _sha(value: str) -> str:
    if not re.fullmatch(SHA, value):
        raise ValueError
    return value


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m tools.work_log", description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--store",
        type=Path,
        metavar="DIR",
        help="저장소 밖의 본인 전용 절대 경로 (기본값: ~/.local/state/hearts/work-log)",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    work = _Parser(add_help=False, allow_abbrev=False)
    work.add_argument("--work", type=_positive, required=True, metavar="N", help="작업 번호")
    event = _Parser(add_help=False, allow_abbrev=False, parents=[work])
    event.add_argument(
        "--event",
        type=_positive,
        required=True,
        metavar="N",
        help="작업 안의 사건 번호. 재시도할 때는 같은 번호를 쓴다",
    )

    def command(name: str, text: str, *parents: argparse.ArgumentParser, **options):
        options = {"description": text, **options}
        return commands.add_parser(name, help=text, parents=parents, allow_abbrev=False, **options)

    scope = _Parser(add_help=False, allow_abbrev=False)
    scope.add_argument("--issue", type=_positive, metavar="N", help="이 이슈의 작업만 본다")
    scope.add_argument("--revision", metavar="REV", help="이 버전의 작업만 본다")
    status = command("status", "작업별 우선순위와 다음 조치를 본다", scope)
    status.add_argument("--json", action="store_true", help="집계값까지 JSON으로 출력한다")

    improve = command("insights", "낭비와 개선 후보를 JSON으로 본다", scope)
    improve.add_argument(
        "--plan",
        type=Path,
        metavar="PATH",
        help="개선 후보(candidates)의 예상 효과와 공수, 선택 항목인"
        " 마일스톤(milestones)을 적은 JSON",
    )

    check = command("audit", "자동 분류를 독립 정답과 대조한다. 충족하면 0으로 끝난다")
    check.add_argument(
        "--reference",
        type=Path,
        required=True,
        metavar="PATH",
        help="따로 확인한 정답과 측정 부담 JSON",
    )

    compare = command("compare", "사전 계획에 따라 두 버전을 비교한다. 충족하면 0으로 끝난다")
    compare.add_argument(
        "--plan", type=Path, required=True, metavar="PATH", help="실행 전에 고정한 계획 JSON"
    )

    start = command("start", "한 버전에서 확인할 사례 하나를 연다", work)
    start.add_argument(
        "--issue", type=_positive, required=True, metavar="N", help="팀 이슈 또는 PR 번호"
    )
    start.add_argument("--group", choices=_GROUPS, required=True, help="작업 구분")
    start.add_argument("--case", required=True, metavar="ALIAS", help="계획에 쓴 가상 사례 이름")
    start.add_argument(
        "--revision", required=True, metavar="REV", help="비교할 제품 또는 작업 절차의 버전"
    )
    start.add_argument(
        "--conditions-hash", required=True, metavar="HEX", help="측정 조건을 고정한 64자리 16진수"
    )
    start.add_argument(
        "--started-us", type=_count, metavar="US", help="요청 접수 시각 (기본값: 현재 시각)"
    )

    minutes = command("time", "유지보수에 든 공수를 더한다", event)
    minutes.add_argument("--phase", choices=_PHASES, required=True, help="작업 단계")
    minutes.add_argument(
        "--minutes", type=_count, required=True, metavar="MIN", help="분. 0은 없었다고 확인한 값"
    )
    minutes.add_argument("--reason", choices=_REASONS, help="시간이 든 이유")

    clock = _Parser(add_help=False, allow_abbrev=False)
    clock.add_argument(
        "--at-us", type=_count, metavar="US", help="실제 시각, Unix 마이크로초 (기본값: 현재 시각)"
    )
    span = _Parser(add_help=False, allow_abbrev=False)
    span.add_argument(
        "--span",
        type=_positive,
        required=True,
        metavar="N",
        help="focus로 시작할 때 쓴 사건 번호",
    )
    begin = command("focus", "사람이 직접 일하는 시간을 재기 시작한다", event, clock)
    begin.add_argument(
        "--activity", choices=focus.ACTIVITIES, required=True, help="지금 하는 일의 종류"
    )
    command("pause", "재던 시간을 멈춘다. 확인하기 전에는 공수로 세지 않는다", event, span, clock)
    confirm = command("confirm", "잰 시간을 확인하거나 바로잡아 공수에 더한다", event, span)
    amount = confirm.add_mutually_exclusive_group(required=True)
    amount.add_argument(
        "--accept",
        action="store_true",
        help="잰 시간을 받아들인다. 같은 단계의 짧은 구간을 합친 뒤 분으로 올리므로"
        " 구간마다 제안한 분의 합보다 작을 수 있다",
    )
    amount.add_argument(
        "--minutes", type=_count, metavar="MIN", help="바로잡은 분. 0은 일하지 않았다는 뜻"
    )
    confirm.add_argument(
        "--phase", choices=_PHASES, help="바로잡은 작업 단계 (기본값: 제안한 단계)"
    )

    finish = command("finish", "종료 시각을 남긴다. 합격 여부는 판정하지 않는다", event)
    finish.add_argument(
        "--ended-us", type=_count, metavar="US", help="결과 인계 시각 (기본값: 현재 시각)"
    )

    command(
        "add",
        "확인 결과나 청구액 같은 사건 하나를 더한다",
        event,
        description=_ADD_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    command(
        "batch",
        "확인 결과나 청구액 여러 건을 한 번에 더한다",
        work,
        description=_BATCH_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    run = _Parser(add_help=False, allow_abbrev=False)
    run.add_argument(
        "--run",
        type=_positive,
        required=True,
        metavar="N",
        help="같은 구분·버전·조건 안에서 겹치지 않는 실행 번호. 빠진 값을 채울 때만 다시 쓴다",
    )
    summary = _Parser(add_help=False, allow_abbrev=False)
    summary.add_argument(
        "--summary", type=Path, required=True, metavar="PATH", help="실행 종료 요약 JSON"
    )
    command("product", "표준 입력의 hearts.run.v1 JSONL에서 수치만 더한다", event, run, summary)
    command(
        "collect-product",
        "product의 수치에 역할·단계별 진단 수치를 함께 더한다",
        event,
        run,
        summary,
    )
    command("agent", "표준 입력의 개발 도구 사용량 JSON에서 수치만 더한다", event, run)
    command("omp", "표준 입력의 OMP 요청별 사용량 JSON에서 수치만 더한다", event, run)
    collect = command(
        "collect-omp",
        "표준 입력의 OMP JSON 이벤트에서 한 에이전트의 사용량만 더한다",
        event,
        run,
        description="omp --mode json이 출력한 이벤트를 표준 입력으로 받습니다. 한 작업의 한"
        " 에이전트만 넣습니다. 대화, 모델 이름, 식별자는 저장하지 않습니다.",
    )
    collect.add_argument(
        "--role", choices=("main", "child", "reviewer"), required=True, help="에이전트의 역할"
    )
    collect.add_argument(
        "--ledger",
        type=Path,
        metavar="PATH",
        help="따로 확인한 ledger_requests, retries, duration_us만 담은 JSON",
    )
    command(
        "benchmark",
        "표준 입력의 가상 사례 평가에서 위반과 성공 여부만 더한다",
        event,
        description="python -m tools.runtime_benchmark --checks --case CASE 결과를 표준 입력으로"
        " 받습니다. 작업의 사례 이름이 CASE와 같아야 합니다. 통과해도 검수를 대신하지 않습니다.",
    )
    command(
        "collect-memory",
        "표준 입력의 Memory 평가 JSON에서 판정 집계만 더한다",
        event,
        description="Memory 평가 결과 JSON 한 건을 표준 입력으로 받습니다. 대화와 기억 내용은"
        " 저장하지 않습니다. 통과해도 안전과 품질 검수를 대신하지 않습니다.",
    )
    head = _Parser(add_help=False, allow_abbrev=False)
    head.add_argument(
        "--head", type=_sha, required=True, metavar="SHA", help="확인할 PR head의 전체 SHA"
    )
    command(
        "pr",
        "표준 입력의 PR JSON에서 변경량과 CI 결과만 더한다",
        event,
        head,
        description="gh pr view N --json number,headRefOid,changedFiles,additions,deletions,"
        "statusCheckRollup 결과를 표준 입력으로 받습니다. 변경량과 CI 결과만 저장합니다.",
    )
    collect = command(
        "collect-pr",
        "pr의 수치에 리뷰·커밋·변경 범위 집계를 함께 더한다",
        event,
        head,
        description="gh pr view N --json number,headRefOid,changedFiles,additions,deletions,"
        "statusCheckRollup,reviews,files,commits 결과를 표준 입력으로 받습니다."
        " 본문, 파일 경로, 작성자는 저장하지 않습니다.",
    )
    collect.add_argument(
        "--base",
        type=_sha,
        metavar="SHA",
        help="비교 기준 커밋의 전체 SHA. 주면 현재 Git 저장소에서 반복 수정한 파일 수를 센다",
    )
    return parser


def _stdin() -> dict:
    return storage.loads(sys.stdin.buffer.read().decode())


def _file(path: Path) -> dict:
    return storage.loads(path.read_text(encoding="utf-8"))


def _stdin_lines() -> Iterator[dict]:
    for line in sys.stdin.buffer:
        if line.strip():
            yield storage.loads(line.decode())


def _data(args: argparse.Namespace) -> dict:
    """명령 하나를 storage.record가 받는 작업 또는 사건으로 바꾼다."""
    if args.command == "start":
        data = {
            "issue": args.issue,
            "group": args.group,
            "case": args.case,
            "revision": args.revision,
            "conditions_hash": args.conditions_hash,
        }
        return data if args.started_us is None else {**data, "started_us": args.started_us}
    if args.command == "time":
        data = {"kind": "time", "phase": args.phase, "minutes": args.minutes}
        if args.reason is not None:
            data["reason"] = args.reason
    elif args.command == "finish":
        data = {"kind": "finish"}
        if args.ended_us is not None:
            data["ended_us"] = args.ended_us
    elif args.command in ("focus", "pause"):
        data = {"kind": args.command}
        if args.command == "focus":
            data["activity"] = args.activity
        else:
            data["span"] = args.span
        if args.at_us is not None:
            data["at_us"] = args.at_us
    elif args.command == "confirm":
        # --accept이면 minutes가 None이다. 기록 쪽에서 같은 단계의 잰 시간을 합친 뒤 분으로 올린다.
        data = {
            "kind": "confirm",
            "span": args.span,
            "minutes": args.minutes,
            "phase": args.phase,
        }
    elif args.command == "collect-product":
        data = runtime.collect(_file(args.summary), _stdin_lines(), args.run)
    elif args.command == "collect-omp":
        ledger = None if args.ledger is None else _file(args.ledger)
        data = agent_usage.omp(_stdin_lines(), args.run, args.role, ledger)
    elif args.command == "collect-memory":
        data = memory.collect(_stdin())
    elif args.command == "collect-pr":
        source = _stdin()
        # 반복 수정 수는 --base로 직접 센 값만 받는다.
        if "churn" in source:
            raise ValueError("invalid_churn")
        if args.base is not None:
            source["churn"] = sources.git_churn(args.base, args.head)
        data = sources.pr(source, args.head)
    elif args.command == "product":
        data = inputs.product(_file(args.summary), _stdin_lines(), args.run)
    elif args.command == "agent":
        data = inputs.agent(_stdin(), args.run)
    elif args.command == "omp":
        data = inputs.agent(capture.omp(_stdin()), args.run)
    elif args.command == "benchmark":
        data = capture.benchmark(_stdin())
    elif args.command == "pr":
        data = inputs.pull_request(_stdin())
        if data["head"] != args.head:
            raise ValueError("head_mismatch")
    else:
        data = _stdin()
        if "event" in data or data.get("kind") not in _MANUAL:
            raise ValueError("invalid_manual_event")
    return {**data, "event": args.event}


def _batch() -> list[dict]:
    source = _stdin()
    events = source.get("events")
    if source.keys() != {"events"} or not isinstance(events, list) or not events:
        raise ValueError("invalid_batch")
    for event in events:
        if not isinstance(event, dict) or event.get("kind") not in _MANUAL:
            raise ValueError("invalid_manual_event")
        key = event.get("event")
        if type(key) is not int or key < 1:
            raise ValueError("invalid_event_key")
    return events


def _reason(entry: dict) -> str:
    failed = entry["risks"] + entry["failures"]
    codes = failed or entry["missing"]
    if not codes:
        return "-"
    # report가 급한 순서로 정렬한 사유 중 앞부분만 보인다. 전체 목록은 --json에 있다.
    text = ", ".join(_LABELS[code] for code in codes[:3])
    more = f" 외 {len(codes) - 3}개" if len(codes) > 3 else ""
    return f"{'실패' if failed else '미확인'}: {text}{more}"


def _width(text: str) -> int:
    return sum(2 if east_asian_width(char) in "WF" else 1 for char in text)


def _table(entries: list[dict]) -> str:
    if not entries:
        return "표시할 작업이 없습니다."
    rows = [("이슈", "작업", "구분", "우선순위", "사유", "다음 조치")]
    for entry in entries:
        rows.append(
            (
                f"#{entry['issue']}",
                str(entry["work"]),
                _GROUPS[entry["group"]],
                entry["priority"],
                _reason(entry),
                entry["next"],
            )
        )
    widths = [max(map(_width, column)) for column in zip(*rows)]
    return "\n".join(
        "  ".join(cell + " " * (width - _width(cell)) for cell, width in zip(row, widths)).rstrip()
        for row in rows
    )


def _selected(root: Path, args: argparse.Namespace) -> list[dict]:
    return [
        item
        for item in storage.read(root)
        if args.issue in (None, item["issue"]) and args.revision in (None, item["revision"])
    ]


def _execute(args: argparse.Namespace) -> int:
    root = args.store or Path.home() / ".local/state/hearts/work-log"
    code = 0
    if args.command == "status":
        entries = report.status(_selected(root, args))
        if not args.json:
            print(_table(entries))
            return 0
        result = entries
    elif args.command == "compare":
        result = report.compare(storage.read(root), _file(args.plan))
        code = 0 if result["verdict"] == "met" else 1
    elif args.command == "insights":
        plan = None if args.plan is None else _file(args.plan)
        # 크기는 고른 작업이 아니라 기록 파일 전체의 값이다.
        result = {
            **insights.report(_selected(root, args), plan),
            "ledger_bytes": storage.size(root),
        }
    elif args.command == "audit":
        result = audit.evaluate(storage.read(root), _file(args.reference))
        code = 0 if result["verdict"] == "met" else 1
    elif args.command == "batch":
        result = {"added": storage.record_many(root, args.work, _batch())}
    else:
        result = {"added": storage.record(root, args.work, _data(args))}
    print(json.dumps(result, ensure_ascii=False))
    return code


def main(argv: list[str] | None = None) -> int:
    # 오류에는 원문, 인자, 경로를 넣지 않는다. 예외 내용도 출력하지 않는다.
    try:
        return _execute(_parser().parse_args(argv))
    except _UsageError:
        message = "명령 형식이 잘못됐습니다. --help로 사용법을 확인하세요."
    except OSError:
        message = "파일이나 작업 기록에 접근할 수 없습니다. 위치와 권한을 확인하세요."
    except ValueError:
        message = (
            "입력 형식이 잘못됐거나 기존 기록과 맞지 않습니다. 작업 시작 여부와 번호를 확인하세요."
        )
    except KeyboardInterrupt:
        return 130
    print(message, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
