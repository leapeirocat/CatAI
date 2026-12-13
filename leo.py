import json
from typing import AsyncIterator

import httpx

import brave_auth
from config import CONFIG, UPSTREAM_HEADERS_TPL

LEO_PATH = "/v1/chat/completions"


class LeoError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _headers(body: bytes) -> dict:
    h = dict(UPSTREAM_HEADERS_TPL)
    h["Content-Type"] = "application/json"
    h["Accept"] = "text/event-stream"
    if CONFIG["credential"]:
        h["Cookie"] = f"__Secure-sku#brave-leo-premium={CONFIG['credential']}"
    h["digest"] = brave_auth.digest_header(body)
    names, sig = brave_auth.signature_string(h, LEO_PATH, "POST", ("digest",))
    h["Authorization"] = brave_auth.authorization_header(
        CONFIG["service_key_aichat"], names, sig, CONFIG["key_id"])
    return h


async def stream_chat(client: httpx.AsyncClient, messages: list, *, model: str,
                      tools=None, temperature=None, max_tokens=None) -> AsyncIterator[dict]:
    payload = {
        "messages": messages,
        "brave_capability": ["chat"],
        "model": model or CONFIG["default_model"],
        "system_language": "en_US",
        "stream": True,
    }
    if tools:
        payload["tools"] = tools
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    body = json.dumps(payload, separators=(",", ":")).encode()
    url = CONFIG["upstream_base"].rstrip("/") + LEO_PATH
    req = client.build_request("POST", url, content=body, headers=_headers(body))
    resp = await client.send(req, stream=True)
    try:
        if resp.status_code != 200:
            text = (await resp.aread()).decode("utf-8", "replace")
            raise LeoError(resp.status_code, text[:350])
        buf = b""
        async for chunk in resp.aiter_bytes():
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.rstrip(b"\r").decode("utf-8", "replace")
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data and data != "[DONE]":
                    yield json.loads(data)
    finally:
        await resp.aclose()


def delta_of(chunk: dict) -> dict | None:
    choices = chunk.get("choices") or []
    return choices[0].get("delta") if choices else None


def text_of(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(p.get("text", "") for p in value if isinstance(p, dict))
    return ""