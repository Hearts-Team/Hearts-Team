"""외부 서비스 접근 동의와 토큰 관리.

지금은 개발자 컴퓨터에서 테스트 계정으로 Google에 로그인하는 흐름만 있다.
서버에서 사용자별 토큰을 암호화해 보관하는 저장소는 connections.py에 있다.

    uv run --locked python -m app.integration.oauth login

비밀값(클라이언트 비밀, 토큰)은 화면, 로그, 예외 메시지에 넣지 않는다.
"""

import base64
import hashlib
import json
import os
import secrets
import time
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

# 제목, 보낸 사람 같은 머리글만 읽는다. 본문은 Google이 주지 않는다.
GMAIL_METADATA = "https://www.googleapis.com/auth/gmail.metadata"

SECRETS = Path("secrets")
CLIENT_FILE = SECRETS / "google_oauth_client.json"
TOKEN_FILE = SECRETS / "gmail_token.json"

LOGIN_TIMEOUT = 300
# 연결만 열고 요청을 보내지 않는 경우에도 기다림이 끝나게 한다.
REQUEST_TIMEOUT = 5
# 만료 직전에 쓰다가 거절당하지 않도록 조금 일찍 갱신한다.
EXPIRY_MARGIN = 60


class OAuthError(Exception):
    """응답 본문과 비밀값을 담지 않는 오류. 무슨 일이 실패했는지만 알린다."""


class GrantRejected(OAuthError):
    """코드나 갱신 토큰이 만료됐거나 사용자가 권한을 철회했다. 다시 동의받아야 한다."""


@dataclass(frozen=True)
class Client:
    """Google Cloud에서 받은 앱 신분증. iOS 앱에는 비밀값이 없다."""

    client_id: str
    client_secret: str = field(repr=False)
    auth_uri: str
    token_uri: str

    @classmethod
    def load(cls, path: Path = CLIENT_FILE) -> "Client":
        try:
            data = json.loads(path.read_text())["installed"]
            return cls(
                client_id=data["client_id"],
                client_secret=data["client_secret"],
                auth_uri=data["auth_uri"],
                token_uri=data["token_uri"],
            )
        except FileNotFoundError:
            raise OAuthError(f"클라이언트 파일이 없습니다: {path}") from None
        except (KeyError, ValueError):
            raise OAuthError("데스크톱 앱 클라이언트 파일이 아닙니다.") from None


def _write_private(path: Path, data: dict) -> None:
    """나만 읽을 수 있는 파일로 저장한다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as file:
        json.dump(data, file)
    os.chmod(path, 0o600)


def _pkce() -> tuple[str, str]:
    """로그인 중간에 코드를 가로채도 쓸 수 없게 하는 일회용 값(PKCE)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _wait_for_code(server: HTTPServer, state: str, timeout: float) -> str:
    """브라우저가 돌아올 때까지 기다렸다가 승인 코드를 받는다."""
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT

        def do_GET(self):
            query = parse_qs(urlparse(self.path).query)
            if "code" not in query and "error" not in query:
                # 파비콘 요청 같은 다른 요청은 로그인 결과로 보지 않는다.
                self.send_response(404)
                self.end_headers()
                return
            if query.get("state", [""])[0] != state:
                result["error"] = "state"
            elif "error" in query:
                result["error"] = query["error"][0]
            else:
                result["code"] = query["code"][0]
            message = "로그인이 끝났습니다. 이 창을 닫아도 됩니다."
            if "error" in result:
                message = "로그인하지 못했습니다. 터미널을 확인하세요."
            body = f"<meta charset='utf-8'><p>{message}</p>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            # 기본 로그는 주소에 담긴 승인 코드를 출력한다.
            pass

    server.RequestHandlerClass = Handler
    server.timeout = 1
    deadline = time.monotonic() + timeout
    while not result and time.monotonic() < deadline:
        server.handle_request()
    if "code" in result:
        return result["code"]
    if result.get("error") == "state":
        raise OAuthError("다른 로그인 요청의 응답입니다. 다시 시도하세요.")
    if "error" in result:
        raise OAuthError(f"Google이 로그인을 거절했습니다: {result['error']}")
    raise OAuthError("로그인 시간이 지났습니다. 다시 시도하세요.")


def _error(response: httpx.Response) -> str | None:
    try:
        return response.json().get("error")
    except (ValueError, AttributeError):
        return None


def _exchange(client: Client, data: dict[str, str], http: httpx.Client) -> dict:
    payload = {"client_id": client.client_id} | data
    if client.client_secret:
        payload["client_secret"] = client.client_secret
    try:
        response = http.post(client.token_uri, data=payload)
    except httpx.HTTPError:
        raise OAuthError("Google 토큰 서버에 연결하지 못했습니다.") from None
    if response.status_code == 400 and _error(response) == "invalid_grant":
        raise GrantRejected("Google 권한이 만료되었거나 철회되었습니다.")
    if response.status_code != 200:
        # 본문에 요청 정보가 섞일 수 있어 상태 코드만 알린다.
        raise OAuthError(f"토큰을 받지 못했습니다 (HTTP {response.status_code}).")
    return response.json()


def login(
    scopes: tuple[str, ...] = (GMAIL_METADATA,),
    client_file: Path = CLIENT_FILE,
    token_file: Path = TOKEN_FILE,
    timeout: float = LOGIN_TIMEOUT,
) -> None:
    """브라우저로 로그인하고 갱신 토큰(refresh token)을 token_file에 저장한다."""
    client = Client.load(client_file)
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(16)
    # 포트 0은 운영체제가 비어 있는 포트를 고르게 한다.
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    url = (
        client.auth_uri
        + "?"
        + urlencode(
            {
                "client_id": client.client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(scopes),
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                # 갱신 토큰을 받으려면 offline과 consent가 필요하다.
                "access_type": "offline",
                "prompt": "consent",
            }
        )
    )
    print("브라우저에서 아래 주소를 열고 테스트 계정으로 로그인하세요.\n")
    print(url + "\n")
    webbrowser.open(url)
    try:
        code = _wait_for_code(server, state, timeout)
    finally:
        server.server_close()

    with httpx.Client(timeout=30) as http:
        token = _exchange(
            client,
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
            },
            http,
        )
    if "refresh_token" not in token:
        raise OAuthError("갱신 토큰을 받지 못했습니다. 다시 로그인하세요.")
    granted = token.get("scope", "").split()
    missing = [scope for scope in scopes if scope not in granted]
    if missing:
        raise OAuthError("요청한 권한을 모두 받지 못했습니다. 동의 화면에서 체크했는지 확인하세요.")
    _write_private(
        token_file,
        {"refresh_token": token["refresh_token"], "scope": token["scope"]},
    )
    print(f"로그인했습니다. 토큰을 {token_file}에 저장했습니다 (나만 읽기 가능).")


class GoogleToken:
    """저장된 갱신 토큰으로 짧게 쓰는 접근 토큰(access token)을 받아 둔다.

    접근 토큰은 메모리에만 두고 파일에 쓰지 않는다.
    """

    def __init__(
        self,
        client: Client,
        refresh_token: str,
        http: httpx.Client | None = None,
        now=time.monotonic,
    ):
        self._client = client
        self._refresh_token = refresh_token
        self._http = http or httpx.Client(timeout=30)
        self._now = now
        self._access_token: str | None = None
        self._expires_at = 0.0

    def __repr__(self) -> str:
        return "GoogleToken(...)"

    @classmethod
    def load(cls, client_file: Path = CLIENT_FILE, token_file: Path = TOKEN_FILE) -> "GoogleToken":
        try:
            refresh_token = json.loads(token_file.read_text())["refresh_token"]
        except FileNotFoundError:
            raise OAuthError(
                "토큰 파일이 없습니다. 먼저 python -m app.integration.oauth login을 실행하세요."
            ) from None
        except (KeyError, ValueError):
            raise OAuthError("토큰 파일 형식이 올바르지 않습니다. 다시 로그인하세요.") from None
        return cls(Client.load(client_file), refresh_token)

    def __call__(self) -> str:
        if self._access_token is None or self._now() >= self._expires_at:
            token = _exchange(
                self._client,
                {"grant_type": "refresh_token", "refresh_token": self._refresh_token},
                self._http,
            )
            self._access_token = token["access_token"]
            self._expires_at = self._now() + int(token.get("expires_in", 0)) - EXPIRY_MARGIN
        return self._access_token


if __name__ == "__main__":
    import sys

    if sys.argv[1:] != ["login"]:
        sys.exit("사용법: python -m app.integration.oauth login")
    try:
        login()
    except OAuthError as error:
        sys.exit(str(error))
