"""실제 공용 앱과 일회용 PostgreSQL을 로컬 휴대폰 시험에 연결한다."""

import argparse
import os
import secrets
import signal
import tempfile
from io import StringIO
from pathlib import Path

import uvicorn
from alembic import command
from alembic.config import Config

from tools.memory_lab import db

from .proxy import HOST, PhoneProxy


def _migrate(state: Path) -> None:
    # 시험용 역할에는 public 스키마 생성 권한이 없다. Compose 안의 관리자만 DDL을 실행한다.
    script = StringIO()
    command.upgrade(Config(str(db.ROOT / "alembic.ini"), output_buffer=script), "head", sql=True)
    db._admin(
        db._load(state),
        f"""\\connect {db.DATABASE}
        {script.getvalue()}
        GRANT USAGE ON SCHEMA public TO {db.ROLE};
        GRANT SELECT, INSERT, UPDATE ON public.developer_keys TO {db.ROLE};
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            public.proactivity_devices, public.proactivity_proposals, public.proactivity_pushes,
            public.proactivity_receipts, public.proactivity_device_acceptance,
            public.proactivity_device_claims TO {db.ROLE};
        """,
    )


def _serve(
    url: str,
    directory: Path,
    port: int,
    scripted: bool,
    key: str,
    budget: str,
    mobile_detail: bool,
    trace: str | None,
    compare_guide: str | None,
    android_7a: bool = False,
    live_voice: bool = False,
) -> None:
    from app.core import gateway
    from app.core.database import key_database
    from app.core.developer_keys import issue
    from app.integration import google_login
    from app.main import create_app

    from .fakes import CLIENT_ID, OWNER, Google, ScriptedModel, install_transports

    google = Google()
    secret = secrets.token_hex(32)
    os.environ.update(
        PLAYGROUND_MODE="shared",
        PLAYGROUND_HOST=HOST,
        PLAYGROUND_PROXY_KEY=secret,
        RUNTIME_DATABASE_URL=url,
        DEVELOPER_KEYS_DATABASE_URL=url.replace("postgresql://", "postgresql+psycopg://", 1),
        HEARTS_MEMORY="1",
        HEARTS_MAIN_MODEL="auto",
        HEARTS_GOOGLE_CLIENT_IDS=CLIENT_ID,
        HEARTS_GOOGLE_LOGIN_ALLOW=f"{google.email}={OWNER}",
        KAT_API_KEY=secrets.token_urlsafe(32),
        KAT_RESULT_URL="https://kat.invalid/kat/result",
        KAT_RESULT_SECRET=secrets.token_urlsafe(32),
        # 공용 설정은 키가 있어야 앱에 모델을 표시한다. 시험 모드는 SDK를 만들지 않는다.
        OPENAI_API_KEY="scripted" if scripted else key,
    )
    google_login.google_signing_key = google.signing_key
    if scripted:
        gateway.build = lambda role, routes=None: ScriptedModel()
    else:
        os.environ.update(
            HEARTS_LLM_DAILY_USD=budget,
            HEARTS_LLM_BUDGET_PATH=str(directory.resolve() / "phone-lab-budget.sqlite"),
        )
    if android_7a:
        from app.playground import scope_for

        os.environ["HEARTS_ANDROID_7A_USER_ID"] = str(scope_for("api", OWNER).user_id)
    if live_voice:
        from fastapi import FastAPI

        from app.main import health
        from app.playground import install_playground
        from app.runtime import live_voice as voice

        # Register before the static mount. The normal shared API never serves this trial.
        app = FastAPI(title="Hearts")
        app.get("/health")(health)
        voice.install(app, directory)
        install_playground(app, shared=True)
    else:
        app = create_app()
    install_transports(app, google, live_model=not scripted)
    if mobile_detail:
        from .mobile_detail import DetailTrial

        DetailTrial(source="openai").install(app)
    if trace is not None:
        from .mobile_trace import Trace

        words = [word.strip() for word in trace.split(",") if word.strip()]
        Trace(words, compare_guide).install(app)
    proxy = PhoneProxy(app, secret, google.id_token, google.calendar_token)
    if live_voice:
        proxy.exact.add(voice.PATH)
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix="api-key-") as file:
        os.fchmod(file.fileno(), 0o600)
        engine = key_database()
        try:
            file.write(issue(engine, OWNER).api_key)
            file.flush()
        finally:
            engine.dispose()
        print(file.name, flush=True)
        uvicorn.run(
            proxy,
            host="127.0.0.1",
            port=port,
            proxy_headers=False,
            access_log=False,
            log_level="warning",
            workers=1,
            ws="none",
            lifespan="on",
            # nginx의 기본값과 같다. 더 짧으면 앱이 쉬던 연결로 보낸 POST가 공용 서버와 달리 실패한다.
            timeout_keep_alive=75,
            timeout_graceful_shutdown=2,
        )


def _stop(number, frame):
    raise KeyboardInterrupt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["up"])
    parser.add_argument("--state", type=Path)
    parser.add_argument("--port", type=int, default=18081)
    parser.add_argument(
        "--android-7a", action="store_true", help="시험 계정의 Android 일반 채팅에 7a 큐 사용"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scripted", action="store_true")
    mode.add_argument(
        "--live-voice", action="store_true", help="Android QA 전용 GPT-Live 유료 음성 대화"
    )
    mode.add_argument(
        "--mobile-detail", action="store_true", help="Android 테스트 가게의 상세 보기 한 번만 허용"
    )
    mode.add_argument(
        "--trace",
        metavar="WORDS",
        help="앱 탐색의 관찰, 전송, 선택과 결과를 출력. 화면에서는 쉼표로 나눈 낱말의 위치만 표시",
    )
    parser.add_argument(
        "--compare-guide",
        metavar="ID",
        help="--trace에서 실행마다 이 앱 안내를 빼고(A) 넣기(B)를 번갈아 비교",
    )
    parser.add_argument(
        "--budget-usd",
        help="한국 날짜별 모델 비용 상한(USD), 기본 0.70, --mobile-detail은 0.10 고정",
    )
    args = parser.parse_args()
    key = os.environ.pop("OPENAI_API_KEY", "").strip()
    if args.compare_guide and args.trace is None:
        parser.error("--compare-guide는 --trace와 함께 사용합니다.")
    if args.live_voice:
        if args.state is None:
            parser.error("--live-voice에는 하루 사용 시간을 보존할 --state가 필요합니다.")
        if args.budget_usd not in (None, "0"):
            parser.error("--live-voice에서는 실행 모델을 사용하지 않습니다.")
        args.budget_usd = "0"
    elif args.mobile_detail:
        if args.state is None:
            parser.error("--mobile-detail에는 예산을 보존할 --state가 필요합니다.")
        if args.budget_usd not in (None, "0.10"):
            parser.error("--mobile-detail의 일일 예산은 0.10달러입니다.")
        args.budget_usd = "0.10"
    elif args.budget_usd is None:
        args.budget_usd = "0.70"
    if not args.scripted and not key:
        parser.error("OPENAI_API_KEY를 설정하거나 --scripted로 실행해 주세요.")
    if not 1 <= args.port <= 65535:
        parser.error("--port는 1~65535 사이로 지정해 주세요.")
    # 다른 서버의 DB, 도구, 푸시, 추적 설정을 시험에 쓰지 않는다.
    for name in tuple(os.environ):
        if name.startswith(
            (
                "PLAYGROUND_",
                "DEVELOPER_KEYS_",
                "HEARTS_",
                "KAT_",
                "BEDROCK_",
                "LANGCHAIN_",
                "LANGSMITH_",
                "PUBLIC_DATA_",
            )
        ) or name in {
            "RUNTIME_DATABASE_URL",
            "MIGRATION_DATABASE_URL",
            "TAVILY_API_KEY",
            "EXA_API_KEY",
            "ELEVENLABS_API_KEY",
        }:
            del os.environ[name]
    if args.state:
        args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 사용자가 지정한 디렉터리 자체나 그 안의 기존 시험 DB는 지우지 않는다.
    state = Path(tempfile.mkdtemp(dir=args.state, prefix="hearts-phone-"))
    for number in db.STOP_SIGNALS:
        signal.signal(number, _stop)
    try:
        url = db._start_disposable(state)
        _migrate(state)
        # 첨부 원본도 시험용 DB와 함께 지운다.
        with tempfile.TemporaryDirectory(dir=state, prefix="files-") as files:
            os.environ["HEARTS_FILES_DIR"] = str(Path(files).resolve())
            _serve(
                url,
                args.state or state,
                args.port,
                args.scripted,
                key,
                args.budget_usd,
                args.mobile_detail,
                args.trace,
                args.compare_guide,
                android_7a=args.android_7a,
                live_voice=args.live_voice,
            )
    finally:
        for number in db.STOP_SIGNALS:
            signal.signal(number, signal.SIG_IGN)
        os.environ.pop("OPENAI_API_KEY", None)
        db._remove_all([state])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except db.LabError as error:
        raise SystemExit(str(error)) from None
