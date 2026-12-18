// Themes (02C): light, dark and high contrast as CSS token sets (styles.css). "system" follows the browser's
// prefers-contrast and prefers-color-scheme and changes with them. The navy navigation is kept in every theme.

import { readPref, writePref } from "./storage";

export type ThemePref = "system" | "light" | "dark" | "high_contrast";
export type ResolvedTheme = "light" | "dark" | "high-contrast";

export const THEME_LABEL: Record<ThemePref, string> = {
  system: "Match system",
  light: "Light",
  dark: "Dark",
  high_contrast: "High contrast",
};

function matches(query: string): boolean {
  try {
    return typeof window.matchMedia === "function" && window.matchMedia(query).matches;
  } catch {
    return false;
  }
}

export function resolveTheme(pref: ThemePref): ResolvedTheme {
  if (pref === "high_contrast") return "high-contrast";
  if (pref !== "system") return pref;
  if (matches("(prefers-contrast: more)")) return "high-contrast";
  return matches("(prefers-color-scheme: dark)") ? "dark" : "light";
}

let current: ThemePref = "system";
let unwatch: (() => void) | null = null;

/** Apply a theme to the document and remember the choice (an allowlisted UI preference) for the next start. */
export function applyTheme(pref: ThemePref): void {
  current = pref;
  writePref("argus.theme", pref);
  const root = document.documentElement;
  root.dataset.theme = resolveTheme(pref);
  root.dataset.themePref = pref;
  unwatch?.();
  unwatch = null;
  if (pref === "system" && typeof window.matchMedia === "function") {
    const queries = ["(prefers-color-scheme: dark)", "(prefers-contrast: more)"].map((q) => window.matchMedia(q));
    const update = () => { if (current === "system") root.dataset.theme = resolveTheme("system"); };
    queries.forEach((q) => q.addEventListener?.("change", update));
    unwatch = () => queries.forEach((q) => q.removeEventListener?.("change", update));
  }
}

export function storedTheme(): ThemePref {
  return (readPref("argus.theme") as ThemePref | null) ?? "system";
}

// WCAG 2.x relative luminance and contrast ratio, for the token contrast checks.
function channel(c: number): number {
  const s = c / 255;
  return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
}

export function parseHex(hex: string): [number, number, number] {
  const h = hex.trim().replace(/^#/, "");
  const full = h.length === 3 ? h.split("").map((x) => x + x).join("") : h;
  if (!/^[0-9a-fA-F]{6}$/.test(full)) throw new Error(`not a hex color: ${hex}`);
  return [0, 2, 4].map((i) => parseInt(full.slice(i, i + 2), 16)) as [number, number, number];
}

export function luminance(hex: string): number {
  const [r, g, b] = parseHex(hex).map(channel) as [number, number, number];
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function contrastRatio(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}
