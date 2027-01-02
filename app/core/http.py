"""프록시를 쓰지 않는 외부 API용 HTTP/1.1 전송 계층."""

import os
from threading import local

import httpx

_tls = local()


def direct_transport() -> httpx.AsyncHTTPTransport:
    # 키 로그 파일을 지정한 동안에는 HTTPX가 매번 현재 설정을 읽게 한다.
    if os.getenv("SSLKEYLOGFILE"):
        return httpx.AsyncHTTPTransport(trust_env=False)
    # httpcore가 연결마다 프로토콜을 설정하므로 스레드와 HTTP 버전을 섞지 않는다.
    context = getattr(_tls, "context", None)
    if context is None:
        _tls.context = context = httpx.create_ssl_context(trust_env=False)
    return httpx.AsyncHTTPTransport(verify=context, trust_env=False)
