"""한 작업에 묶인 CI 시험은 각 묶음의 성공 기록이 모두 필요하다."""

import pytest

from tools.ci_test_report import main


def test_a_passing_group_cannot_hide_a_missing_or_skipped_group(tmp_path):
    report = tmp_path / "report.xml"

    def check(second):
        report.write_text(
            '<testsuite><testcase classname="tests.memory.test_a"/>'
            f'<testcase classname="tests.proactivity_extra.test_b"/>{second}</testsuite>'
        )
        main(str(report), "tests.memory.test_a", "tests.proactivity")

    check('<testcase classname="tests.proactivity.test_b"/>')
    with pytest.raises(SystemExit, match="No tests ran"):
        check("")
    for tag in ("skipped", "failure", "error"):
        with pytest.raises(SystemExit, match="must run and pass"):
            check(f'<testcase classname="tests.proactivity.test_b"><{tag}/></testcase>')
