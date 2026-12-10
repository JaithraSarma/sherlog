import { describe, expect, it } from "vitest";

import {
  elapsedMs,
  formatAge,
  formatArgs,
  formatClock,
  formatConfidence,
  formatDateTime,
  formatDuration,
  parseDedupKey,
  parseEvidenceRef,
  stepAnchor,
} from "./format";

const NOW = new Date("2026-12-10T12:00:00Z");
const ago = (s: number) => new Date(NOW.getTime() - s * 1000).toISOString();

describe("formatAge", () => {
  it.each([
    [0, "just now"],
    [9, "just now"],
    [-30, "just now"],
    [10, "10 s ago"],
    [59, "59 s ago"],
    [60, "1 min ago"],
    [4 * 60 + 59, "4 min ago"],
    [3600, "1 h ago"],
    [47 * 3600, "47 h ago"],
    [48 * 3600, "2 d ago"],
    [30 * 86400, "30 d ago"],
  ])("%i s ago reads %s", (s, want) => {
    expect(formatAge(ago(s), NOW)).toBe(want);
  });

  it("falls back to the UTC date past 30 days", () => {
    expect(formatAge("2026-10-01T23:30:00Z", NOW)).toBe("2026-10-01");
  });

  it("shows an em dash for an unreadable timestamp", () => {
    expect(formatAge("not a date", NOW)).toBe("—");
  });
});

describe("formatDuration", () => {
  it.each([
    [0, "0 ms"],
    [120, "120 ms"],
    [999, "999 ms"],
    [1000, "1.0 s"],
    [4250, "4.2 s"],
    [9999, "9.9 s"],
    [41_000, "41 s"],
    [60_000, "1 min"],
    [372_000, "6 min 12 s"],
    [3_600_000, "1 h"],
    [7_500_000, "2 h 5 min"],
  ])("%i ms reads %s", (ms, want) => {
    expect(formatDuration(ms)).toBe(want);
  });

  it.each([-1, Number.NaN, Number.POSITIVE_INFINITY])("refuses %s", (ms) => {
    expect(formatDuration(ms)).toBe("—");
  });
});

describe("elapsedMs", () => {
  it("measures between two timestamps", () => {
    expect(elapsedMs("2026-12-10T03:12:05Z", "2026-12-10T03:12:46.500Z")).toBe(41_500);
  });

  it("is null while unfinished or unreadable", () => {
    expect(elapsedMs("2026-12-10T03:12:05Z", null)).toBeNull();
    expect(elapsedMs("garbage", "2026-12-10T03:12:05Z")).toBeNull();
  });
});

describe("formatConfidence", () => {
  it.each([
    [0.82, "0.82"],
    [0, "0.00"],
    [1, "1.00"],
    [0.825, "0.82"],
    [0.8251, "0.83"],
  ])("%s reads %s", (v, want) => {
    expect(formatConfidence(v)).toBe(want);
  });

  it.each([null, undefined, -0.1, 1.01, Number.NaN])("shows an em dash for %s", (v) => {
    expect(formatConfidence(v)).toBe("—");
  });
});

describe("timestamps", () => {
  it("are shown in UTC", () => {
    expect(formatClock("2026-12-10T04:12:05+01:00")).toBe("03:12:05");
    expect(formatDateTime("2026-12-10T03:12:05.123456Z")).toBe("2026-12-10 03:12:05 UTC");
  });
});

describe("parseEvidenceRef", () => {
  it("splits a tool_call ref", () => {
    expect(parseEvidenceRef("tool_call://kube_describe/3")).toEqual({
      tool: "kube_describe",
      step: "3",
      key: "kube_describe/3",
    });
  });

  it.each([
    "",
    "f_1",
    "tool_call://kube_describe",
    "tool_call://Kube/3",
    "tool_call://kube/3/4",
    "https://example.com/x",
    "tool_call://kube/3 ",
    " tool_call://kube/3",
    "tool_call://kube/<script>",
  ])("rejects %j", (ref) => {
    expect(parseEvidenceRef(ref)).toBeNull();
  });

  it("anchors a step with a DOM-safe id", () => {
    expect(stepAnchor("prom_query/12")).toBe("step-prom_query-12");
  });
});

describe("parseDedupKey", () => {
  it("splits namespace and workload", () => {
    expect(parseDedupKey("shop|cartservice")).toEqual({ namespace: "shop", target: "cartservice" });
  });

  it("decodes percent-encoding, so an encoded bar stays inside its part", () => {
    expect(parseDedupKey("a%7Cb|High%20latency")).toEqual({ namespace: "a|b", target: "High latency" });
  });

  it("treats '-' as absent and keeps hashed parts as stored", () => {
    expect(parseDedupKey("-|sha256:ab12")).toEqual({ namespace: null, target: "sha256:ab12" });
  });

  it("keeps malformed encoding verbatim", () => {
    expect(parseDedupKey("shop|bad%zz")).toEqual({ namespace: "shop", target: "bad%zz" });
  });

  it("copes with a key without a bar", () => {
    expect(parseDedupKey("lonely")).toEqual({ namespace: null, target: "lonely" });
  });
});

describe("formatArgs", () => {
  it("is compact JSON", () => {
    expect(formatArgs({ namespace: "shop", window_minutes: 15 })).toBe('{"namespace":"shop","window_minutes":15}');
  });

  it("cuts long args with an ellipsis at the limit", () => {
    const out = formatArgs({ q: "x".repeat(200) }, 40);
    expect(out).toHaveLength(40);
    expect(out.endsWith("…")).toBe(true);
  });
});
