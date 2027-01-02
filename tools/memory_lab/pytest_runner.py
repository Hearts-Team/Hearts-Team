"""DB 시험의 실제 실행 결과를 확인한다. JUnit 보고서는 pytest가 요청받은 곳에 쓴다."""

import re
import sys
from pathlib import Path

import pytest


class Results:
    # xdist도 작업자별 실행과 수집 중 건너뛴 파일을 이 프로세스로 보낸다.
    selected = 0
    passed = 0
    skipped = 0

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        self.selected = session.testscollected

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.skipped:
            self.skipped += 1

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.skipped:
            self.skipped += 1
        elif report.failed:
            # xdist의 최종 요약 전에 위치만 알린다. nodeid에는 시험 입력값이 들어갈 수 있다.
            path, line, _ = report.location
            if line is not None and re.fullmatch(r"tests/(?:[\w-]+/)*test_[\w-]+\.py", path):
                print(f"FAILED {path}:{line + 1}", file=sys.stderr, flush=True)
        elif report.when == "call" and report.passed:
            self.passed += 1


def main() -> int:
    results = Results()
    code = pytest.main(sys.argv[2:], plugins=[results])
    if code:
        return code
    if results.skipped:
        print(f"실행하지 않은 시험이 {results.skipped}개 있어 실패로 처리합니다.", file=sys.stderr)
        return 1
    if not results.passed or results.passed < results.selected:
        print("선택한 시험을 모두 실행하지 못했습니다.", file=sys.stderr)
        return 1
    Path(sys.argv[1]).touch()
    return 0


if __name__ == "__main__":
    sys.exit(main())
