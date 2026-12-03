"""Small helpers shared by the HTTP clients."""

from __future__ import annotations

import requests

DEFAULT_TIMEOUT = 30
USER_AGENT = "meetnotes/0.1 (+https://github.com/cllamasm/meetnotes)"


def new_session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def error_detail(resp) -> str:
    """Best-effort short error message from a response body (never includes headers)."""
    try:
        body = resp.json()
    except ValueError:
        return (resp.text or "").strip()[:300]
    if isinstance(body, dict):
        for key in ("detail", "message", "error"):
            val = body.get(key)
            if isinstance(val, dict):
                val = val.get("message") or str(val)
            if val:
                return str(val)[:300]
    return str(body)[:300]
