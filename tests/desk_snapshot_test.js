// Offline test of how page/desk.js shows a snapshot the Mac could only partly read (F-0036): loads the real file in node:vm with a tiny fake DOM and a stub
// api(), so no browser, proxy or Mac helper is needed. Usage: node tests/desk_snapshot_test.js <repo-dir>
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

// ---- stub api: each snapshot request answers the next entry of STATE.snaps
const STATE = { snaps: [] };
async function api(url) {
  if (url === "/phone-api/desk") { const s = STATE.snaps.shift(); return { ok: true, json: async () => JSON.parse(JSON.stringify(s)) }; }
  return { ok: true, json: async () => ({ ok: true }) };
}
const ctx = { document, api, errorMessage: async () => "error", showKey: () => {}, openStatusLink: () => {}, statusCard: () => new El("div"),
  localStorage: { getItem: () => null, setItem: () => {} }, console, Date, Math, JSON, Promise, setTimeout, String, Array, Object, Number, isNaN, confirm: () => true, window: {} };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(repo, "page", "desk.js"), "utf8") + "\nthis.PhoneDesk = PhoneDesk;", ctx);
const D = ctx.PhoneDesk;

function snap(extra) {
  return Object.assign({ updated: 1, chats: [], focus: {}, phone_cards: [], list: [],
    recaps: [{ id: "r1", at: 1, source: "chat one", kind: "alert", headline: "h1", body: "b1", unread: true, session: "s1" }] }, extra || {});
}

(async () => {
  const root = new El("div");
  const text = () => root.textContent;
  // one section the Mac couldn't read: the others show, and the phone says which one failed and why
  STATE.snaps = [snap({ errors: { chats: "OperationalError: unable to open database file" } })];
  D.state.tab = "chats"; await D.load(); D.render(root);
  check("F-0036 a failed section is named on screen", /chats/i.test(D.state.note) && D.state.note.includes("unable to open database file"), D.state.note);
  check("F-0036 the note is drawn", text().includes("unable to open database file"), text().slice(0, 200));
  check("F-0036 the other sections still show", (D.state.data.recaps || []).length === 1, D.state.data.recaps);
  // the next good snapshot clears the note
  STATE.snaps = [snap()];
  await D.load(); D.render(root);
  check("F-0036 a good snapshot clears the note", D.state.note === "", D.state.note);
  // the helper failed outright ({ok:false} with HTTP 200): keep what was on screen and say why, not an empty 'caught up' Desk
  STATE.snaps = [{ ok: false, error: "ImportError: no module named desk_data", phone_cards: [] }];
  const goodAt = D.state.refreshedAt;
  await new Promise((r) => setTimeout(r, 5));
  await D.load(); D.render(root);
  check("F-0036 an {ok:false} snapshot keeps the last good 'Refreshed' time", goodAt && D.state.refreshedAt === goodAt, [goodAt, D.state.refreshedAt]);
  check("F-0036 an {ok:false} snapshot shows its error", D.state.note.includes("no module named desk_data"), D.state.note);
  check("F-0036 an {ok:false} snapshot keeps the last good data", (D.state.data.recaps || []).length === 1, D.state.data);
  // several failed sections are all named
  STATE.snaps = [snap({ errors: { chats: "A: x", focus: "B: y" } })];
  await D.load();
  check("F-0036 every failed section is named", /chats/i.test(D.state.note) && /focus/i.test(D.state.note), D.state.note);

  console.log("desk_snapshot_test: " + passes + " passed, " + fails + " failed");
  process.exit(fails ? 1 : 0);
})();
