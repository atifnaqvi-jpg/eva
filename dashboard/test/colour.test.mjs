/**
 * The colour palette and contrast helpers (2026-12-25).
 *
 * The stored value stays hex; the name is a label only. `onBrandText` must agree
 * with the widget's `readableText`.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

const {
  COLOUR_PRESETS,
  colourLabel,
  contrastRatio,
  DARK_TEXT,
  isHexColour,
  onBrandContrast,
  onBrandText,
  presetFor,
  toSixDigitHex,
} = await import("../lib/colour.ts");

test("the amber preset has a name and is readable with dark text", () => {
  assert.equal(colourLabel("#f5c400"), "Amber");
  assert.equal(colourLabel(" #F5C400 "), "Amber");
  assert.equal(onBrandText("#f5c400"), DARK_TEXT);
  const ratio = onBrandContrast("#f5c400");
  assert.ok(ratio !== null && ratio > 7, `expected a readable contrast, got ${ratio}`);
});

test("the default cobalt keeps white text", () => {
  assert.equal(colourLabel("#1f6feb"), "Cobalt");
  assert.equal(onBrandText("#1f6feb"), "#ffffff");
});

test("every preset has a distinct name and hex", () => {
  const names = new Set(COLOUR_PRESETS.map((preset) => preset.name));
  const hexes = new Set(COLOUR_PRESETS.map((preset) => preset.hex));
  assert.equal(names.size, COLOUR_PRESETS.length);
  assert.equal(hexes.size, COLOUR_PRESETS.length);
});

test("an unknown colour is Custom, not a nearest guess", () => {
  assert.equal(colourLabel("#123456"), "Custom");
  assert.equal(presetFor("#123456"), undefined);
});

test("white on black is the full 21:1 and hex shorthand expands", () => {
  assert.equal(contrastRatio("#ffffff", "#000000"), 21);
  assert.equal(toSixDigitHex("#abc"), "#aabbcc");
  assert.equal(isHexColour("#abc"), true);
  assert.equal(isHexColour("red"), false);
});
