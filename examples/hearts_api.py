"""공용 개발 서버용 Python 클라이언트. 저장소 루트에서 python -m examples.hearts_api."""

import argparse
import json
import sys
from collections.abc import Iterator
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


def run_events(response: httpx.Response) -> Iterator[tuple[str, dict]]:
    """원본 SSE는 그대로 출력하고 빈 줄로 끝난 결과와 입력 요청만 해석한다."""
    event = ""
    data = []
    for line in response.iter_lines():
        print(line, flush=True)
        if not line:
            if event in {"result", "clarification", "approval"}:
                payload = json.loads("\n".join(data))
                if not isinstance(payload, dict):
                    raise ValueError("이벤트 형식 오류")
                yield event, payload
            event = ""
            data.clear()
            continue
        field, _, value = line.partition(":")
        if field == "event":
            event = value.removeprefix(" ")
        elif field == "data":
            data.append(value.removeprefix(" "))


def follow_run(client: httpx.Client, run_id: str) -> int:
    path = f"/api/runs/{run_id}"
    try:
        with client.stream("GET", f"{path}/events") as response:
            response.raise_for_status()
            for event, payload in run_events(response):
                if event == "result":
                    status = payload.get("status")
                    if status == "completed":
                        return 0
                    if status in ("failed", "partial_failed", "cancelled"):
                        print(f"실행 종료 ({status}) · GET {path}", file=sys.stderr)
                        return 1
                    raise ValueError("알 수 없는 실행 상태")

                if event == "clarification":
                    action, field, fields = "answer", "question_id", "option_id 또는 text 중 하나"
                else:
                    action, field, fields = "decision", "approval_id", "approve (true 또는 false)"
                if not isinstance(payload.get(field), str) or not payload[field]:
                    raise ValueError("입력 요청 ID 누락")
                print(
                    f"입력 대기 · GET {path}에서 내용을 먼저 확인하세요.\n"
                    f"POST {path}/{action}에 {field}={payload[field]} 및 {fields}를 보내세요.",
                    file=sys.stderr,
                )
                return 3
        reason = "최종 결과 전에 이벤트 스트림이 종료됐습니다."
    except httpx.HTTPStatusError as error:
        print(f"이벤트 구독 실패 (HTTP {error.response.status_code}) · GET {path}", file=sys.stderr)
        return 1
    except httpx.RequestError:
        reason = "이벤트 스트림 연결이 끊겼습니다."
    except ValueError:
        reason = "이벤트 내용을 확인할 수 없습니다."
    print(f"{reason} GET {path}에서 기존 실행을 확인하세요.", file=sys.stderr)
    return 4


def main() -> int:
    parser = argparse.ArgumentParser(description="공용 서버 인증 확인 또는 Agent 실행")
    parser.add_argument("message", nargs="?", help="생략하면 GET /api/config만 호출")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--mock", action="store_true", help="오프라인 Mock 사용")
    options.add_argument(
        "--phone-draft",
        action="store_true",
        help="이번 요청에 전화 초안 허용. 발신은 별도 승인 필요",
    )
    args = parser.parse_args()
    if args.phone_draft and not args.message:
        parser.error("--phone-draft 사용 시 요청 내용을 입력하세요.")
    try:
        with hearts_client() as client:
            if args.message is None:
                client.get("/api/config").raise_for_status()
                print("공용 서버 API 인증 성공")
                return 0
            body = {"message": args.message}
            if args.mock:
                body["mode"] = "mock"
            if args.phone_draft:
                body["allow_phone_draft"] = True
            run = client.post("/api/runs", json=body).raise_for_status().json()
            run_id = run.get("run_id") if isinstance(run, dict) else None
            if not isinstance(run_id, str) or not run_id:
                raise ValueError("서버 응답에서 실행 ID를 확인할 수 없습니다.")
            return follow_run(client, run_id)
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
