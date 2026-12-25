import os

from fastapi import FastAPI

from app.core.server_logging import protect_server_logs


async def health() -> dict[str, str]:
    """API 프로세스가 요청에 응답하는지 확인한다."""
    return {"status": "ok"}


def create_app() -> FastAPI:
    protect_server_logs()
    app = FastAPI(title="Hearts")
    # Docker 상태 검사는 Playground와 무관하게 같은 경로를 사용한다.
    app.get("/health")(health)
    mode = os.getenv("PLAYGROUND_MODE", "off")
    if mode == "shared":
        from app.playground import install_playground

        install_playground(app, shared=True)
    elif mode != "off":
        raise RuntimeError("PLAYGROUND_MODE는 off 또는 shared로 설정하세요.")
    return app


app = create_app()
