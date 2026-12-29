"""여러 시험을 함께 실행해도 필수 묶음 하나가 통째로 빠지면 CI를 실패시킨다."""

import sys
import xml.etree.ElementTree as ET


def main(report: str, *groups: str) -> None:
    tree = ET.parse(report)
    names = [case.get("classname", "") for case in tree.iter("testcase")]
    if not names or any(
        tree.find(f".//{tag}") is not None for tag in ("skipped", "error", "failure")
    ):
        sys.exit("All selected tests must run and pass.")
    for group in groups:
        count = sum(name == group or name.startswith(group + ".") for name in names)
        if not count:
            sys.exit(f"No tests ran in {group}.")
        print(f"{group}  {count} passed")


if __name__ == "__main__":
    main(*sys.argv[1:])
