"""Offline tests for Google Account OAuth login, native Google Gemini provider, CLI, connections, and server."""
from __future__ import annotations

import base64
import io
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from freehand import cli, connections, server, session
from freehand.runtime import agent, auth, providers


def _fake_id_token(sub: str, email: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub, "email": email}).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def test_google_login_refresh_and_logout(monkeypatch, tmp_path):
    store = auth.Store(tmp_path)
    token_calls: list[tuple[str, dict[str, str]]] = []

    def fake_post_form(url: str, fields: dict[str, str], timeout: float = 60):
        token_calls.append((url, fields))
        if url == auth.GOOGLE_REVOKE_ENDPOINT:
            return {}
        if fields.get("grant_type") == "authorization_code":
            return {
                "access_token": "goog-access-1",
                "refresh_token": "goog-refresh-1",
                "expires_in": 3600,
                "id_token": _fake_id_token("sub-123", "user@gmail.com"),
            }
        if fields.get("grant_type") == "refresh_token":
            return {
                "access_token": "goog-access-2",
                "expires_in": 3600,
            }
        raise AssertionError(f"unexpected post_form {url} {fields}")

    monkeypatch.setattr(auth, "post_form", fake_post_form)

    def simulate_browser(url: str) -> None:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        assert parsed.netloc == "accounts.google.com"
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["client_id"] == ["cid-1"]
        cb_url = f"{qs['redirect_uri'][0]}?code=auth-code-1&state={qs['state'][0]}"
        threading.Thread(target=lambda: urllib.request.urlopen(cb_url, timeout=5).read(), daemon=True).start()

    acct, first = auth.google_login(
        store,
        client_id="cid-1",
        client_secret="csec-1",
        open_browser=simulate_browser,
        on_url=lambda _msg: None,
        project="proj-1",
    )
    assert first is True
    assert acct["email"] == "user@gmail.com"
    assert store.has_google_login() is True
    assert store.google_project() == "proj-1"
    assert store.google_access_token() == "goog-access-1"

    # Force refresh
    assert store.google_access_token(force_refresh=True) == "goog-access-2"
    assert token_calls[-1][0] == auth.GOOGLE_TOKEN_ENDPOINT
    assert token_calls[-1][1]["refresh_token"] == "goog-refresh-1"

    # google_problem / google_token use Store when signed in
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))
    assert auth.google_problem() is None
    assert auth.google_token() == "goog-access-2"

    # Terminal refresh error clears tokens and raises NeedLogin
    def fail_refresh(url: str, fields: dict[str, str], timeout: float = 60):
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b'{"error":"invalid_grant"}'))

    monkeypatch.setattr(auth, "post_form", fail_refresh)
    with pytest.raises(auth.NeedLogin):
        store.google_access_token(force_refresh=True)
    assert store.has_google_login() is False

    # Re-login and logout
    monkeypatch.setattr(auth, "post_form", fake_post_form)
    auth.google_login(store, open_browser=simulate_browser, on_url=lambda _msg: None)
    assert store.has_google_login() is True
    assert auth.google_logout(store) is True
    assert store.has_google_login() is False


def test_google_provider_streaming_tools_and_conversions(monkeypatch, tmp_path):
    prov = providers.get("google")
    assert prov.name == providers.GOOGLE

    sse_payload = (
        'data: {"modelVersion":"gemini-2.5-pro","candidates":[{"content":{"parts":['
        '{"text":"thinking...","thought":true,"thoughtSignature":"sig-1"},'
        '{"functionCall":{"name":"bash","args":{"command":"echo hi"}},"thoughtSignature":"sig-2"}'
        ']}}]}\n\n'
        'data: {"candidates":[{"content":{"parts":[{"text":"Done."}]},"finishReason":"STOP"}],'
        '"usageMetadata":{"promptTokenCount":100,"cachedContentTokenCount":20,"candidatesTokenCount":15,"thoughtsTokenCount":5}}\n\n'
    ).encode("utf-8")

    captured: dict[str, object] = {}

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def fake_urlopen(req, timeout=300):
        captured["url"] = req.full_url
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResp(sse_payload)

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))

    events: list[tuple[str, dict]] = []
    fake_agent = SimpleNamespace(
        cfg={"model": "gemini-2.5-pro", "google_project": "my-proj", "reasoning_effort": "high"},
        system="sys prompt",
        items=[prov.user([{"type": "input_text", "text": "hello"}])],
        tool_specs=[{"name": "bash", "description": "run", "parameters": {"type": "object"}}],
        _set_resp=lambda r: None,
        _check_cancel=lambda: None,
        _on_stream=lambda ev, data: events.append((ev, data)),
    )

    resp = prov.send(fake_agent, "oauth-token-123", kind="google")
    assert "models/gemini-2.5-pro:streamGenerateContent?alt=sse" in str(captured["url"])
    assert captured["headers"]["authorization"] == "Bearer oauth-token-123"
    assert captured["headers"]["x-goog-user-project"] == "my-proj"
    assert resp["usage"] == {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 20}, "output_tokens": 20}

    items, calls, text = prov.digest(resp)
    assert text == "Done."
    assert len(calls) == 1
    assert calls[0]["name"] == "bash"
    assert items[0]["parts"][1]["thoughtSignature"] == "sig-2"

    # Tool result pairs call and resolves functionResponse.name on next body()
    fake_agent.items.extend(items)
    assert prov.open_calls(fake_agent.items) == [calls[0]["call_id"]]
    fake_agent.items.append(prov.tool_result(calls[0]["call_id"], "hi\n"))
    assert prov.open_calls(fake_agent.items) == []
    wire = prov.body(fake_agent)
    assert wire["contents"][-1]["parts"][0]["functionResponse"]["name"] == "bash"
    assert "_call_id" not in wire["contents"][-1]["parts"][0]

    # strip_reasoning removes thought + thoughtSignature
    assert prov.strip_reasoning(fake_agent.items) >= 2
    assert prov.strip_images([{"role": "user", "parts": [{"inline_data": {"mime_type": "image/png", "data": "abc"}}]}]) == 1

    # Transcript conversion round-trip
    resp_items = providers.convert(fake_agent.items, providers.GOOGLE, providers.RESPONSES)
    assert resp_items is not None
    back = providers.convert(resp_items, providers.RESPONSES, providers.GOOGLE)
    assert back is not None
    assert any("functionCall" in p for it in back for p in it.get("parts") or [])

    # API key mode sends x-goog-api-key
    prov.send(fake_agent, "AIza-test-key", kind="api_key")
    assert captured["headers"]["x-goog-api-key"] == "AIza-test-key"


def test_cli_connections_and_server_google_account(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))
    store = auth.Store(tmp_path)

    # Seed signed-in Google account
    store.save({
        "active": None,
        "accounts": {},
        "google_active": "sub-1",
        "google_accounts": {
            "sub-1": {
                "subject": "sub-1",
                "email": "dev@example.com",
                "client_id": "cid-1",
                "access_token": "tok-1",
                "refresh_token": "ref-1",
                "expires_at": time.time() + 3600,
            }
        },
        "google_oauth": {"client_id": "cid-1"},
    })

    # CLI status
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Signed in with Google as dev@example.com" in out

    # CLI models --provider google
    class FakeModelsResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=5: FakeModelsResp(json.dumps({
            "models": [{"name": "models/gemini-2.5-flash", "displayName": "Gemini 2.5 Flash",
                        "inputTokenLimit": 1048576, "supportedGenerationMethods": ["generateContent"]}]
        }).encode()),
    )
    assert cli.main(["models", "--provider", "google"]) == 0
    assert "gemini-2.5-flash" in capsys.readouterr().out

    # Connections & session
    assert session.credentials_problem({"provider": providers.GOOGLE, "auth": "google"}) is None
    ov = connections.overview()
    assert any(p["id"] == "google" for p in ov["presets"])
    assert connections.credential({"provider": providers.GOOGLE, "auth": "google"})["ready"] is True

    # Agent.credentials auto-selects google when signed in
    ag = agent.Agent(tmp_path / "sess")
    ag.cfg = {"provider": providers.GOOGLE, "model": "gemini-2.5-flash"}
    ag.provider = providers.get(providers.GOOGLE)
    tok, kind = ag.credentials()
    assert tok == "tok-1" and kind == "google"

    # Server credentials & use_service & sign_out
    hub = server.Hub(tmp_path)
    creds = {c["id"]: c for c in hub.credentials()}
    assert creds["google"]["present"] is True
    assert creds["google"]["detail"] == "dev@example.com"
    hub.use_service("google")
    assert hub.current_service(session.load_settings()) == "google"

    monkeypatch.setattr(auth, "post_form", lambda *a, **kw: {})
    hub.sign_out("google")
    assert store.has_google_login() is False
