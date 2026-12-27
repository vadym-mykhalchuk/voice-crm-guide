import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main

HOME = {"origin": "http://testserver"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "limits", main.Limits())
    monkeypatch.setenv("DEEPGRAM_API_KEY", "secret-for-the-test")
    return TestClient(main.app)


def test_page_does_not_contain_the_key(client):
    page = client.get("/")
    assert page.status_code == 200 and "secret-for-the-test" not in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


@pytest.mark.parametrize("headers", [{}, {"origin": "https://evil.example"}])
def test_other_sites_cannot_start_a_conversation(client, headers):
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws", headers=headers):
        pass


def test_a_full_demo_says_so(client):
    main.limits.active = main.AT_ONCE
    with client.websocket_connect("/ws", headers=HOME) as socket:
        assert "try again" in socket.receive_json()["text"]


def test_a_missing_key_is_reported_without_details(client, monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY")
    with client.websocket_connect("/ws", headers=HOME) as socket:
        assert socket.receive_json() == {"type": "end", "text": "The voice service is not set up on this server."}
    assert main.limits.active == 0


def test_minutes_add_up_and_start_again_the_next_day():
    now = [86400.0 * 100]
    limits = main.Limits(clock=lambda: now[0])
    for _ in range(12):
        assert limits.refusal() is None
        with limits.session():
            now[0] += main.SESSION_SECONDS
    assert "tomorrow" in limits.refusal()
    now[0] += 86400
    assert limits.refusal() is None


def test_a_failed_conversation_frees_its_place():
    limits = main.Limits()
    with pytest.raises(RuntimeError), limits.session():
        raise RuntimeError
    assert limits.active == 0
