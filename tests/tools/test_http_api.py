import pytest
import respx

from sherlog.errors import FrameworkError, ToolError
from sherlog.tools.http_api import get_json

URL = "http://backend.local/api"


@respx.mock
async def test_returns_the_json_object_and_sends_the_params():
    route = respx.get(URL).respond(json={"status": "success"})
    assert await get_json("svc", URL, {"q": "x"}, 1.0) == {"status": "success"}
    assert route.calls.last.request.url.params["q"] == "x"


@respx.mock
async def test_a_json_body_that_is_not_an_object_is_a_framework_error():
    respx.get(URL).respond(json=["not", "an", "object"])
    with pytest.raises(FrameworkError, match="svc returned an unexpected response"):
        await get_json("svc", URL, {}, 1.0)


@respx.mock
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"error": "bad matcher"}, "bad matcher"),
        ({"message": "x"}, ""),
        (["x"], ""),
        ("plain text", "plain text"),
    ],
)
async def test_client_error_reason_from_json_error_field_or_text(body, reason):
    if isinstance(body, str):
        respx.get(URL).respond(400, text=body)
    else:
        respx.get(URL).respond(400, json=body)
    with pytest.raises(ToolError) as raised:
        await get_json("svc", URL, {}, 1.0)
    assert str(raised.value) == f"svc rejected the query: HTTP 400: {reason}"
