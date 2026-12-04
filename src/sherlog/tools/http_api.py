"""GET-JSON against the observability backends (Prometheus, Loki), with one error policy for both.

Messages name the backend and the failure class, never the URL: an operator's URL can carry credentials
(`https://user:pass@host`) and internal addresses. Transport failures and 5xx are the backend being down
(FrameworkError); a 4xx is the backend refusing this query, which the model can see and work around.
"""

from typing import Any

import httpx

from sherlog.context.sanitize import untrusted_field
from sherlog.errors import FrameworkError, ToolError

_ERROR_MAX_CHARS = 160


def _error_text(response: httpx.Response) -> str:
    # Prometheus puts the reason in a JSON `error` field; Loki answers in plain text.
    try:
        body = response.json()
    except ValueError:
        return response.text
    return str(body.get("error", "")) if isinstance(body, dict) else ""


async def get_json(service: str, url: str, params: dict[str, str], timeout_s: float) -> dict[str, Any]:
    """The JSON object `url` answers with, or the error the policy above names."""
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            response = await client.get(url, params=params)
    except httpx.HTTPError as e:
        # Raised outside the handler's chain on purpose: httpx messages and causes carry the request URL.
        failure = type(e).__name__
    else:
        failure = None
    if failure is not None:
        raise FrameworkError(f"{service} request failed: {failure}")
    if response.status_code >= 500:
        raise FrameworkError(f"{service} returned HTTP {response.status_code}")
    if response.status_code >= 400:
        reason = untrusted_field(_error_text(response), _ERROR_MAX_CHARS)
        raise ToolError(f"{service} rejected the query: HTTP {response.status_code}: {reason}")
    try:
        body = response.json()
    except ValueError:
        raise FrameworkError(f"{service} response is not JSON") from None
    if not isinstance(body, dict):
        raise FrameworkError(f"{service} returned an unexpected response")
    return body
