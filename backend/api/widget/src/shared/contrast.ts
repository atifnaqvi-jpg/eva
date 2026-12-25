/**
 * Choosing text colour on the brand colour (2026-12-25).
 *
 * The widget paints the brand colour behind text in the header, the visitor bubble,
 * the send and send-to-team buttons, and (in the loader) the launcher. White on a
 * light brand — the owner's #f5c400 is only about 1.6:1 — is unreadable, so the
 * foreground is derived from the colour's WCAG relative luminance. The dashboard's
 * `lib/colour.ts` mirrors this function.
 */
export function readableText(colour: string): string {
  const match = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(colour.trim());
  if (!match) return "#fff";
  let hex = match[1] ?? "";
  if (hex.length === 3) hex = hex.split("").map((c) => c + c).join("");
  const channel = (value: number): number => {
    const s = value / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  const luminance = (h: string): number =>
    0.2126 * channel(parseInt(h.slice(0, 2), 16)) +
    0.7152 * channel(parseInt(h.slice(2, 4), 16)) +
    0.0722 * channel(parseInt(h.slice(4, 6), 16));
  const brandLum = luminance(hex);
  const whiteContrast = 1.05 / (brandLum + 0.05);
  const darkContrast = (brandLum + 0.05) / (luminance("111827") + 0.05);
  return darkContrast > whiteContrast ? "#111827" : "#fff";
}
