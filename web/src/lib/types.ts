// Shapes of the two read endpoints, mirrored from src/sherlog/api/models.py and src/sherlog/store/investigations.py.
// `verdict`, `ledger`, `alerts`, `args` and `response` are free-form JSON objects in the API; their structure is
// parsed (and checked) in parse.ts, never assumed.

export type State = "ready" | "running" | "done" | "dead";

export type JsonObject = { [key: string]: unknown };

export interface InvestigationSummary {
  id: string;
  dedup_key: string;
  state: State;
  attempts: number;
  refires: number;
  primary_category: string | null;
  created_at: string;
  finished_at: string | null;
  // Added to the API after the first cut; null when an older API omits them.
  alertname: string | null;
  confidence: number | null;
  last_error: string | null;
}

export interface ToolStep {
  attempt: number;
  step: number;
  tool: string;
  args: JsonObject;
  response: JsonObject;
  is_error: boolean;
  duration_ms: number;
  truncated: boolean;
  created_at: string;
}

export interface InvestigationDetail {
  id: string;
  dedup_key: string;
  alerts: JsonObject[];
  state: State;
  attempts: number;
  max_attempts: number;
  last_error: string | null;
  verdict: JsonObject | null;
  ledger: JsonObject | null;
  stopped_by: string | null;
  provider: string | null;
  tokens: number;
  tool_calls: number;
  refires: number;
  slack_error: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
  tool_steps: ToolStep[];
}

// sherlog.verdict.Verdict
export type VerdictSource = "agent" | "baseline" | "baseline_fallback";

export interface Verdict {
  primary_category: string;
  confidence: number | null;
  evidence_ids: string[];
  falsifier: string;
  secondary_categories: string[];
  culprit: string | null;
  summary: string;
  recommendation: string;
  source: string;
}

// sherlog.verdict.Finding
export interface Finding {
  id: string;
  claim: string;
  evidence_ref: string;
  retracted_by: string | null;
  implicit: boolean;
}

// The persisted Alertmanager alert (Alertmanager's own field names).
export interface Alert {
  status: string;
  labels: Record<string, string>;
  annotations: Record<string, string>;
  startsAt: string | null;
}

// One row of a deploy_timeline response (src/sherlog/tools/deploy_timeline.py `_row`).
export interface RankedChange {
  kind: string;
  at: string;
  resource: string;
  summary: string;
  signature: string;
  score: number | null;
  eligible: boolean;
  eligibility: string;
  after_alert_start: boolean;
}
