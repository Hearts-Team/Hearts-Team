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
