/**
 * Tests for chat/static/chat-dock.js — the chat dock used by /chat.
 *
 * The dock is a plain <script>, not a module: it wraps itself in an IIFE that
 * runs on load and binds to elements the page supplies. So rather than adding
 * exports to production code just to test it, each test rebuilds the markup and
 * re-runs the source with `new Function`, which gives a clean dock per test and
 * sidesteps the require cache.
 *
 * The network is never touched — global.fetch is stubbed in every test. Most of
 * these guard the failure paths, because a failed turn is what actually broke:
 * a rejected fetch left the typing dots animating over a permanently disabled
 * composer, looking exactly like Wren thinking while nothing ran.
 */

const fs = require("fs");
const path = require("path");

const DOCK_SRC = fs.readFileSync(
  path.join(__dirname, "..", "chat", "static", "chat-dock.js"), "utf8");

// The dock's contract with a page is this markup: the ids it binds to.
// index.html supplies exactly these.
const MARKUP = `
  <div id="messages"></div>
  <form id="composer">
    <button id="attach" type="button">Attach</button>
    <input type="file" id="attachFile" accept=".csv,text/csv,.pdf,application/pdf" hidden>
    <textarea id="input" rows="1"></textarea>
    <button id="send" type="submit">Send</button>
  </form>
  <button id="newChat">New chat</button>
`;

function loadDock() {
  document.body.innerHTML = MARKUP;
  new Function(DOCK_SRC)();
}

const $ = (sel) => document.querySelector(sel);
const messages = () => document.getElementById("messages");
const input = () => document.getElementById("input");
const sendBtn = () => document.getElementById("send");
const lastMessage = () => messages().lastElementChild.textContent;
const dots = () => document.querySelectorAll(".msg.typing .typing-dot");

function submit(text) {
  if (text !== undefined) input().value = text;
  document.getElementById("composer")
    .dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
}

// Let the dock's awaited fetch/.json() settle before asserting.
const settle = () => new Promise((r) => setTimeout(r, 0));

// A turn that stays in flight, so the busy state can be inspected.
function pendingTurn() {
  global.fetch = jest.fn(() => new Promise(() => {}));
}

function resolvesWith(payload) {
  global.fetch = jest.fn(() => Promise.resolve({ json: async () => payload }));
}

beforeEach(() => {
  global.fetch = jest.fn(() => Promise.resolve({ json: async () => ({}) }));
  loadDock();
});

describe("boot", () => {
  test("greets once on load", () => {
    const wren = messages().querySelectorAll(".msg.wren");
    expect(wren).toHaveLength(1);
    expect(wren[0].textContent).toContain("Hi —");
  });
});

describe("the growing composer", () => {
  // The composer is a <textarea> so a long message wraps into view instead of
  // scrolling out of sight sideways. That costs the free Enter-to-send an
  // <input> gave us, and needs the height driven from the content, since CSS
  // cannot measure it. jsdom has no layout, so scrollHeight is stubbed: what
  // is asserted is that the dock reads it and writes it back as the height.
  // content is what the text needs; border is what box-sizing: border-box
  // leaves out of scrollHeight, and what the dock has to add back.
  function stubMetrics({ content, border = 0 }) {
    const el = input();
    const define = (prop, value) => Object.defineProperty(el, prop, {
      configurable: true, get: () => value,
    });
    define("scrollHeight", content);
    define("clientHeight", content);
    define("offsetHeight", content + border);
  }

  function press(key, opts = {}) {
    input().dispatchEvent(new KeyboardEvent("keydown",
      { key, bubbles: true, cancelable: true, ...opts }));
  }

  test("grows to fit the content as it is typed", () => {
    stubMetrics({ content: 72 });
    input().value = "a long message that wraps";
    input().dispatchEvent(new Event("input", { bubbles: true }));
    expect(input().style.height).toBe("72px");
  });

  test("adds the border the content measurement leaves out", () => {
    // Without this the box is two pixels short of its own last line, and
    // shows a scrollbar it should never have needed.
    stubMetrics({ content: 72, border: 2 });
    input().value = "a long message that wraps";
    input().dispatchEvent(new Event("input", { bubbles: true }));
    expect(input().style.height).toBe("74px");
  });

  test("Enter sends the message", () => {
    resolvesWith({ type: "final", text: "ok" });
    input().value = "hello";
    press("Enter");
    expect(global.fetch).toHaveBeenCalledWith("/chat", expect.objectContaining({
      body: JSON.stringify({ message: "hello" }),
    }));
  });

  test("Shift+Enter does not send — it is a new line", () => {
    input().value = "line one";
    press("Enter", { shiftKey: true });
    expect(global.fetch).not.toHaveBeenCalled();
    expect(input().value).toBe("line one");  // left for the browser to extend
  });

  test("shrinks back to one line after the message is sent", () => {
    resolvesWith({ type: "final", text: "ok" });
    stubMetrics({ content: 72 });
    input().value = "a long message that wraps";
    input().dispatchEvent(new Event("input", { bubbles: true }));
    submit();
    expect(input().style.height).toBe("auto");
  });

  test("shrinks back to one line on a new chat", () => {
    stubMetrics({ content: 72 });
    input().value = "a long message that wraps";
    input().dispatchEvent(new Event("input", { bubbles: true }));
    document.getElementById("newChat").click();
    expect(input().value).toBe("");
    expect(input().style.height).toBe("auto");
  });
});

describe("sending a turn", () => {
  test("posts the message to /chat and echoes it into the thread", async () => {
    resolvesWith({ type: "final", text: "hi back" });
    submit("hello");
    expect(global.fetch).toHaveBeenCalledWith("/chat", expect.objectContaining({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "hello" }),
    }));
    expect(messages().querySelector(".msg.user").textContent).toBe("hello");
    expect(input().value).toBe("");  // cleared so it can't be sent twice
  });

  test("ignores an empty or whitespace-only message", () => {
    submit("   ");
    expect(global.fetch).not.toHaveBeenCalled();
  });

  test("shows typing dots and turns Send into Stop while the turn runs", () => {
    pendingTurn();
    submit("hello");
    expect(dots()).toHaveLength(3);
    // The composer is NOT locked: a message typed now is queued, not lost.
    expect(input().disabled).toBe(false);
    // The button stays enabled during a turn — it is the Stop control.
    expect(sendBtn().disabled).toBe(false);
    expect(sendBtn().textContent).toBe("Stop");
    expect(sendBtn().classList.contains("stop")).toBe(true);
  });

  test("renders the reply and unlocks the composer when the turn ends", async () => {
    resolvesWith({ type: "final", text: "Wren is your agent." });
    submit("hello");
    await settle();
    expect(dots()).toHaveLength(0);
    expect(lastMessage()).toBe("Wren is your agent.");
    expect(input().disabled).toBe(false);
    expect(sendBtn().textContent).toBe("Send");
    expect(sendBtn().classList.contains("stop")).toBe(false);
  });

  // The model ends some turns with no text at all (measured 2026-08-15: 5 of 11
  // runs on one eval case). A blank wren bubble reads as a rendering bug and
  // hides that the turn is over, so the dock names what happened.
  test("says so instead of drawing an empty bubble when the reply has no text", async () => {
    resolvesWith({ type: "final", text: "" });
    submit("what's due soon?");
    await settle();
    expect(dots()).toHaveLength(0);
    expect(lastMessage()).toContain("empty reply");
    expect(messages().querySelectorAll(".msg.wren")).toHaveLength(1);  // the greeting only
    expect(input().disabled).toBe(false);
  });

  test("treats a whitespace-only reply as empty", async () => {
    resolvesWith({ type: "final", text: "  \n " });
    submit("hello");
    await settle();
    expect(lastMessage()).toContain("empty reply");
  });

  test("renders bare HTTP(S) URLs as safe new-tab links", async () => {
    resolvesWith({ type: "final", text: "Read https://example.com/docs." });
    submit("where are the docs?");
    await settle();
    const link = messages().querySelector(".msg.wren:last-of-type a");
    expect(link.textContent).toBe("https://example.com/docs");
    expect(link.href).toBe("https://example.com/docs");
    expect(link.target).toBe("_blank");
    expect(link.rel).toBe("noopener noreferrer");
    expect(lastMessage()).toBe("Read https://example.com/docs.");
  });

  test("renders Markdown links and preserves surrounding multiline text", async () => {
    resolvesWith({
      type: "final",
      text: "Read [the docs](https://example.com/docs).\nThen visit https://example.org.",
    });
    submit("where are the docs?");
    await settle();
    const links = messages().querySelectorAll(".msg.wren:last-of-type a");
    expect([...links].map((link) => [link.textContent, link.href])).toEqual([
      ["the docs", "https://example.com/docs"],
      ["https://example.org", "https://example.org/"],
    ]);
    expect(lastMessage()).toBe("Read the docs.\nThen visit https://example.org.");
  });

  test("keeps unsafe, malformed, and HTML-like reply content as text", async () => {
    const text = "[bad](javascript:alert(1)) [broken](https://example.com not-a-url) <script>globalThis.PWNED = true</script>";
    resolvesWith({ type: "final", text });
    submit("show me links");
    await settle();
    const reply = messages().querySelector(".msg.wren:last-of-type");
    expect(reply.querySelectorAll("a")).toHaveLength(0);
    expect(reply.querySelector("script")).toBeNull();
    expect(reply.textContent).toBe(text);
    expect(globalThis.PWNED).toBeUndefined();
  });

  test("does not linkify user messages or system notices", async () => {
    resolvesWith({ error: "See https://example.com/help" });
    submit("See https://example.com/user");
    await settle();
    expect(messages().querySelector(".msg.user a")).toBeNull();
    expect(messages().querySelector(".msg.system a")).toBeNull();
  });
});

// The server summarizes a long session's oldest turns away and drops them. That
// is the moment the thread stops remembering exact wording, so it gets a visible
// marker — otherwise a later "she forgot that" has no cause you can scroll to.
describe("a turn the server compacted", () => {
  test("notes the compaction above the reply", async () => {
    resolvesWith({ type: "final", text: "hi back", compacted: true });
    submit("hello");
    await settle();
    const system = messages().querySelectorAll(".msg.system");
    expect(system).toHaveLength(1);
    expect(system[0].textContent).toContain("summarized to save room");
    // The note comes first: it explains the reply that follows it.
    expect(lastMessage()).toBe("hi back");
  });

  test("notes it on a failed turn too — the history is gone either way", async () => {
    resolvesWith({ error: "model unreachable", compacted: true });
    submit("hello");
    await settle();
    const system = [...messages().querySelectorAll(".msg.system")].map((m) => m.textContent);
    expect(system[0]).toContain("summarized to save room");
    expect(system[1]).toContain("model unreachable");
    expect(input().disabled).toBe(false);
  });

  test("says nothing on an ordinary turn", async () => {
    resolvesWith({ type: "final", text: "hi back" });
    submit("hello");
    await settle();
    expect(messages().querySelectorAll(".msg.system")).toHaveLength(0);
  });
});

describe("a turn that fails", () => {
  // The regression this file exists for. A dropped connection (laptop asleep,
  // tailnet blip) rejects the fetch; an HTML error page rejects .json(). Either
  // one escaping unhandled leaves the dots spinning over a dead composer, which
  // reads as "Wren is thinking" forever and silently eats the message.
  test("a rejected fetch clears the dots and unlocks the composer", async () => {
    global.fetch = jest.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    submit("hello");
    await settle();
    expect(dots()).toHaveLength(0);
    expect(input().disabled).toBe(false);
    expect(sendBtn().textContent).toBe("Send");
    expect(lastMessage()).toContain("couldn't reach Wren");
    expect(lastMessage()).toContain("Failed to fetch");
    expect(lastMessage()).toContain("wasn't sent");
  });

  test("a non-JSON error page clears the dots and unlocks the composer", async () => {
    global.fetch = jest.fn(() => Promise.resolve({
      json: () => Promise.reject(new SyntaxError("Unexpected token '<'")),
    }));
    submit("hello");
    await settle();
    expect(dots()).toHaveLength(0);
    expect(input().disabled).toBe(false);
    expect(lastMessage()).toContain("couldn't reach Wren");
  });

  test("a server error payload is surfaced, not swallowed", async () => {
    resolvesWith({ error: "a turn is already running for this session" });
    submit("hello");
    await settle();
    expect(dots()).toHaveLength(0);
    expect(input().disabled).toBe(false);
    expect(lastMessage()).toContain("a turn is already running");
  });

  test("the dock still works after a failure — recovery is real, not cosmetic", async () => {
    global.fetch = jest.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    submit("first");
    await settle();

    resolvesWith({ type: "final", text: "second worked" });
    submit("second");
    await settle();
    expect(global.fetch).toHaveBeenLastCalledWith("/chat", expect.objectContaining({
      body: JSON.stringify({ message: "second" }),
    }));
    expect(lastMessage()).toBe("second worked");
    expect(input().disabled).toBe(false);
  });
});

describe("stopping a turn", () => {
  test("submitting while busy cancels instead of sending a second message", () => {
    pendingTurn();
    submit("hello");
    expect(global.fetch).toHaveBeenCalledTimes(1);

    submit();  // the button is showing "Stop"
    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(global.fetch).toHaveBeenLastCalledWith("/chat/cancel", { method: "POST" });
  });

  test("a failed cancel doesn't throw — the running turn still owns the UI", async () => {
    // The cancel is fire-and-forget: the turn's own fetch resolves as
    // "cancelled" and does the cleanup, so a rejected cancel must stay quiet
    // rather than surface as an unhandled rejection.
    pendingTurn();
    submit("hello");
    global.fetch = jest.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    expect(() => submit()).not.toThrow();
    await settle();
  });

  test("a cancelled turn reports Stopped and unlocks the composer", async () => {
    resolvesWith({ type: "cancelled" });
    submit("hello");
    await settle();
    expect(dots()).toHaveLength(0);
    expect(lastMessage()).toBe("Stopped.");
    expect(input().disabled).toBe(false);
  });
});

describe("confirming a write", () => {
  const CONFIRM = {
    type: "confirm",
    summary: "Send email to owner@example.com",
    detail: "Hi, following up on claim #4471",
  };

  test("renders the summary and detail, clears the dots, and waits", async () => {
    resolvesWith(CONFIRM);
    submit("email the adjuster");
    await settle();
    expect($(".confirm").textContent).toContain("Send email to owner@example.com");
    expect($(".confirm .detail").textContent).toBe("Hi, following up on claim #4471");
    expect($(".confirm .actions").querySelectorAll("button")).toHaveLength(2);
    expect(dots()).toHaveLength(0);
    // Unlocked while it waits on the decision — the turn is paused, not running.
    expect(input().disabled).toBe(false);
  });

  test("Confirm approves the write and dismisses the card", async () => {
    resolvesWith(CONFIRM);
    submit("email the adjuster");
    await settle();

    resolvesWith({ type: "final", text: "Sent." });
    $(".confirm .yes").click();
    expect(global.fetch).toHaveBeenLastCalledWith("/chat/confirm", expect.objectContaining({
      body: JSON.stringify({ approved: true }),
    }));
    await settle();
    expect($(".confirm")).toBeNull();
    expect(lastMessage()).toBe("Sent.");
  });

  test("Cancel declines the write", async () => {
    resolvesWith(CONFIRM);
    submit("email the adjuster");
    await settle();

    resolvesWith({ type: "final", text: "Okay, skipped." });
    $(".confirm .no").click();
    expect(global.fetch).toHaveBeenLastCalledWith("/chat/confirm", expect.objectContaining({
      body: JSON.stringify({ approved: false }),
    }));
    await settle();
    expect($(".confirm")).toBeNull();
  });

  test("a confirm whose continuation fails still unlocks the composer", async () => {
    resolvesWith(CONFIRM);
    submit("email the adjuster");
    await settle();

    global.fetch = jest.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    $(".confirm .yes").click();
    await settle();
    expect(dots()).toHaveLength(0);
    expect(input().disabled).toBe(false);
    expect(lastMessage()).toContain("couldn't reach Wren");
  });

  test("summary and detail are text, never markup", async () => {
    // Both are model-derived, and the model reads untrusted input (emails, web
    // pages), so a payload like this is reachable. It must land as literal text.
    resolvesWith({
      type: "confirm",
      summary: '<img src=x onerror="globalThis.PWNED = true">',
      detail: "<script>globalThis.PWNED = true</script>",
    });
    submit("do the thing");
    await settle();
    expect($(".confirm img")).toBeNull();
    expect($(".confirm script")).toBeNull();
    expect(globalThis.PWNED).toBeUndefined();
    expect($(".confirm").textContent).toContain("<img src=x");
  });
});

describe("new chat", () => {
  test("resets the server session, clears the thread, and re-greets", async () => {
    resolvesWith({ type: "final", text: "hi back" });
    submit("hello");
    await settle();
    expect(messages().children.length).toBeGreaterThan(1);

    document.getElementById("newChat").click();
    await settle();
    expect(global.fetch).toHaveBeenLastCalledWith("/chat/new", { method: "POST" });
    const remaining = messages().children;
    expect(remaining).toHaveLength(1);
    expect(remaining[0].textContent).toContain("Hi —");
  });

  test("unlocks the composer when started mid-turn", async () => {
    // The old turn's answer is ignored, so it never clears the busy state.
    // Without the client-side reset the dock sits showing "Stop" forever on a
    // fresh session that can't be typed into.
    pendingTurn();
    submit("hello");
    expect(sendBtn().textContent).toBe("Stop");

    document.getElementById("newChat").click();
    await settle();
    expect(sendBtn().textContent).not.toBe("Stop");
    expect(input().disabled).toBe(false);
  });

  test("the cancelled turn's late answer stays out of the new thread", async () => {
    // The server does answer the old request, with "cancelled".
    let answerOld;
    global.fetch = jest.fn(() => new Promise((r) => { answerOld = r; }));
    submit("old question");
    global.fetch = jest.fn(() => new Promise(() => {}));
    document.getElementById("newChat").click();
    submit("new question");

    answerOld({ json: async () => ({ type: "cancelled" }) });
    await settle();

    expect(messages().textContent).not.toContain("Stopped.");
    expect(sendBtn().textContent).toBe("Stop");  // the new turn still runs
    expect(dots()).toHaveLength(3);
  });

  test("a failed /chat/new still resets the dock", async () => {
    global.fetch = jest.fn(() => Promise.reject(new Error("offline")));
    document.getElementById("newChat").click();
    await settle();
    // The rejected fetch must not skip the reset — the thread still clears and
    // re-greets rather than leaving a half-reset dock.
    expect(messages().children).toHaveLength(1);
    expect(lastMessage()).toContain("Hi —");
    expect(sendBtn().textContent).not.toBe("Stop");
  });
});

describe("frontier escalation", () => {
  const escBtn = () => document.querySelector(".escalate");
  const LOCAL = { type: "final", text: "local answer", escalate_to: "gemini-2.5-flash (gemini)" };

  test("a local reply that can be escalated offers a redo button", async () => {
    resolvesWith(LOCAL);
    submit("hello");
    await settle();
    expect(escBtn()).not.toBeNull();
    expect(escBtn().textContent).toContain("Redo with gemini-2.5-flash");
  });

  test("a local reply with no escalate_to offers no button", async () => {
    resolvesWith({ type: "final", text: "local answer" });
    submit("hello");
    await settle();
    expect(escBtn()).toBeNull();
  });

  test("clicking redo posts to /chat/escalate and runs it as a turn", async () => {
    resolvesWith(LOCAL);
    submit("hello");
    await settle();

    pendingTurn();
    escBtn().click();
    expect(global.fetch).toHaveBeenLastCalledWith("/chat/escalate", expect.objectContaining({
      method: "POST",
      body: JSON.stringify({}),
    }));
    expect(dots()).toHaveLength(3);
    expect(sendBtn().textContent).toBe("Stop");
  });

  test("an escalated reply is badged and offers no further redo", async () => {
    resolvesWith(LOCAL);
    submit("hello");
    await settle();

    resolvesWith({ type: "final", text: "frontier answer", escalated: true,
                   model_label: "gemini-2.5-flash (gemini)" });
    escBtn().click();
    await settle();
    const badge = document.querySelector(".msg.wren.escalated .badge");
    expect(badge).not.toBeNull();
    expect(badge.textContent).toContain("⚡");
    expect(badge.textContent).toContain("gemini-2.5-flash");
    // The frontier reply carries no fresh redo button; the one that launched it
    // is spent (disabled), so the same turn can't be escalated twice.
    expect(document.querySelectorAll(".escalate")).toHaveLength(1);
    expect(escBtn().disabled).toBe(true);
  });

  test("a new message clears the prior redo button", async () => {
    resolvesWith(LOCAL);
    submit("hello");
    await settle();
    expect(escBtn()).not.toBeNull();

    resolvesWith({ ...LOCAL, text: "another" });
    submit("again");
    await settle();
    // Exactly one — the old button was cleared when the new turn began.
    expect(document.querySelectorAll(".escalate")).toHaveLength(1);
  });

  test("a failed escalation re-enables the button — the local answer is unchanged", async () => {
    resolvesWith(LOCAL);
    submit("hello");
    await settle();

    global.fetch = jest.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    escBtn().click();
    await settle();
    expect(escBtn().disabled).toBe(false);  // retry is valid
    expect(input().disabled).toBe(false);
    expect(lastMessage()).toContain("couldn't reach Wren");
  });
});

describe("the busy offer", () => {
  const BUSY = {
    type: "busy",
    reason: "Wren is busy: gemma4:26b-mlx holds the slot.",
    escalate_to: "gemini-3.6-flash (gemini)",
  };
  const offerButtons = () =>
    Array.from(document.querySelectorAll(".offer .escalate"));

  async function offered() {
    resolvesWith(BUSY);
    submit("what's on today?");
    await settle();
  }

  test("says why and offers both ways forward", async () => {
    await offered();
    expect(messages().querySelector(".msg.system").textContent)
      .toBe(BUSY.reason);
    expect(offerButtons().map((b) => b.textContent))
      .toEqual(["Ask gemini-3.6-flash (gemini)", "Wait for Wren"]);
  });

  test("unlocks the composer — nothing is running", async () => {
    await offered();
    expect(dots()).toHaveLength(0);
    expect(input().disabled).toBe(false);
    expect(sendBtn().textContent).toBe("Send");
  });

  test("asking the frontier model re-sends the same message", async () => {
    await offered();
    resolvesWith({ type: "final", text: "frontier answer", escalated: true });
    offerButtons()[0].click();
    expect(global.fetch).toHaveBeenLastCalledWith("/chat", expect.objectContaining({
      body: JSON.stringify({ message: "what's on today?", backend: "frontier" }),
    }));
  });

  test("waiting re-sends the same message with the probe switched off", async () => {
    await offered();
    resolvesWith({ type: "final", text: "local answer" });
    offerButtons()[1].click();
    expect(global.fetch).toHaveBeenLastCalledWith("/chat", expect.objectContaining({
      body: JSON.stringify({ message: "what's on today?", force_local: true }),
    }));
  });

  test("the offer is spent on the first tap", async () => {
    // The session allows one turn at a time, so a second tap on the other
    // button would only earn a 409.
    await offered();
    pendingTurn();
    offerButtons()[0].click();
    expect(offerButtons()).toHaveLength(0);
  });

  test("a new typed message clears a stale offer", async () => {
    await offered();
    pendingTurn();
    submit("never mind, something else");
    expect(offerButtons()).toHaveLength(0);
  });
});

// Up walks back through the messages you sent, Down walks forward — the recall
// a shell and every other chat client give you. The promise has two halves, and
// both are asserted here: Up recalls, AND Up still moves the caret between the
// lines of a message you are writing. Gating recall on caret position is what
// buys the second half, so the caret tests are as load-bearing as the rest.
describe("queueing a message mid-turn", () => {
  function press(key, opts = {}) {
    return input().dispatchEvent(new KeyboardEvent("keydown",
      { key, bubbles: true, cancelable: true, ...opts }));
  }

  const queuedBubbles = () => messages().querySelectorAll(".msg.user.queued");

  // Type into the composer while a turn is running and press Enter.
  function queue(text) {
    input().value = text;
    press("Enter");
  }

  test("Enter mid-turn queues instead of posting a second turn", () => {
    pendingTurn();
    submit("first");
    queue("second");
    // Still one POST: the server allows one turn per session, so the second
    // message waits rather than earning a 409.
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(queuedBubbles()).toHaveLength(1);
    expect(queuedBubbles()[0].textContent).toBe("second");
    expect(input().value).toBe("");  // the composer is free for the next one
  });

  test("the queued message is sent when the reply lands, in its own bubble", async () => {
    resolvesWith({ type: "final", text: "answer one" });
    submit("first");
    queue("second");
    await settle();

    expect(global.fetch).toHaveBeenLastCalledWith("/chat", expect.objectContaining({
      body: JSON.stringify({ message: "second" }),
    }));
    expect(queuedBubbles()).toHaveLength(0);  // it un-dims where it already sat
    expect(messages().querySelectorAll(".msg.user")).toHaveLength(2);
    expect(messages().querySelectorAll(".msg.wren:not(.typing)")).toHaveLength(3);
  });

  test("several queued messages go one at a time, oldest first", async () => {
    resolvesWith({ type: "final", text: "ok" });
    submit("first");
    queue("second");
    queue("third");
    expect(queuedBubbles()).toHaveLength(2);
    expect(global.fetch).toHaveBeenCalledTimes(1);  // one turn at a time

    await settle();
    const sent = global.fetch.mock.calls.map((c) => JSON.parse(c[1].body).message);
    expect(sent).toEqual(["first", "second", "third"]);
    expect(queuedBubbles()).toHaveLength(0);
  });

  test("the button still stops the running turn — Stop is not a send", () => {
    pendingTurn();
    submit("first");
    queue("second");
    submit();
    expect(global.fetch).toHaveBeenLastCalledWith("/chat/cancel", { method: "POST" });
  });

  test("a stopped turn hands the queue back to the composer", async () => {
    resolvesWith({ type: "cancelled" });
    submit("first");
    queue("second");
    await settle();

    expect(global.fetch).toHaveBeenCalledTimes(1);  // nothing auto-sent
    expect(queuedBubbles()).toHaveLength(0);
    expect(input().value).toBe("second");
  });

  test("a failed turn hands the queue back too — nothing typed is lost", async () => {
    global.fetch = jest.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    submit("first");
    queue("second");
    await settle();
    expect(input().value).toBe("second");
  });

  test("a queue handed back keeps the draft that was already in the box", async () => {
    resolvesWith({ type: "cancelled" });
    submit("first");
    queue("second");
    input().value = "half a thought";
    await settle();
    expect(input().value).toBe("second\n\nhalf a thought");
  });

  test("a confirm card holds the queue — nothing fires into a pending decision", async () => {
    resolvesWith({ type: "confirm", summary: "Send email", detail: "" });
    submit("email them");
    queue("and then what?");
    await settle();

    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(queuedBubbles()).toHaveLength(1);   // still waiting
    expect(input().value).toBe("");            // and not handed back
  });

  test("the queue goes with the thread on a new chat", async () => {
    pendingTurn();
    submit("first");
    queue("second");
    document.getElementById("newChat").click();
    await settle();
    expect(queuedBubbles()).toHaveLength(0);

    // Nothing left over to fire when the next turn lands.
    resolvesWith({ type: "final", text: "ok" });
    const before = global.fetch.mock.calls.length;
    submit("fresh");
    await settle();
    expect(global.fetch.mock.calls.length).toBe(before + 1);
  });

  test("a queued message joins the Up-arrow history when it is queued", () => {
    pendingTurn();
    submit("first");
    queue("second");
    input().setSelectionRange(0, 0);
    press("ArrowUp");
    expect(input().value).toBe("second");
  });
});

describe("message history", () => {
  function press(key, opts = {}) {
    return input().dispatchEvent(new KeyboardEvent("keydown",
      { key, bubbles: true, cancelable: true, ...opts }));
  }

  const caretAt = (pos) => input().setSelectionRange(pos, pos);
  const typed = () => input().dispatchEvent(new Event("input", { bubbles: true }));

  // Send a message and let its turn finish, so the composer is enabled and
  // empty again — the state you would actually be in when reaching for Up.
  async function sent(text) {
    resolvesWith({ type: "final", text: "ok" });
    submit(text);
    await settle();
  }

  test("Up does nothing before anything has been sent", () => {
    expect(press("ArrowUp")).toBe(true);  // not prevented — the caret keeps it
    expect(input().value).toBe("");
  });

  test("Up brings back the message you just sent", async () => {
    await sent("what's on today?");
    press("ArrowUp");
    expect(input().value).toBe("what's on today?");
  });

  test("Up walks back and Down walks forward again", async () => {
    await sent("one");
    await sent("two");
    press("ArrowUp");
    expect(input().value).toBe("two");
    press("ArrowUp");
    expect(input().value).toBe("one");
    press("ArrowDown");
    expect(input().value).toBe("two");
    press("ArrowDown");
    expect(input().value).toBe("");  // past the newest — back to the empty draft
  });

  test("Up stops on the oldest message", async () => {
    await sent("one");
    press("ArrowUp");
    press("ArrowUp");
    press("ArrowUp");
    expect(input().value).toBe("one");
  });

  test("Down past the newest restores what you were typing", async () => {
    await sent("one");
    input().value = "half a thought";
    caretAt(0);
    press("ArrowUp");
    expect(input().value).toBe("one");
    press("ArrowDown");
    expect(input().value).toBe("half a thought");
  });

  test("Up with the caret mid-message moves the caret, not the history", async () => {
    // The composer is a textarea: a long message wraps to several lines, and Up
    // has to keep moving between them. Recall must not steal that.
    await sent("one");
    input().value = "line one\nline two";
    caretAt(12);
    expect(press("ArrowUp")).toBe(true);  // left to the browser
    expect(input().value).toBe("line one\nline two");
  });

  test("Down does nothing when no walk is under way", async () => {
    await sent("one");
    input().value = "line one\nline two";
    caretAt(3);
    expect(press("ArrowDown")).toBe(true);
    expect(input().value).toBe("line one\nline two");
  });

  test("editing a recalled message starts the next walk over", async () => {
    await sent("one");
    await sent("two");
    press("ArrowUp");
    press("ArrowUp");
    expect(input().value).toBe("one");
    typed();          // you edit it — it is your draft now
    caretAt(0);
    press("ArrowUp");
    expect(input().value).toBe("two");  // the newest again, not older than "one"
  });

  test("the same message sent twice appears in the walk once", async () => {
    await sent("again");
    await sent("again");
    press("ArrowUp");
    expect(input().value).toBe("again");
    press("ArrowUp");
    expect(input().value).toBe("again");
    press("ArrowDown");
    expect(input().value).toBe("");  // one entry, so this was already the newest
  });

  test("New chat clears the thread but keeps the history", async () => {
    // Deliberate: re-asking the last question in a fresh thread is the common
    // reason to reach for Up.
    await sent("what's on today?");
    document.getElementById("newChat").click();
    press("ArrowUp");
    expect(input().value).toBe("what's on today?");
  });
});

// The paperclip button: pick a .csv, POST it to /api/imports, and either drop
// a note in the thread and prefill the composer, or show why it failed.
describe("uploading a CSV via the paperclip", () => {
  const attachBtn = () => document.getElementById("attach");
  const attachInput = () => document.getElementById("attachFile");

  function pickFile(name, content, type = "text/csv") {
    const file = new File([content], name, { type });
    Object.defineProperty(attachInput(), "files", {
      configurable: true,
      value: [file],
    });
    attachInput().dispatchEvent(new Event("change", { bubbles: true }));
  }

  test("clicking the paperclip opens the file picker", () => {
    const click = jest.fn();
    attachInput().click = click;
    attachBtn().click();
    expect(click).toHaveBeenCalledTimes(1);
  });

  test("uploads a valid CSV, notes the row count, and prefills the composer", async () => {
    global.fetch = jest.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ n: 1, name: "transactions.csv", rows: 1234, columns: ["a"] }),
    }));
    pickFile("transactions.csv", "a,b\n1,2");
    await settle();

    expect(global.fetch).toHaveBeenCalledTimes(1);  // no /chat turn was started
    const [url, opts] = global.fetch.mock.calls[0];
    expect(url).toBe("/api/imports");
    expect(opts.method).toBe("POST");
    expect(opts.body).toBeInstanceOf(FormData);
    expect(lastMessage()).toBe("Uploaded transactions.csv — 1,234 rows.");
    expect(input().value).toBe("I uploaded transactions.csv. ");
  });

  test("appends the prefill to whatever was already being typed", async () => {
    global.fetch = jest.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ n: 1, name: "a.csv", rows: 2, columns: [] }),
    }));
    input().value = "here's the file";
    pickFile("a.csv", "a\n1");
    await settle();
    expect(input().value).toBe("here's the file I uploaded a.csv. ");
  });

  test("a 400 JSON error is shown as a message", async () => {
    global.fetch = jest.fn(() => Promise.resolve({
      ok: false,
      status: 400,
      json: async () => ({ error: "That file isn't a CSV Wren can read." }),
    }));
    pickFile("transactions.csv", "not really csv");
    await settle();
    expect(lastMessage()).toBe("That file isn't a CSV Wren can read.");
  });

  test("a 413 with a non-JSON body shows the generic too-large message", async () => {
    global.fetch = jest.fn(() => Promise.resolve({
      ok: false,
      status: 413,
      json: () => Promise.reject(new SyntaxError("Unexpected token '<'")),
    }));
    pickFile("big.csv", "x".repeat(10));
    await settle();
    expect(lastMessage()).toBe("File is too large (max 5 MB).");
  });

  test("a non-JSON error body on another status shows a generic message", async () => {
    global.fetch = jest.fn(() => Promise.resolve({
      ok: false,
      status: 500,
      json: () => Promise.reject(new SyntaxError("Unexpected token '<'")),
    }));
    pickFile("a.csv", "a\n1");
    await settle();
    expect(lastMessage()).toBe("Upload failed (HTTP 500).");
  });

  test("uploads a valid PDF, notes the page count, and prefills the composer", async () => {
    global.fetch = jest.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ n: 1, name: "report.pdf", kind: "pdf", pages: 3 }),
    }));
    pickFile("report.pdf", "%PDF-1.4", "application/pdf");
    await settle();

    expect(global.fetch).toHaveBeenCalledTimes(1);
    const [url, opts] = global.fetch.mock.calls[0];
    expect(url).toBe("/api/imports");
    expect(opts.method).toBe("POST");
    expect(opts.body).toBeInstanceOf(FormData);
    expect(lastMessage()).toBe("Uploaded report.pdf — 3 pages.");
    expect(input().value).toBe("I uploaded report.pdf. ");
  });

  test("a non-.csv/.pdf file is rejected client-side without a request", async () => {
    global.fetch = jest.fn();
    pickFile("notes.txt", "hello");
    await settle();
    expect(global.fetch).not.toHaveBeenCalled();
    expect(lastMessage()).toContain("Only .csv or .pdf");
  });

  test("an oversized file is rejected client-side without a request", async () => {
    global.fetch = jest.fn();
    pickFile("big.csv", "x".repeat(6 * 1024 * 1024));
    await settle();
    expect(global.fetch).not.toHaveBeenCalled();
    expect(lastMessage()).toContain("too large");
  });

  test("a filename with markup renders as text, not HTML", async () => {
    const evilName = "<img src=x onerror=alert(1)>.csv";
    global.fetch = jest.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ n: 1, name: evilName, rows: 3, columns: [] }),
    }));
    pickFile(evilName, "a,b\n1,2");
    await settle();
    expect(messages().querySelector("img")).toBeNull();
    expect(lastMessage()).toContain(evilName);
  });

  test("the file input value is reset after upload so the same file can be re-picked", async () => {
    global.fetch = jest.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ n: 1, name: "a.csv", rows: 1, columns: [] }),
    }));
    pickFile("a.csv", "a\n1");
    expect(attachInput().value).toBe("");  // reset synchronously, before the request resolves
    await settle();
  });

  test("the file input value is reset even when the upload fails", async () => {
    global.fetch = jest.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    pickFile("a.csv", "a\n1");
    expect(attachInput().value).toBe("");
    await settle();
    expect(lastMessage()).toContain("Upload failed");
  });
});
