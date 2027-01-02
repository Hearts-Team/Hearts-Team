import subprocess
import sys
from pathlib import Path

from tools.memory_lab import pytest_runner


def test_worker_failure_reports_location_without_inputs_and_keeps_running(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_sample.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('value', ['private-input'])\n"
        "def test_failure(value): assert False, value\n"
        "def test_later(): pass\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            str(Path(pytest_runner.__file__).resolve()),
            "passed",
            "-q",
            "-n1",
            "--tb=no",
            "-rN",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.strip() == "FAILED tests/test_sample.py:2"
    assert "1 failed, 1 passed" in result.stdout
    assert not (tmp_path / "passed").exists()
