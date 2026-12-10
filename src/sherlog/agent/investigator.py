"""The investigator: a hand-rolled state machine whose working memory is the findings ledger (§17).

TOOL_CALL runs queued investigation tools (the first sweep's calls open the queue); EVIDENCE_EVAL indexes
what came back; HYPOTHESIS_UPDATE applies the model's ledger actions and judges its verdict; PLAN rebuilds the
prompt from state (never from chat history) and asks the reasoning model for its next actions; STOP ends it.

Budgets are enforced here and in the LLM session, not in the prompt. A verdict comes only from the verdict
phase, entered while two LLM calls are still left: when the model replies in text without a tool call (it
has concluded), when a budget runs low, or after two turns in a row that gathered nothing new (a call that
repeats an executed one is not run again). Its reply is structured output (no tools, `VERDICT_FORMAT`) that
may add up to `MAX_NEW_FINDINGS` findings, each checked like record_finding; an invalid reply is fed back for
one retry, then the rules baseline over the same results decides (`baseline_fallback`). FrameworkErrors
propagate: the worker retries the attempt, and the next attempt resumes from the checkpoint saved after
every tool call, on the provider and models the checkpoint names and with the wall-clock time already spent.
"""

import json
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError

from sherlog.agent.prompts import (
    LOCAL_TOOLS,
    MAX_ACTIVE_FINDINGS,
    MAX_NEW_FINDINGS,
    VERDICT_FORMAT,
    Evidence,
    RecordFindingArgs,
    RetractFindingArgs,
    Turn,
    fit_messages,
    system_prompt,
    tool_payload,
)
from sherlog.baseline import diagnose
from sherlog.clock import Clock, utc_now
from sherlog.context.redact import redact
from sherlog.errors import BudgetExceeded, FrameworkError, MixedProviderRun
from sherlog.integrations.alertmanager import Alert, alert_digest, workload_of
from sherlog.llm.budget import BudgetKind, InvestigationBudget
from sherlog.llm.client import LLMSession, estimate_tokens
from sherlog.observability import span
from sherlog.sweep import sweep_calls
from sherlog.tools.gateway import ToolGateway, ToolResult
from sherlog.tools.memory_search import NAME as MEMORY_TOOL
from sherlog.tools.recorder import canonical_json
from sherlog.verdict import EVIDENCE_REF, FindingsLedger, Verdict

log = logging.getLogger(__name__)

CHECKPOINT_VERSION = 5
CheckpointSink = Callable[[dict[str, Any]], Awaitable[bool]]
# Notes shown back to the model per turn: bounded in number and in total size so a reply full of bad calls
# cannot crowd the evidence out of the next prompt. One note fits a provider refusal that lists the enum.
_MAX_NOTES = 12
_NOTE_MAX_CHARS = 1000
_NOTES_MAX_CHARS = 2400
# Model turns in a row that may gather nothing new before the verdict phase starts.
MAX_STALLED_TURNS = 2
# Verdict-phase turns: the first and its single retry.
MAX_FINAL_TURNS = 2
# The action that carries the verdict phase's structured reply through TOOL_CALL to HYPOTHESIS_UPDATE.
_VERDICT = "verdict"
_NOT_EXECUTED = "evidence_ref is not the ref of a call made in this investigation"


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
    # One of the opening sweep's calls, whose digest stays in every prompt.
    opening: bool = False


@dataclass(frozen=True)
class InvestigationResult:
    verdict: Verdict | None
    ledger: FindingsLedger
    results: list[ToolResult]
    tokens: int
    # Of `tokens`, prompt tokens the provider served from its cache.
    cached_tokens: int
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


def resumable(checkpoint: dict[str, Any] | None) -> dict[str, Any] | None:
    """`checkpoint` if this version of the investigator can resume it, else None. A checkpoint written by
    another version (a deploy landed mid-investigation) is discarded and the investigation starts afresh:
    refusing it would fail every remaining attempt the same way."""
    if checkpoint is None:
        return None
    if checkpoint.get("version") != CHECKPOINT_VERSION:
        log.warning(
            "discarding a version %r checkpoint (this is version %d); starting afresh",
            checkpoint.get("version"),
            CHECKPOINT_VERSION,
        )
        return None
    return checkpoint


def checkpoint_results(checkpoint: dict[str, Any] | None) -> list[ToolResult]:
    """The tool results a resumable checkpoint holds (redacted, as the gateway returned them), else none."""
    state = resumable(checkpoint)
    return [] if state is None else [ToolResult.model_validate(r) for r in state["results"]]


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
        self._system = system_prompt(MEMORY_TOOL in gateway.allowlist)
        self.ledger = FindingsLedger(clock=clock)
        self._clock = clock
        self.results: list[ToolResult] = []
        # Unpredictable per investigation, so cluster text cannot carry a matching closing sentinel.
        self._tag = secrets.token_hex(8)
        self.phase = Phase.TOOL_CALL
        self.queue: list[Action] = []
        self.actions: list[Action] = []
        # Refs of the opening sweep's results, and what the model's last actions did.
        self.opening: list[str] = []
        self.notes: list[str] = []
        # Why the verdict phase started (`concluded`, `budget_<kind>` or `no_progress`), once it has, and its
        # turns so far.
        self.ending: str | None = None
        self.final_turns = 0
        self.stalled = 0
        # Whether the model's current turn has gathered anything new; None outside a model turn (the sweep).
        self.progress: bool | None = None
        self.verdict: Verdict | None = None
        self.stopped_by = ""
        self._indexed = 0
        self._timeline: ToolResult | None = None
        self._eligible: dict[str, list[bool]] = {}
        self._implicated: set[str] = set()
        # Executed calls by (tool, validated args), so a repeat is answered from the record, not run again.
        self._calls: dict[str, str] = {}
        # Cached prompt tokens of earlier attempts; this attempt's are the session's.
        self._cached_before = 0

    async def run(self, alert: Alert, checkpoint: dict[str, Any] | None = None) -> InvestigationResult:
        """Investigate `alert`, or carry on from a previous attempt's `checkpoint`."""
        self.alert = alert
        checkpoint = resumable(checkpoint)
        if checkpoint is not None:
            self._restore(checkpoint)
        else:
            self.queue = [Action(name=n, arguments=a, opening=True) for n, a in sweep_calls(alert)]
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
            args = _json_object(action.arguments)
            key = self._call_key(action.name, args)
            if key is not None and key in self._calls:
                self._note(
                    f"{action.name} not run: duplicate of {self._calls[key]}; its digest is in Opening "
                    "evidence or Recent evidence"
                )
                continue
            try:
                self.budget.check("tool_calls")
                self.budget.check("wall_clock")
            except BudgetExceeded as e:
                self._note(f"{action.name} not run: the {e.limit} budget is spent")
                continue
            # Unparseable arguments still go through the gateway, which records and reports them.
            result = await self.gateway.call(action.name, args if args is not None else action.arguments)
            self.budget.spend("tool_calls")
            self.results.append(result)
            # Only answered calls: a call that failed (a transient tool error) may be tried again.
            if key is not None and not result.is_error:
                self._calls[key] = result.ref
            if action.opening:
                self.opening.append(result.ref)
            if not result.is_error and self.progress is not None:
                self.progress = True
            await self._checkpoint(Phase.TOOL_CALL)
        return Phase.EVIDENCE_EVAL

    async def _evidence_eval(self) -> Phase:
        for result in self.results[self._indexed :]:
            self._index(result)
        self._indexed = len(self.results)
        return Phase.HYPOTHESIS_UPDATE

    async def _hypothesis_update(self) -> Phase:
        reply: Action | None = None
        for action in self.actions:
            if action.name == "record_finding":
                self._note(self._add_finding(_json_object(action.arguments), "record_finding")[1])
            elif action.name == "retract_finding":
                self._note(self._retract(action))
            else:
                reply = action
        self.actions = []
        if reply is not None:
            # A verdict's findings are staged: they enter the ledger only with a verdict that stands, so a
            # retry starts from the ledger as it was and a rejected reply's claims never become evidence.
            staged = self.ledger.to_dict()
            verdict, problems = self._judge(reply.arguments)
            if verdict is not None and not problems:
                self.verdict = verdict
                self.stopped_by = self.ending or "concluded"
                return Phase.STOP
            self.ledger = FindingsLedger.from_dict(staged, clock=self._clock)
            self._note("verdict rejected; fix it in your next reply: " + "; ".join(problems))
            self._note("the rejected verdict's new findings and cited refs were not kept: restate them")
            self.final_turns += 1
            if self.final_turns >= MAX_FINAL_TURNS:
                return self._fallback(self.ending or "concluded")
        elif self.progress is not None and self.ending is None:
            self.stalled = 0 if self.progress else self.stalled + 1
            if self.stalled >= MAX_STALLED_TURNS:
                self.ending = "no_progress"
        self.progress = None
        await self._checkpoint(Phase.PLAN)
        return Phase.PLAN

    async def _plan(self) -> Phase:
        left = self.budget.remaining()
        if self.ending is None:
            need = self._need(self._messages(left))
            low = self._running_low(left, need)
            if low is not None:
                self.ending = f"budget_{low}"
        verdict_turn = self.ending is not None
        messages = self._messages(left)
        need = self._need(messages)
        if left["llm_calls"] < 1 or left["tokens"] < need or left["wall_clock"] <= 0:
            return self._fallback(self.ending or "budget_tokens")
        try:
            if verdict_turn:
                response = await self.session.chat("reasoning", messages, response_format=VERDICT_FORMAT)
            else:
                response = await self.session.chat("reasoning", messages, tools=self.tools)
        except BudgetExceeded as e:
            return self._fallback(f"budget_{e.limit}")
        # State changes only after the call succeeded, so a retried attempt resumes with the same context.
        self.notes = []
        self.progress = False
        if verdict_turn:
            if response.error is not None:
                self._note(f"the provider refused your last reply: {response.error}")
            self.actions = [Action(name=_VERDICT, arguments=response.content or "")]
            self.queue = []
            await self._checkpoint(Phase.TOOL_CALL)
            return Phase.TOOL_CALL
        calls = [Action(name=c.name, arguments=c.arguments) for c in response.tool_calls]
        self.actions = [a for a in calls if a.name in LOCAL_TOOLS]
        self.queue = [a for a in calls if a.name not in LOCAL_TOOLS]
        if response.error is not None:
            self._note(f"the provider refused your last tool call: {response.error}")
        elif not calls:
            # A reply in text has concluded; the verdict is asked for in its own structured form, and the
            # text itself is not parsed.
            self.ending = "concluded"
        # The call's tokens are spent: a tool failing next must not lose them from a resumed budget.
        await self._checkpoint(Phase.TOOL_CALL)
        return Phase.TOOL_CALL

    # Helpers

    def _sent(self) -> list[dict[str, Any]]:
        """What goes with the messages: the verdict's response format in the verdict phase, else the tools."""
        return [VERDICT_FORMAT] if self.ending is not None else self.tools

    def _need(self, messages: list[dict[str, Any]]) -> int:
        return estimate_tokens(messages, self._sent()) + self.settings.completion_cap("reasoning")

    def _running_low(self, left: dict[BudgetKind, int | float], need: int) -> BudgetKind | None:
        """The budget that leaves room for nothing but the verdict phase's two calls, or None."""
        if left["tool_calls"] < 1:
            return "tool_calls"
        if left["llm_calls"] < 1 + MAX_FINAL_TURNS:
            return "llm_calls"
        if left["tokens"] < (1 + MAX_FINAL_TURNS) * need:
            return "tokens"
        # A slow provider reply may take the whole HTTP timeout.
        if left["wall_clock"] < (1 + MAX_FINAL_TURNS) * self.settings.llm_timeout_s:
            return "wall_clock"
        return None

    def _messages(self, left: dict[BudgetKind, int | float]) -> list[dict[str, Any]]:
        changes = self._timeline
        shown = [r for r in self.results if changes is None or r.ref != changes.ref]
        opening = set(self.opening)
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
            opening=[Evidence(r.ref, r.digest) for r in shown if r.ref in opening],
            recent=[Evidence(r.ref, r.digest) for r in reversed(shown) if r.ref not in opening],
            final=self.ending is not None,
        )
        return fit_messages(
            turn, self._tag, self._sent(), self.settings.prompt_token_limit, system=self._system
        )

    def _note(self, text: str) -> None:
        used = sum(len(n) for n in self.notes)
        if len(self.notes) < _MAX_NOTES and used < _NOTES_MAX_CHARS:
            self.notes.append(text[: min(_NOTE_MAX_CHARS, _NOTES_MAX_CHARS - used)])

    def _call_key(self, name: str, args: dict[str, Any] | None) -> str | None:
        """The identity of a call as the gateway would record it (validated, redacted args), or None when the
        gateway would refuse it anyway."""
        if args is None or name not in self.gateway.allowlist:
            return None
        try:
            parsed = self.gateway.tools[name].args_model.model_validate(args)
        except ValidationError:
            return None
        return canonical_json([name, redact(parsed.model_dump(mode="json"))])

    def _index(self, result: ToolResult) -> None:
        """Note what the verdict check needs: ranked changes' eligibility and the objects results show."""
        data = result.data
        if result.is_error or data is None:
            return
        if result.tool == "deploy_timeline":
            self._timeline = result
            for row in data["changes"]:
                self._eligible.setdefault(row["resource"], []).append(bool(row["eligible"]))
            return
        # Only the alerted workload and its pods: a namespace-wide event or a described dependency shows
        # an object exists, not that it is failing here.
        workload = workload_of(self.alert)
        if workload is None:
            return
        if result.tool == "kube_describe" and (data["name"] == workload or data["kind"] == "Pod"):
            pods = [pod["name"] for pod in data["pods"] if pod["name"].startswith(f"{workload}-")]
            if data["name"] == workload:
                self._implicated.add(f"{data['kind'].lower()}/{data['name']}")
            self._implicated.update(f"pod/{name}" for name in pods)
        elif result.tool == "kube_events" and result.args.get("workload") == workload:
            for event in data["events"]:
                kind, _, name = event["object"].partition("/")
                self._implicated.add(f"{kind.lower()}/{name}")

    def _executed(self, ref: str) -> bool:
        return any(r.ref == ref for r in self.results)

    def _validated[T: BaseModel](self, raw: object, model: type[T], what: str) -> T | str:
        """`raw` as `model`, or a note saying why `what` was rejected."""
        if not isinstance(raw, dict):
            return f"{what} rejected: arguments are not a JSON object"
        try:
            return model.model_validate(raw)
        except ValidationError as e:
            return f"{what} rejected: " + "; ".join(_problems(e))

    def _add_finding(self, raw: object, what: str, *, implicit: bool = False) -> tuple[str | None, str]:
        """Record a finding from a record_finding call, a verdict's new_findings, or (`implicit`) a tool ref
        a verdict cites: its id (None when rejected) and a note saying what happened."""
        args = self._validated(raw, RecordFindingArgs, what)
        if isinstance(args, str):
            return None, args
        if not self._executed(args.evidence_ref):
            return None, f"{what} rejected: {_NOT_EXECUTED}"
        if len(self.ledger.active()) >= MAX_ACTIVE_FINDINGS:
            return None, f"{what} rejected: the ledger holds {MAX_ACTIVE_FINDINGS} active findings"
        self.progress = True
        finding = self.ledger.add(args.claim, args.evidence_ref, implicit=implicit)
        return finding.id, f"{what}: recorded {finding.id}"

    def _retract(self, action: Action) -> str:
        args = self._validated(_json_object(action.arguments), RetractFindingArgs, "retract_finding")
        if isinstance(args, str):
            return args
        if not self._executed(args.evidence_ref):
            return f"retract_finding rejected: {_NOT_EXECUTED}"
        active = {f.id for f in self.ledger.active()}
        if args.finding_id not in active:
            return "retract_finding rejected: finding_id is not an active finding"
        # The ledger only lets a later finding retract an earlier one: the retraction is itself evidence.
        by = self.ledger.add(f"retracts {args.finding_id}: {args.reason}", args.evidence_ref)
        self.ledger.retract(args.finding_id, by.id)
        self.progress = True
        return f"retract_finding: {args.finding_id} retracted by {by.id}"

    def _judge(self, reply: str | dict[str, Any]) -> tuple[Verdict | None, list[str]]:
        """The verdict in a structured reply, after recording its new findings and citing their ids, and
        what is wrong with it (empty when it stands)."""
        raw = _json_object(reply)
        if raw is None:
            return None, ["the reply is not a JSON object"]
        raw = dict(raw)
        new = raw.pop("new_findings", None) or []
        if not isinstance(new, list):
            return None, ["new_findings: must be a list"]
        if len(new) > MAX_NEW_FINDINGS:
            self._note(f"only the first {MAX_NEW_FINDINGS} new findings are read")
        added: list[str] = []
        for item in new[:MAX_NEW_FINDINGS]:
            finding_id, note = self._add_finding(item, "new finding")
            self._note(note)
            if finding_id is not None:
                added.append(finding_id)
        cited = raw.get("evidence_ids")
        if isinstance(cited, list):
            cited = [self._cite(item, raw.get("summary")) for item in cited]
            raw["evidence_ids"] = cited + [i for i in added if i not in cited]
        if isinstance(raw.get("culprit"), str):
            # `ConfigMap/checkout-config` names the same object as the kind/name form verdicts take.
            raw["culprit"] = raw["culprit"].lower()
        try:
            verdict = Verdict.model_validate({**raw, "source": "agent"})
        except ValidationError as e:
            return None, _problems(e)
        return verdict, verdict.validate_against(self.ledger) + self._culprit_problems(verdict.culprit)

    def _cite(self, item: object, summary: object) -> object:
        """A cited tool_call:// ref of an executed call, recorded as an implicit finding and cited by its
        id; anything else unchanged. An unexecuted ref is kept, and fails validation as a finding id would."""
        if not isinstance(item, str) or not re.fullmatch(EVIDENCE_REF, item):
            return item
        claim = (summary if isinstance(summary, str) and summary.strip() else "cited by the verdict")[:200]
        finding_id, note = self._add_finding(
            {"claim": claim, "evidence_ref": item}, "cited ref", implicit=True
        )
        self._note(note)
        return finding_id if finding_id is not None else item

    def _culprit_problems(self, culprit: str | None) -> list[str]:
        """A culprit that is a change in the timeline must be eligible, whatever else names it; any other
        culprit must be an object the alerted workload's results show. Never a GitHub deploy (additions 8)."""
        if culprit is None:
            return []
        if culprit.startswith("github/"):
            return [f"culprit {culprit} is a GitHub deploy, not a cluster object"]
        if culprit in self._eligible:
            if any(self._eligible[culprit]):
                return []
            return [f"culprit {culprit} is a change not eligible for blame"]
        if culprit in self._implicated:
            return []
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
            cached_tokens=self._cached_before + self.session.cached_tokens,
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
            "opening": self.opening,
            "notes": self.notes,
            "ending": self.ending,
            "final_turns": self.final_turns,
            "stalled": self.stalled,
            "progress": self.progress,
            "ledger": self.ledger.to_dict(),
            # Redacted results (the gateway's output) with their digests and refs; the fallback needs data.
            "results": [r.model_dump(mode="json") for r in self.results],
            "budget": self.budget.used(),
            "cached_tokens": self._cached_before + self.session.cached_tokens,
            "next_step": self.gateway.next_step,
            # A resumed attempt pins these again (constraint 9) and continues the wall-clock cap.
            "provider": self.session.provider.name,
            "models": {
                "reasoning": self.session.model_for("reasoning"),
                "triage": self.session.model_for("triage"),
            },
            "elapsed_s": self.budget.elapsed(),
        }
        if not await self.checkpoint_sink(state):
            raise FrameworkError("checkpoint refused: the job's lease is gone")

    def _restore(self, state: dict[str, Any]) -> None:
        pinned = (
            self.session.provider.name,
            self.session.model_for("reasoning"),
            self.session.model_for("triage"),
        )
        saved = (state["provider"], state["models"]["reasoning"], state["models"]["triage"])
        if pinned != saved:
            # The worker resumes on the checkpoint's provider; a changed model there would still mix models.
            raise MixedProviderRun(f"checkpoint pinned {' '.join(saved)}, this attempt {' '.join(pinned)}")
        self.results = [ToolResult.model_validate(r) for r in state["results"]]
        last = max((r.step for r in self.results), default=0)
        if self.gateway.next_step <= max(last, state["next_step"] - 1):
            # The worker starts a resumed attempt past every recorded step; anything else would reuse refs.
            raise ValueError(f"gateway starts at step {self.gateway.next_step}, but step {last} is taken")
        self.phase = Phase(state["phase"])
        self.queue = [Action.model_validate(a) for a in state["queue"]]
        self.actions = [Action.model_validate(a) for a in state["actions"]]
        self.opening = list(state["opening"])
        self.notes = list(state["notes"])
        self.ending = state["ending"]
        self.final_turns = state["final_turns"]
        self.stalled = state["stalled"]
        self.progress = state["progress"]
        self.ledger = FindingsLedger.from_dict(state["ledger"], clock=self._clock)
        for kind, amount in state["budget"].items():
            self.budget.spend(kind, amount)
        self._cached_before = state["cached_tokens"]
        self.budget.resume_elapsed(state["elapsed_s"])
        for result in self.results:
            self._index(result)
            key = self._call_key(result.tool, result.args)
            if key is not None and not result.is_error:
                self._calls.setdefault(key, result.ref)
        self._indexed = len(self.results)
