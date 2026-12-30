/**
 * ADMN-21 browser driver: the Documents screen's row menu, version history, remove,
 * delete and History panel, in real Chromium.
 *
 * Emits one JSON report on stdout. The verdict is `admn21_walk.py`'s `clauses()` — a
 * pure function over this report — so every clause can be shown to fail independently.
 * This file only *observes*; it does not decide.
 *
 * The walk is the row's own shape: two FAQ documents made live through the screen, a
 * new version uploaded on the same document (live set untouched), that version restored
 * from the version history panel, remove-from-live then Make live again, the last live
 * document's empty-set confirm, a delete with its 30-day confirm, and the History
 * panel before and after anything was published.
 *
 * Run through `scripts/admn21_walk.py`, which supplies the credentials.
 */

import { createRequire } from "node:module";

const { chromium } = createRequire(
  `${process.env.EVA_WIDGET ?? "../backend/api/widget"}/package.json`,
)("playwright");

const BASE = process.env.EVA_BASE_URL ?? "http://localhost";
const EMAIL = process.env.EVA_EMAIL;
const PASSWORD = process.env.EVA_PASSWORD;
const WORKSPACE = process.env.EVA_WORKSPACE ?? `ADMN21 ${Date.now()}`;
const RUN = process.env.EVA_RUN ?? Date.now().toString(36);

const QUESTION_A = `How long does standard shipping take ${RUN}`;
const ANSWER_A = `Standard shipping takes 3-5 business days (${RUN}).`;
const QUESTION_B = `Do you ship to the EU ${RUN}`;
const ANSWER_B = `Yes, we ship to the EU (${RUN}).`;

const report = {
  menu_live: {},
  menu_not_live: {},
  after_new_version: {},
  versions_panel: {},
  after_restore: {},
  after_remove_live: {},
  after_make_live_again: {},
  last_remove_confirm: {},
  after_last_remove: {},
  delete_confirm: {},
  after_delete: {},
  history_before_publish: {},
  history_after_publish: {},
  fatal: null,
  steps: [],
};

async function apiState(page, attempts = 3) {
  // The walk is chatty against one IP and SEC-02 allows 60 requests a minute, so a
  // 429 is a harness artifact, not a product state: retry after the window resets
  // rather than crashing on a response that is not the JSON shape we expect.
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    const state = await page.evaluate(async () => {
      const botsResponse = await fetch("/api/v1/bots", { credentials: "same-origin" });
      const docsResponse = await fetch("/api/v1/knowledge/documents", {
        credentials: "same-origin",
      });
      const bots = botsResponse.ok ? await botsResponse.json() : null;
      const docs = docsResponse.ok ? await docsResponse.json() : null;
      if (!Array.isArray(bots) || !Array.isArray(docs)) {
        return { retry: botsResponse.status === 429 || docsResponse.status === 429 };
      }
      const bot = bots[0] ?? {};
      return {
        retry: false,
        botId: bot.id ?? null,
        versions: bot.active_knowledge_version_ids ?? [],
        previous_set_id: bot.previous_knowledge_set_id ?? null,
        documents: docs.map((doc) => ({ id: doc.id, title: doc.title })),
      };
    });
    if (!state.retry) return state;
    await page.waitForTimeout(15000);
  }
  throw new Error("apiState kept getting 429 after retries");
}

function rowFor(page, text) {
  return page.locator("table tbody tr", { hasText: text }).first();
}

async function openMenu(page, title) {
  const row = rowFor(page, title);
  await row.locator("button", { hasText: "Actions" }).click();
  await page.waitForTimeout(250);
  return row.locator('[role="menu"]');
}

async function menuItems(page, menu) {
  return menu.evaluate((element) =>
    Array.from(element.querySelectorAll('[role="menuitem"]')).map((item) => ({
      text: (item.innerText || "").trim(),
      href: item.getAttribute("href"),
    })),
  );
}

async function liveRowCount(page) {
  return page
    .locator("table tbody tr", { has: page.locator("span", { hasText: /^live$/ }) })
    .count()
    .catch(() => -1);
}


// SEC-02 allows 60 requests a minute from one IP, and this walk — plus the screen's
// own 4-second poll while something is processing — can cross that ceiling. A 429 is
// a harness constraint, not a product state: wait for the window to clear and retry
// the same click rather than reading the response as success.
async function clickWithResponse(page, locator, matches, attempts = 4) {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    const [response] = await Promise.all([
      page.waitForResponse(matches, { timeout: 60000 }),
      locator.click(),
    ]);
    if (response.status() !== 429) return response;
    await page.waitForTimeout(30000);
  }
  throw new Error("click kept being rate limited (429)");
}

async function waitUntilNoProcessing(page) {
  for (let attempt = 0; attempt < 60; attempt += 1) {
    const processing = await page.evaluate(async () => {
      const response = await fetch("/api/v1/knowledge/documents", {
        credentials: "same-origin",
      });
      if (!response.ok) return null;
      const docs = await response.json();
      return docs.some((doc) => doc.status === "processing");
    });
    if (processing === false) return;
    await page.waitForTimeout(5000);
  }
}

async function addFaqThenMakeLive(page, question, answer) {
  await page.getByRole("tab", { name: "Add a Q&A" }).click();
  await page.fill('input[placeholder], input[type="text"]', question);
  await page.fill("textarea", answer);
  await Promise.all([
    page.waitForResponse(
      (response) =>
        response.url().includes("/api/v1/knowledge/faqs") &&
        response.request().method() === "POST",
      { timeout: 30000 },
    ),
    page.click('button[type="submit"]'),
  ]);
  await page.waitForTimeout(1200);
  await clickWithResponse(
    page,
    rowFor(page, question).locator("button", { hasText: "Make live" }),
    (response) =>
      response.url().includes("/api/v1/knowledge/publish") &&
      response.request().method() === "POST",
  );
  await page.waitForTimeout(1200);
}

async function openHistory(page) {
  await page.locator("button", { hasText: /^History$/ }).first().click();
  await page.waitForTimeout(800);
  const panel = page.locator("h3", { hasText: "Publish history" }).locator("..");
  const restore = panel.locator("button", { hasText: "Restore previous set" }).first();
  return {
    sets: await panel
      .locator("li")
      .allInnerTexts()
      .catch(() => []),
    restore_rendered: (await restore.count()) > 0,
    restore_disabled: (await restore.count()) > 0 ? await restore.isDisabled() : null,
    hint: await restore
      .locator("xpath=..")
      .locator("span")
      .first()
      .innerText()
      .catch(() => ""),
  };
}

async function closePanel(page) {
  const close = page.locator("button", { hasText: /^Close$/ }).first();
  if ((await close.count()) > 0) {
    await close.click();
    await page.waitForTimeout(300);
  }
}

async function main() {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
  const page = await context.newPage();
  page.on("pageerror", (error) => report.steps.push({ name: "pageerror", detail: String(error) }));

  try {
    await page.goto(`${BASE}/login`, { waitUntil: "networkidle" });
    await page.getByRole("button", { name: "Create a workspace" }).click();
    await page.fill('input[type="email"]', EMAIL);
    await page.fill('input[type="password"]', PASSWORD);
    await page.fill('input[type="text"]', WORKSPACE);
    await Promise.all([
      page.waitForURL((url) => !url.pathname.startsWith("/login"), { timeout: 20000 }),
      page.click('button[type="submit"]'),
    ]);
    report.steps.push({ name: "register", detail: "created a workspace through /login" });

    await page.goto(`${BASE}/knowledge`, { waitUntil: "networkidle" });
    await page.waitForTimeout(1200);

    // The History panel on a tenant that has published nothing: no sets and the
    // restore control disabled with a reason.
    report.history_before_publish = await openHistory(page);
    await closePanel(page);
    report.steps.push({
      name: "history before publish",
      detail: JSON.stringify(report.history_before_publish),
    });

    await addFaqThenMakeLive(page, QUESTION_A, ANSWER_A);
    await addFaqThenMakeLive(page, QUESTION_B, ANSWER_B);

    // ----------------------------------------------------- the row menu, both states
    let menu = await openMenu(page, QUESTION_A);
    const liveItems = await menuItems(page, menu);
    const menuLive = {
      items: liveItems.map((item) => item.text),
      download_href: (liveItems.find((item) => /Download/i.test(item.text)) ?? {}).href ?? "",
    };
    await rowFor(page, QUESTION_A).locator("button", { hasText: "Actions" }).click();
    await page.waitForTimeout(200);

    // Document B is not live after A was made live? No: A then B were both made live,
    // so the non-live state is produced by removing B from live first below. For the
    // menu's two states we use a third FAQ that is never made live.
    await page.getByRole("tab", { name: "Add a Q&A" }).click();
    await page.fill('input[placeholder], input[type="text"]', `What is the warranty ${RUN}`);
    await page.fill("textarea", `One year (${RUN}).`);
    await Promise.all([
      page.waitForResponse(
        (response) =>
          response.url().includes("/api/v1/knowledge/faqs") &&
          response.request().method() === "POST",
        { timeout: 30000 },
      ),
      page.click('button[type="submit"]'),
    ]);
    await page.waitForTimeout(1200);
    menu = await openMenu(page, `What is the warranty ${RUN}`);
    const notLiveItems = await menuItems(page, menu);
    const menuNotLive = {
      items: notLiveItems.map((item) => item.text),
    };
    await rowFor(page, `What is the warranty ${RUN}`).locator("button", { hasText: "Actions" }).click();
    await page.waitForTimeout(200);

    report.menu_live = menuLive;
    report.menu_not_live = menuNotLive;
    report.steps.push({
      name: "row menus",
      detail: `live=${menuLive.items.join("|")} not-live=${menuNotLive.items.join("|")}`,
    });

    // ------------------------------------------------------ upload a new version (A)
    const beforeVersion = await apiState(page);
    menu = await openMenu(page, QUESTION_A);
    await menu.locator('[role="menuitem"]', { hasText: "Upload new version" }).click();
    await page.waitForTimeout(400);
    const uploadForm = page.locator("form", {
      has: page.locator("h3", { hasText: "Upload a new version" }),
    });
    await uploadForm.locator('input[type="file"]').setInputFiles({
      name: "shipping-updated.md",
      mimeType: "text/markdown",
      buffer: Buffer.from(`# Shipping\n\nUpdated answer for ${RUN}.\n`),
    });
    await Promise.all([
      page.waitForResponse(
        (response) =>
          /\/api\/v1\/knowledge\/documents\/[^/]+\/versions/.test(response.url()) &&
          response.request().method() === "POST",
        { timeout: 30000 },
      ),
      uploadForm.locator('button[type="submit"]').click(),
    ]);
    await page.waitForTimeout(1200);

    // The worker processes the version; wait until the version list reports it ready.
    // Poll the one route only — the screen's own 4-second documents poll runs at the
    // same time, and stacking three requests per loop on top of it trips SEC-02's
    // 60-per-minute IP limit.
    let versionsAfterUpload = [];
    const docId = beforeVersion.documents.find((doc) => doc.title === QUESTION_A)?.id;
    const deadline = Date.now() + 180000;
    while (Date.now() < deadline) {
      const response = await page.evaluate(
        async ({ id }) =>
          (
            await fetch(`/api/v1/knowledge/documents/${id}/versions`, {
              credentials: "same-origin",
            })
          ).json(),
        { id: docId },
      );
      if (Array.isArray(response)) {
        versionsAfterUpload = response;
        if (versionsAfterUpload.length >= 2 && versionsAfterUpload[0].status === "ready") break;
      }
      await page.waitForTimeout(5000);
    }
    await waitUntilNoProcessing(page);
    const afterVersion = await apiState(page);
    report.after_new_version = {
      version_numbers: versionsAfterUpload.map((version) => version.version_no),
      newest_status: versionsAfterUpload[0]?.status ?? null,
      live_before: beforeVersion.versions,
      live_after: afterVersion.versions,
      document_count_before: beforeVersion.documents.length,
      document_count_after: afterVersion.documents.length,
    };
    report.steps.push({
      name: "new version",
      detail: JSON.stringify(report.after_new_version),
    });

    // ------------------------------------------------ version history panel + restore
    await page.reload({ waitUntil: "networkidle" });
    await page.waitForTimeout(1200);
    menu = await openMenu(page, QUESTION_A);
    await menu.locator('[role="menuitem"]', { hasText: "Version history" }).click();
    await page.waitForTimeout(1000);
    const versionsPanel = page.locator("h3", { hasText: "Versions of" }).locator("..");
    const versionRows = await versionsPanel.locator("table tbody tr").allInnerTexts();
    report.versions_panel = { rows: versionRows };
    report.steps.push({
      name: "versions panel",
      detail: `${versionRows.length} row(s)`,
    });

    const newestId = versionsAfterUpload[0]?.version_id;
    const v2Row = versionsPanel
      .locator("table tbody tr", { hasText: "shipping-updated.md" })
      .first();
    await clickWithResponse(
      page,
      v2Row.locator("button", { hasText: "Restore" }),
      (response) =>
        /\/versions\/[^/]+\/activate/.test(response.url()) &&
        response.request().method() === "POST",
    );
    await page.waitForTimeout(1200);
    await page.reload({ waitUntil: "networkidle" });
    await page.waitForTimeout(1200);
    const afterRestore = await apiState(page);
    report.after_restore = {
      versions: afterRestore.versions,
      newest_version_id: newestId,
      live_rows: await liveRowCount(page),
    };
    report.steps.push({
      name: "restore v2",
      detail: `api=${afterRestore.versions.length} live_rows=${report.after_restore.live_rows}`,
    });

    // --------------------------------------------------- remove from live, then back
    menu = await openMenu(page, QUESTION_A);
    await menu.locator('[role="menuitem"]', { hasText: "Remove from live" }).click();
    await page.waitForTimeout(400);
    const removeDialog = page.locator('[role="dialog"][aria-label="Confirm remove from live"]');
    const removeCopy = await removeDialog.innerText();
    await clickWithResponse(
      page,
      removeDialog.locator("button", { hasText: "Remove from live" }),
      (response) =>
        /\/documents\/[^/]+\/remove$/.test(new URL(response.url()).pathname) &&
        response.request().method() === "POST",
    );
    await page.waitForTimeout(1200);
    await page.reload({ waitUntil: "networkidle" });
    await page.waitForTimeout(1200);
    const afterRemove = await apiState(page);
    report.after_remove_live = {
      confirm_copy: removeCopy,
      versions: afterRemove.versions,
      still_in_documents: afterRemove.documents.some((doc) => doc.title === QUESTION_A),
      row_offers_make_live:
        (await rowFor(page, QUESTION_A)
          .locator("button", { hasText: "Make live" })
          .count()) > 0,
      live_rows: await liveRowCount(page),
    };
    report.steps.push({
      name: "remove from live",
      detail: JSON.stringify(report.after_remove_live),
    });

    // Make live again from the row's Served column.
    await clickWithResponse(
      page,
      rowFor(page, QUESTION_A).locator("button", { hasText: "Make live" }),
      (response) =>
        response.url().includes("/api/v1/knowledge/publish") &&
        response.request().method() === "POST",
    );
    await page.waitForTimeout(1200);
    const afterMakeLive = await apiState(page);
    report.after_make_live_again = {
      versions: afterMakeLive.versions,
      live_rows: await liveRowCount(page),
    };

    // ------------------------------------ remove every live document: empty-set confirm
    // A and B are live now. Remove B (one left), then A (the last) and read the copy:
    // the ruling requires the confirm to say the bot will answer only with its greeting.
    menu = await openMenu(page, QUESTION_B);
    await menu.locator('[role="menuitem"]', { hasText: "Remove from live" }).click();
    await page.waitForTimeout(300);
    await page
      .locator('[role="dialog"][aria-label="Confirm remove from live"]')
      .locator("button", { hasText: "Remove from live" })
      .click();
    await page.waitForTimeout(1200);

    menu = await openMenu(page, QUESTION_A);
    await menu.locator('[role="menuitem"]', { hasText: "Remove from live" }).click();
    await page.waitForTimeout(300);
    const lastDialog = page.locator('[role="dialog"][aria-label="Confirm remove from live"]');
    report.last_remove_confirm = { copy: await lastDialog.innerText() };
    await clickWithResponse(
      page,
      lastDialog.locator("button", { hasText: "Remove from live" }),
      (response) =>
        /\/documents\/[^/]+\/remove$/.test(new URL(response.url()).pathname) &&
        response.request().method() === "POST",
    );
    await page.waitForTimeout(1200);
    const afterLastRemove = await apiState(page);
    report.after_last_remove = {
      versions: afterLastRemove.versions,
      live_rows: await liveRowCount(page),
    };
    report.steps.push({
      name: "empty live set",
      detail: JSON.stringify(report.after_last_remove),
    });

    // ----------------------------------------------------- delete document A
    menu = await openMenu(page, QUESTION_A);
    await menu.locator('[role="menuitem"]', { hasText: "Delete" }).click();
    await page.waitForTimeout(400);
    const deleteDialog = page.locator('[role="dialog"][aria-label="Confirm delete document"]');
    report.delete_confirm = { copy: await deleteDialog.innerText() };
    await clickWithResponse(
      page,
      deleteDialog.locator("button", { hasText: "Delete document" }),
      (response) =>
        /\/api\/v1\/knowledge\/documents\/[^/]+$/.test(new URL(response.url()).pathname) &&
        response.request().method() === "DELETE",
    );
    await page.waitForTimeout(1200);
    await page.reload({ waitUntil: "networkidle" });
    await page.waitForTimeout(1200);
    const afterDelete = await apiState(page);
    report.after_delete = {
      in_documents: afterDelete.documents.some((doc) => doc.title === QUESTION_A),
      on_screen: (await rowFor(page, QUESTION_A).count()) > 0,
      versions: afterDelete.versions,
      live_rows: await liveRowCount(page),
    };
    report.steps.push({ name: "delete", detail: JSON.stringify(report.after_delete) });

    // ----------------------------------------------------- History panel after publish
    report.history_after_publish = await openHistory(page);
    report.steps.push({
      name: "history after publish",
      detail: `sets=${report.history_after_publish.sets.length} restore_disabled=${report.history_after_publish.restore_disabled}`,
    });
  } catch (error) {
    report.fatal = error.message;
  } finally {
    await browser.close();
  }

  process.stdout.write(JSON.stringify(report) + "\n");
}

main();
