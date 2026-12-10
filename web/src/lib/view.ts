// Turns an investigation into what the detail page shows: the verdict and findings resolved to the tool steps
// they cite, and each step annotated with who cites it. Pure, so the evidence threading is unit-tested.

import { parseEvidenceRef, stepAnchor, stepKey } from "./format";
import { ShapeError, parseAlert, parseFindings, parseRankedChanges, parseVerdict } from "./parse";
import type { Alert, Finding, InvestigationDetail, RankedChange, ToolStep, Verdict } from "./types";

export type Parsed<T> = { ok: true; value: T } | { ok: false; problem: string };

export interface FindingView extends Finding {
  /** `tool/step` of the cited call, or null when the ref is not a `tool_call://` ref. */
  refKey: string | null;
  /** False when the cited call is not among the recorded steps. */
  stepRecorded: boolean;
  /** The claim of the finding that retracted this one. */
  retractedReason: string | null;
  citedByVerdict: boolean;
}

export interface EvidenceView {
  findingId: string;
  /** The finding's `tool_call://` ref, or null when the verdict cites a finding the ledger does not hold. */
  ref: string | null;
  refKey: string | null;
  stepRecorded: boolean;
}

export interface StepView {
  key: string;
  anchor: string;
  step: ToolStep;
  /** Finding ids citing this call, then "verdict" when the verdict's evidence does. */
  citedBy: string[];
  /** Parsed ranked changes, for a successful deploy_timeline call. */
  changes: RankedChange[] | null;
}

export interface InvestigationView {
  alert: Alert | null;
  verdict: Parsed<Verdict> | null;
  evidence: EvidenceView[];
  findings: Parsed<FindingView[]> | null;
  steps: StepView[];
}

function attempt<T>(read: () => T): Parsed<T> {
  try {
    return { ok: true, value: read() };
  } catch (e) {
    if (e instanceof ShapeError) return { ok: false, problem: e.message };
    throw e;
  }
}

export function buildView(detail: InvestigationDetail): InvestigationView {
  const recorded = new Set(detail.tool_steps.map((s) => stepKey(s.tool, s.step)));
  const first = detail.alerts[0];
  const alert = first === undefined ? null : parseAlert(first);
  const storedVerdict = detail.verdict;
  const storedLedger = detail.ledger;
  const verdict = storedVerdict === null ? null : attempt(() => parseVerdict(storedVerdict));
  const rawFindings = storedLedger === null ? null : attempt(() => parseFindings(storedLedger));

  const evidenceIds = new Set(verdict?.ok ? verdict.value.evidence_ids : []);
  const byId = new Map<string, Finding>(rawFindings?.ok ? rawFindings.value.map((f) => [f.id, f]) : []);

  const findings: Parsed<FindingView[]> | null =
    rawFindings === null
      ? null
      : rawFindings.ok
        ? {
            ok: true,
            value: rawFindings.value.map((f) => {
              const ref = parseEvidenceRef(f.evidence_ref);
              return {
                ...f,
                refKey: ref?.key ?? null,
                stepRecorded: ref !== null && recorded.has(ref.key),
                retractedReason: f.retracted_by === null ? null : (byId.get(f.retracted_by)?.claim ?? null),
                citedByVerdict: evidenceIds.has(f.id),
              };
            }),
          }
        : rawFindings;

  const evidence: EvidenceView[] = [...evidenceIds].map((id) => {
    const f = byId.get(id);
    const ref = f === undefined ? null : parseEvidenceRef(f.evidence_ref);
    return {
      findingId: id,
      ref: f?.evidence_ref ?? null,
      refKey: ref?.key ?? null,
      stepRecorded: ref !== null && recorded.has(ref.key),
    };
  });

  const citers = new Map<string, string[]>();
  for (const f of byId.values()) {
    const ref = parseEvidenceRef(f.evidence_ref);
    if (ref === null) continue;
    citers.set(ref.key, [...(citers.get(ref.key) ?? []), f.id]);
  }
  for (const e of evidence) {
    if (e.refKey === null) continue;
    const list = citers.get(e.refKey) ?? [];
    if (!list.includes("verdict")) citers.set(e.refKey, [...list, "verdict"]);
  }

  const steps: StepView[] = detail.tool_steps.map((step) => {
    const key = stepKey(step.tool, step.step);
    return {
      key,
      anchor: stepAnchor(key),
      step,
      citedBy: citers.get(key) ?? [],
      changes: step.tool === "deploy_timeline" && !step.is_error ? parseRankedChanges(step.response) : null,
    };
  });

  return { alert, verdict, evidence, findings, steps };
}
