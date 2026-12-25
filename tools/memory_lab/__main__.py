"""기억 실험 명령."""

import argparse
import json
import sys
from pathlib import Path

from tools.memory_lab.schema import Violation, validate_run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.memory_lab", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="실험 묶음을 읽기만 하고 형식을 확인한다")
    validate.add_argument("--input", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(validate_run(args.input)))
    except Violation as violation:
        print(violation, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
