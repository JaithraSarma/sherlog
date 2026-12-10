import type { Metadata } from "next";
import Link from "next/link";

import { LinkPending } from "@/components/LinkPending";
import { Notice } from "@/components/Notice";
import { StateLabel } from "@/components/StateLabel";
import { listInvestigations } from "@/lib/api";
import { ApiProblemError } from "@/lib/problem";
import { elapsedMs, formatAge, formatConfidence, formatDateTime, formatDuration, parseDedupKey } from "@/lib/format";
import type { InvestigationSummary } from "@/lib/types";

export const metadata: Metadata = { title: "Investigations" };

const DASH = "—";

function retryNote(row: InvestigationSummary): string | null {
  if (row.state === "ready" && row.attempts > 0) return `Retrying after attempt ${row.attempts}`;
  return null;
}

function Row({ row, now }: { row: InvestigationSummary; now: Date }) {
  const { namespace, target } = parseDedupKey(row.dedup_key);
  // With no workload label the dedup key names the alert itself; don't repeat it as a workload.
  const workload = target !== null && target !== row.alertname ? target : null;
  const took = elapsedMs(row.created_at, row.finished_at);
  const note = retryNote(row);
  return (
    <tr>
      <td className="hide-narrow">
        <StateLabel state={row.state} />
      </td>
      <td className="cell-alert">
        <Link className="row-link" href={`/i/${row.id}`}>
          {row.alertname ?? "Unnamed alert"}
          <LinkPending />
        </Link>
        {/* At phone width the state and workload move under the name so the row fits without scrolling. */}
        <div className="show-narrow">
          <StateLabel state={row.state} />
          {workload !== null && <span className="muted"> on {workload}</span>}
        </div>
        {row.state === "dead" && (
          <div className="row-reason">
            Failed after {row.attempts} attempt{row.attempts === 1 ? "" : "s"}
            {row.last_error !== null && (
              <>
                : {row.last_error}
              </>
            )}
          </div>
        )}
        {note !== null && <div className="row-reason">{note}</div>}
      </td>
      <td className="hide-narrow cell-workload">
        {workload ?? <span className="muted">{DASH}</span>}
        {namespace !== null && <div className="muted">{namespace}</div>}
      </td>
      <td className="nowrap">{row.primary_category ?? <span className="muted">{DASH}</span>}</td>
      <td className="num hide-narrow">
        {row.confidence === null ? <span className="muted">{DASH}</span> : formatConfidence(row.confidence)}
      </td>
      <td className="num nowrap hide-narrow">
        {took === null ? <span className="muted">{DASH}</span> : formatDuration(took)}
      </td>
      <td className="nowrap">
        <time dateTime={row.created_at} title={formatDateTime(row.created_at)}>
          {formatAge(row.created_at, now)}
        </time>
      </td>
    </tr>
  );
}

export default async function InvestigationsPage() {
  const result = await listInvestigations();
  // An HTTP error status, not a 200 page with an error inside; error.tsx shows the same copy.
  if (!result.ok) throw new ApiProblemError(result.problem);
  return (
    <>
      <h1 className="page-title">Investigations</h1>
      {result.data.length === 0 ? (
        <Notice title="No investigations yet">
          <p>Alerts from Alertmanager appear here once Sherlog receives them.</p>
        </Notice>
      ) : (
        <div className="table-wrap">
          <table className="investigations">
            <caption className="visually-hidden">Newest investigations first</caption>
            <thead>
              <tr>
                <th scope="col" className="hide-narrow">
                  State
                </th>
                <th scope="col">Alert</th>
                <th scope="col" className="hide-narrow">
                  Workload
                </th>
                <th scope="col">Category</th>
                <th scope="col" className="num hide-narrow">
                  Confidence
                </th>
                <th scope="col" className="num hide-narrow">
                  Took
                </th>
                <th scope="col">Started</th>
              </tr>
            </thead>
            <tbody>
              {result.data.map((row) => (
                <Row key={row.id} row={row} now={new Date()} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
