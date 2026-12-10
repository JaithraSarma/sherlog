// WCAG 2.2 AA contrast for every text colour the stylesheet uses, on every background it can sit on, in both
// themes. Reads the tokens from globals.css so a colour change cannot skip the check.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

const css = readFileSync(fileURLToPath(new URL("../app/globals.css", import.meta.url)), "utf8");

type Rgb = [number, number, number];

function block(selector: string): Record<string, string> {
  const start = css.indexOf(`${selector} {`);
  if (start < 0) throw new Error(`no ${selector} block in globals.css`);
  const body = css.slice(start, css.indexOf("}", start));
  const tokens: Record<string, string> = {};
  for (const m of body.matchAll(/--([a-z-]+):\s*([^;]+);/g)) {
    if (m[1] !== undefined && m[2] !== undefined) tokens[m[1]] = m[2].trim();
  }
  return tokens;
}

function hex(value: string | undefined): Rgb {
  const m = /^#([0-9a-f]{6})$/i.exec(value ?? "");
  if (m?.[1] === undefined) throw new Error(`not a hex colour: ${value}`);
  const n = Number.parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

/** `rgb(r g b / a)` composited over `under`. */
function tint(value: string | undefined, under: Rgb): Rgb {
  const m = /^rgb\((\d+) (\d+) (\d+) \/ ([\d.]+)\)$/.exec(value ?? "");
  if (m === null) throw new Error(`not an rgb() tint: ${value}`);
  const a = Number(m[4]);
  const over = [Number(m[1]), Number(m[2]), Number(m[3])];
  return under.map((u, i) => Math.round((over[i] ?? 0) * a + u * (1 - a))) as Rgb;
}

function luminance([r, g, b]: Rgb): number {
  const lin = (c: number) => {
    const s = c / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

function contrast(a: Rgb, b: Rgb): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

const themes = {
  light: block(":root"),
  dark: block(':root[data-theme="dark"]'),
};

describe.each(Object.entries(themes))("%s theme", (_name, t) => {
  const surface = hex(t["surface"]);
  const backgrounds: Record<string, Rgb> = {
    canvas: hex(t["canvas"]),
    surface,
    "evidence highlight": tint(t["accent-tint"], surface),
  };
  const texts = ["ink", "muted", "accent", "red", "amber", "green"];

  for (const [bgName, bg] of Object.entries(backgrounds)) {
    it.each(texts)(`%s on ${bgName} is at least 4.5:1`, (text) => {
      expect(contrast(hex(t[text]), bg)).toBeGreaterThanOrEqual(4.5);
    });
  }

  it("selected text (surface on accent) is at least 4.5:1", () => {
    expect(contrast(surface, hex(t["accent"]))).toBeGreaterThanOrEqual(4.5);
  });

  it("the focus ring (accent) is at least 3:1 against the page and panels", () => {
    expect(contrast(hex(t["accent"]), hex(t["canvas"]))).toBeGreaterThanOrEqual(3);
    expect(contrast(hex(t["accent"]), surface)).toBeGreaterThanOrEqual(3);
  });
});

it("the prefers-color-scheme dark block matches the explicit dark theme", () => {
  expect(block(':root:not([data-theme="light"])')).toEqual(themes.dark);
});
