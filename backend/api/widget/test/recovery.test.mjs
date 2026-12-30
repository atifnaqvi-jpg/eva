/**
 * WIDG-21: the widget recovers from an expired conversation.
 *
 * Runs the shipped `dist/loader.js` in a DOM stub (the same approach as
 * storage_audit.test.mjs) and drives a real turn through the message port. The
 * first `messages` request answers with the stale-conversation SSE frame the server
 * sends after the 30-minute idle close (or a 404 `conversation_not_found` when the
 * row is gone); the loader must drop the stored id, open a new conversation, and
 * resend the visitor's message once without forwarding an error to the app.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const HERE = dirname(fileURLToPath(import.meta.url));
const BUNDLE = join(HERE, "..", "dist", "loader.js");

const API = "https://api.example.test";
const APP_ORIGIN = "https://api.example.test";

function makeElement(tag, extra = {}) {
  const el = {
    tagName: tag.toUpperCase(),
    style: { cssText: "" },
    className: "",
    textContent: "",
    children: [],
    attributes: {},
    listeners: {},
    hidden: false,
    setAttribute(name, value) {
      this.attributes[name] = value;
    },
    getAttribute(name) {
      return name in this.attributes ? this.attributes[name] : null;
    },
    append(...kids) {
      this.children.push(...kids);
    },
    appendChild(kid) {
      this.children.push(kid);
      return kid;
    },
    remove() {},
    focus() {},
    addEventListener(type, fn) {
      (this.listeners[type] ??= []).push(fn);
    },
    removeEventListener() {},
    querySelectorAll: () => [],
    ...extra,
  };
  return el;
}

function makeStorage(seed = {}) {
  const data = new Map(Object.entries(seed));
  return {
    data,
    getItem: (k) => (data.has(k) ? data.get(k) : null),
    setItem: (k, v) => data.set(k, String(v)),
    removeItem: (k) => data.delete(k),
  };
}

function jsonResponse(payload, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    body: null,
    json: async () => payload,
  };
}

function streamResponse(sse) {
  const encoded = new TextEncoder().encode(sse);
  let sent = false;
  return {
    ok: true,
    status: 200,
    json: async () => ({}),
    body: {
      getReader: () => ({
        read: async () => {
          if (!sent) {
            sent = true;
            return { value: encoded, done: false };
          }
          return { value: undefined, done: true };
        },
      }),
    },
  };
}

function errorFrame(code) {
  return `event: error\ndata: ${JSON.stringify({ code })}\n\n`;
}

function finalSse() {
  return (
    `event: token\ndata: ${JSON.stringify({ text: "Refunds take 30 days." })}\n\n` +
    `event: final\ndata: ${JSON.stringify({
      message_id: "m1",
      citations: [],
      suggestions: [],
      confidence: 0.9,
      declined: false,
    })}\n\n`
  );
}

/**
 * Boot the built loader with a controllable fetch and a DOM stub.
 *
 * Returns the posted app messages, the fetch calls, the storage, and a `send`
 * helper that drives the app->loader message port.
 */
async function boot({ expiredCode = "conversation_expired", retrySucceeds = true } = {}) {
  const posted = [];
  const calls = [];
  let conversationPosts = 0;
  let messagePosts = 0;

  const local = makeStorage();
  const session = makeStorage({
    eva_visitor: "vis-1",
    eva_conversation: "old-conv",
  });

  const fetch = async (url, options = {}) => {
    const href = String(url);
    calls.push({ url: href, method: options.method ?? "GET", body: options.body });

    if (href === `${API}/api/v1/widget/session`) {
      return jsonResponse({
        token: "tok-1",
        bot: { name: "Bot", welcome: null, suggestions: [], appearance: {}, public_id: "p" },
        powered_by_visible: true,
        online: true,
        next_open: null,
      });
    }
    if (href === `${API}/api/v1/widget/conversations`) {
      conversationPosts += 1;
      return jsonResponse({ conversation_id: `new-conv-${conversationPosts}` });
    }
    if (href.includes("/api/v1/widget/conversations/old-conv/messages")) {
      if (expiredCode === "conversation_not_found") {
        return jsonResponse(
          { detail: { error: { code: "conversation_not_found", message: "unknown" } } },
          404,
        );
      }
      return streamResponse(errorFrame(expiredCode));
    }
    if (href.includes("/api/v1/widget/conversations/new-conv")) {
      messagePosts += 1;
      if (href.endsWith("/messages")) {
        if (retrySucceeds) return streamResponse(finalSse());
        return streamResponse(errorFrame(expiredCode));
      }
    }
    throw new Error(`unexpected fetch in test: ${href}`);
  };

  const head = makeElement("head");
  const body = makeElement("body");
  const script = makeElement("script");
  script.attributes["data-bot"] = "bot-live-1";
  script.attributes["data-api"] = API;
  script.src = `${API}/widget/loader.js`;

  const document = {
    currentScript: script,
    readyState: "complete",
    head,
    body,
    createElement: (tag) => {
      const el = makeElement(tag);
      if (tag === "iframe") {
        el.contentWindow = {
          posted,
          postMessage(message) {
            posted.push(message);
          },
        };
      }
      return el;
    },
    addEventListener() {},
    removeEventListener() {},
    querySelectorAll: () => [],
    getElementById: () => null,
  };

  const windowListeners = {};

  const context = vm.createContext({
    console,
    URL,
    Promise,
    JSON,
    Math,
    Object,
    Array,
    String,
    Number,
    Error,
    Set,
    Uint8Array,
    TextEncoder,
    TextDecoder,
    document,
    location: { href: "https://shop.example.test/", origin: "https://shop.example.test" },
    localStorage: local,
    sessionStorage: session,
    crypto: { getRandomValues: (arr) => arr.fill(7) },
    fetch,
    setTimeout: (fn) => 0,
    clearTimeout() {},
    addEventListener: (type, fn) => {
      (windowListeners[type] ??= []).push(fn);
    },
    removeEventListener() {},
  });
  context.window = context;

  vm.runInContext(readFileSync(BUNDLE, "utf8"), context, { filename: "loader.js" });

  const button = body.children.find((el) => el.tagName === "BUTTON");
  assert.ok(button, "the loader created no launcher button");

  // Click the launcher: mints the session and creates the iframe.
  for (const fn of button.listeners.click ?? []) fn();
  await new Promise((resolve) => setTimeout(resolve, 10));

  const frame = body.children.find((el) => el.tagName === "IFRAME");
  assert.ok(frame, "openChat created no iframe");

  function sendAppMessage(message) {
    for (const fn of windowListeners.message ?? []) {
      fn({ source: frame.contentWindow, origin: APP_ORIGIN, data: message });
    }
  }

  async function send(text) {
    sendAppMessage({ type: "send", text });
    await new Promise((resolve) => setTimeout(resolve, 30));
  }

  return {
    posted,
    calls,
    local,
    session,
    send,
    sendAppMessage,
    get conversationPosts() {
      return conversationPosts;
    },
    get messagePosts() {
      return messagePosts;
    },
  };
}

function turnErrors(posted) {
  return posted.filter((m) => m.type === "turn" && m.event === "error");
}

test("conversation_expired clears the id, opens a new conversation and resends once (WIDG-21)", async () => {
  const env = await boot({ expiredCode: "conversation_expired" });
  await env.send("What is the return window?");

  const errors = turnErrors(env.posted);
  assert.deepEqual(errors, [], "the swallowed expiry must not reach the app as an error");

  const messageCalls = env.calls.filter((c) => c.url.includes("/messages"));
  assert.equal(messageCalls.length, 2, "the message should be sent exactly twice (original + retry)");
  assert.ok(messageCalls[0].url.includes("/old-conv/messages"));
  assert.ok(messageCalls[1].url.includes("/new-conv-1/messages"));

  assert.equal(env.conversationPosts, 1, "a new conversation should be created once");
  const post = env.calls.find((c) => c.url === `${API}/api/v1/widget/conversations`);
  assert.equal(JSON.parse(post.body).visitor_session_id, "vis-1", "same visitor, new conversation");

  // The visitor id survives; the stored conversation id is the new one.
  assert.equal(env.session.getItem("eva_visitor"), "vis-1");
  assert.equal(env.session.getItem("eva_conversation"), "new-conv-1");

  // The retry's answer reached the app.
  assert.ok(env.posted.some((m) => m.type === "turn" && m.event === "token"));
  assert.ok(env.posted.some((m) => m.type === "turn" && m.event === "final"));
});

test("conversation_not_found (404 before the stream) recovers the same way (WIDG-21)", async () => {
  const env = await boot({ expiredCode: "conversation_not_found" });
  await env.send("What is the return window?");

  assert.deepEqual(turnErrors(env.posted), []);
  const messageCalls = env.calls.filter((c) => c.url.includes("/messages"));
  assert.equal(messageCalls.length, 2);
  assert.ok(messageCalls[1].url.includes("/new-conv-1/messages"));
  assert.equal(env.session.getItem("eva_conversation"), "new-conv-1");
  assert.ok(env.posted.some((m) => m.type === "turn" && m.event === "final"));
});

test("only one retry: a second expiry is shown as an error (WIDG-21)", async () => {
  const env = await boot({ expiredCode: "conversation_expired", retrySucceeds: false });
  await env.send("What is the return window?");

  const messageCalls = env.calls.filter((c) => c.url.includes("/messages"));
  assert.equal(messageCalls.length, 2, "the loader must not loop on a persistent expiry");
  assert.equal(env.conversationPosts, 1);
  const errors = turnErrors(env.posted);
  assert.equal(errors.length, 1, "the surviving expiry is forwarded to the app");
  assert.equal(errors[0].code, "conversation_expired");
});

test("conversation_not_active stays an error and starts no new conversation (WIDG-21)", async () => {
  const env = await boot({ expiredCode: "conversation_not_active" });
  await env.send("What is the return window?");

  const messageCalls = env.calls.filter((c) => c.url.includes("/messages"));
  assert.equal(messageCalls.length, 1, "a handover must not silently start a new conversation");
  assert.equal(env.conversationPosts, 0);
  const errors = turnErrors(env.posted);
  assert.equal(errors.length, 1);
  assert.equal(errors[0].code, "conversation_not_active");
  // The stored id is left alone: it still names the handed-over conversation.
  assert.equal(env.session.getItem("eva_conversation"), "old-conv");
});
