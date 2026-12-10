import json
import math

import httpx
import pytest
import respx
from pydantic import SecretStr

from sherlog.config import Settings
from sherlog.errors import FrameworkError
from sherlog.memory.embed import CF_MODEL, EMBEDDING_DIMS, CloudflareEmbedder, HashEmbedder

ACCOUNT = "0123456789abcdef0123456789abcdef"
URL = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/ai/run/{CF_MODEL}"
TOKEN = "cf-test-token-value"


def reply(rows: list[list[float]]) -> dict:
    return {
        "success": True,
        "errors": [],
        "messages": [],
        "result": {"shape": [len(rows), EMBEDDING_DIMS], "data": rows, "pooling": "cls"},
    }


def embedder() -> CloudflareEmbedder:
    return CloudflareEmbedder(ACCOUNT, SecretStr(TOKEN))


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


async def test_hash_embedder_is_deterministic_unit_length_and_768_wide():
    [a, b] = await HashEmbedder().embed(["category:memory-limit kind:pod", "category:memory-limit kind:pod"])
    assert a == b and len(a) == EMBEDDING_DIMS
    assert math.isclose(math.sqrt(sum(x * x for x in a)), 1.0)


def test_hash_embedder_is_close_on_shared_tokens_and_ignores_token_order():
    e = HashEmbedder()
    base = e.embed_one("category:memory-limit kind:pod signal:oom alert:KubePodCrashLooping")
    reordered = e.embed_one("alert:KubePodCrashLooping signal:oom kind:pod category:memory-limit")
    near = e.embed_one("category:memory-limit kind:pod signal:oom alert:KubePodNotReady")
    far = e.embed_one("category:dns-failure kind:configmap signal:dns-error alert:BoutiqueFrontendErrors")
    assert base == reordered
    assert cosine(base, near) > cosine(base, far)


def test_hash_embedder_refuses_text_with_no_tokens():
    with pytest.raises(ValueError, match="no tokens"):
        HashEmbedder().embed_one("   ")


@respx.mock
async def test_cloudflare_embedder_posts_the_texts_with_cls_pooling_and_returns_unit_vectors():
    route = respx.post(URL).respond(json=reply([[3.0] + [0.0] * 767, [0.0, 4.0] + [0.0] * 766]))
    vectors = await embedder().embed(["a b", "c"])
    assert vectors[0][0] == 1.0 and vectors[1][1] == 1.0
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {"text": ["a b", "c"], "pooling": "cls"}


async def test_cloudflare_embedder_sends_nothing_for_no_texts():
    assert await embedder().embed([]) == []


@respx.mock
@pytest.mark.parametrize(
    ("response", "message"),
    [
        (
            httpx.Response(401, json={"success": False, "errors": [{"message": f"bad token {TOKEN}"}]}),
            r"^Workers AI rejected the credentials \(401\): token needs Workers AI Read and the account id "
            r"must match$",
        ),
        (httpx.Response(403, text="forbidden"), r"^Workers AI rejected the credentials \(403\)"),
        (httpx.Response(503, text="unavailable"), r"^workers ai returned HTTP 503$"),
    ],
)
async def test_cloudflare_http_failures_name_the_status_only(response, message):
    respx.post(URL).mock(return_value=response)
    with pytest.raises(FrameworkError, match=message) as info:
        await embedder().embed(["a"])
    assert ACCOUNT not in str(info.value) and TOKEN not in str(info.value)


@respx.mock
async def test_cloudflare_transport_failure_names_the_class_without_the_url():
    respx.post(URL).mock(side_effect=httpx.ConnectTimeout(f"timed out connecting to {URL}"))
    with pytest.raises(FrameworkError, match="^workers ai request failed: ConnectTimeout$") as info:
        await embedder().embed(["a"])
    assert info.value.__cause__ is None and info.value.__context__ is None


@respx.mock
@pytest.mark.parametrize(
    "body",
    [
        "not json",
        [],
        {"success": False, "result": None},
        {"success": True, "result": {"data": "x"}},
        {"success": True, "result": {"data": []}},
        reply([[0.1] * 10]),
        reply([["x"] * EMBEDDING_DIMS]),
        reply([[True] * EMBEDDING_DIMS]),
        reply([[0.0] * EMBEDDING_DIMS]),
        {"success": True, "result": {"data": [1]}},
    ],
)
async def test_cloudflare_unexpected_bodies_are_framework_errors(body):
    if isinstance(body, str):
        respx.post(URL).respond(text=body)
    else:
        respx.post(URL).respond(json=body)
    with pytest.raises(FrameworkError, match="unexpected response"):
        await embedder().embed(["a"])


@pytest.mark.parametrize("account", ["", "acct/../../x", "0123456789ABCDEF0123456789ABCDEF"])
def test_account_id_is_held_to_cloudflare_grammar(account):
    with pytest.raises(ValueError, match="32-character hex"):
        CloudflareEmbedder(account, SecretStr(TOKEN))


def test_from_settings_needs_both_account_and_token():
    with pytest.raises(ValueError, match="SHERLOG_CF_ACCOUNT_ID and SHERLOG_CF_API_TOKEN"):
        CloudflareEmbedder.from_settings(Settings(_env_file=None, cf_account_id=ACCOUNT))
    with pytest.raises(ValueError, match="SHERLOG_CF_ACCOUNT_ID"):
        CloudflareEmbedder.from_settings(Settings(_env_file=None, cf_api_token=TOKEN))
    built = CloudflareEmbedder.from_settings(
        Settings(_env_file=None, cf_account_id=ACCOUNT, cf_api_token=TOKEN)
    )
    assert built.name == "cf"
