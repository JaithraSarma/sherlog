import "server-only";

// The only module that knows the API's address and read token. `server-only` makes importing it from a client
// component a build error, so the token cannot reach a browser bundle (ADR 0009); scripts/check-bundle.mjs
// checks the built client chunks as well.

import { ShapeError, parseDetail, parseSummaryList } from "./parse";
import type { InvestigationDetail, InvestigationSummary } from "./types";

const TIMEOUT_MS = 10_000;
const LIST_LIMIT = 50;
// sherlog.api requires a UUID path parameter; anything else is a 404 here without a round trip.
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** A failure the page explains to the reader. `detail` never contains the token. */
export interface ApiProblem {
  title: string;
  detail: string;
}

export type ApiResult<T> = { ok: true; data: T } | { ok: false; problem: ApiProblem };

interface Config {
  base: URL;
  token: string;
}

function config(): Config | ApiProblem {
  const url = process.env.SHERLOG_API_URL;
  const token = process.env.SHERLOG_API_READ_TOKEN;
  if (!url) {
    return { title: "The viewer is not configured", detail: "SHERLOG_API_URL is not set on the server running this viewer." };
  }
  let base: URL;
  try {
    base = new URL(url);
  } catch {
    return { title: "The viewer is not configured", detail: "SHERLOG_API_URL is not a valid URL." };
  }
  if (base.protocol !== "https:" && base.protocol !== "http:") {
    return { title: "The viewer is not configured", detail: "SHERLOG_API_URL must be an http or https URL." };
  }
  if (!token) {
    return {
      title: "The viewer is not configured",
      detail: "SHERLOG_API_READ_TOKEN is not set on the server running this viewer.",
    };
  }
  return { base, token };
}

function problemForStatus(status: number, host: string): ApiProblem {
  switch (status) {
    case 401:
      return {
        title: "The Sherlog API refused the read token",
        detail: `${host} answered 401. Check that SHERLOG_API_READ_TOKEN matches the API's read token.`,
      };
    case 503:
      return {
        title: "The Sherlog API has no read token configured",
        detail: `${host} answered 503. Set SHERLOG_API_READ_TOKEN on the API as well as on this viewer.`,
      };
    case 429:
      return {
        title: "The Sherlog API is rate limiting this viewer",
        detail: `${host} answered 429. Wait a minute and reload.`,
      };
    default:
      return { title: "The Sherlog API returned an error", detail: `${host} answered ${status}.` };
  }
}

type Fetched = { kind: "ok"; data: unknown } | { kind: "not_found"; host: string } | { kind: "problem"; problem: ApiProblem };

async function get(path: string): Promise<Fetched> {
  const cfg = config();
  if (!("token" in cfg)) return { kind: "problem", problem: cfg };
  // Joined onto the base path, so an API served under a prefix (https://host/sherlog) keeps it.
  const url = new URL(cfg.base.pathname.replace(/\/+$/, "") + path, cfg.base);
  const host = cfg.base.host;
  let res: Response;
  try {
    res = await fetch(url, {
      headers: { authorization: `Bearer ${cfg.token}`, accept: "application/json" },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (e) {
    const timedOut = e instanceof DOMException && e.name === "TimeoutError";
    return {
      kind: "problem",
      problem: {
        title: timedOut ? "The Sherlog API did not answer in time" : "Can't reach the Sherlog API",
        detail: timedOut
          ? `${host} did not answer within ${TIMEOUT_MS / 1000} s.`
          : `Tried ${host}. Check SHERLOG_API_URL and that the API is running.`,
      },
    };
  }
  if (res.status === 404) return { kind: "not_found", host };
  if (!res.ok) return { kind: "problem", problem: problemForStatus(res.status, host) };
  try {
    return { kind: "ok", data: await res.json() };
  } catch {
    return {
      kind: "problem",
      problem: { title: "The Sherlog API returned an error", detail: `${host} answered with invalid JSON.` },
    };
  }
}

function unreadable(e: unknown): ApiProblem {
  if (e instanceof ShapeError) {
    return {
      title: "This viewer cannot read the API's answer",
      detail: `The response does not match the shape this viewer expects (${e.message}). The viewer and API versions may differ.`,
    };
  }
  throw e;
}

export async function listInvestigations(): Promise<ApiResult<InvestigationSummary[]>> {
  const res = await get(`/v1/investigations?limit=${LIST_LIMIT}`);
  if (res.kind === "problem") return { ok: false, problem: res.problem };
  if (res.kind === "not_found") {
    // The list route always exists on a Sherlog API, so a 404 means the URL points somewhere else.
    return {
      ok: false,
      problem: {
        title: "SHERLOG_API_URL does not point at a Sherlog API",
        detail: `${res.host} has no /v1/investigations route. Check SHERLOG_API_URL.`,
      },
    };
  }
  try {
    return { ok: true, data: parseSummaryList(res.data) };
  } catch (e) {
    return { ok: false, problem: unreadable(e) };
  }
}

/** The investigation, null when the API has no such id, or a problem. */
export async function getInvestigation(id: string): Promise<ApiResult<InvestigationDetail | null>> {
  if (!UUID.test(id)) return { ok: true, data: null };
  const res = await get(`/v1/investigations/${encodeURIComponent(id)}`);
  if (res.kind === "problem") return { ok: false, problem: res.problem };
  if (res.kind === "not_found") return { ok: true, data: null };
  try {
    return { ok: true, data: parseDetail(res.data) };
  } catch (e) {
    return { ok: false, problem: unreadable(e) };
  }
}
