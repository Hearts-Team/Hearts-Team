"""운영자가 직접 전달할 개인 키를 로컬에서 준비한다. 원문은 터미널에 출력하지 않는다."""

import argparse
import os
import re
from pathlib import Path
from uuid import uuid4

from app.core.developer_keys import LIFETIME, digest, generate_key


def write_private(path: Path, text: str) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(text)


def prepare(directory: Path, owners: list[str]) -> None:
    directory = directory.resolve()
    if any((parent / ".git").exists() for parent in directory.parents):
        raise ValueError("Git 저장소 밖의 새 디렉터리를 지정하세요.")
    if not owners or len({name.casefold() for name in owners}) != len(owners):
        raise ValueError("개발자 식별자는 비어 있거나 중복될 수 없습니다.")
    if not all(re.fullmatch(r"[가-힣A-Za-z0-9_-]{1,40}", name) for name in owners):
        raise ValueError("식별자에는 한글, 영문, 숫자, 밑줄, 하이픈만 사용하세요.")

    directory.mkdir(mode=0o700)
    write_private(directory / ".gitignore", "*\n")
    rows = []
    for owner in owners:
        token = generate_key()
        write_private(directory / f"{owner}.hearts-key", token + "\n")
        rows.append(
            f"('{uuid4()}', '{owner}', '{digest(token)}', "
            f"now(), now() + interval '{LIFETIME.days} days')"
        )
    values = ",\n".join(rows)
    # 같은 파일을 재적용해도 만료된 키를 연장하거나 폐기한 키를 복원하지 않는다.
    write_private(
        directory / "register.hearts-keys.sql",
        "INSERT INTO developer_keys (id, owner, digest, created_at, expires_at) VALUES\n"
        + values
        + "\nON CONFLICT (id) DO NOTHING;\n",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Git 저장소 밖에 만들 새 폴더")
    parser.add_argument("owners", nargs="+", help="개발자별 고유 식별자")
    args = parser.parse_args()
    try:
        prepare(args.directory, args.owners)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"{len(args.owners)}명분 준비 완료. 서버에 등록하기 전까지 키는 비활성 상태입니다.")
