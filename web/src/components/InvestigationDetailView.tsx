// The detail page body: answer first (verdict), the findings it rests on, then the timeline every claim points
// into. Server-rendered; only the evidence thread (highlight, expand) runs in the browser. Every string from the
// API is rendered as React text, and no value from the API becomes an href.

import Link from "next/link";
import { Fragment, type ReactNode } from "react";

import {
  elapsedMs,
  findingAnchor,
  formatArgs,
  formatClock,
  formatConfidence,
  formatDate,
  formatDateTime,
  formatDuration,
  formatJson,
  parseDedupKey,
} from "@/lib/format";
import type { InvestigationDetail, RankedChange } from "@/lib/types";
import { buildView, type EvidenceView, type FindingView, type InvestigationView, type StepView } from "@/lib/view";

import { CitingItem, EvidenceThread, StepEvent, StepLink } from "./Evidence";
import { ChevronLeft } from "./icons";
import { LinkPending } from "./LinkPending";
import { StateLabel } from "./StateLabel";

const DASH = "—";

const SOURCE: Record<string, string> = {
  agent: "Agent",
  baseline: "Rules baseline",
  baseline_fallback: "Rules fallback",
};

function sourceLabel(source: string): string {
  return SOURCE[source] ?? source;
}

function Mono({ children, title }: { children: ReactNode; title?: string }) {
  return (
    <span className="mono" {...(title === undefined ? {} : { title })}>
      {children}
    </span>
  );
}

/** A UTC clock time, with its date above it when that differs from `day` (the investigation's start date):
 * alerts and changes often predate the run, and a bare clock would read as the same day. */
/** `kind/name` with a line-break opportunity after each "/", so a narrow column breaks there rather than
 * mid-name. */
function breakAfterSlash(text: string): ReactNode {
  const parts = text.split("/");
  return parts.map((part, i) => (
    <Fragment key={i}>
      {part}
      {i < parts.length - 1 && (
        <>
          /<wbr />
        </>
      )}
    </Fragment>
  ));
}

function Time({ iso, day }: { iso: string; day: string }) {
  const date = formatDate(iso);
  return (
    <time className="mono event-time" dateTime={iso} title={formatDateTime(iso)}>
      {date !== day && <span className="event-date">{date}</span>}
      {formatClock(iso)}
    </time>
  );
}

export function titleOf(detail: InvestigationDetail, view: InvestigationView): string {
  const { namespace, target } = parseDedupKey(detail.dedup_key);
  const alertname = view.alert?.labels["alertname"];
  const where = target !== null && target !== alertname ? target : namespace;
  if (alertname && where) return `${alertname} on ${where}`;
  return alertname || where || "Investigation";
}

function Header({ detail, view }: { detail: InvestigationDetail; view: InvestigationView }) {
  const took = elapsedMs(detail.created_at, detail.finished_at);
  return (
    <header>
      <Link className="back" href="/">
        <ChevronLeft />
        Investigations
        <LinkPending />
      </Link>
      <h1 className="detail-title">{titleOf(detail, view)}</h1>
      <dl className="facts">
        <div>
          <dt>State</dt>
          <dd>
            <StateLabel state={detail.state} />
          </dd>
        </div>
        <div>
          <dt>Started</dt>
          <dd>
            <Mono>{formatDateTime(detail.created_at)}</Mono>
          </dd>
        </div>
        <div>
          <dt>Took</dt>
          <dd>
            <Mono>{took === null ? DASH : formatDuration(took)}</Mono>
          </dd>
        </div>
        <div>
          <dt>Attempts</dt>
          <dd>
            {detail.attempts} of {detail.max_attempts}
          </dd>
        </div>
        {detail.stopped_by !== null && (
          <div>
            <dt>Stopped by</dt>
            <dd>
              <Mono>{detail.stopped_by}</Mono>
            </dd>
          </div>
        )}
        {detail.provider !== null && (
          <div>
            <dt>Provider</dt>
            <dd>
              <Mono>{detail.provider}</Mono>
            </dd>
          </div>
        )}
        {/* A rules-baseline run calls no model, so "Tokens 0" would be noise in the header. */}
        {(detail.tokens > 0 || detail.provider !== null) && (
          <div>
            <dt>Tokens</dt>
            <dd>{detail.tokens.toLocaleString("en-US")}</dd>
          </div>
        )}
        <div>
          <dt>Id</dt>
          <dd>
            <Mono>{detail.id}</Mono>
          </dd>
        </div>
      </dl>
    </header>
  );
}

function EvidenceItem({ e }: { e: EvidenceView }) {
  return (
    <li>
      <a className="mono" href={`#${findingAnchor(e.findingId)}`}>
        {e.findingId}
      </a>
      {e.ref === null ? (
        <span className="muted">not in the findings ledger</span>
      ) : e.refKey !== null && e.stepRecorded ? (
        <StepLink className="mono" stepKey={e.refKey}>
          {e.ref}
        </StepLink>
      ) : (
        <span className="mono muted" title="No recorded tool call matches this reference">
          {e.ref}
        </span>
      )}
    </li>
  );
}

function NoVerdict({ detail }: { detail: InvestigationDetail }) {
  switch (detail.state) {
    case "ready":
      return <p>Queued. The verdict appears here once a worker has investigated the alert; reload to check.</p>;
    case "running":
      return <p>Investigating now. The verdict appears here when the run finishes; reload to check.</p>;
    case "dead":
      return (
        <>
          <p>
            No verdict: the job failed after {detail.attempts} attempt{detail.attempts === 1 ? "" : "s"}.
          </p>
          {detail.last_error !== null && (
            <p className="annotation">
              <span className="muted">Last error: </span>
              <Mono>{detail.last_error}</Mono>
            </p>
          )}
        </>
      );
    case "done":
      return (
        <p>
          No verdict.{" "}
          {detail.stopped_by === "no_namespace"
            ? "The alert has no namespace label, so there was nothing to investigate."
            : `The run stopped (${detail.stopped_by ?? "reason not recorded"}) without reaching one.`}
        </p>
      );
  }
}

function VerdictPanel({ detail, view }: { detail: InvestigationDetail; view: InvestigationView }) {
  const v = view.verdict;
  return (
    <section aria-labelledby="verdict-title">
      <h2 className="section-title" id="verdict-title">
        Verdict
      </h2>
      <div className="panel verdict">
        {v === null ? (
          <NoVerdict detail={detail} />
        ) : !v.ok ? (
          <p className="error-text">The stored verdict cannot be read: {v.problem}.</p>
        ) : (
          <>
            <dl className="verdict-facts">
              <div>
                <dt>Category</dt>
                <dd>
                  {v.value.primary_category}
                  {v.value.secondary_categories.length > 0 && (
                    <span className="muted"> (also {v.value.secondary_categories.join(", ")})</span>
                  )}
                </dd>
              </div>
              <div>
                <dt>Culprit</dt>
                <dd>
                  {v.value.culprit === null ? (
                    <span className="muted">none named</span>
                  ) : (
                    <span className="mono path">{breakAfterSlash(v.value.culprit)}</span>
                  )}
                </dd>
              </div>
              <div>
                <dt>Confidence</dt>
                <dd>{formatConfidence(v.value.confidence)}</dd>
              </div>
              <div>
                <dt>Source</dt>
                <dd>{sourceLabel(v.value.source)}</dd>
              </div>
            </dl>
            <dl className="verdict-body">
              <div>
                <dt>Summary</dt>
                <dd className="verdict-summary">{v.value.summary || DASH}</dd>
              </div>
              <div>
                <dt>Recommendation</dt>
                <dd>{v.value.recommendation || DASH}</dd>
              </div>
              <div>
                <dt>Would be wrong if</dt>
                <dd>{v.value.falsifier || DASH}</dd>
              </div>
              <div>
                <dt>Evidence</dt>
                <dd>
                  <ul className="evidence-list">
                    {view.evidence.map((e) => (
                      <EvidenceItem key={e.findingId} e={e} />
                    ))}
                  </ul>
                </dd>
              </div>
            </dl>
          </>
        )}
      </div>
    </section>
  );
}

function FindingRow({ f }: { f: FindingView }) {
  const retracted = f.retracted_by !== null;
  return (
    <CitingItem
      id={findingAnchor(f.id)}
      stepKey={f.stepRecorded ? f.refKey : null}
      className={retracted ? "finding-retracted" : ""}
    >
      <span className="mono finding-id">{f.id}</span>
      <span className="finding-claim">
        {retracted && <span className="visually-hidden">Retracted: </span>}
        {f.claim}
      </span>
      <span className="finding-meta">
        {f.refKey !== null && f.stepRecorded ? (
          <StepLink className="mono" stepKey={f.refKey}>
            {f.evidence_ref}
          </StepLink>
        ) : (
          <span className="mono" title="No recorded tool call matches this reference">
            {f.evidence_ref}
          </span>
        )}
        {retracted && (
          <span>
            Retracted by <a href={`#${findingAnchor(f.retracted_by ?? "")}`}>{f.retracted_by}</a>
            {f.retractedReason !== null && <>: {f.retractedReason}</>}
          </span>
        )}
        {f.citedByVerdict && <span>Cited by verdict</span>}
        {f.implicit && <span>Implicit: the verdict cited this call directly, so the claim is its summary</span>}
      </span>
    </CitingItem>
  );
}

function Findings({ view }: { view: InvestigationView }) {
  const f = view.findings;
  if (f === null) return null;
  return (
    <section aria-labelledby="findings-title">
      <h2 className="section-title" id="findings-title">
        Findings
      </h2>
      <div className="panel">
        {!f.ok ? (
          <p className="verdict error-text">The stored findings cannot be read: {f.problem}.</p>
        ) : f.value.length === 0 ? (
          <p className="verdict muted">The investigation recorded no findings.</p>
        ) : (
          <ol className="findings">
            {f.value.map((finding) => (
              <FindingRow key={finding.id} f={finding} />
            ))}
          </ol>
        )}
      </div>
    </section>
  );
}

function AlertEvent({ detail, view }: { detail: InvestigationDetail; view: InvestigationView }) {
  const alert = view.alert;
  if (alert === null) return null;
  const { alertname, namespace, severity, ...rest } = alert.labels;
  const ordered: [string, string | undefined][] = [
    ["alertname", alertname],
    ["severity", severity],
    ["namespace", namespace],
    ...Object.entries(rest).sort(([a], [b]) => a.localeCompare(b)),
  ];
  const labels = ordered.filter((e): e is [string, string] => e[1] !== undefined);
  const more = detail.alerts.length - 1;
  return (
    <li className="event event-alert">
      {alert.startsAt === null ? <span className="mono event-time">{DASH}</span> : <Time iso={alert.startsAt} day={formatDate(detail.created_at)} />}
      <div className="event-body">
        <div className="event-head">
          <span className="event-title">Alert fired</span>
          {alert.status !== "firing" && <span className="badge">{alert.status}</span>}
        </div>
        <dl className="labels">
          {labels.map(([k, v]) => (
            <div key={k}>
              <dt className="mono">{k}</dt>
              <dd className="mono">{v}</dd>
            </div>
          ))}
        </dl>
        {Object.entries(alert.annotations)
          .sort(([a], [b]) => a.localeCompare(b))
          .map(([k, v]) => (
            <p key={k} className="annotation">
              <span className="muted">{k}: </span>
              {v}
            </p>
          ))}
        {(more > 0 || detail.refires > 0) && (
          <p className="cited-by">
            {more > 0 && `${more} more alert${more === 1 ? "" : "s"} coalesced into this investigation. `}
            {detail.refires > 0 && `Re-fired ${detail.refires} time${detail.refires === 1 ? "" : "s"} since.`}
          </p>
        )}
      </div>
    </li>
  );
}

function ChangesTable({ changes, day }: { changes: RankedChange[]; day: string }) {
  if (changes.length === 0) return <p className="cited-by">No changes in the lookback window.</p>;
  return (
    // Focusable so a keyboard user can scroll it; at phone width each row stacks instead (data-label).
    <div className="changes" tabIndex={0} role="region" aria-label="Ranked changes">
      <table>
        <caption>Rank score orders changes for reading; it is not a probability.</caption>
        <thead>
          <tr>
            <th scope="col" className="num">
              Rank score
            </th>
            <th scope="col">Change</th>
            <th scope="col">At</th>
            <th scope="col">Signature</th>
            <th scope="col">Eligible for blame</th>
          </tr>
        </thead>
        <tbody>
          {changes.map((c, i) => (
            <tr key={i}>
              <td className="num mono" data-label="Rank score">
                {c.score === null ? DASH : c.score.toFixed(2)}
              </td>
              {/* Each cell holds one wrapper so the stacked phone layout keeps it in the value column. */}
              <td className="resource" data-label="Change">
                <div>
                  <span className="mono path">{breakAfterSlash(c.resource)}</span>
                  <div className="muted">
                    {c.kind}
                    {c.summary && `: ${c.summary}`}
                  </div>
                </div>
              </td>
              <td className="nowrap" data-label="At">
                <Time iso={c.at} day={day} />
              </td>
              <td data-label="Signature">
                <Mono>{c.signature}</Mono>
              </td>
              <td data-label="Eligible for blame">
                <div>
                  {c.eligible ? "Yes" : "No"}
                  {c.eligibility && <div className="muted">{c.eligibility}</div>}
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function citedByText(citedBy: string[]): string {
  return `Cited by ${citedBy.join(", ")}`;
}

function Step({ s, day }: { s: StepView; day: string }) {
  const { step } = s;
  const error = step.is_error && typeof step.response["error"] === "string" ? step.response["error"] : null;
  return (
    <StepEvent
      stepKey={s.key}
      error={step.is_error}
      time={<Time iso={step.created_at} day={day} />}
      head={
        <div className="event-head">
          <span className="mono event-title">{step.tool}</span>
          <span className="mono muted">#{step.step}</span>
          <span className="mono muted">{formatDuration(step.duration_ms)}</span>
          {step.is_error && <span className="badge badge-error">error</span>}
          {step.truncated && (
            <span className="badge" title="The response was cut to fit the model's budget; the full response is below">
              truncated
            </span>
          )}
          {s.citedBy.length > 0 && <span className="cited-by">{citedByText(s.citedBy)}</span>}
        </div>
      }
      details={
        <>
          <code className="mono args" title={formatJson(step.args)}>
            {formatArgs(step.args)}
          </code>
          {error !== null && <p className="mono error-text annotation">{error}</p>}
          {s.changes !== null && <ChangesTable changes={s.changes} day={day} />}
        </>
      }
      response={
        // Focusable so a keyboard user can scroll a long response.
        <pre className="mono response" tabIndex={0} aria-label={`Response of ${step.tool} #${step.step}`}>
          {formatJson(step.response)}
        </pre>
      }
    />
  );
}

function EndEvent({ detail, view }: { detail: InvestigationDetail; view: InvestigationView }) {
  const at = detail.finished_at;
  const v = view.verdict;
  let title: ReactNode;
  if (detail.state === "dead") title = <span className="event-title error-text">Failed</span>;
  else if (detail.state === "running") title = <span className="event-title">Investigating</span>;
  else if (detail.state === "ready") title = <span className="event-title">Waiting for a worker</span>;
  else if (v !== null && v.ok) {
    title = (
      <>
        <a className="event-title" href="#verdict-title">
          Verdict
        </a>
        <span className="muted">source: {sourceLabel(v.value.source)}</span>
      </>
    );
  } else title = <span className="event-title">Finished without a verdict</span>;
  return (
    <li className={`event event-end event-${detail.state}`}>
      {at === null ? <span className="mono event-time">{DASH}</span> : <Time iso={at} day={formatDate(detail.created_at)} />}
      <div className="event-body">
        <div className="event-head">{title}</div>
      </div>
    </li>
  );
}

function Timeline({ detail, view }: { detail: InvestigationDetail; view: InvestigationView }) {
  const multipleAttempts = new Set(view.steps.map((s) => s.step.attempt)).size > 1;
  const items: ReactNode[] = [];
  let attempt: number | null = null;
  for (const s of view.steps) {
    if (multipleAttempts && s.step.attempt !== attempt) {
      attempt = s.step.attempt;
      items.push(
        <li key={`attempt-${attempt}`} className="event-attempt">
          Attempt {attempt}
        </li>,
      );
    }
    items.push(<Step key={s.key} s={s} day={formatDate(detail.created_at)} />);
  }
  return (
    <section aria-labelledby="timeline-title">
      <h2 className="section-title" id="timeline-title">
        Timeline
      </h2>
      <div className="panel">
        <ol className="timeline">
          <AlertEvent detail={detail} view={view} />
          {items}
          {view.steps.length === 0 && (
            <li className="event event-empty">
              <span />
              <p className="event-body muted">No tool calls recorded.</p>
            </li>
          )}
          <EndEvent detail={detail} view={view} />
        </ol>
      </div>
    </section>
  );
}

export function InvestigationDetailView({ detail }: { detail: InvestigationDetail }) {
  const view = buildView(detail);
  return (
    <div className="reading">
      <Header detail={detail} view={view} />
      <EvidenceThread stepKeys={view.steps.map((s) => s.key)}>
        <VerdictPanel detail={detail} view={view} />
        <Findings view={view} />
        <Timeline detail={detail} view={view} />
      </EvidenceThread>
    </div>
  );
}
