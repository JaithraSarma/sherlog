import type { Metadata } from "next";
import Link from "next/link";

import { Notice } from "@/components/Notice";
import { StateLabel } from "@/components/StateLabel";
import { listInvestigations } from "@/lib/api";
import { elapsedMs, formatAge, formatDateTime, formatDuration, parseDedupKey } from "@/lib/format";
import type { InvestigationSummary } from "@/lib/types";

export const metadata: Metadata = { title: "Investigations" };

const DASH = "—";

function stateTitle(row: InvestigationSummary): string | undefined {
  if (row.state === "dead") {
    return `Failed after ${row.attempts} attempt${row.attempts === 1 ? "" : "s"}. Open it for the last error.`;
  }
  if (row.state === "ready" && row.attempts > 0) return `Waiting to retry after attempt ${row.attempts}.`;
  return undefined;
}

function Row({ row, now }: { row: InvestigationSummary; now: Date }) {
  const { namespace, target } = parseDedupKey(row.dedup_key);
  const took = elapsedMs(row.created_at, row.finished_at);
  const title = stateTitle(row);
  return (
    <tr>
      <td className="hide-narrow">
        <StateLabel state={row.state} {...(title === undefined ? {} : { title })} />
      </td>
      <td className="cell-target" title={target ?? undefined}>
        <Link className="row-link" href={`/i/${row.id}`}>
          {target ?? "Unnamed alert"}
        </Link>
        {/* At phone width the state moves under the name so the row fits without scrolling. */}
        <div className="show-narrow">
          <StateLabel state={row.state} />
        </div>
      </td>
      <td className="hide-narrow">{namespace ?? <span className="muted">{DASH}</span>}</td>
      <td className="nowrap">{row.primary_category ?? <span className="muted">{DASH}</span>}</td>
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
  return (
    <>
      <h1 className="page-title">Investigations</h1>
      {!result.ok ? (
        <Notice title={result.problem.title} problem>
          <p>{result.problem.detail}</p>
        </Notice>
      ) : result.data.length === 0 ? (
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
                <th scope="col">Workload or alert</th>
                <th scope="col" className="hide-narrow">
                  Namespace
                </th>
                <th scope="col">Category</th>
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
