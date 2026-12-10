import { describe, expect, it } from "vitest";

import { ShapeError, parseDetail, parseSummaryList } from "./parse";
import type { InvestigationDetail, ToolStep } from "./types";
import { buildView } from "./view";

function step(tool: string, n: number, extra: Partial<ToolStep> = {}): ToolStep {
  return {
    attempt: 1,
    step: n,
    tool,
    args: {},
    response: {},
    is_error: false,
    duration_ms: 10,
    truncated: false,
    created_at: "2026-12-10T03:12:06Z",
    ...extra,
  };
}

function detail(extra: Partial<InvestigationDetail> = {}): InvestigationDetail {
  return {
    id: "6f1c1f40-6b8e-4d1e-9c55-0a3c5b7d2e11",
    dedup_key: "shop|cartservice",
    alerts: [
      { status: "firing", labels: { alertname: "KubePodCrashLooping", namespace: "shop" }, startsAt: "2026-12-10T03:12:05Z" },
    ],
    state: "done",
    attempts: 1,
    max_attempts: 3,
    last_error: null,
    verdict: null,
    ledger: null,
    stopped_by: "concluded",
    provider: "groq",
    tokens: 1000,
    tool_calls: 3,
    refires: 0,
    slack_error: null,
    created_at: "2026-12-10T03:12:05Z",
    updated_at: "2026-12-10T03:12:46Z",
    finished_at: "2026-12-10T03:12:46Z",
    tool_steps: [],
    ...extra,
  };
}

const finding = (id: string, ref: string, more: Record<string, unknown> = {}) => ({
  id,
  claim: `claim ${id}`,
  evidence_ref: ref,
  retracted_by: null,
  created_at: "2026-12-10T03:12:10Z",
  implicit: false,
  ...more,
});

const verdict = (evidence_ids: string[]) => ({
  primary_category: "memory-limit",
  confidence: 0.82,
  evidence_ids,
  falsifier: "memory stays flat",
  secondary_categories: [],
  culprit: "deployment/cartservice",
  summary: "OOMKilled",
  recommendation: "raise the limit",
  source: "agent",
});

describe("buildView evidence threading", () => {
  const d = detail({
    tool_steps: [step("kube_describe", 1), step("prom_query", 2), step("kube_events", 3)],
    ledger: {
      next_id: 5,
      findings: [
        finding("f_1", "tool_call://kube_describe/1"),
        finding("f_2", "tool_call://prom_query/2", { retracted_by: "f_3" }),
        finding("f_3", "tool_call://prom_query/2"),
        finding("f_4", "tool_call://kube_logs/9", { implicit: true }),
      ],
    },
    verdict: verdict(["f_1", "f_3", "f_9"]),
  });
  const view = buildView(d);

  it("marks each step with the findings and the verdict that cite it", () => {
    const cited = Object.fromEntries(view.steps.map((s) => [s.key, s.citedBy]));
    expect(cited).toEqual({
      "kube_describe/1": ["f_1", "verdict"],
      "prom_query/2": ["f_2", "f_3", "verdict"],
      "kube_events/3": [],
    });
  });

  it("resolves verdict evidence through the ledger, flagging what it cannot find", () => {
    expect(view.evidence).toEqual([
      { findingId: "f_1", ref: "tool_call://kube_describe/1", refKey: "kube_describe/1", stepRecorded: true },
      { findingId: "f_3", ref: "tool_call://prom_query/2", refKey: "prom_query/2", stepRecorded: true },
      { findingId: "f_9", ref: null, refKey: null, stepRecorded: false },
    ]);
  });

  it("gives a retracted finding the claim that retracted it", () => {
    if (view.findings === null || !view.findings.ok) throw new Error("findings should parse");
    const [f1, f2, f3, f4] = view.findings.value;
    expect(f2?.retractedReason).toBe("claim f_3");
    expect(f1?.citedByVerdict).toBe(true);
    expect(f3?.citedByVerdict).toBe(true);
    expect(f4?.implicit).toBe(true);
    expect(f4?.stepRecorded).toBe(false);
  });
});

describe("buildView without a verdict or ledger", () => {
  it("leaves them null for a running investigation", () => {
    const view = buildView(detail({ state: "running", finished_at: null, tool_steps: [step("kube_describe", 1)] }));
    expect(view.verdict).toBeNull();
    expect(view.findings).toBeNull();
    expect(view.steps[0]?.citedBy).toEqual([]);
    expect(view.alert?.labels["alertname"]).toBe("KubePodCrashLooping");
  });

  it("reports a malformed verdict in place instead of throwing", () => {
    const view = buildView(detail({ verdict: { primary_category: 3 } }));
    expect(view.verdict).toEqual({ ok: false, problem: "verdict.primary_category: expected a string" });
  });
});

describe("deploy_timeline steps", () => {
  const change = {
    id: "c1",
    kind: "rollout",
    at: "2026-12-10T03:00:00Z",
    resource: "deployment/cartservice",
    summary: "rollout to revision 7",
    signature: "contrast_new_only",
    score: 0.91,
    eligible: true,
    eligibility: "new-revision contrast",
    after_alert_start: false,
  };

  it("parses ranked changes from a successful call", () => {
    const view = buildView(detail({ tool_steps: [step("deploy_timeline", 1, { response: { changes: [change] } })] }));
    expect(view.steps[0]?.changes).toEqual([
      {
        kind: "rollout",
        at: "2026-12-10T03:00:00Z",
        resource: "deployment/cartservice",
        summary: "rollout to revision 7",
        signature: "contrast_new_only",
        score: 0.91,
        eligible: true,
        eligibility: "new-revision contrast",
        after_alert_start: false,
      },
    ]);
  });

  it("does not read changes from an error or an unexpected shape", () => {
    const view = buildView(
      detail({
        tool_steps: [
          step("deploy_timeline", 1, { is_error: true, response: { error: "forbidden" } }),
          step("deploy_timeline", 2, { response: { changes: [{ kind: 1 }] } }),
        ],
      }),
    );
    expect(view.steps.map((s) => s.changes)).toEqual([null, null]);
  });
});

describe("parse at the API boundary", () => {
  it("accepts the list shape", () => {
    const rows = parseSummaryList({
      investigations: [
        {
          id: "x",
          dedup_key: "a|b",
          state: "dead",
          attempts: 3,
          refires: 0,
          primary_category: null,
          created_at: "2026-12-10T03:12:05Z",
          finished_at: null,
        },
      ],
    });
    expect(rows[0]?.state).toBe("dead");
    // An API from before alertname, confidence and last_error were added still parses.
    expect(rows[0]).toMatchObject({ alertname: null, confidence: null, last_error: null });
  });

  it("reads the list's alert name, confidence and last error", () => {
    const [row] = parseSummaryList({
      investigations: [
        {
          id: "x",
          dedup_key: "a|b",
          state: "dead",
          attempts: 3,
          refires: 0,
          primary_category: "memory-limit",
          created_at: "2026-12-10T03:12:05Z",
          finished_at: null,
          alertname: "KubePodCrashLooping",
          confidence: 0.82,
          last_error: "FrameworkError: provider down",
        },
      ],
    });
    expect(row).toMatchObject({
      alertname: "KubePodCrashLooping",
      confidence: 0.82,
      last_error: "FrameworkError: provider down",
    });
  });

  it("rejects a confidence that is not a number", () => {
    expect(() =>
      parseSummaryList({
        investigations: [
          {
            id: "x",
            dedup_key: "a|b",
            state: "done",
            attempts: 1,
            refires: 0,
            created_at: "t",
            finished_at: null,
            confidence: "high",
          },
        ],
      }),
    ).toThrow("investigations[0].confidence: expected a number or null");
  });

  it("rejects an unknown state", () => {
    expect(() =>
      parseSummaryList({
        investigations: [
          { id: "x", dedup_key: "a|b", state: "zombie", attempts: 1, refires: 0, created_at: "t", finished_at: null },
        ],
      }),
    ).toThrow(ShapeError);
  });

  it("rejects a detail missing its tool steps", () => {
    const partial: Record<string, unknown> = { ...detail() };
    delete partial["tool_steps"];
    expect(() => parseDetail(partial)).toThrow("investigation.tool_steps: expected a list");
  });

  it("round-trips a full detail", () => {
    const d = detail({ tool_steps: [step("kube_describe", 1)] });
    expect(parseDetail(JSON.parse(JSON.stringify(d)))).toEqual(d);
  });
});
