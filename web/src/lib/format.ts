// Pure formatting helpers. Everything is shown in UTC: alerts, Slack and the cluster all speak UTC, and an
// on-call reader comparing timestamps across tools should not have to convert.

const EM_DASH = "—";

function toDate(iso: string): Date | null {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** "just now", "42 s ago", "4 min ago", "2 h ago", "3 d ago", then the UTC date once older than 30 days. */
export function formatAge(iso: string, now: Date): string {
  const then = toDate(iso);
  if (then === null) return EM_DASH;
  const s = Math.floor((now.getTime() - then.getTime()) / 1000);
  // A small negative skew between the API's clock and ours reads as "just now", not "in 2 s".
  if (s < 10) return "just now";
  if (s < 60) return `${s} s ago`;
  const min = Math.floor(s / 60);
  if (min < 60) return `${min} min ago`;
  const h = Math.floor(min / 60);
  if (h < 48) return `${h} h ago`;
  const d = Math.floor(h / 24);
  if (d <= 30) return `${d} d ago`;
  return formatDate(iso);
}

/** "120 ms", "4.2 s", "41 s", "6 min 12 s", "2 h 5 min". */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return EM_DASH;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const s = ms / 1000;
  if (s < 10) return `${(Math.floor(s * 10) / 10).toFixed(1)} s`;
  const whole = Math.floor(s);
  if (whole < 60) return `${whole} s`;
  const min = Math.floor(whole / 60);
  if (min < 60) {
    const rest = whole % 60;
    return rest === 0 ? `${min} min` : `${min} min ${rest} s`;
  }
  const h = Math.floor(min / 60);
  const restMin = min % 60;
  return restMin === 0 ? `${h} h` : `${h} h ${restMin} min`;
}

/** Milliseconds between two ISO timestamps, or null when either is missing or unreadable. */
export function elapsedMs(fromIso: string, toIso: string | null): number | null {
  if (toIso === null) return null;
  const a = toDate(fromIso);
  const b = toDate(toIso);
  if (a === null || b === null) return null;
  return b.getTime() - a.getTime();
}

/** Two decimals ("0.82"); an em dash for anything that is not a number in [0, 1]. */
export function formatConfidence(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0 || value > 1) return EM_DASH;
  return value.toFixed(2);
}

/** "03:12:05" in UTC. */
export function formatClock(iso: string): string {
  const d = toDate(iso);
  return d === null ? EM_DASH : d.toISOString().slice(11, 19);
}

/** "2026-12-10" in UTC. */
export function formatDate(iso: string): string {
  const d = toDate(iso);
  return d === null ? EM_DASH : d.toISOString().slice(0, 10);
}

/** "2026-12-10 03:12:05 UTC". */
export function formatDateTime(iso: string): string {
  const d = toDate(iso);
  return d === null ? EM_DASH : `${d.toISOString().slice(0, 10)} ${d.toISOString().slice(11, 19)} UTC`;
}

export interface EvidenceRef {
  tool: string;
  step: string;
  /** `tool/step`: the key a finding's ref and a recorded tool step share. */
  key: string;
}

// sherlog.verdict.EVIDENCE_REF
const EVIDENCE_REF = /^tool_call:\/\/([a-z][a-z0-9_]*)\/([A-Za-z0-9_-]+)$/;

/** A `tool_call://<tool>/<step>` reference, or null when the string is not one. */
export function parseEvidenceRef(ref: string): EvidenceRef | null {
  const m = EVIDENCE_REF.exec(ref);
  if (m === null || m[1] === undefined || m[2] === undefined) return null;
  return { tool: m[1], step: m[2], key: `${m[1]}/${m[2]}` };
}

export function stepKey(tool: string, step: number): string {
  return `${tool}/${step}`;
}

/** The DOM id of a tool step: tool names are `[a-z0-9_]`, so the id needs no escaping. */
export function stepAnchor(key: string): string {
  return `step-${key.replace("/", "-")}`;
}

export function findingAnchor(id: string): string {
  return `finding-${id}`;
}

export interface DedupTarget {
  namespace: string | null;
  /** The workload, or the alert name when the alert named no workload. */
  target: string | null;
}

function dedupPart(part: string): string | null {
  if (part === "" || part === "-") return null;
  // Over-long label values are stored as a hash; show that rather than pretend it is a name.
  if (part.startsWith("sha256:")) return part;
  try {
    return decodeURIComponent(part);
  } catch {
    // Not valid percent-encoding: show it exactly as stored.
    return part;
  }
}

/** Split a `namespace|target` dedup key (each part percent-encoded, "-" when absent). */
export function parseDedupKey(key: string): DedupTarget {
  const bar = key.indexOf("|");
  if (bar < 0) return { namespace: null, target: dedupPart(key) };
  return { namespace: dedupPart(key.slice(0, bar)), target: dedupPart(key.slice(bar + 1)) };
}

/** Pretty JSON for a tool's args or response; stable, two-space indent. */
export function formatJson(value: unknown): string {
  return JSON.stringify(value, null, 2) ?? "";
}

/** Compact one-line args (`{"namespace":"shop"}`), cut at `max` characters with an ellipsis. */
export function formatArgs(args: Record<string, unknown>, max = 120): string {
  const text = JSON.stringify(args) ?? "{}";
  return text.length <= max ? text : `${text.slice(0, max - 1)}…`;
}
