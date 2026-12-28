"""기억 실험 명령."""

import argparse
import json
import sys
from pathlib import Path

from tools.memory_lab import db
from tools.memory_lab.schema import Violation, validate_run


def seq_of_case(value: str) -> tuple[str, int]:
    case_id, _, seq = value.rpartition(":")
    if not case_id or not seq.isdecimal():
        raise argparse.ArgumentTypeError("CASE_ID:SEQ 형식으로 적으세요.")
    return case_id, int(seq)


def positive(value: str) -> int:
    if not value.isdecimal() or not int(value):
        raise argparse.ArgumentTypeError("1 이상의 정수를 적으세요.")
    return int(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.memory_lab", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate", help="실험 묶음을 읽기만 하고 형식을 확인한다")
    validate.add_argument("--input", type=Path, required=True)

    replay = commands.add_parser("replay", help="사건을 시험 DB에서 도착 순서대로 재생한다")
    replay.add_argument("--input", type=Path, required=True)
    replay.add_argument("--run", type=Path, required=True)
    replay.add_argument("--restart-after", type=seq_of_case, metavar="CASE_ID:SEQ")
    replay.add_argument("--variant", help="제품 대신 재생할 등록된 구현")

    pilot = commands.add_parser("pilot", help="가상 인물 세 명의 답을 구현별로 관측한다")
    pilot.add_argument("--run", type=Path, required=True)

    grade = commands.add_parser("grade", help="관측을 정답과 비교해 최초 실패 단계를 찾는다")
    grade.add_argument("--input", type=Path, required=True)
    grade.add_argument("--run", type=Path, required=True)

    compare = commands.add_parser("compare-scenes", help="장면별 판정과 실패 기준을 비교한다")
    compare.add_argument("--before", type=Path, required=True)
    compare.add_argument("--after", type=Path, required=True)

    database = commands.add_parser("db", help="시험 전용 PostgreSQL")
    actions = database.add_subparsers(dest="action", required=True)
    for name, text in (("up", "켜고 접속 정보를 저장한다"), ("down", "DB와 볼륨을 지운다")):
        actions.add_parser(name, help=text).add_argument("--state", type=Path, required=True)
    test = actions.add_parser("test", help="새 DB에서 pytest를 실행하고 지운다")
    test.add_argument(
        "--workers",
        type=positive,
        default=1,
        metavar="N",
        help="DB를 N개 켜고 시험을 나눠 실행한다",
    )
    test.add_argument("pytest", nargs=argparse.REMAINDER, metavar="-- PYTEST_ARGS")

    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            print(json.dumps(validate_run(args.input)))
        elif args.command == "replay":
            from tools.memory_lab.replay import replay as run_replay

            return 0 if run_replay(args.input, args.run, args.restart_after, args.variant) else 1
        elif args.command == "pilot":
            from tools.memory_lab.pilot import pilot as run_pilot

            return 0 if run_pilot(args.run) else 1
        elif args.command == "grade":
            from tools.memory_lab.grade import grade as run_grade

            report = run_grade(args.input, args.run)
            counts = ("planned", "pass", "fail", "not_run", "unjudged")
            print(json.dumps({name: report[name] for name in counts}))
        elif args.command == "compare-scenes":
            from tools.memory_lab.scenes import compare_scenes

            report = compare_scenes(args.before, args.after)
            print(json.dumps(report))
            return 1 if report["unpaired"] else 0
        elif args.action == "up":
            print(db.up(args.state))
        elif args.action == "down":
            removed = db.remove(args.state)
            print("시험 DB를 지웠습니다." if removed else "지울 시험 DB가 없습니다.")
        else:
            return db.run_tests(args.pytest[args.pytest[:1] == ["--"] :], args.workers)
    except (Violation, db.LabError) as error:
        print(error, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
