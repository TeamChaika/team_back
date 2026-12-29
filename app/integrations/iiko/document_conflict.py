"""Classify rejected document reads without exposing upstream error details."""

import asyncio
import json
import re

import httpx

from app.integrations.iiko.errors import IikoError

# The scheduler uses the _http_409 suffix for the durable six-hour retry.
CONFLICTS = {
    "iiko_document_http_409": "iiko отклонила чтение документов (HTTP 409).",
    "iiko_document_access_http_409": "iiko отказала в доступе при чтении документов (HTTP 409).",
    "iiko_document_department_access_http_409": (
        "iiko отказала в доступе к подразделению при чтении документов (HTTP 409)."
    ),
}
_DENIED = re.compile(
    r"нет (?:прав|доступа|разрешения)|не име(?:ет|ете) (?:прав|доступа)|"
    r"отсутству(?:ет|ют) (?:прав|доступ)|(?:недостаточно|не хватает) (?:прав|полномочий)|"
    r"доступ (?:к .{1,100} )?"
    r"(?:отклонен|запрещен|закрыт)|запрещен доступ|"
    r"access (?:to .{1,100} )?(?:is )?(?:denied|forbidden)|permission denied|"
    r"no (?:access|rights?|permissions?)|"
    r"not (?:allowed|authorized)|(?:do|does) not have (?:the |enough )?"
    r"(?:access|permission|rights?)|"
    r"insufficient (?:permissions?|rights?)|accessdeniedexception"
)
_DEPARTMENT = re.compile(r"подразделен|торгов\w* предприяти|departments?\b")


async def document_conflict(response: httpx.Response) -> IikoError:
    """A missing, delayed or unreadable explanation is still a rejected export."""
    code = "iiko_document_http_409"
    if "text/html" not in response.headers.get("content-type", "").lower():
        try:
            async with asyncio.timeout(1):
                prefix = await anext(response.aiter_bytes(chunk_size=4096), b"")
            text = prefix.decode("utf-8", errors="replace").strip()
            if text.startswith(("{", '"')):
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    parsed = parsed.get("message") or parsed.get("error")
                text = parsed if isinstance(parsed, str) else ""
            text = " ".join(text.lower().replace("ё", "е").split())
            if _DENIED.search(text):
                code = (
                    "iiko_document_department_access_http_409"
                    if _DEPARTMENT.search(text)
                    else "iiko_document_access_http_409"
                )
        except (httpx.HTTPError, httpx.StreamError, TimeoutError, ValueError, RecursionError):
            pass
    return IikoError(code, CONFLICTS[code], upstream_status_code=409)
