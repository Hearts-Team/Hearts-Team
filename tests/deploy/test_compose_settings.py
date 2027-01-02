"""앱이 읽는 설정이 서버 컨테이너까지 전달되는지 확인한다.

Compose는 적어 둔 변수만 넘긴다. 빠지면 .env에 적은 값이 경고 없이 무시되고 기능이 꺼진다.
"""

import ast
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SETTING = re.compile(
    r"(?:HEARTS|KAT|PLAYGROUND|DEVELOPER_KEYS|PUBLIC_DATA|RUNTIME)_[A-Z0-9]+(?:_[A-Z0-9]+)*"
)
# API 컨테이너에 일부러 넘기지 않는 이름. 새 설정은 docker-compose.yml에 적는 것이 기본이다.
NOT_PASSED = {
    "API_PORT": "Compose가 포트를 열 때만 쓴다",
    "AWS_PROFILE": "EC2는 인스턴스 역할을 쓴다",
    "BROWSER_PROFILE_ORIGIN": "브라우저 워커만 읽는다",
    "HEARTS_API_KEY": "PC의 시험 도구가 쓴다",
    "HEARTS_BOOKING_PARTNER_FILE": "docker-compose.booking.yml이 넘긴다",
    "HEARTS_IPHONE_USE": "별도의 개발 환경에서만 켠다",
    "HEARTS_PUSH_CREDENTIALS_DIR": "Compose가 폴더를 연결할 때만 쓴다",
    "HEARTS_RELEASE": "Dockerfile이 이미지에 넣는다",
    "HEARTS_RUNTIME_DIR": "한 호스트에서 따로 기동하는 원 실행부·API·배정기만 소켓을 공유한다",
    "HEARTS_RUNTIME_ROLE": "기본 API 컨테이너는 단일 서버로 유지하고 분리 시험에서만 지정한다",
    "KAKAO_REST_API_KEY": "팀이 정할 때까지 주변 장소 찾기를 꺼 둔다",
    "POSTGRES_PASSWORD": "DB 컨테이너만 받는다",
    "POSTGRES_PORT": "Compose가 포트를 열 때만 쓴다",
    "PREVIEW_DIGEST": "따로 띄우는 미리보기 API만 읽는다",
    "PREVIEW_EXPIRES": "따로 띄우는 미리보기 API만 읽는다",
    "SSLKEYLOGFILE": "PC에서 TLS를 진단할 때만 쓴다",
}
# .env와 관계없이 컨테이너 안에서 늘 같은 값.
FIXED = {"HEARTS_LLM_BUDGET_PATH", "PREVIEW_SOCKET_DIR", "UVICORN_ACCESS_LOG"}


def names_read(source: str) -> set[str]:
    """환경 변수를 직접 읽는 이름과, 상수로 모아 둔 설정 이름."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and node.args:
            read = ast.unparse(node.func) in ("os.getenv", "os.environ.get")
            key = node.args[0] if read else None
        elif isinstance(node, ast.Subscript):
            key = node.slice if ast.unparse(node.value) == "os.environ" else None
        else:
            key = node if isinstance(node, ast.Constant) else None
            if key and not (isinstance(key.value, str) and SETTING.fullmatch(key.value)):
                key = None
        if isinstance(key, ast.Constant):
            names.add(key.value)
    return names


def test_server_container_receives_every_setting():
    names = set().union(
        *(names_read(p.read_text(encoding="utf-8")) for p in (ROOT / "app").rglob("*.py"))
    )
    # 이름을 조립해 읽는 설정(APNs 등)은 .env.example에서 찾는다.
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    names |= set(re.findall(r"(?m)^(?:# ?)?([A-Z][A-Z0-9_]+)=", example))

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    passed = compose["services"]["api"]["environment"]
    # 예외 목록도 실제와 같아야 한다. 넘기기 시작했거나 사라진 이름은 목록에서 지운다.
    assert names - passed.keys() == NOT_PASSED.keys()

    # 값을 비워 둔 이름은 Compose가 .env의 같은 이름을 그대로 넘긴다.
    ignores_env = {
        name
        for name, value in passed.items()
        if value is not None and not re.fullmatch(rf"\$\{{{name}(?::?-[^${{}}]*)?\}}", value)
    }
    assert ignores_env == FIXED
