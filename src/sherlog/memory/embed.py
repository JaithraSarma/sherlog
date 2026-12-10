"""Embedders for incident signatures: Cloudflare Workers AI (the real arm) and a deterministic feature hash
(the control arm, §22). Both take signature text only, which code builds from whitelisted tokens
(`sherlog.memory.store.signature`); nothing an attacker wrote is ever sent to be embedded.
"""

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Any, Protocol, Self

import httpx
from pydantic import SecretStr

from sherlog.config import Settings
from sherlog.errors import FrameworkError

EMBEDDING_DIMS = 768
CF_MODEL = "@cf/baai/bge-base-en-v1.5"
CF_API = "https://api.cloudflare.com/client/v4"
# Cloudflare account ids are 32 hex characters; held to that because the id goes into the request path.
_ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")


class Embedder(Protocol):
    # Recorded with eval results, so a run says which embedder produced its memories.
    name: str

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One unit-length vector of `EMBEDDING_DIMS` floats per text, in order."""
        ...


def _normalised(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if norm == 0:
        # A zero vector has no cosine distance to anything (pgvector answers NaN).
        raise ValueError("cannot embed text with no tokens")
    return [x / norm for x in vector]


class HashEmbedder:
    """Feature hashing over whitespace tokens: each token adds ±1 at a position its SHA-256 picks. Signatures
    that share tokens are close and nothing else is: retrieval by exact token overlap, with no learned
    similarity, which is what the control arm has to isolate."""

    name = "hash"

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_one(text) for text in texts]

    def embed_one(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIMS
        for token in text.split():
            digest = hashlib.sha256(token.encode()).digest()
            index = int.from_bytes(digest[:4], "big") % EMBEDDING_DIMS
            vector[index] += 1.0 if digest[4] & 1 else -1.0
        return _normalised(vector)


def _unexpected() -> FrameworkError:
    return FrameworkError("workers ai returned an unexpected response")


def _vectors(body: Any, count: int) -> list[list[float]]:
    """The embeddings in a Workers AI REST reply (`{"success": true, "result": {"shape", "data"}}`)."""
    if (
        not isinstance(body, dict)
        or body.get("success") is not True
        or not isinstance(body.get("result"), dict)
    ):
        raise _unexpected()
    data = body["result"].get("data")
    if not isinstance(data, list) or len(data) != count:
        raise _unexpected()
    vectors: list[list[float]] = []
    for row in data:
        if not isinstance(row, list) or len(row) != EMBEDDING_DIMS:
            raise _unexpected()
        if not all(isinstance(x, int | float) and not isinstance(x, bool) for x in row):
            raise _unexpected()
        try:
            vectors.append(_normalised([float(x) for x in row]))
        except ValueError:
            raise _unexpected() from None
    return vectors


class CloudflareEmbedder:
    """`@cf/baai/bge-base-en-v1.5` over the Workers AI REST API, one request per batch of texts.

    Every failure is a FrameworkError naming only the failure class or HTTP status: the request URL holds the
    account id, and an error body can echo the request.
    """

    name = "cf"

    def __init__(
        self, account_id: str, api_token: SecretStr, *, timeout_s: float = 30.0, base_url: str = CF_API
    ) -> None:
        if not _ACCOUNT_ID.fullmatch(account_id):
            raise ValueError("SHERLOG_CF_ACCOUNT_ID must be a 32-character hex Cloudflare account id")
        self._url = f"{base_url}/accounts/{account_id}/ai/run/{CF_MODEL}"
        self._token = api_token
        self._timeout_s = timeout_s

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """The embedder for the configured account; a missing id or token is an operator error, named."""
        if not settings.cf_account_id or settings.cf_api_token is None:
            raise ValueError(
                "Cloudflare embeddings need SHERLOG_CF_ACCOUNT_ID and SHERLOG_CF_API_TOKEN (or _FILE)"
            )
        return cls(settings.cf_account_id, settings.cf_api_token)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            async with httpx.AsyncClient(timeout=self._timeout_s) as client:
                response = await client.post(
                    self._url,
                    headers={"Authorization": f"Bearer {self._token.get_secret_value()}"},
                    # `cls` pooling, which Cloudflare recommends; vectors from `mean` pooling are not
                    # comparable with these, so it is fixed here rather than left to the default.
                    json={"text": list(texts), "pooling": "cls"},
                )
        except httpx.HTTPError as e:
            # Raised outside the handler on purpose: httpx messages and causes carry the request URL.
            failure = type(e).__name__
        else:
            failure = None
        if failure is not None:
            raise FrameworkError(f"workers ai request failed: {failure}")
        if response.status_code in (401, 403):
            # The one failure an operator fixes, not waits out: say what to fix.
            raise FrameworkError(
                f"Workers AI rejected the credentials ({response.status_code}): token needs Workers AI Read "
                "and the account id must match"
            )
        if response.status_code != 200:
            raise FrameworkError(f"workers ai returned HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise _unexpected() from None
        return _vectors(body, len(texts))
