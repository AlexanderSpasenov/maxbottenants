from __future__ import annotations

import asyncio
from typing import Any

import certifi
import httpx

from app.core.config import get_settings
from app.integrations.max.base import MaxClient

_shared_http_client: httpx.Client | None = None
_shared_http_client_key: tuple[str, str] | None = None


def _get_http_client(base_url: str, verify: bool | str) -> httpx.Client:
    """Return a process-wide client so MAX connections are reused."""
    global _shared_http_client, _shared_http_client_key
    key = (base_url, str(verify))
    if _shared_http_client is None or _shared_http_client_key != key:
        _shared_http_client = httpx.Client(
            base_url=base_url,
            timeout=10.0,
            verify=verify,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        _shared_http_client_key = key
    return _shared_http_client


class RealMaxClient(MaxClient):
    """MAX Bot API client with a shared connection pool."""

    def __init__(self) -> None:
        settings = get_settings()
        self.base_url = settings.max_api_base_url.rstrip("/")
        self.token = settings.max_bot_token
        v = (settings.max_tls_verify or "true").strip().lower()
        if v in {"0", "false", "no", "off"}:
            self.verify: bool | str = False
        elif v in {"1", "true", "yes", "on", ""}:
            # Prefer system CA bundle so Docker image can ship Russian Trusted CA.
            import os

            for path in (
                "/etc/ssl/certs/ca-certificates.crt",
                "/etc/pki/tls/certs/ca-bundle.crt",
            ):
                if os.path.exists(path):
                    self.verify = path
                    break
            else:
                self.verify = certifi.where()
        else:
            self.verify = settings.max_tls_verify.strip()
        self._http = _get_http_client(self.base_url, self.verify)

    def _headers(self) -> dict[str, str]:
        if not self.token:
            raise RuntimeError("MAX_BOT_TOKEN is not configured")
        return {"Authorization": self.token}

    def _post(
        self,
        path: str,
        *,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
        json_body: dict[str, Any],
    ) -> dict[str, Any]:
        response = self._http.post(
            path,
            headers=headers,
            params=params,
            json=json_body,
        )
        response.raise_for_status()
        return response.json()

    async def send_message(self, chat_id: int | str, text: str, **kwargs: Any) -> dict[str, Any]:
        params = dict(kwargs.pop("params", None) or {})
        # MAX API expects user_id or chat_id as query param; prefer explicit params.
        if "user_id" not in params and "chat_id" not in params:
            # Fallback: treat chat_id arg as user_id for direct messages.
            params["user_id"] = str(chat_id)
        return await asyncio.to_thread(
            self._post,
            "/messages",
            headers=self._headers(),
            params=params,
            json_body={"text": text, **kwargs},
        )

    async def answer_callback(self, callback_id: str, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._post,
            "/answers",
            headers=self._headers(),
            json_body={"callback_id": callback_id, **kwargs},
        )
