/**
 * Brand-colour names, the preset palette, and contrast maths (2026-12-25).
 *
 * The stored value stays a hex string: `primaryColor` is validated server-side and
 * renders inside a third party's page — named colours are rejected there on purpose.
 * The name is a label for the owner and never crosses the API.
 *
 * `onBrandText` mirrors `readableText` in the widget's `src/shared/contrast.ts`; if
 * one changes, the other must.
 */

export type ColourPreset = { name: string; hex: string };

export const COLOUR_PRESETS: readonly ColourPreset[] = [
  { name: "Cobalt", hex: "#1f6feb" },
  { name: "Indigo", hex: "#4f46e5" },
  { name: "Violet", hex: "#7c3aed" },
  { name: "Purple", hex: "#9333ea" },
  { name: "Magenta", hex: "#c026d3" },
  { name: "Rose", hex: "#e11d48" },
  { name: "Red", hex: "#dc2626" },
  { name: "Coral", hex: "#f97316" },
  { name: "Amber", hex: "#f5c400" },
  { name: "Gold", hex: "#eab308" },
  { name: "Lime", hex: "#65a30d" },
  { name: "Green", hex: "#16a34a" },
  { name: "Emerald", hex: "#059669" },
  { name: "Teal", hex: "#0d9488" },
  { name: "Cyan", hex: "#0891b2" },
  { name: "Sky", hex: "#0284c7" },
  { name: "Slate", hex: "#475569" },
  { name: "Charcoal", hex: "#111827" },
];

export function isHexColour(value: string): boolean {
  return /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(value.trim());
}

export function presetFor(hex: string): ColourPreset | undefined {
  const needle = hex.trim().toLowerCase();
  return COLOUR_PRESETS.find((preset) => preset.hex.toLowerCase() === needle);
}

/** "Amber" for a preset; "Custom" for anything else. */
export function colourLabel(hex: string): string {
  return presetFor(hex)?.name ?? "Custom";
}

/** Expand #abc to #aabbcc so `<input type="color">` accepts it. */
export function toSixDigitHex(value: string): string | null {
  const trimmed = value.trim();
  if (!isHexColour(trimmed)) return null;
  if (trimmed.length === 4) {
    return (
      "#" +
      trimmed
        .slice(1)
        .split("")
        .map((ch) => ch + ch)
        .join("")
    ).toLowerCase();
  }
  return trimmed.toLowerCase();
}

function channel(value: number): number {
  const s = value / 255;
  return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
}

export function relativeLuminance(hex: string): number | null {
  const six = toSixDigitHex(hex);
  if (six === null) return null;
  return (
    0.2126 * channel(parseInt(six.slice(1, 3), 16)) +
    0.7152 * channel(parseInt(six.slice(3, 5), 16)) +
    0.0722 * channel(parseInt(six.slice(5, 7), 16))
  );
}

/** WCAG contrast ratio between two colours, or null if either is not hex. */
export function contrastRatio(a: string, b: string): number | null {
  const la = relativeLuminance(a);
  const lb = relativeLuminance(b);
  if (la === null || lb === null) return null;
  const [hi, lo] = la > lb ? [la, lb] : [lb, la];
  return (hi + 0.05) / (lo + 0.05);
}

export const LIGHT_TEXT = "#ffffff";
export const DARK_TEXT = "#111827";

/** The text colour the widget uses on a brand colour: the higher-contrast choice. */
export function onBrandText(hex: string): string {
  const white = contrastRatio(hex, LIGHT_TEXT) ?? 0;
  const dark = contrastRatio(hex, DARK_TEXT) ?? 0;
  return dark > white ? DARK_TEXT : LIGHT_TEXT;
}

export function onBrandContrast(hex: string): number | null {
  const text = onBrandText(hex);
  return contrastRatio(hex, text);
}
