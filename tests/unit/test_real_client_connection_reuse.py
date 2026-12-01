import asyncio
from unittest.mock import MagicMock

import app.integrations.max.real_client as real_client_module
from app.core.config import get_settings


def test_real_max_client_reuses_one_http_client(monkeypatch):
    response = MagicMock()
    response.json.return_value = {"ok": True}
    fake_http = MagicMock()
    fake_http.post.return_value = response
    constructor = MagicMock(return_value=fake_http)

    monkeypatch.setattr(real_client_module, "_shared_http_client", None)
    monkeypatch.setattr(real_client_module, "_shared_http_client_key", None)
    monkeypatch.setattr(real_client_module.httpx, "Client", constructor)
    monkeypatch.setattr(real_client_module.httpx, "Limits", lambda **kwargs: kwargs)
    monkeypatch.setenv("MAX_BOT_TOKEN", "test-token")
    get_settings.cache_clear()

    try:
        first = real_client_module.RealMaxClient()
        second = real_client_module.RealMaxClient()

        assert first._http is second._http
        assert constructor.call_count == 1

        result = asyncio.run(first.send_message(123, "hello"))
        assert result == {"ok": True}
        assert fake_http.post.call_count == 1
    finally:
        get_settings.cache_clear()
