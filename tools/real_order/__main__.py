"""본인의 PC에서 실제 주문 시험 서버를 켠다. 허용한 자료와 유료 호출만 연결한다."""

import argparse
import os
import secrets
import signal
import tempfile
from functools import partial
from getpass import getpass
from pathlib import Path

import uvicorn

# 외부 요청의 주소와 로그, TLS 검사를 바꾸거나 기록을 다른 곳에 보내는 설정
_OVERRIDES = ("OPENAI_", "LANGCHAIN_", "LANGSMITH_", "HEARTS_")
_TLS_OVERRIDES = {"SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR"}


def _take_secrets() -> tuple[str, str]:
    """비밀값을 환경에서 꺼내 브라우저와 다른 하위 프로세스가 물려받지 않게 한다."""
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    email = os.environ.get("HEARTS_REAL_GOOGLE_EMAIL", "").strip()
    for name in tuple(os.environ):
        if name.startswith(_OVERRIDES) or name in _TLS_OVERRIDES:
            del os.environ[name]
    return key, email


def _is_private(directory: Path) -> bool:
    info = directory.stat()
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


def _serve(args: argparse.Namespace, key: str, google) -> None:
    # 환경을 정리한 뒤에 불러온다. openai는 import할 때 로그 설정을 읽는다.
    from .service import HOST, PORT, create_app

    orders = voice = shopping = decisions = None
    if args.allow_naver_cart:
        from .shopping import NaverShopping

        shopping = NaverShopping(api_key=key)
    else:
        from .decision import Decisions

        decisions = Decisions(api_key=key if args.allow_model else None)
    if args.naver:
        from .naver import NaverOrders

        orders = NaverOrders()
    if args.allow_voice:
        from .voice import converse

        voice = partial(converse, api_key=key)
    token = secrets.token_urlsafe(18)
    app = create_app(
        token=token,
        orders=orders,
        google=google,
        decisions=decisions,
        voice=voice,
        shopping=shopping,
    )
    # 0600으로 만들고 서버가 끝나면 지운다. 코드는 출력하지 않는다.
    with tempfile.NamedTemporaryFile(mode="w", dir=args.state, prefix="pair-") as file:
        file.write(token)
        file.flush()
        print(file.name, flush=True)
        uvicorn.run(
            app,
            host=HOST,
            port=PORT,
            proxy_headers=False,
            server_header=False,
            access_log=False,
            log_level="warning",
            workers=1,
            ws="none",
            lifespan="on",
            timeout_graceful_shutdown=2,
        )


def _stop(number, frame):
    raise KeyboardInterrupt


def _hang_up(number, frame):
    # uvicorn은 SIGHUP을 처리하지 않는다. 터미널을 닫아도 브라우저를 정리하도록 SIGTERM으로 바꾼다.
    signal.raise_signal(signal.SIGTERM)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--state", type=Path, required=True, help="연결 코드를 잠시 둘 본인 전용 디렉터리"
    )
    parser.add_argument(
        "--google-uid", type=int, help="Aside에 로그인한 Google 계정의 순서. 첫 계정은 0"
    )
    parser.add_argument("--naver", action="store_true", help="네이버 주문 조회를 허용")
    parser.add_argument(
        "--allow-naver-cart",
        action="store_true",
        help="--allow-model과 함께 네이버쇼핑의 빈 장바구니에 상품 한 개만 담도록 허용",
    )
    parser.add_argument("--allow-model", action="store_true", help="도구 선택에 유료 모델을 사용")
    parser.add_argument("--allow-voice", action="store_true", help="승인 후 유료 AI 통화를 허용")
    args = parser.parse_args()
    key, email = _take_secrets()
    if args.allow_naver_cart:
        if args.naver or args.google_uid is not None or args.allow_voice or not args.allow_model:
            parser.error("--allow-naver-cart는 --state와 --allow-model만 함께 지정해 주세요.")
    elif args.google_uid is None and not args.naver:
        parser.error("--google-uid, --naver, --allow-naver-cart 중 하나 이상을 지정해 주세요.")
    if (args.allow_model or args.allow_voice) and not key:
        parser.error("--allow-model과 --allow-voice에는 OPENAI_API_KEY가 필요해요.")

    os.umask(0o077)
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _is_private(args.state):
        parser.error(
            "--state는 본인만 접근할 수 있는 디렉터리여야 해요. chmod 700으로 바꿔 주세요."
        )

    google = None
    if args.google_uid is not None:
        from .google import GoogleSources

        try:
            google = GoogleSources(args.google_uid, email or getpass("조회할 Google 이메일: "))
        except ValueError as error:
            parser.error(str(error))

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _hang_up)
    _serve(args, key, google)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
