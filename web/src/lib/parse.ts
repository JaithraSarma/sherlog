// Runtime checks at the trust boundary: the API's JSON is checked before any page reads it. A response that does
// not match is an error the page reports ("the API answered with something this viewer cannot read"), never
// something papered over with defaults. The free-form parts (verdict, ledger, alert, tool responses) are read
// field by field, and a malformed one is reported as unreadable in place rather than failing the whole page.

import type {
  Alert,
  Finding,
  InvestigationDetail,
  InvestigationSummary,
  JsonObject,
  RankedChange,
  State,
  ToolStep,
  Verdict,
} from "./types";

export class ShapeError extends Error {
  constructor(where: string, expected: string) {
    super(`${where}: expected ${expected}`);
    this.name = "ShapeError";
  }
}

const STATES: readonly State[] = ["ready", "running", "done", "dead"];

export function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function obj(value: unknown, where: string): JsonObject {
  if (!isObject(value)) throw new ShapeError(where, "an object");
  return value;
}

function str(o: JsonObject, key: string, where: string): string {
  const v = o[key];
  if (typeof v !== "string") throw new ShapeError(`${where}.${key}`, "a string");
  return v;
}

function strOrNull(o: JsonObject, key: string, where: string): string | null {
  const v = o[key];
  if (v === null || v === undefined) return null;
  if (typeof v !== "string") throw new ShapeError(`${where}.${key}`, "a string or null");
  return v;
}

function int(o: JsonObject, key: string, where: string): number {
  const v = o[key];
  if (typeof v !== "number" || !Number.isInteger(v)) throw new ShapeError(`${where}.${key}`, "an integer");
  return v;
}

function numberOrNull(o: JsonObject, key: string, where: string): number | null {
  const v = o[key];
  if (v === null || v === undefined) return null;
  if (typeof v !== "number" || !Number.isFinite(v)) throw new ShapeError(`${where}.${key}`, "a number or null");
  return v;
}

function bool(o: JsonObject, key: string, where: string): boolean {
  const v = o[key];
  if (typeof v !== "boolean") throw new ShapeError(`${where}.${key}`, "a boolean");
  return v;
}

function objOrNull(o: JsonObject, key: string, where: string): JsonObject | null {
  const v = o[key];
  if (v === null || v === undefined) return null;
  return obj(v, `${where}.${key}`);
}

function state(o: JsonObject, where: string): State {
  const v = str(o, "state", where);
  const found = STATES.find((s) => s === v);
  if (found === undefined) throw new ShapeError(`${where}.state`, STATES.join(" | "));
  return found;
}

function list(o: JsonObject, key: string, where: string): unknown[] {
  const v = o[key];
  if (!Array.isArray(v)) throw new ShapeError(`${where}.${key}`, "a list");
  return v;
}

export function parseSummaryList(body: unknown): InvestigationSummary[] {
  const root = obj(body, "response");
  return list(root, "investigations", "response").map((raw, i) => {
    const where = `investigations[${i}]`;
    const o = obj(raw, where);
    return {
      id: str(o, "id", where),
      dedup_key: str(o, "dedup_key", where),
      state: state(o, where),
      attempts: int(o, "attempts", where),
      refires: int(o, "refires", where),
      primary_category: strOrNull(o, "primary_category", where),
      created_at: str(o, "created_at", where),
      finished_at: strOrNull(o, "finished_at", where),
      alertname: strOrNull(o, "alertname", where),
      confidence: numberOrNull(o, "confidence", where),
      last_error: strOrNull(o, "last_error", where),
    };
  });
}

function parseStep(raw: unknown, i: number): ToolStep {
  const where = `tool_steps[${i}]`;
  const o = obj(raw, where);
  return {
    attempt: int(o, "attempt", where),
    step: int(o, "step", where),
    tool: str(o, "tool", where),
    args: obj(o["args"], `${where}.args`),
    response: obj(o["response"], `${where}.response`),
    is_error: bool(o, "is_error", where),
    duration_ms: int(o, "duration_ms", where),
    truncated: bool(o, "truncated", where),
    created_at: str(o, "created_at", where),
  };
}

export function parseDetail(body: unknown): InvestigationDetail {
  const where = "investigation";
  const o = obj(body, where);
  return {
    id: str(o, "id", where),
    dedup_key: str(o, "dedup_key", where),
    alerts: list(o, "alerts", where).map((a, i) => obj(a, `${where}.alerts[${i}]`)),
    state: state(o, where),
    attempts: int(o, "attempts", where),
    max_attempts: int(o, "max_attempts", where),
    last_error: strOrNull(o, "last_error", where),
    verdict: objOrNull(o, "verdict", where),
    ledger: objOrNull(o, "ledger", where),
    stopped_by: strOrNull(o, "stopped_by", where),
    provider: strOrNull(o, "provider", where),
    tokens: int(o, "tokens", where),
    tool_calls: int(o, "tool_calls", where),
    refires: int(o, "refires", where),
    slack_error: strOrNull(o, "slack_error", where),
    created_at: str(o, "created_at", where),
    updated_at: str(o, "updated_at", where),
    finished_at: strOrNull(o, "finished_at", where),
    tool_steps: list(o, "tool_steps", where).map(parseStep),
  };
}

function stringList(o: JsonObject, key: string, where: string): string[] {
  return list(o, key, where).map((v, i) => {
    if (typeof v !== "string") throw new ShapeError(`${where}.${key}[${i}]`, "a string");
    return v;
  });
}

/** The stored verdict, or a ShapeError naming the first field that does not match `sherlog.verdict.Verdict`. */
export function parseVerdict(raw: JsonObject): Verdict {
  const where = "verdict";
  const confidence = raw["confidence"];
  return {
    primary_category: str(raw, "primary_category", where),
    confidence: typeof confidence === "number" && Number.isFinite(confidence) ? confidence : null,
    evidence_ids: stringList(raw, "evidence_ids", where),
    falsifier: str(raw, "falsifier", where),
    secondary_categories: raw["secondary_categories"] === undefined ? [] : stringList(raw, "secondary_categories", where),
    culprit: strOrNull(raw, "culprit", where),
    summary: str(raw, "summary", where),
    recommendation: str(raw, "recommendation", where),
    source: str(raw, "source", where),
  };
}

/** The findings of a stored ledger (`FindingsLedger.to_dict`), in recorded order. */
export function parseFindings(raw: JsonObject): Finding[] {
  return list(raw, "findings", "ledger").map((f, i) => {
    const where = `ledger.findings[${i}]`;
    const o = obj(f, where);
    return {
      id: str(o, "id", where),
      claim: str(o, "claim", where),
      evidence_ref: str(o, "evidence_ref", where),
      retracted_by: strOrNull(o, "retracted_by", where),
      implicit: o["implicit"] === true,
    };
  });
}

function stringMap(value: unknown): Record<string, string> {
  if (!isObject(value)) return {};
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(value)) {
    if (typeof v === "string") out[k] = v;
  }
  return out;
}

/** A stored alert. Labels and annotations keep only string values; anything else in them is not shown. */
export function parseAlert(raw: JsonObject): Alert {
  return {
    status: typeof raw["status"] === "string" ? raw["status"] : "unknown",
    labels: stringMap(raw["labels"]),
    annotations: stringMap(raw["annotations"]),
    startsAt: typeof raw["startsAt"] === "string" ? raw["startsAt"] : null,
  };
}

/** The ranked changes of a successful deploy_timeline response, or null when the response has another shape. */
export function parseRankedChanges(response: JsonObject): RankedChange[] | null {
  const changes = response["changes"];
  if (!Array.isArray(changes)) return null;
  const rows: RankedChange[] = [];
  for (const c of changes) {
    if (!isObject(c)) return null;
    const { kind, at, resource, summary, signature, score, eligible, eligibility } = c;
    if (
      typeof kind !== "string" ||
      typeof at !== "string" ||
      typeof resource !== "string" ||
      typeof eligible !== "boolean"
    ) {
      return null;
    }
    rows.push({
      kind,
      at,
      resource,
      summary: typeof summary === "string" ? summary : "",
      signature: typeof signature === "string" ? signature : "n/a",
      score: typeof score === "number" && Number.isFinite(score) ? score : null,
      eligible,
      eligibility: typeof eligibility === "string" ? eligibility : "",
      after_alert_start: c["after_alert_start"] === true,
    });
  }
  return rows;
}
