from __future__ import annotations

import json
from datetime import datetime
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from pydantic import BaseModel

from app.config import settings
from app.models.provider_config import ProviderConfigRead
from app.models.turn import ChatMessage
from app.providers import llm_provider as llm_provider_module
from app.providers.llm_provider import LLMProvider
from app.services import chatgpt_auth_service as chatgpt_auth_module
from app.services.chatgpt_auth_service import ChatGPTAuthError, ChatGPTAuthService
from app.services.runtime_provider_service import RuntimeProviderService


class _StructuredPayload(BaseModel):
    ok: bool


def _chatgpt_config() -> ProviderConfigRead:
    return ProviderConfigRead(
        id=uuid4(),
        campaign_id=uuid4(),
        base_url="https://api.openai.com/v1",
        model_name="gpt-test",
        has_api_key=True,
        context_window=128000,
        provider_kind="chatgpt",
        created_at=datetime.utcnow(),
    )


class _FakeStreamResponse:
    status_code = 200

    def __init__(self, lines: list[str]):
        self.lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_lines(self):
        for line in self.lines:
            yield line

    async def aread(self):
        return b""


class _ResponsesClient:
    requests: list[dict] = []
    response_text = "Hello from ChatGPT."

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def stream(self, method, url, headers=None, json=None):
        self.requests.append(
            {"method": method, "url": url, "headers": headers, "json": json}
        )
        lines = [
            "event: response.output_text.delta",
            "data: " + __import__("json").dumps(
                {"type": "response.output_text.delta", "delta": self.response_text}
            ),
            "event: response.completed",
            "data: " + __import__("json").dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "usage": {"input_tokens": 12, "output_tokens": 4}
                    },
                }
            ),
        ]
        return _FakeStreamResponse(lines)


@pytest.mark.asyncio
async def test_chatgpt_plan_stream_uses_stateless_responses_contract(monkeypatch):
    _ResponsesClient.requests = []
    _ResponsesClient.response_text = "Hello from ChatGPT."
    monkeypatch.setattr(llm_provider_module.httpx, "AsyncClient", _ResponsesClient)

    provider = LLMProvider()
    chunks = [
        chunk
        async for chunk in provider.generate_stream(
            [
                ChatMessage(role="system", content="System contract"),
                ChatMessage(role="user", content="Say hello"),
            ],
            _chatgpt_config(),
            "oauth-token",
        )
    ]

    assert "".join(chunks) == "Hello from ChatGPT."
    request = _ResponsesClient.requests[0]
    assert request["url"] == "https://api.openai.com/v1/responses"
    assert request["headers"]["Authorization"] == "Bearer oauth-token"
    assert request["json"]["stream"] is True
    assert request["json"]["store"] is False
    assert request["json"]["input"][0]["role"] == "developer"
    assert request["json"]["input"][1]["role"] == "user"
    assert "temperature" not in request["json"]
    assert "max_output_tokens" not in request["json"]
    assert request["json"]["reasoning"] == {"effort": settings.LLM_REASONING_EFFORT}
    assert provider.last_telemetry["transport"] == "chatgpt_responses"


@pytest.mark.asyncio
async def test_chatgpt_plan_structured_calls_parse_streamed_json(monkeypatch):
    _ResponsesClient.requests = []
    _ResponsesClient.response_text = json.dumps({"ok": True})
    monkeypatch.setattr(llm_provider_module.httpx, "AsyncClient", _ResponsesClient)

    provider = LLMProvider()
    result = await provider.generate_json(
        [ChatMessage(role="system", content="Верни только JSON.")],
        _chatgpt_config(),
        "oauth-token",
        response_model=_StructuredPayload,
    )

    assert result == {"ok": True}
    assert _ResponsesClient.requests[0]["json"]["stream"] is True
    assert _ResponsesClient.requests[0]["json"]["store"] is False
    assert _ResponsesClient.requests[0]["json"]["reasoning"] == {
        "effort": settings.LLM_REASONING_EFFORT
    }
    assert provider.last_telemetry["transport"] == "chatgpt_responses"


@pytest.mark.asyncio
async def test_chatgpt_plan_reasoning_effort_is_one_setting_defaulting_to_low(monkeypatch):
    assert type(settings).model_fields["LLM_REASONING_EFFORT"].default == "low"
    monkeypatch.setattr(llm_provider_module.httpx, "AsyncClient", _ResponsesClient)
    _ResponsesClient.response_text = "Ок."
    for configured, expected in (("none", {"effort": "none"}), ("", None)):
        _ResponsesClient.requests = []
        monkeypatch.setattr(settings, "LLM_REASONING_EFFORT", configured)
        async for _chunk in LLMProvider().generate_stream(
            [ChatMessage(role="user", content="Привет")], _chatgpt_config(), "oauth-token"
        ):
            pass
        assert _ResponsesClient.requests[0]["json"].get("reasoning") == expected


def test_chatgpt_sign_in_uses_dynamic_client_pkce_and_loopback(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    ChatGPTAuthService._attempts.clear()
    service = ChatGPTAuthService()

    authorization_url = service.start_sign_in(
        redirect_uri="http://127.0.0.1:8000/api/runtime/providers/chatgpt/callback",
        return_url="http://localhost:5173/#/settings",
    )
    query = parse_qs(urlparse(authorization_url).query)

    assert query["client_id"] == ["dynamic_agent_client"]
    assert query["agent_name_hint"] == ["PersonalDM"]
    assert query["redirect_uri"] == [
        "http://127.0.0.1:8000/api/runtime/providers/chatgpt/callback"
    ]
    assert query["code_challenge_method"] == ["S256"]
    assert query["resource"] == ["https://api.openai.com/v1"]
    assert "chatgpt.tokens.use.direct" in query["scope"][0]
    assert query["ext_agent_host_id"][0].startswith("urn:uuid:")
    assert "code_verifier" not in query


def test_chatgpt_sign_in_rejects_nonlocal_return_url(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    service = ChatGPTAuthService()

    with pytest.raises(ChatGPTAuthError, match="локальный PersonalDM"):
        service.start_sign_in(
            redirect_uri="http://127.0.0.1:8000/api/runtime/providers/chatgpt/callback",
            return_url="https://example.com/steal",
        )


class _FakeSyncResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeSyncClient:
    calls: list[tuple[str, str, dict]] = []

    def __init__(self, *args, **kwargs):
        self.init_kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url.endswith("/.well-known/openid-configuration"):
            return _FakeSyncResponse(
                {"revocation_endpoint": "https://auth.openai.com/oauth/revoke"}
            )
        if url.endswith("/v1/models"):
            return _FakeSyncResponse(
                {
                    "models": [
                        {
                            "slug": "gpt-test",
                            "display_name": "GPT Test",
                            "visibility": "list",
                            "context_window": 272000,
                            "max_context_window": 872000,
                        },
                        {
                            "slug": ChatGPTAuthService.DEFAULT_MODEL,
                            "display_name": "Luna",
                            "visibility": "list",
                            "context_window": 272000,
                        },
                        {
                            "slug": "hidden-test",
                            "display_name": "Hidden",
                            "visibility": "hidden",
                        },
                    ]
                }
            )
        raise AssertionError(f"Unexpected GET {url}")

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if url.endswith("/oauth/revoke"):
            return _FakeSyncResponse({})
        raise AssertionError(f"Unexpected POST {url}")


def _connected_profile() -> dict:
    import time

    return {
        "email": "user@example.com",
        "name": "User",
        "issuer": ChatGPTAuthService.ISSUER,
        "subject": "account-subject",
        "client_id": "issued-client-id",
        "ext_agent_host_id": "urn:uuid:00000000-0000-4000-8000-000000000001",
        "id_token": "id-token",
        "access_token": "access-token",
        "refresh_token": "refresh-token",
        "token_type": "Bearer",
        "expires_in": 3600,
        "scopes": [ChatGPTAuthService.REQUIRED_SCOPE],
        "saved_at": time.time(),
    }


def test_chatgpt_model_listing_uses_sync_client_and_filters_visibility(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(chatgpt_auth_module.httpx, "Client", _FakeSyncClient)
    _FakeSyncClient.calls = []

    service = ChatGPTAuthService()
    service._save_profile(_connected_profile())

    models = service.list_models()
    assert models == [
        {"slug": "gpt-test", "display_name": "GPT Test", "context_window": 872000},
        {"slug": ChatGPTAuthService.DEFAULT_MODEL, "display_name": "Luna", "context_window": 272000},
    ]
    assert _FakeSyncClient.calls[0][0:2] == (
        "GET",
        "https://api.openai.com/v1/models",
    )
    assert ChatGPTAuthService.default_model(models) == "gpt-5.6-luna"
    assert ChatGPTAuthService.default_model(models[:1]) == "gpt-test"
    assert ChatGPTAuthService.default_model([]) is None


def test_chatgpt_text_configuration_defaults_model_and_context_from_metadata(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(chatgpt_auth_module.httpx, "Client", _FakeSyncClient)
    monkeypatch.setattr(RuntimeProviderService, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(
        RuntimeProviderService, "_apply_runtime_settings", staticmethod(lambda updates: None)
    )
    ChatGPTAuthService()._save_profile(_connected_profile())
    service = RuntimeProviderService()

    service.configure_text("chatgpt")
    values = service.read_env()
    assert values["PDM_TEXT_PROVIDER"] == "chatgpt"
    assert values["PDM_LLM_MODEL"] == "gpt-5.6-luna"
    assert values["PDM_LLM_CONTEXT_WINDOW"] == "272000"

    service.configure_text("chatgpt", model="gpt-test")
    assert service.read_env()["PDM_LLM_CONTEXT_WINDOW"] == "872000"

    with pytest.raises(ValueError, match="Выберите модель"):
        service.configure_text("chatgpt", model="hidden-test")


def test_chatgpt_disconnect_revokes_refresh_and_keeps_registration(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(chatgpt_auth_module.httpx, "Client", _FakeSyncClient)
    _FakeSyncClient.calls = []

    service = ChatGPTAuthService()
    service._save_profile(_connected_profile())

    assert service.disconnect() is True
    assert service.connection_summary()["connected"] is False

    retained = service._load_profile()
    assert retained is not None
    assert retained["client_id"] == "issued-client-id"
    assert retained["subject"] == "account-subject"
    assert "access_token" not in retained
    assert "refresh_token" not in retained
    assert any(
        method == "POST" and url.endswith("/oauth/revoke")
        for method, url, _ in _FakeSyncClient.calls
    )


@pytest.mark.asyncio
async def test_model_requests_reuse_one_keep_alive_client(monkeypatch):
    """Each call used to build a client and repay the TLS handshake (~0.25 s on api.openai.com)."""
    constructed: list[dict] = []

    class _CountingClient(_ResponsesClient):
        def __init__(self, *args, **kwargs):
            constructed.append(kwargs)

    _ResponsesClient.requests = []
    _ResponsesClient.response_text = json.dumps({"ok": True})
    monkeypatch.setattr(llm_provider_module.httpx, "AsyncClient", _CountingClient)

    for _ in range(3):
        await LLMProvider().generate_json(
            [ChatMessage(role="system", content="Верни только JSON.")],
            _chatgpt_config(), "oauth-token", response_model=_StructuredPayload,
        )
    assert len(_ResponsesClient.requests) == 3
    assert len(constructed) == 1


@pytest.mark.asyncio
async def test_rejected_structured_responses_keep_usage_for_all_attempts(monkeypatch):
    from app.services.llm_usage_tracker import _aggregate_usage

    monkeypatch.setattr(_ResponsesClient, "response_text", '{"bad": true}')
    monkeypatch.setattr(llm_provider_module.httpx, "AsyncClient", _ResponsesClient)
    provider = LLMProvider()
    with pytest.raises(llm_provider_module.LLMProviderError):
        await provider.generate_json(
            [ChatMessage(role="system", content="JSON")], _chatgpt_config(), "oauth-token",
            response_model=_StructuredPayload,
        )
    usage, attempts = _aggregate_usage(provider.last_telemetry)
    assert (attempts, usage["input_tokens"], usage["output_tokens"]) == (3, 36, 12)


@pytest.mark.asyncio
@pytest.mark.parametrize("code, attempts", [("invalid_json_schema", 1), ("server_error", 3)])
async def test_permanent_schema_error_is_recorded_once_but_transient_errors_retry(monkeypatch, code, attempts):
    class Rejected(_FakeStreamResponse):
        status_code = 400 if code == "invalid_json_schema" else 503

        async def aread(self):
            return json.dumps({"error": {"code": code, "param": "text.format.schema"}}).encode()

    class Client(_ResponsesClient):
        def stream(self, *args, **kwargs):
            return Rejected([])

    monkeypatch.setattr(llm_provider_module.httpx, "AsyncClient", Client)
    provider = LLMProvider()
    with pytest.raises(llm_provider_module.LLMProviderError, match=code):
        await provider.generate_json([ChatMessage(role="user", content="Осмотр.")],
                                     _chatgpt_config(), "test-token", response_model=_StructuredPayload)
    assert provider.last_telemetry["status"] == "structured_error"
    assert len(provider.last_telemetry["attempts"]) == attempts
