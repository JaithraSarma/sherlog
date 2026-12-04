"""The investigator: a hand-rolled state machine whose working memory is the findings ledger (Ã‚Â§17).

TOOL_CALL runs queued investigation tools (the first sweep's calls open the queue); EVIDENCE_EVAL indexes
what came back; HYPOTHESIS_UPDATE applies the model's ledger actions and judges its verdict; PLAN rebuilds the
prompt from state (never from chat history) and asks the reasoning model for its next actions; STOP ends it.

Budgets are enforced here and in the LLM session, not in the prompt. When one runs low the model gets one
forced submit_verdict. A verdict that fails validation is fed back once; a second failure, or a budget spent
without a valid verdict, ends with the rules baseline over the same results (`baseline_fallback`).
FrameworkErrors propagate: the worker retries the attempt, and the next attempt resumes from the checkpoint
saved after every tool call.
"""

import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError

from sherlog.agent.prompts import (
    FORCE_VERDICT,
    LOCAL_TOOLS,
    MAX_ACTIVE_FINDINGS,
    Evidence,
    RecordFindingArgs,
    RetractFindingArgs,
    Turn,
    fit_messages,
    tool_payload,
)
from sherlog.baseline import diagnose
from sherlog.clock import Clock, utc_now
from sherlog.errors import BudgetExceeded, FrameworkError, MixedProviderRun
from sherlog.integrations.alertmanager import Alert, alert_digest
from sherlog.llm.budget import BudgetKind, InvestigationBudget
from sherlog.llm.client import LLMSession, estimate_tokens
from sherlog.observability import span
from sherlog.sweep import sweep_calls
from sherlog.tools.gateway import ToolGateway, ToolResult
from sherlog.verdict import FindingsLedger, Verdict

log = logging.getLogger(__name__)

CHECKPOINT_VERSION = 1
CheckpointSink = Callable[[dict[str, Any]], Awaitable[bool]]
# Notes shown back to the model per turn, and the length of each: bounded so a reply full of bad calls
# cannot crowd the evidence out of the next prompt.
_MAX_NOTES = 12
_NOTE_MAX_CHARS = 400


class Phase(StrEnum):
    PLAN = "plan"
    TOOL_CALL = "tool_call"
    EVIDENCE_EVAL = "evidence_eval"
    HYPOTHESIS_UPDATE = "hypothesis_update"
    STOP = "stop"


class Action(BaseModel):
    """One call asked for: by the model (arguments as the raw JSON it wrote) or by the sweep (a dict)."""

    name: str
    arguments: str | dict[str, Any]


@dataclass(frozen=True)
class InvestigationResult:
    verdict: Verdict | None
    ledger: FindingsLedger
    results: list[ToolResult]
    tokens: int
    tool_calls: int
    llm_calls: int
    stopped_by: str
    provider: str
    model: str


def _json_object(arguments: str | dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(arguments, dict):
        return arguments
    try:
        value = json.loads(arguments)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _problems(error: ValidationError) -> list[str]:
    # include_input=False: rejected values are the model's (or an attacker steering it); never echoed.
    return [
        f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}"
        for e in error.errors(include_url=False, include_input=False)
    ]


class Investigator:
    """One investigation: create, `run` once."""

    def __init__(
        self,
        llm_session: LLMSession,
        gateway: ToolGateway,
        budget: InvestigationBudget,
        checkpoint_sink: CheckpointSink | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self.session = llm_session
        self.gateway = gateway
        self.budget = budget
        self.checkpoint_sink = checkpoint_sink
        self.settings = llm_session.settings
        self.tools = tool_payload(gateway.tools, gateway.allowlist)
        self.ledger = FindingsLedger(clock=clock)
        self._clock = clock
        self.results: list[ToolResult] = []
        # Unpredictable per investigation, so cluster text cannot carry a matching closing sentinel.
        self._tag = secrets.token_hex(8)
        self.phase = Phase.TOOL_CALL
        self.queue: list[Action] = []
        self.actions: list[Action] = []
        # Refs of results the model has not been shown yet, and what its last actions did.
        self.fresh: list[str] = []
        self.notes: list[str] = []
        self.verdict_failures = 0
        # The budget that forced the final verdict turn, once one has.
        self.forced: BudgetKind | None = None
        self.verdict: Verdict | None = None
        self.stopped_by = ""
        self._indexed = 0
        self._timeline: ToolResult | None = None
        self._eligible: dict[str, list[bool]] = {}
        self._implicated: set[str] = set()

    async def run(self, alert: Alert, checkpoint: dict[str, Any] | None = None) -> InvestigationResult:
        """Investigate `alert`, or carry on from a previous attempt's `checkpoint`."""
        self.alert = alert
        if checkpoint is not None:
            self._restore(checkpoint)
        else:
            self.queue = [Action(name=name, arguments=args) for name, args in sweep_calls(alert)]
            if not self.queue:
                # No namespace label: nothing to sweep and no evidence to reason over.
                return self._result("no_namespace")
        handlers = {
            Phase.PLAN: self._plan,
            Phase.TOOL_CALL: self._tool_call,
            Phase.EVIDENCE_EVAL: self._evidence_eval,
            Phase.HYPOTHESIS_UPDATE: self._hypothesis_update,
        }
        while self.phase is not Phase.STOP:
            phase = self.phase
            with span(f"investigator.{phase}", {"sherlog.phase": phase.value}):
                self.phase = await handlers[phase]()
            log.info("investigator phase %s -> %s", phase, self.phase)
        return self._result(self.stopped_by)

    # Phases

    async def _tool_call(self) -> Phase:
        while self.queue:
            action = self.queue.pop(0)
            try:
                self.budget.check("tool_calls")
                self.budget.check("wall_clock")
            except BudgetExceeded as e:
                self._note(f"{action.name} not run: the {e.limit} budget is spent")
                continue
            args = _json_object(action.arguments)
            # Unparseable arguments still go through the gateway, which records and reports them.
            result = await self.gateway.call(action.name, args if args is not None else action.arguments)
            self.budget.spend("tool_calls")
            self.results.append(result)
            self.fresh.append(result.ref)
            await self._checkpoint(Phase.TOOL_CALL)
        return Phase.EVIDENCE_EVAL

    async def _evidence_eval(self) -> Phase:
        for result in self.results[self._indexed :]:
            self._index(result)
        self._indexed = len(self.results)
        return Phase.HYPOTHESIS_UPDATE

    async def _hypothesis_update(self) -> Phase:
        # Ledger actions first, in the model's order, so a verdict may cite findings recorded the same turn.
        verdicts = [a for a in self.actions if a.name == "submit_verdict"]
        for action in self.actions:
            if action.name == "record_finding":
                self._note(self._record(action))
            elif action.name == "retract_finding":
                self._note(self._retract(action))
        self.actions = []
        if len(verdicts) > 1:
            self._note("only the first submit_verdict of a turn is read")
        if verdicts:
            verdict, problems = self._judge(verdicts[0])
            if verdict is not None and not problems:
                self.verdict = verdict
                self.stopped_by = f"budget_{self.forced}" if self.forced else "verdict"
                return Phase.STOP
            self.verdict_failures += 1
            if self.verdict_failures >= 2:
                return self._fallback("invalid_verdict")
            # Guidance first: a long problem (an enum listing every category) is what the cap cuts.
            self._note(
                "submit_verdict rejected; fix and resubmit, a second rejection ends the investigation: "
                + "; ".join(problems)
            )
        if self.forced is not None:
            # The forced turn was the last one, and it produced no valid verdict.
            return self._fallback(f"budget_{self.forced}")
        await self._checkpoint(Phase.PLAN)
        return Phase.PLAN

    async def _plan(self) -> Phase:
        left = self.budget.remaining()
        messages = self._messages(left)
        need = estimate_tokens(messages, self.tools) + self.settings.completion_cap("reasoning")
        if self.forced is None:
            self.forced = self._running_low(left, need)
            if self.forced is not None:
                messages = self._messages(left)
                need = estimate_tokens(messages, self.tools) + self.settings.completion_cap("reasoning")
        if left["llm_calls"] < 1 or left["tokens"] < need or left["wall_clock"] <= 0:
            return self._fallback(f"budget_{self.forced or 'tokens'}")
        try:
            response = await self.session.chat(
                "reasoning",
                messages,
                tools=self.tools,
                tool_choice=FORCE_VERDICT if self.forced else None,
            )
        except BudgetExceeded as e:
            return self._fallback(f"budget_{e.limit}")
        pinned = (self.session.provider.name, self.session.model_for("reasoning"))
        if (response.provider, response.model) != pinned:
            raise MixedProviderRun(f"reply from {response.provider} {response.model}, pinned to {pinned}")
        # Shown now, so they are no longer news; state changes only after the call succeeded, so a retried
        # attempt resumes with the same context.
        self.fresh, self.notes = [], []
        calls = [Action(name=c.name, arguments=c.arguments) for c in response.tool_calls]
        self.actions = [a for a in calls if a.name in LOCAL_TOOLS]
        self.queue = [] if self.forced else [a for a in calls if a.name not in LOCAL_TOOLS]
        if response.error is not None:
            self._note(f"the provider refused your last tool call: {response.error}")
        elif not calls:
            self._note("your last reply called no tool; call a tool, record findings or submit_verdict")
        return Phase.TOOL_CALL

    # Helpers

    def _running_low(self, left: dict[BudgetKind, int | float], need: int) -> BudgetKind | None:
        """The budget that leaves room for nothing but the final verdict call, or None."""
        if left["tool_calls"] < 1:
            return "tool_calls"
        if left["llm_calls"] < 2:
            return "llm_calls"
        if left["tokens"] < 2 * need:
            return "tokens"
        # A slow provider reply may take the whole HTTP timeout.
        if left["wall_clock"] < 2 * self.settings.llm_timeout_s:
            return "wall_clock"
        return None

    def _messages(self, left: dict[BudgetKind, int | float]) -> list[dict[str, Any]]:
        by_ref = {r.ref: r for r in self.results}
        changes = self._timeline
        turn = Turn(
            alert=alert_digest(self.alert),
            # Wall clock is left out: it differs between a recording and its replay.
            budget=(
                f"{left['tool_calls']} tool calls, {left['llm_calls']} LLM calls, "
                f"about {left['tokens']} tokens"
            ),
            notes=self.notes,
            ledger=self.ledger.active(),
            calls=[r.ref + (" (error)" if r.is_error else "") for r in self.results],
            changes=None if changes is None else Evidence(changes.ref, changes.digest),
            fresh=[
                Evidence(ref, by_ref[ref].digest)
                for ref in self.fresh
                if changes is None or ref != changes.ref
            ],
            final=self.forced is not None,
        )
        return fit_messages(turn, self._tag, self.tools, self.settings.prompt_token_limit)

    def _note(self, text: str) -> None:
        if len(self.notes) < _MAX_NOTES:
            self.notes.append(text[:_NOTE_MAX_CHARS])

    def _index(self, result: ToolResult) -> None:
        """Note what the verdict check needs: ranked changes' eligibility and the objects results show."""
        data = result.data
        if result.is_error or data is None:
            return
        if result.tool == "deploy_timeline":
            self._timeline = result
            for row in data["changes"]:
                self._eligible.setdefault(row["resource"], []).append(bool(row["eligible"]))
        elif result.tool == "kube_describe":
            self._implicated.add(f"{data['kind'].lower()}/{data['name']}")
            self._implicated.update(f"pod/{pod['name']}" for pod in data["pods"])
        elif result.tool == "kube_events":
            for event in data["events"]:
                kind, _, name = event["object"].partition("/")
                self._implicated.add(f"{kind.lower()}/{name}")

    def _executed(self, ref: str) -> bool:
        return any(r.ref == ref for r in self.results)

    def _parse[T: BaseModel](self, action: Action, model: type[T]) -> T | str:
        raw = _json_object(action.arguments)
        if raw is None:
            return f"{action.name} rejected: arguments are not a JSON object"
        try:
            return model.model_validate(raw)
        except ValidationError as e:
            return f"{action.name} rejected: " + "; ".join(_problems(e))

    def _record(self, action: Action) -> str:
        args = self._parse(action, RecordFindingArgs)
        if isinstance(args, str):
            return args
        if not self._executed(args.evidence_ref):
            return "record_finding rejected: evidence_ref is not the ref of a call made in this investigation"
        if len(self.ledger.active()) >= MAX_ACTIVE_FINDINGS:
            return f"record_finding rejected: the ledger holds {MAX_ACTIVE_FINDINGS} active findings"
        return f"record_finding: recorded {self.ledger.add(args.claim, args.evidence_ref).id}"

    def _retract(self, action: Action) -> str:
        args = self._parse(action, RetractFindingArgs)
        if isinstance(args, str):
            return args
        if not self._executed(args.evidence_ref):
            return (
                "retract_finding rejected: evidence_ref is not the ref of a call made in this investigation"
            )
        active = {f.id for f in self.ledger.active()}
        if args.finding_id not in active:
            return "retract_finding rejected: finding_id is not an active finding"
        # The ledger only lets a later finding retract an earlier one: the retraction is itself evidence.
        by = self.ledger.add(f"retracts {args.finding_id}: {args.reason}", args.evidence_ref)
        self.ledger.retract(args.finding_id, by.id)
        return f"retract_finding: {args.finding_id} retracted by {by.id}"

    def _judge(self, action: Action) -> tuple[Verdict | None, list[str]]:
        raw = _json_object(action.arguments)
        if raw is None:
            return None, ["arguments are not a JSON object"]
        try:
            verdict = Verdict.model_validate({**raw, "source": "agent"})
        except ValidationError as e:
            return None, _problems(e)
        return verdict, verdict.validate_against(self.ledger) + self._culprit_problems(verdict.culprit)

    def _culprit_problems(self, culprit: str | None) -> list[str]:
        """A culprit must be an eligible change or an object the tool results show (additions item 8)."""
        if culprit is None:
            return []
        if culprit.startswith("github/"):
            return [f"culprit {culprit} is a GitHub deploy, not a cluster object"]
        eligible = any(self._eligible.get(culprit, []))
        if eligible or culprit in self._implicated:
            return []
        if culprit in self._eligible:
            return [f"culprit {culprit} is a change not eligible for blame"]
        return [f"culprit {culprit} is neither an eligible change nor an object the tool results show"]

    def _fallback(self, stopped_by: str) -> Phase:
        self.stopped_by = stopped_by
        if self.results:
            verdict = diagnose(self.results, self.ledger)
            self.verdict = verdict.model_copy(update={"source": "baseline_fallback"})
        log.info(
            "investigator stopped by %s; baseline fallback over %d results", stopped_by, len(self.results)
        )
        return Phase.STOP

    def _result(self, stopped_by: str) -> InvestigationResult:
        used = self.budget.used()
        return InvestigationResult(
            verdict=self.verdict,
            ledger=self.ledger,
            results=self.results,
            tokens=used["tokens"],
            tool_calls=used["tool_calls"],
            llm_calls=used["llm_calls"],
            stopped_by=stopped_by,
            provider=self.session.provider.name,
            model=self.session.model_for("reasoning"),
        )

    # Checkpoints

    async def _checkpoint(self, phase: Phase) -> None:
        if self.checkpoint_sink is None:
            return
        state = {
            "version": CHECKPOINT_VERSION,
            "phase": phase.value,
            "queue": [a.model_dump() for a in self.queue],
            "actions": [a.model_dump() for a in self.actions],
            "fresh": self.fresh,
            "notes": self.notes,
            "verdict_failures": self.verdict_failures,
            "forced": self.forced,
            "ledger": self.ledger.to_dict(),
            # Redacted results (the gateway's output) with their digests and refs; the fallback needs data.
            "results": [r.model_dump(mode="json") for r in self.results],
            "budget": self.budget.used(),
            "next_step": self.gateway.next_step,
        }
        if not await self.checkpoint_sink(state):
            raise FrameworkError("checkpoint refused: the job's lease is gone")

    def _restore(self, state: dict[str, Any]) -> None:
        if state.get("version") != CHECKPOINT_VERSION:
            raise ValueError(f"unsupported checkpoint version {state.get('version')!r}")
        self.results = [ToolResult.model_validate(r) for r in state["results"]]
        last = max((r.step for r in self.results), default=0)
        if self.gateway.next_step <= max(last, state["next_step"] - 1):
            # The worker starts a resumed attempt past every recorded step; anything else would reuse refs.
            raise ValueError(f"gateway starts at step {self.gateway.next_step}, but step {last} is taken")
        self.phase = Phase(state["phase"])
        self.queue = [Action.model_validate(a) for a in state["queue"]]
        self.actions = [Action.model_validate(a) for a in state["actions"]]
        self.fresh = list(state["fresh"])
        self.notes = list(state["notes"])
        self.verdict_failures = state["verdict_failures"]
        self.forced = state["forced"]
        self.ledger = FindingsLedger.from_dict(state["ledger"], clock=self._clock)
        for kind, amount in state["budget"].items():
            self.budget.spend(kind, amount)
        for result in self.results:
            self._index(result)
        self._indexed = len(self.results)
