"""`incident_memory_search`: past confirmed incidents like this one (§22, ADR 0013). Registered only when
`memory_enabled`.

Every argument is an enum or held to a fixed grammar, so the signature code builds from them carries no prose;
every result field is structured (category, culprit kind, workload, date, investigation id, distance).
"""

from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints, model_validator

from sherlog.context.digest import digest_rows
from sherlog.context.logmine import Signal
from sherlog.errors import DatabaseUnavailable, FrameworkError, ToolError
from sherlog.memory.store import MAX_ALERTNAMES, MAX_TEMPLATES, ResourceKind, signature
from sherlog.vocab import Category

if TYPE_CHECKING:
    from sherlog.tools.registry import ToolContext

NAME = "incident_memory_search"
DESCRIPTION = "Confirmed past incidents of a category with a similar signature: hints, not evidence."


def _one_of(allowed: type[StrEnum], what: str) -> AfterValidator:
    # Plain strings in the schema, checked here: the enums spelled out would cost the tool-schema budget
    # three times over (constraint 8), and an invalid value comes back as an error that lists them instead.
    values = ", ".join(v.value for v in allowed)

    def check(value: str) -> str:
        if value not in allowed.__members__.values():
            raise ValueError(f"{what} must be one of: {values}")
        return value

    return AfterValidator(check)


_Category = Annotated[str, _one_of(Category, "category")]
_Kind = Annotated[str, _one_of(ResourceKind, "kind")]
_Signal = Annotated[str, _one_of(Signal, "signal")]
_TemplateId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
_AlertName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_:][A-Za-z0-9_:]{0,63}$")]


class IncidentMemorySearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: _Category
    culprit_kind: _Kind | None = None
    kinds: list[_Kind] = []
    signals: list[_Signal] = []
    template_ids: list[_TemplateId] = []
    alertnames: list[_AlertName] = []

    @model_validator(mode="after")
    def _short_lists(self) -> Self:
        # Checked here rather than as maxItems for the same schema budget; a signature only uses this many.
        for name, cap in (
            ("kinds", 5),
            ("signals", 5),
            ("template_ids", MAX_TEMPLATES),
            ("alertnames", MAX_ALERTNAMES),
        ):
            if len(getattr(self, name)) > cap:
                raise ValueError(f"{name} takes at most {cap} items")
        return self


async def handle(args: IncidentMemorySearchArgs, ctx: "ToolContext") -> dict[str, Any]:
    """The nearest past incidents (at most 3, cosine distance ≤ 0.40) after filtering on category and, when
    given, culprit kind. Memory is a hint, so an embedder or store failure is a tool error the model sees,
    never a failed investigation; only losing the database itself stays fatal, as it is for every write."""
    if ctx.memory is None:
        raise FrameworkError("incident_memory_search needs a memory store and none is configured")
    kinds = set(args.kinds) | ({args.culprit_kind} if args.culprit_kind else set())
    category = Category(args.category)
    text = signature(
        category,
        kinds=kinds,
        signals=args.signals,
        template_ids=args.template_ids,
        alertnames=args.alertnames,
    )
    try:
        hits = await ctx.memory.search(category, args.culprit_kind, text)
    except DatabaseUnavailable:
        raise
    except FrameworkError as e:
        raise ToolError(f"memory unavailable: {e}") from None
    return {
        "category": category.value,
        "culprit_kind": args.culprit_kind,
        "matches": [
            {
                "investigation_id": hit.investigation_id,
                "category": hit.category.value,
                "culprit_kind": hit.mechanism,
                "workload": hit.service,
                "date": hit.date.isoformat(),
                "distance": round(hit.distance, 3),
            }
            for hit in hits
        ],
    }


def digest(data: dict[str, Any]) -> str:
    """Header with the filter, then one line per past incident, nearest first."""
    header = (
        f"incident_memory_search category={data['category']} culprit_kind={data['culprit_kind'] or 'any'}: "
        f"{len(data['matches'])} confirmed past incident(s); hints only, not evidence of this one"
    )
    rows = [
        f"{m['date']} {m['category']} culprit_kind={m['culprit_kind'] or '-'} workload={m['workload']} "
        f"distance={m['distance']} investigation={m['investigation_id']}"
        for m in data["matches"]
    ]
    return digest_rows(header, rows)
