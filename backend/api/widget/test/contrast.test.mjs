/**
 * readableText: the widget chooses its text colour from the brand colour (2026-12-25).
 *
 * The owner's amber #f5c400 is ~1.6:1 against white — unreadable. The helper picks
 * whichever of white and near-black has the better WCAG contrast.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

const { readableText } = await import("../src/shared/contrast.ts");

test("the owner's amber #f5c400 gets near-black text, not white", () => {
  assert.equal(readableText("#f5c400"), "#111827");
});

test("the default blue #1f6feb gets white text", () => {
  assert.equal(readableText("#1f6feb"), "#fff");
});

test("short hex and upper case are accepted", () => {
  assert.equal(readableText("#000"), "#fff");
  assert.equal(readableText("#FFF"), "#111827");
});

test("a non-hex value falls back to white rather than guessing", () => {
  assert.equal(readableText("rgb(1, 2, 3)"), "#fff");
});
