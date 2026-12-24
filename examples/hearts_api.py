"""공용 개발 서버용 Python 클라이언트. 저장소 루트에서 python -m examples.hearts_api."""

import argparse
import sys
from pathlib import Path

import httpx

from .hearts_key import read_api_key

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
SERVER = httpx.URL("https://15.165.133.77")


def hearts_client() -> httpx.Client:
    """공용 서버의 /api/ 요청에만 개인 키를 붙인다."""
    key = read_api_key(ENV_FILE)

    def authenticate(request: httpx.Request) -> None:
        # 절대 URL이나 리다이렉트로 목적지가 바뀌어도 키를 전달하지 않는다.
        url = request.url
        if url.netloc != SERVER.netloc or url.scheme != "https" or not url.path.startswith("/api/"):
            raise ValueError("Hearts 공용 서버의 /api/ 경로만 호출할 수 있습니다.")
        request.headers["X-API-Key"] = key

    return httpx.Client(
        base_url=SERVER,
        event_hooks={"request": [authenticate]},
        follow_redirects=False,
        timeout=httpx.Timeout(185, connect=10),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="공용 서버 인증 확인 또는 Agent 실행")
    parser.add_argument("message", nargs="?", help="생략하면 GET /api/config만 호출")
    parser.add_argument("--mock", action="store_true", help="오프라인 Mock 사용")
    args = parser.parse_args()
    try:
        with hearts_client() as client:
            if args.message is None:
                client.get("/api/config").raise_for_status()
                print("공용 서버 API 인증 성공")
                return 0
            body = {"message": args.message}
            if args.mock:
                body["mode"] = "mock"
            run = client.post("/api/runs", json=body).raise_for_status().json()
            with client.stream("GET", f"/api/runs/{run['run_id']}/events") as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    print(line, flush=True)
        return 0
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        print(f"공용 서버 요청 실패 (HTTP {status})", file=sys.stderr)
    except httpx.RequestError:
        print("공용 서버 연결을 확인해 주세요.", file=sys.stderr)
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
