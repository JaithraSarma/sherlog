"""Read-only GitHub client: recent deployments of the configured repos, and successful runs of the
workflows named as deploy workflows (CI, lint and scheduled runs ship nothing, so they are not changes).

Only GET requests, and the token (optional; anonymous access covers public repos at a lower rate limit) is
sent only to api.github.com. Commit messages, workflow names, refs and descriptions are written by whoever
can push, so each summary passes through `untrusted_field` with a 160-character cap.

Error policy matches the other HTTP backends: GitHub refusing us (rate limit, credentials, a repo it will
not show) is a ToolError with the reason; a transport failure or a 5xx is GitHub being down, a
FrameworkError. Messages name the repo (operator config) and never the token or a response body.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from pydantic import SecretStr

from sherlog.context.sanitize import untrusted_field
from sherlog.errors import FrameworkError, ToolError

API = "https://api.github.com"
API_VERSION = "2022-11-28"
PER_PAGE = 50
SUMMARY_MAX = 160
TIMEOUT_S = 10.0
_CONCLUSIONS = frozenset(
    {"success", "failure", "cancelled", "skipped", "timed_out", "action_required", "neutral", "stale"}
)
_HEX = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class GitHubChange:
    repo: str
    kind: Literal["deployment", "workflow_run"]
    id: int
    at: datetime
    summary: str


def _time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("not a timestamp")
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("timestamp without a timezone")
    return at.astimezone(UTC)


def _short_sha(value: object) -> str:
    return value[:7] if isinstance(value, str) and len(value) >= 7 and set(value) <= _HEX else "unknown"


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _refusal(repo: str, response: httpx.Response) -> ToolError:
    status = response.status_code
    prefix = f"github {repo}: HTTP {status}"
    # A 403 with retry-after is GitHub's secondary rate limit, not a permission problem.
    limited = response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in response.headers
    if status == 429 or (status == 403 and limited):
        reset = response.headers.get("x-ratelimit-reset", "")
        if reset.isdigit():
            until = datetime.fromtimestamp(int(reset), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return ToolError(f"{prefix} rate limited until {until}")
        return ToolError(f"{prefix} rate limited")
    reasons = {
        401: "credentials rejected",
        403: "forbidden",
        404: "not found or not visible to the token",
    }
    return ToolError(f"{prefix} {reasons[status]}" if status in reasons else prefix)


def _ships(run: dict[str, Any], deploy_workflows: frozenset[str]) -> bool:
    """Whether a workflow run deployed something: a named deploy workflow that succeeded, not on a schedule
    or for a pull request."""
    event = _text(run["event"])
    if event == "schedule" or event.startswith("pull_request") or run.get("conclusion") != "success":
        return False
    return _text(run.get("path")).rsplit("/", 1)[-1] in deploy_workflows


class GitHubClient:
    def __init__(self, token: SecretStr | None, *, timeout_s: float = TIMEOUT_S) -> None:
        self._token = token
        self._timeout_s = timeout_s

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION}
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token.get_secret_value()}"
        return headers

    async def _get(self, client: httpx.AsyncClient, repo: str, path: str, params: dict[str, str]) -> Any:
        try:
            response = await client.get(f"{API}/repos/{repo}/{path}", params=params, headers=self._headers())
        except httpx.HTTPError as e:
            # Raised outside the handler so the httpx exception (which carries the request) is not chained.
            failure = type(e).__name__
        else:
            failure = None
        if failure is not None:
            raise FrameworkError(f"github {repo}: request failed: {failure}")
        if response.status_code >= 500:
            raise FrameworkError(f"github {repo}: HTTP {response.status_code}")
        if response.status_code >= 400:
            raise _refusal(repo, response)
        try:
            return response.json()
        except ValueError:
            raise FrameworkError(f"github {repo}: response is not JSON") from None

    async def recent_changes(
        self, repo: str, since: datetime, *, deploy_workflows: frozenset[str] = frozenset()
    ) -> list[GitHubChange]:
        """Deployments created at or after `since`, and successful runs completed since then of the workflows
        whose file names are in `deploy_workflows`, newest first. Scheduled and pull-request runs are left out
        even for those workflows: they do not ship the change being investigated."""
        runs: dict[str, Any] = {"workflow_runs": []}
        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            deployments = await self._get(client, repo, "deployments", {"per_page": str(PER_PAGE)})
            if deploy_workflows:
                runs = await self._get(
                    client,
                    repo,
                    "actions/runs",
                    {
                        "status": "success",
                        "per_page": str(PER_PAGE),
                        "created": ">=" + since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    },
                )
        try:
            changes = [self._deployment(repo, d) for d in deployments] + [
                self._run(repo, r) for r in runs["workflow_runs"] if _ships(r, deploy_workflows)
            ]
        except (KeyError, TypeError, ValueError):
            raise FrameworkError(f"github {repo}: unexpected response") from None
        return sorted((c for c in changes if c.at >= since), key=lambda c: (c.at, c.id), reverse=True)

    @staticmethod
    def _deployment(repo: str, d: dict[str, Any]) -> GitHubChange:
        if not isinstance(d["id"], int):
            raise ValueError("deployment id")
        environment, ref, sha = _text(d.get("environment")), _text(d.get("ref")), _short_sha(d.get("sha"))
        text = f"deployment to {environment} of {ref} at {sha}: {_text(d.get('description'))}"
        return GitHubChange(
            repo, "deployment", d["id"], _time(d["created_at"]), untrusted_field(text, SUMMARY_MAX)
        )

    @staticmethod
    def _run(repo: str, r: dict[str, Any]) -> GitHubChange:
        if not isinstance(r["id"], int):
            raise ValueError("run id")
        conclusion = r.get("conclusion") if r.get("conclusion") in _CONCLUSIONS else "other"
        message = _text((r.get("head_commit") or {}).get("message")).partition("\n")[0]
        text = (
            f"workflow {_text(r.get('name'))} {conclusion} on {_text(r.get('head_branch'))} at "
            f"{_short_sha(r.get('head_sha'))}: {message}"
        )
        # Completion time: when the run finished is when its deploy, if any, landed.
        return GitHubChange(
            repo, "workflow_run", r["id"], _time(r["updated_at"]), untrusted_field(text, SUMMARY_MAX)
        )
