import json
import sys

import httpx
import pytest

from examples import hearts_api


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    monkeypatch.delenv("HEARTS_API_KEY", raising=False)
    monkeypatch.setattr(hearts_api, "ENV_FILE", path)
    return path


def test_auto_header_on_all_requests(env_file, monkeypatch):
    key = "hearts_dev_" + "a" * 43
    env_file.write_text(f'OTHER_KEY=unused\nHEARTS_API_KEY="{key}" # local\n')
    sent = []

    def send(self, request):
        sent.append(request.headers.get_list("X-API-Key"))
        return httpx.Response(200, content=b"ok")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with hearts_api.hearts_client() as client:
        client.get("/api/config")
        client.post("/api/runs", json={"message": "test", "mode": "mock"})
        client.get("/api/runs/123")
        with client.stream("GET", "/api/runs/123/events") as response:
            assert response.read() == b"ok"
        client.post("/api/runs/123/cancel")
        for url in ("https://example.org/api/runs", "http://15.165.133.77/api/config", "/login"):
            with pytest.raises(ValueError):
                client.get(url)
    assert sent == [[key]] * 5


def test_missing_or_invalid_key_fails_before_request(env_file, monkeypatch):
    with pytest.raises(ValueError, match="HEARTS_API_KEY"):
        hearts_api.hearts_client()
    env_file.write_text("HEARTS_API_KEY=invalid-test-value")
    with pytest.raises(ValueError) as error:
        hearts_api.hearts_client()
    assert "invalid-test-value" not in str(error.value)
    monkeypatch.setenv("HEARTS_API_KEY", "hearts_dev_" + "b" * 43)
    with hearts_api.hearts_client():
        pass


@pytest.fixture
def run_cli(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["hearts_api", "--mock", "일정 알려줘"])

    def run(stream):
        def handle(request):
            if request.method == "POST":
                assert request.url.path == "/api/runs"
                assert json.loads(request.content)["mode"] == "mock"
                return httpx.Response(202, json={"run_id": "r1"})
            assert request.url.path == "/api/runs/r1/events"
            if isinstance(stream, httpx.ReadError):
                raise stream
            if isinstance(stream, httpx.Response):
                return stream
            return httpx.Response(200, text=stream)

        client = httpx.Client(
            base_url="https://example.invalid", transport=httpx.MockTransport(handle)
        )
        monkeypatch.setattr(hearts_api, "hearts_client", lambda: client)
        return hearts_api.main()

    return run


@pytest.mark.parametrize(
    "status, code", [("completed", 0), ("failed", 1), ("partial_failed", 1), ("cancelled", 1)]
)
def test_cli_exit_follows_final_result(run_cli, capsys, status, code):
    stream = ': keep-alive\n\nid: 1\ndata: {"event_type":"task_completed"}\n\n'
    stream += f'event: result\ndata: {{\ndata: "status":"{status}"}}\n\n'
    assert run_cli(stream) == code
    captured = capsys.readouterr()
    assert captured.out == stream
    assert (status in captured.err) == (code != 0)


@pytest.mark.parametrize(
    "event, field, route, inputs",
    [
        ("clarification", "question_id", "answer", ["option_id", "text"]),
        ("approval", "approval_id", "decision", ["approve"]),
    ],
)
def test_cli_stops_on_wait_without_submitting(run_cli, capsys, event, field, route, inputs):
    payload = json.dumps({"run_id": "r1", field: "id1"})
    assert run_cli(f"id: 2\nevent: {event}\ndata: {payload}\n\n") == 3
    message = capsys.readouterr().err
    assert "GET /api/runs/r1" in message
    assert f"POST /api/runs/r1/{route}" in message
    assert f"{field}=id1" in message
    assert all(name in message for name in inputs)


@pytest.mark.parametrize(
    "stream",
    [
        'data: {"event_type":"task_completed"}\n\n',
        'event: result\ndata: {"status":"completed"}\n',
        "event: result\ndata: invalid\n\n",
        httpx.ReadError("disconnected"),
    ],
)
def test_cli_incomplete_stream_points_to_existing_run(run_cli, capsys, stream):
    assert run_cli(stream) == 4
    assert "GET /api/runs/r1" in capsys.readouterr().err


def test_cli_subscription_failure_keeps_run_id(run_cli, capsys):
    assert run_cli(httpx.Response(503)) == 1
    message = capsys.readouterr().err
    assert "HTTP 503" in message and "GET /api/runs/r1" in message
