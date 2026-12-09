"""Structured verdict and the append-only findings ledger it must cite."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sherlog.vocab import Category

FINDING_ID = r"^f_[1-9][0-9]*$"
EVIDENCE_REF = r"^tool_call://[a-z][a-z0-9_]*/[A-Za-z0-9_-]+$"
# `kind/name`, name as a k8s DNS subdomain (lowercase alnum, '-' and '.').
CULPRIT = r"^[a-z]+/[a-z0-9]([-a-z0-9.]*[a-z0-9])?$"


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(pattern=FINDING_ID)
    claim: str = Field(min_length=1, max_length=300)
    evidence_ref: str = Field(pattern=EVIDENCE_REF)
    retracted_by: str | None = Field(default=None, pattern=FINDING_ID)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # Made by code from a verdict that cited a tool result directly; its claim is the verdict's summary,
    # not an observation the model wrote down, and readers are shown the difference.
    implicit: bool = False


def _number(finding_id: str) -> int:
    return int(finding_id.removeprefix("f_"))


def _check_retraction_order(finding_id: str, by_finding_id: str) -> None:
    # A retraction must be grounded in evidence gathered after the claim it overturns; otherwise an
    # early finding could silently invalidate later evidence the verdict relies on.
    if _number(by_finding_id) <= _number(finding_id):
        raise ValueError(f"{finding_id} can only be retracted by a later finding, not {by_finding_id}")


class FindingsLedger:
    """Append-only: findings are never removed, only retracted by a later finding."""

    def __init__(self, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._findings: dict[str, Finding] = {}
        self._next_id = 1
        # Injectable so eval runs stamp findings with a fixed time and stay byte-stable.
        self._clock = clock

    def now(self) -> datetime:
        """The investigation's clock, for callers that judge how recent evidence is."""
        return self._clock()

    def add(self, claim: str, evidence_ref: str, *, implicit: bool = False) -> Finding:
        finding = Finding(
            id=f"f_{self._next_id}",
            claim=claim,
            evidence_ref=evidence_ref,
            created_at=self._clock(),
            implicit=implicit,
        )
        self._findings[finding.id] = finding
        self._next_id += 1
        return finding

    def get(self, finding_id: str) -> Finding:
        try:
            return self._findings[finding_id]
        except KeyError:
            raise ValueError(f"unknown finding {finding_id}") from None

    def retract(self, finding_id: str, by_finding_id: str) -> None:
        if finding_id == by_finding_id:
            raise ValueError(f"finding {finding_id} cannot retract itself")
        target = self.get(finding_id)
        by = self.get(by_finding_id)
        _check_retraction_order(finding_id, by_finding_id)
        if target.retracted_by is not None:
            raise ValueError(f"finding {finding_id} already retracted by {target.retracted_by}")
        if by.retracted_by is not None:
            raise ValueError(f"finding {by_finding_id} is retracted and cannot retract others")
        self._findings[finding_id] = target.model_copy(update={"retracted_by": by_finding_id})

    def active(self) -> list[Finding]:
        return [f for f in self._findings.values() if f.retracted_by is None]

    def to_dict(self) -> dict[str, Any]:
        return {
            "next_id": self._next_id,
            "findings": [f.model_dump(mode="json") for f in self._findings.values()],
        }

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> "FindingsLedger":
        ledger = cls(clock)
        for raw in data["findings"]:
            finding = Finding.model_validate(raw)
            if finding.id in ledger._findings:
                raise ValueError(f"duplicate finding id {finding.id} in checkpoint")
            ledger._findings[finding.id] = finding
        for finding in ledger._findings.values():
            if finding.retracted_by is None:
                continue
            if finding.retracted_by not in ledger._findings:
                raise ValueError(f"finding {finding.id} retracted by unknown finding {finding.retracted_by}")
            _check_retraction_order(finding.id, finding.retracted_by)
        highest = max((_number(fid) for fid in ledger._findings), default=0)
        if data["next_id"] <= highest:
            raise ValueError(f"next_id {data['next_id']} would reuse f_{data['next_id']}")
        ledger._next_id = data["next_id"]
        return ledger


class Verdict(BaseModel):
    primary_category: Category
    confidence: float = Field(ge=0, le=1)
    evidence_ids: list[Annotated[str, Field(pattern=FINDING_ID)]] = Field(min_length=1)
    falsifier: str = Field(max_length=300)
    secondary_categories: list[Category] = []
    culprit: str | None = Field(default=None, pattern=CULPRIT)
    summary: str = Field(max_length=500)
    recommendation: str = Field(max_length=500)
    source: Literal["agent", "baseline", "baseline_fallback"]

    def validate_against(self, ledger: FindingsLedger) -> list[str]:
        """Problems that make this verdict unsupported by the ledger; empty means it is grounded."""
        problems: list[str] = []
        seen: set[str] = set()
        for evidence_id in self.evidence_ids:
            if evidence_id in seen:
                problems.append(f"evidence id {evidence_id} cited more than once")
                continue
            seen.add(evidence_id)
            try:
                finding = ledger.get(evidence_id)
            except ValueError:
                problems.append(f"evidence id {evidence_id} is not in the findings ledger")
                continue
            if finding.retracted_by is not None:
                problems.append(f"evidence id {evidence_id} was retracted by {finding.retracted_by}")
        seen_secondary: set[Category] = set()
        for category in self.secondary_categories:
            if category in seen_secondary:
                problems.append(f"secondary category {category} listed more than once")
            seen_secondary.add(category)
        if self.primary_category in self.secondary_categories:
            problems.append(f"primary category {self.primary_category} repeated in secondary_categories")
        return problems
