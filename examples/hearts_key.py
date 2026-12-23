"""로컬 클라이언트 전용. .env의 다른 설정을 프로세스에 로드하지 않는다."""

import os
import re
from pathlib import Path


def read_api_key(env_file: Path) -> str:
    key = os.environ.get("HEARTS_API_KEY")
    if key is None and env_file.is_file():
        # 발급된 키에는 공백, 따옴표, #이 없다. 셸 명령이나 변수는 확장하지 않는다.
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            if match := re.fullmatch(r"\s*(?:export\s+)?HEARTS_API_KEY\s*=(.*)", line):
                key = match[1].partition("#")[0].strip()
                if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
                    key = key[1:-1]
    if not key:
        raise ValueError(".env에 HEARTS_API_KEY를 설정해 주세요.")
    if not re.fullmatch(r"hearts_dev_[A-Za-z0-9_-]{43}", key):
        raise ValueError("HEARTS_API_KEY 형식을 확인해 주세요. 개인 키 원문만 입력하세요.")
    return key
