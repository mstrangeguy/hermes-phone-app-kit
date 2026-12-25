// Offline test of page/desk.js behaviour: loads the real file in node:vm with a tiny fake DOM and a stub
// api(), so no browser, proxy or Mac helper is needed. Usage: node tests/desk_page_test.js <repo-dir>
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const repo = process.argv[2] || path.join(__dirname, "..");
let passes = 0, fails = 0;
function check(name, ok, extra) {
  if (ok) passes++; else { fails++; console.log("FAIL " + name + (extra !== undefined ? " " + JSON.stringify(extra) : "")); }
}

// ---- fake DOM: just what desk.js uses
class El {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.parent = null; this.listeners = {}; this.attrs = {}; this._text = ""; this.className = ""; this.scrollTop = 0; this.value = ""; }
  get classList() { const e = this; return { add(c) { e.className = (e.className + " " + c).trim(); }, remove(c) { e.className = e.className.split(" ").filter((x) => x !== c).join(" "); }, contains(c) { return e.className.split(" ").includes(c); } }; }
  append(...xs) { for (const x of xs) { if (typeof x === "string") { const t = new El("#text"); t._text = x; x = t; } x.parent = this; this.children.push(x); } }
  set textContent(v) { this.children = []; this._text = String(v); }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
  click() { let stop = false; const ev = { stopPropagation() { stop = true; }, preventDefault() {} }; for (let n = this; n && !stop; n = n.parent) for (const f of n.listeners.click || []) f(ev); }
  closest() { return null; }
  contains(x) { for (let n = x; n; n = n.parent) if (n === this) return true; return false; }
  all() { return [this].concat(...this.children.map((c) => c.all())); }
}
const document = { createElement: (t) => new El(t), activeElement: null };

// ---- stub api: snapshot from STATE.snap; actions answer STATE.answer and are recorded
const STATE = { snap: null, answer: { ok: true }, posts: [], gets: 0, onGet: null, getFail: false, delays: [] };
async function api(url, opts) {
  if (url === "/phone-api/desk") {
    STATE.gets++;
    if (STATE.onGet) STATE.onGet(STATE.gets); // e.g. a tap made while this reload is on its way
    const now = JSON.parse(JSON.stringify(STATE.snap)); // what the Mac has at this moment
    await new Promise((r) => setTimeout(r, STATE.getDelay || 0)); // a slow answer (F-0139 r4)
    if (STATE.getFail && STATE.gets > 1) return { ok: false };
    return { ok: true, json: async () => now };
  }
  const body = JSON.parse(opts.body);
  STATE.posts.push(body);
  await new Promise((r) => setTimeout(r, STATE.delays.shift() || 0)); // a later tick (or a set delay), so taps can overlap
  const a = Array.isArray(STATE.answer) ? STATE.answer.shift() : STATE.answer;
  // the Mac keeps what it saved: the next snapshot shows it
  if (a && a.ok !== false && body.action === "task_update" && "done" in body) STATE.snap.list.find((t) => t.id === body.id).done = body.done;
  // a step save as the Mac applies it (backend/desk_phone.py): a target value when the page sends one, else a toggle
  if (a && a.ok !== false && body.action === "task_update" && "step" in body) {
    const s = STATE.snap.list.find((t) => t.id === body.id).steps[body.step];
    s.ok = "ok" in body ? !!body.ok : !s.ok;
  }
  return { ok: true, json: async () => a };
}
const ctx = { document, api, errorMessage: async () => "error", showKey: () => {}, openStatusLink: () => {}, statusCard: () => new El("div"),
  localStorage: { getItem: () => null, setItem: () => {} }, console, Date, Math, JSON, Promise, setTimeout, String, Array, Object, Number, isNaN, confirm: () => true, window: {} };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(repo, "page", "desk.js"), "utf8") + "\nthis.PhoneDesk = PhoneDesk;", ctx);
const D = ctx.PhoneDesk;
const settle = () => new Promise((r) => setTimeout(r, 0));
// long enough for a save, its recovery reload and the reconcile loop's 50 ms waits to finish
const quiet = async () => { for (let i = 0; i < 12; i++) await new Promise((r) => setTimeout(r, 25)); };
const find = (root, pred) => root.all().find(pred);

function snap() {
  return { updated: 1, chats: [], focus: {}, phone_cards: [],
    recaps: [{ id: "r1", at: 1, source: "chat one", kind: "fyi", headline: "h1", body: "b1", unread: true, session: "s1" },
             { id: "r2", at: 2, source: "chat two", kind: "alert", headline: "h2", body: "b2", unread: true, session: "s2" }],
    list: [{ id: "t1", title: "task one", done: false, myday: true, steps: [{ t: "step a", ok: false }], note: "" },
           { id: "t2", title: "task two", done: false, myday: true, steps: [], note: "" }] };
}

(async () => {
  const root = new El("div");
  async function fresh(tab, answer) {
    STATE.snap = snap(); STATE.answer = Array.isArray(answer) ? answer.slice() : answer; STATE.posts = []; STATE.gets = 0; STATE.onGet = null; STATE.getFail = false; STATE.delays = []; STATE.getDelay = 0;
    D.state.tab = tab; D.state.open = ""; D.state.note = "";
    await D.load(); D.render(root);
  }
  const FAIL = { ok: false, error: "RuntimeError: the phone's list file is empty or damaged; nothing was saved, so nothing is lost" };
  const task = () => D.state.data.list[0];

  // F-0112: task toggles whose save fails must undo the tick and say why
  await fresh("list", FAIL);
  find(root, (e) => e.className === "desk-check").click(); await quiet();
  check("done toggle: save sent", STATE.posts.length === 1 && STATE.posts[0].done === true, STATE.posts);
  check("done toggle: failed save undoes the tick", task().done === false, task().done);
  check("done toggle: failed save shows the error", D.state.note.includes("nothing was saved"), D.state.note);
  check("done toggle: error on screen", root.textContent.includes("nothing was saved"));

  await fresh("list", FAIL);
  find(root, (e) => (e.className || "").startsWith("desk-star")).click(); await quiet();
  check("My Day star: failed save undoes it", task().myday === true, task().myday);
  check("My Day star: failed save shows the error", D.state.note.includes("nothing was saved"), D.state.note);

  await fresh("list", FAIL);
  D.state.open = "t:t1"; D.render(root);
  find(root, (e) => (e.className || "").startsWith("desk-substep")).click(); await quiet();
  check("step toggle: failed save undoes it", task().steps[0].ok === false, task().steps[0]);
  check("step toggle: failed save shows the error", D.state.note.includes("nothing was saved"), D.state.note);

  // two quick taps whose saves both fail end on what the Mac has (not done), not on a restored optimistic value
  await fresh("list", [FAIL, FAIL]);
  find(root, (e) => e.className === "desk-check").click();
  D.render(root); find(root, (e) => e.className === "desk-check").click();
  await quiet();
  check("double tap, both fail: ends on the Mac's value", task().done === false && STATE.posts.length === 2, [task().done, STATE.posts]);
  check("double tap, both fail: error shown", D.state.note.includes("nothing was saved"), D.state.note);
  // first save fails, second saves: the reload after both answered shows the saved value
  await fresh("list", [{ ok: true }, FAIL]);
  find(root, (e) => e.className === "desk-check").click();
  D.render(root); find(root, (e) => e.className === "desk-check").click();
  await quiet();
  check("double tap, first saves, second fails: ends on the Mac's value", task().done === true, [task().done, STATE.posts]);
  check("double tap, first saves, second fails: error shown", D.state.note.includes("nothing was saved"), D.state.note);

  // a tap made while the recovery reload is on its way, whose save succeeds, is not painted over by that reload
  await fresh("list", [FAIL, { ok: true }]);
  const boxes = () => root.all().filter((e) => e.className === "desk-check");
  STATE.onGet = (n) => { if (n === 2) boxes()[1].click(); };
  boxes()[0].click();
  await quiet();
  const t2 = () => D.state.data.list.find((x) => x.id === "t2");
  check("tap during the recovery reload: the failed tick is gone", task().done === false, task().done);
  check("tap during the recovery reload: the saved tick stays", t2().done === true && STATE.snap.list[1].done === true, [t2().done, STATE.posts]);
  check("tap during the recovery reload: error shown", D.state.note.includes("nothing was saved"), D.state.note);
  // the save fails and the recovery reload fails too: say so, don't pretend the screen matches the Mac
  await fresh("list", FAIL);
  STATE.getFail = true;
  find(root, (e) => e.className === "desk-check").click();
  await quiet();
  check("save and reload both fail: the note says so", D.state.note.includes("nothing was saved") && D.state.note.includes("could not reload") && D.state.note.includes("undone"), D.state.note);
  check("save and reload both fail: the failed tick is undone on screen", task().done === false, task().done);
  // two quick taps, both saves fail, the reload fails too: back to the value before both taps
  await fresh("list", [FAIL, FAIL]);
  STATE.getFail = true;
  find(root, (e) => e.className === "desk-check").click();
  D.render(root); find(root, (e) => e.className === "desk-check").click();
  await quiet();
  check("double tap, both saves and the reload fail: back to not done", task().done === false, task().done);
  // three taps (fail, save, save) and the reload fails: the Mac has the third tap's value; nothing is undone over it
  await fresh("list", [FAIL, { ok: true }, { ok: true }]);
  STATE.getFail = true;
  for (let i = 0; i < 3; i++) { D.render(root); find(root, (e) => e.className === "desk-check").click(); }
  await quiet(); await quiet();
  check("three taps (fail, save, save), reload fails: shows what the Mac saved (done)", task().done === true && STATE.snap.list[0].done === true, [task().done, STATE.snap.list[0].done]);
  // the same, but the second tap's failure arrives first (round-4 objection)
  await fresh("list", [FAIL, FAIL]);
  STATE.getFail = true; STATE.delays = [40, 0];
  find(root, (e) => e.className === "desk-check").click();
  D.render(root); find(root, (e) => e.className === "desk-check").click();
  await quiet(); await quiet();
  check("double tap, answers out of order, saves and reload fail: back to not done", task().done === false, task().done);
  // first tap saves, second fails, the reload fails: the saved first tap stays (what the Mac has)
  await fresh("list", [{ ok: true }, FAIL]);
  STATE.getFail = true;
  find(root, (e) => e.className === "desk-check").click();
  D.render(root); find(root, (e) => e.className === "desk-check").click();
  await quiet();
  check("double tap, second save and the reload fail: keeps the saved tick", task().done === true, task().done);
  // the My Day star: a failed save with a failed reload is undone too
  await fresh("list", FAIL);
  STATE.getFail = true;
  find(root, (e) => (e.className || "").startsWith("desk-star")).click();
  await quiet();
  check("star: save and reload both fail: undone on screen", task().myday === true, task().myday);

  // the Mac answering ok:true keeps the change and shows nothing
  await fresh("list", { ok: true });
  find(root, (e) => e.className === "desk-check").click(); await quiet();
  check("done toggle: saved change stays", task().done === true && D.state.note === "", [task().done, D.state.note]);

  // the request never reaching the Mac counts as failed too
  await fresh("list", null);
  find(root, (e) => e.className === "desk-check").click(); await quiet();
  check("done toggle: no answer undoes the tick", task().done === false, task().done);

  // same pattern for recap read marks (pass 13 lead on F-0112)
  const RFAIL = { ok: false, error: "OSError: disk full" };
  await fresh("recaps", RFAIL);
  find(root, (e) => e.className === "desk-mini").click(); await quiet();
  check("recap Mark read: failed save keeps it unread", D.state.data.recaps.filter((r) => r.unread).length === 2);
  check("recap Mark read: failed save shows the error", D.state.note.includes("disk full"), D.state.note);

  await fresh("recaps", RFAIL);
  find(root, (e) => e.textContent === "Mark all read" && e.tagName === "BUTTON").click(); await quiet();
  check("Mark all read: failed save keeps them unread", D.state.data.recaps.every((r) => r.unread));
  check("Mark all read: failed save shows the error", D.state.note.includes("disk full"), D.state.note);

  await fresh("recaps", RFAIL);
  find(root, (e) => (e.className || "").includes("desk-recap")).click(); await quiet();
  check("recap tap: failed read mark keeps it unread", D.state.data.recaps[0].unread === true);

  // F-0111 (D15): unread recaps beyond the 80 the phone lists are counted, and Mark all read sends the read-up-to time
  await fresh("recaps", { ok: true });
  D.state.data.older_unread = 40; D.render(root);
  const head111 = find(root, (e) => (e.className || "") === "name" && /new since/.test(e.textContent));
  check("F-0111 header counts the unread beyond the list", !!head111 && head111.textContent.includes("42 new") && head111.textContent.includes("showing 2"), head111 && head111.textContent);
  find(root, (e) => e.textContent === "Mark all read" && e.tagName === "BUTTON").click(); await quiet();
  const p111 = STATE.posts[0] || {};
  check("F-0111 Mark all read sends upto = the newest listed recap", p111.upto === 2 && (p111.ids || []).length === 2, p111);
  // only older recaps unread (the Mac says 3); the save fails and the reload fails too: the local undo brings the count back
  await fresh("recaps", RFAIL);
  STATE.snap.recaps.forEach((r) => { r.unread = false; }); STATE.snap.older_unread = 3; await D.load(); D.render(root);
  const mb = find(root, (e) => e.textContent === "Mark all read" && e.tagName === "BUTTON");
  check("F-0111 Mark all read is offered when only older recaps are unread", !!mb);
  STATE.getFail = true;
  if (mb) { mb.click(); await quiet(); }
  check("F-0111 a failed Mark all read (reload failed too) brings the older count back", D.state.data.older_unread === 3, D.state.data.older_unread);

  // r2 (openai): nothing listed (the newest are routine, hidden) but older unread: Mark all read sends the Mac's mark_upto
  await fresh("recaps", { ok: true });
  STATE.snap.recaps = []; STATE.snap.older_unread = 1; STATE.snap.mark_upto = 5; await D.load(); D.render(root);
  const mb2 = find(root, (e) => e.textContent === "Mark all read" && e.tagName === "BUTTON");
  if (mb2) { mb2.click(); await quiet(); }
  check("F-0111 r2 nothing listed: Mark all read sends upto = the Mac's mark_upto", (STATE.posts[0] || {}).upto === 5, STATE.posts[0]);
  // r3 (openai): with nothing listed but older unread, the page doesn't say "No recaps yet."
  await fresh("recaps", { ok: true });
  STATE.snap.recaps = []; STATE.snap.older_unread = 1; STATE.snap.mark_upto = 5; await D.load(); D.render(root);
  check("F-0111 r3 nothing listed but older unread: no 'No recaps yet.'", !find(root, (e) => e.textContent === "No recaps yet."));
  STATE.snap.older_unread = 0; await D.load(); D.render(root);
  check("F-0111 r3 nothing at all: 'No recaps yet.' still shows", !!find(root, (e) => e.textContent === "No recaps yet."));

  // F-0139: a step tap sends the value it shows (not a toggle), so a failed tap and a saved one with a failed reload end
  // with the screen and the Mac agreeing; the note says "undone" only when an undo was applied
  await fresh("list", { ok: true });
  D.state.open = "t:t1"; D.render(root);
  find(root, (e) => (e.className || "").startsWith("desk-substep")).click(); await quiet();
  check("F-0139 a step tap sends the value it shows", STATE.posts[0] && STATE.posts[0].step === 0 && STATE.posts[0].ok === true, STATE.posts);
  await fresh("list", [FAIL, { ok: true }]);
  STATE.getFail = true;
  D.state.open = "t:t1"; D.render(root);
  find(root, (e) => (e.className || "").startsWith("desk-substep")).click();
  D.render(root); find(root, (e) => (e.className || "").startsWith("desk-substep")).click();
  await quiet();
  check("F-0139 failed tap, then a saved tap, reload fails: the screen matches the Mac", task().steps[0].ok === STATE.snap.list[0].steps[0].ok, [task().steps[0].ok, STATE.snap.list[0].steps[0].ok, STATE.posts]);
  check("F-0139 ... and the note doesn't claim an undo that didn't happen", D.state.note.includes("nothing was saved") && !D.state.note.includes("undone"), D.state.note);

  // F-0139 r2 (openai): two quick taps whose requests would reach the Mac out of order (the first one slower) still end
  // with the Mac on the last tap: saves go out one at a time, in tap order
  await fresh("list", [{ ok: true }, { ok: true }]);
  STATE.delays = [60, 0];
  D.state.open = "t:t1"; D.render(root);
  find(root, (e) => (e.className || "").startsWith("desk-substep")).click();
  D.render(root); find(root, (e) => (e.className || "").startsWith("desk-substep")).click();
  await quiet();
  check("F-0139 r2 two taps, first request slower: the Mac ends on the last tap, like the screen", STATE.snap.list[0].steps[0].ok === false && task().steps[0].ok === false, [STATE.snap.list[0].steps[0].ok, task().steps[0].ok, STATE.posts]);
  // r2 (opus, fable, grok): a failed Mark all read with a failed reload says "undone" (its undo applied)
  await fresh("recaps", { ok: false, error: "disk full" });
  STATE.getFail = true;
  STATE.snap.recaps = [{ id: "u1", at: 3, unread: true, kind: "fyi", source: "x", headline: "h", body: "" }]; await D.load(); D.render(root);
  const mar = find(root, (e) => e.textContent === "Mark all read" && e.tagName === "BUTTON");
  if (mar) { mar.click(); await quiet(); }
  check("F-0139 r2 a failed Mark all read with a failed reload is undone on screen and says so", !!mar && D.state.data.recaps[0].unread === true && D.state.note.includes("undone"), [!!mar, D.state.note]);

  // F-0139 r3 (openai): a poll that answers while a save is still on its way may predate that save: it is dropped, so the
  // screen keeps the last tap (the Mac's next answer after the saves shows it)
  await fresh("list", [{ ok: true }, { ok: true }]);
  STATE.delays = [0, 80];
  D.state.open = "t:t1"; D.render(root);
  find(root, (e) => (e.className || "").startsWith("desk-substep")).click();
  D.render(root); find(root, (e) => (e.className || "").startsWith("desk-substep")).click();
  await new Promise((r) => setTimeout(r, 20)); // the first save answered, the second is on its way
  await D.load();
  await quiet();
  check("F-0139 r3 a poll answering mid-save doesn't put an older state on screen: the screen matches the Mac", task().steps[0].ok === STATE.snap.list[0].steps[0].ok && task().steps[0].ok === false, [task().steps[0].ok, STATE.snap.list[0].steps[0].ok]);

  // F-0139 r4 (openai, grok): a poll that started between the two saves (the Mac had the first tap) but answers only after
  // the second save succeeded is dropped too: a save that finishes makes any poll already on its way stale
  await fresh("list", [{ ok: true }, { ok: true }]);
  STATE.delays = [0, 40];
  D.state.open = "t:t1"; D.render(root);
  find(root, (e) => (e.className || "").startsWith("desk-substep")).click();
  D.render(root); find(root, (e) => (e.className || "").startsWith("desk-substep")).click();
  await new Promise((r) => setTimeout(r, 15)); // first save answered, second on its way
  STATE.getDelay = 100; const poll = D.load(); STATE.getDelay = 0;
  await poll; await quiet();
  check("F-0139 r4 a poll started between the saves and answered after the last: the screen keeps the last tap, like the Mac", task().steps[0].ok === false && STATE.snap.list[0].steps[0].ok === false, [task().steps[0].ok, STATE.snap.list[0].steps[0].ok]);

  // Bot Recap: lines instead of the recap feed when the helper sends "bots"; answers go out once and are never lost
  const now = Date.now() / 1000;
  const line = (id, state, extra) => Object.assign({ id, title: "title " + id, detail: "", area: "Routers", state, urgent: false, new: false,
    last: now - 60, changed: now - 60, n: 1, answer: null, closed: null, ups: [{ at: now - 60, h: "post " + id, s: state }] }, extra || {});
  const withBots = () => Object.assign(snap(), { bots: { chat: "botchat", waiting: 0, error: "", ranges: [{ k: "2h", label: "Last 2 hours", from: now - 7200, posts: 4 }, { k: "today", label: "Today", from: now - 40000, posts: 9 }],
    lines: [line("L1", "you"), line("L2", "open", { urgent: true }), line("L3", "done"), line("L4", "done", { urgent: true }), line("L5", "done", { last: now - 9000, changed: now - 9000 })] },
    chats: [{ id: "c1", title: "chat c1", status: "paused", since: now, said: "", bar: "c.", todos: [{ c: "first step", s: "completed" }, { c: "second step", s: "pending" }] },
      { id: "c2", title: "chat c2", status: "needs", block: "approval", since: now, said: "", bar: "", todos: [] },
      { id: "c3", title: "chat c3", status: "done", since: now, said: "", bar: "", todos: [] },
      { id: "botchat", title: "Bot Chat", status: "done", since: now, said: "", bar: "", todos: [], bot: true }] });
  async function bot(tab, answer) {
    await fresh(tab, answer || { ok: true });
    STATE.snap = withBots(); STATE.posts = []; D.state.range = "2h"; D.state.botsDone = false; D.state.allRecaps = false; D.state.looked = Date.now(); D.state.drafts = {}; D.state.replyErr = {};
    await D.load(); D.render(root);
  }
  const text = () => root.textContent;
  const button = (label) => find(root, (e) => e.tagName === "BUTTON" && e.textContent === label);
  const area = () => find(root, (e) => e.tagName === "TEXTAREA");
  const type = (v) => { const a = area(); a.value = v; for (const f of a.listeners.input) f({}); };
  await bot("recaps");
  check("Bot Recap: shown instead of the feed, tab renamed", text().includes("title L1") && !text().includes("h1b1") && !!button("Bot Recap1"), text().slice(0, 200));
  check("Bot Recap: badge counts what waits on the owner", D.counts().recaps === 1, D.counts());
  check("Bot Recap: an urgent resolved line stays visible, routine ones fold", text().includes("title L4") && !text().includes("title L3") && !!button("Show 1 routine"));
  button("Today").click();
  check("Bot Recap: a wider time range counts the older resolved line", !!button("Show 2 routine"), text());
  button("Every recap, all chats").click();
  check("Bot Recap: the full feed is one tap away, and back", text().includes("h2"));
  button("‹ Bot Recap").click();
  check("Bot Recap: back", text().includes("title L1"));

  // time buttons filter what waits and what is open too; urgent and due lines stay; the rest is counted, one tap away
  await bot("recaps");
  const old = { last: now - 90000, changed: now - 90000 };
  D.state.data.bots.lines = [line("L6", "you", Object.assign({ due: now - 60, pin: true }, old)), line("L1", "you"), line("L7", "you", old), line("L8", "you", old),
    line("L9", "open", old), line("L10", "you", { due: now + 5 * 86400, due_day: true, pin: false })];
  D.state.older = {}; D.render(root);
  check("time button: older lines are left out and counted", !text().includes("title L7") && !!button("Show 2 older") && text().includes("Needs you · 3"), text());
  check("time button: a due line stays whatever its age, and says so", text().includes("title L6") && text().includes("Overdue: today"), text());
  check("time button: a due day has no clock time", !!find(root, (e) => e.className === "desk-due" && /^Due \w{3}, \w{3} \d+$/.test(e.textContent)), text());
  check("time button: a group with only older lines says so", text().includes("Nothing new in this time.") && !!button("Show 1 older"));
  button("Show 2 older").click();
  check("time button: older lines are one tap away", text().includes("title L7") && text().includes("title L8") && !!button("Hide older ones"));
  find(root, (e) => (e.className || "").includes("desk-line st-you")).click();
  check("a line with one post doesn't repeat it as history", !text().includes("post L6"));

  await bot("recaps", { ok: false, error: "That chat is open on another Mac, so nothing was sent." });
  find(root, (e) => (e.className || "").includes("desk-line st-you")).click();
  type("yes");
  STATE.delays = [30];
  button("Send").click(); const again = button("Sending…"); if (again) again.click(); await quiet();
  check("answer: two taps send once, with the line's id", STATE.posts.length === 1 && STATE.posts[0].action === "bots_answer" && STATE.posts[0].id === "L1" && STATE.posts[0].text === "yes", STATE.posts);
  check("answer: a refusal says why and keeps the text", text().includes("nothing was sent") && area().value === "yes", area() && area().value);
  STATE.answer = { ok: true }; button("Send").click(); await quiet();
  check("answer: sent, box cleared, line closed", !area() && !D.state.drafts.L1, D.state.drafts);

  await bot("recaps");
  find(root, (e) => (e.className || "").includes("desk-line st-you")).click();
  type("half typed"); document.activeElement = area();
  const before = area(); D.rerender();
  check("answer: a background refresh leaves the box being typed in alone", area() === before);
  document.activeElement = null; D.rerender();
  check("answer: the text survives a redraw", area().value === "half typed");

  await bot("chats");
  const tags = () => { let n = 0; const walk = (e) => { if ((e.className || "") === "desk-ptag") n++; (e.children || []).forEach(walk); }; walk(root); return n; };
  check("profile tag: none when the helper doesn't say", tags() === 0, tags());
  D.state.data.profile = { name: "ops", label: "Ops" }; D.rerender(true);
  check("profile tag: on every chat, with the name and an initial", tags() === 3 && text().includes("OOps") && !!find(root, (e) => /^desk-pinit h\d+$/.test(e.className || "")), [tags(), text().slice(0, 300)]);
  D.state.data.profile = { name: "default", label: "Main" }; D.rerender(true);
  check("profile tag: the main profile has no initial", tags() === 3 && text().includes("Main") && !text().includes("DMain"), text().slice(0, 300));
  D.state.tab = "recaps"; D.rerender(true);
  check("profile tag: one on each Bot Recap group", tags() === 3, tags());
  D.state.tab = "chats"; delete D.state.data.profile; D.rerender(true);
  check("chats: finished ones not seen yet come before paused ones", text().indexOf("Finished, not seen") > 0 && text().indexOf("Finished, not seen") < text().indexOf("Paused"), text().slice(0, 300));
  check("chats: a finished Bot Chat is left to Bot Recap", !text().includes("Bot Chat ") && text().includes("chat c1"));
  find(root, (e) => (e.className || "").includes("desk-chat st-paused")).click();
  check("chats: opens in place with its task list and a reply box", text().includes("second step") && !!area());
  type("go on"); button("Send").click(); await quiet();
  check("chats: reply posted to that chat", STATE.posts.some((p) => p.action === "chat_reply" && p.id === "c1" && p.text === "go on"), STATE.posts);
  find(root, (e) => (e.className || "").includes("desk-chat st-needs")).click();
  check("chats: no reply box while an approval is open", !area() && !!button("Open the chat to answer"));

  console.log("desk_page_test: " + passes + " passed, " + fails + " failed");
  process.exit(fails ? 1 : 0);
})();
