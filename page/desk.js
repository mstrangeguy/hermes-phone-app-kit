// Desk screen (optional, config.json "desk"). Replaces the Status screen when on.
// Four tabs from the owner's desk helper on the Mac: Recaps (what Hermes sent),
// Chats (state of each chat), My list (to-dos) and Focus (a ranked list).
// Uses app.js globals at call time: api, errorMessage, showKey, openStatusLink,
// statusCard, PhoneParts, CLOCK. Text goes in with textContent only.
"use strict";

const PhoneDesk = (() => {
  const S = { data: null, tab: "recaps", listAll: false, open: "", catchup: null, busy: "", note: "", loaded: false, seq: 0 };
  try { S.tab = localStorage.getItem("hermes.phone.deskTab") || "recaps"; } catch (e) { /* private mode */ }

  // ------------------------------------------------------------ helpers
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function btn(cls, text, onClick) {
    const b = el("button", cls, text);
    b.type = "button";
    b.addEventListener("click", (ev) => { ev.stopPropagation(); onClick(ev); });
    return b;
  }
  function clockOpts() {
    return (typeof PhoneParts !== "undefined" && PhoneParts.clockOptions) ? PhoneParts.clockOptions(CLOCK.setting) : {};
  }
  function when(sec) {
    if (!sec) return "";
    const d = new Date(sec * 1000), now = new Date();
    const t = d.toLocaleTimeString([], Object.assign({ hour: "numeric", minute: "2-digit" }, clockOpts()));
    if (d.toDateString() === now.toDateString()) return t;
    const y = new Date(now); y.setDate(now.getDate() - 1);
    if (d.toDateString() === y.toDateString()) return "Yday " + t;
    return d.toLocaleDateString([], { weekday: "short" }) + " " + t;
  }
  function age(sec) {
    const s = Math.max(0, Date.now() / 1000 - (sec || 0));
    if (s < 60) return "now";
    if (s < 3600) return Math.floor(s / 60) + "m";
    if (s < 86400) return Math.floor(s / 3600) + "h " + String(Math.floor((s % 3600) / 60)).padStart(2, "0") + "m";
    return Math.floor(s / 86400) + "d";
  }
  function chatLink(session) {
    return /^[A-Za-z0-9_.:-]{1,128}$/.test(session || "") ? "#s=" + session : "";
  }
  function openChat(session) {
    const link = chatLink(session);
    if (!link) return;
    act({ action: "chat_seen", id: session }, true);
    openStatusLink(link);
  }

  // ------------------------------------------------------------ data
  // Resolves true when this load put the Mac's answer on screen (not superseded, not failed).
  async function load() {
    const seq = ++S.seq;
    let shown = false;
    try {
      const res = await api("/phone-api/desk");
      if (!res.ok) throw new Error(await errorMessage(res));
      const data = await res.json();
      // the Mac helper failed outright: it answers 200 with {ok:false}; keep what is on screen and say why
      if (data && data.ok === false) throw new Error(data.error || "The Mac could not read the Desk");
      // superseded, or a save is still on its way: this answer may predate it (F-0139), keep the screen's taps
      if (seq !== S.seq || inflight) return false;
      S.data = data;
      S.refreshedAt = Date.now(); // only a snapshot that arrived counts as a refresh
      // sections the Mac could not read come back empty and named in "errors": say so instead of showing "nothing"
      const errs = Object.entries((data && data.errors) || {});
      S.note = errs.length ? "The Mac could not read " + errs.map(([k, v]) => k + " (" + v + ")").join("; ") + "." : "";
      shown = true;
    } catch (e) {
      if (e.status === 401) return showKey(e.message);
      if (seq !== S.seq) return false;
      S.note = e.message || "Could not load the Desk";
    }
    S.loaded = true;
    return shown;
  }
  // quiet: no reload or busy state (fire and forget, e.g. "seen" on open).
  async function act(body, quiet) {
    if (!quiet) { S.busy = body.action; rerender(); }
    let out = null;
    try {
      const res = await api("/phone-api/desk/action", { method: "POST", body: JSON.stringify(body) });
      out = res.ok ? await res.json() : { ok: false, error: await errorMessage(res) };
    } catch (e) {
      out = { ok: false, error: e.message || "Could not reach the Mac" };
    }
    if (quiet) return out;
    S.busy = "";
    if (out && out.ok === false) S.note = out.error || "That didn't work";
    await load();
    rerender();
    return out;
  }
  // An optimistic change (a tick, a star, a read mark) already drawn: send it, and if the Mac didn't save it,
  // show what the Mac really has and say why, instead of letting the next poll flip it back with no word.
  // Reload rather than undo locally (with two taps in flight a local undo can restore the wrong value), only
  // once every save in flight has answered, and again if a tap started during the reload (each tap bumps S.seq,
  // so a reload, or a poll, begun before it is discarded instead of painting a snapshot without it).
  // If the reload fails too, each failed change is undone on screen, newest tap first, and only where nothing
  // changed that value since (setLocal's guard), so a change that did save stays.
  let inflight = 0, failed = "", reconciling = false, undos = [], taps = 0;
  const idle = () => new Promise((r) => setTimeout(r, 50));
  // Set obj[key] = v on screen; returns its undo. Each change to the same obj+key gets the next generation (kept in a
  // side map, not on the task). An undo puts the old value back only while its own change is still the newest one
  // standing, then steps the generation back, so failed taps unwind newest first and a later tap that saved is never
  // undone by an older failed one (whatever the values are).
  const GEN = new WeakMap();
  function setLocal(obj, key, v) {
    const keys = GEN.get(obj) || {};
    GEN.set(obj, keys);
    const prev = keys[key] || 0, mine = prev + 1;
    const old = obj[key];
    keys[key] = mine;
    obj[key] = v;
    // returns whether it applied (F-0139: the note says "undone" only when something was)
    return () => { if (keys[key] === mine) { obj[key] = old; keys[key] = prev; return true; } return false; };
  }
  // Saves go to the Mac one at a time, in tap order (F-0139): a step tap sends the value it shows, so two quick taps
  // whose requests overtook each other would leave the Mac on the first tap's value.
  let sendQ = Promise.resolve();
  async function save(body, undo) {
    const n = ++taps; // tap order: undos run newest tap first, whatever order the answers came back in
    inflight++;
    S.seq++;
    const turn = sendQ.then(() => act(body, true));
    sendQ = turn.then(() => {}, () => {});
    const out = await turn;
    inflight--;
    S.seq++; // a poll already on its way may have read the Mac before this save landed (F-0139): it is stale now
    if (!(out && out.ok !== false)) {
      failed = (out && out.error) || "That change didn't reach the Mac";
      if (undo) undos.push([n, undo]);
    }
    if (inflight || !failed || reconciling) return;
    reconciling = true;
    let shown = false;
    while (!shown) {
      while (inflight) await idle();
      const seq = S.seq;
      const ok = await load();
      if (ok === true) { shown = true; break; }
      if (S.seq === seq + 1) break; // not superseded: the reload itself failed
    }
    let undone = false;
    if (!shown) for (const [, u] of undos.sort((a, b) => b[0] - a[0])) undone = u() === true || undone;
    undos = [];
    const note = failed;
    failed = "";
    reconciling = false;
    S.note = shown ? note : undone ? note + ". The Desk could not reload either, so that change was undone on screen; it shows the Mac's state again at the next refresh."
      : note + ". The Desk could not reload either; it shows the Mac's state again at the next refresh.";
    rerender();
  }
  let ROOT = null;
  // Not while typing in the Add box: a redraw would drop what is being typed.
  function rerender() {
    if (!ROOT || ROOT.closest("[hidden]")) return;
    const a = document.activeElement;
    if (a && a.tagName === "INPUT" && ROOT.contains(a) && a.value) return;
    render(ROOT);
  }

  // ------------------------------------------------------------ counts
  function counts() {
    const d = S.data || {};
    const recaps = (d.recaps || []).filter((r) => r.unread).length + (d.older_unread || 0); // F-0111: the whole feed
    const needs = (d.chats || []).filter((c) => c.status === "needs").length;
    const now = ((d.focus || {}).items || []).filter((f) => f.group === "now").length;
    const late = (d.list || []).filter((t) => !t.done && t.due && new Date(t.due) < new Date()).length;
    return { recaps, needs, now, late };
  }

  // ------------------------------------------------------------ tabs
  const TABS = [["recaps", "Recaps", "recaps"], ["chats", "Chats", "needs"], ["list", "My list", "late"], ["focus", "Focus", "now"]];
  function tabs() {
    const c = counts();
    const row = el("div", "desk-tabs");
    for (const [id, label, key] of TABS) {
      const b = btn("desk-tab" + (S.tab === id ? " on" : ""), label, () => {
        S.tab = id; S.open = "";
        try { localStorage.setItem("hermes.phone.deskTab", id); } catch (e) { /* */ }
        rerender();
        ROOT.scrollTop = 0;
      });
      if (c[key]) b.append(el("span", "desk-badge", String(c[key])));
      row.append(b);
    }
    return row;
  }

  // ------------------------------------------------------------ recaps
  const KIND = { needs_you: ["you", "Needs you"], alert: ["alert", "Alert"], done: ["done", "Done"], fyi: ["fyi", "FYI"], skip: ["fyi", "Routine"] };
  function recapRow(r) {
    const row = el("div", "session desk-recap" + (r.unread ? " unread" : " read"));
    row.setAttribute("role", "button");
    row.tabIndex = 0;
    const top = el("div", "row");
    top.append(el("span", "desk-time", when(r.at)), el("span", "name desk-src", r.source || ""));
    const k = KIND[r.kind] || KIND.fyi;
    top.append(el("span", "desk-kind k-" + k[0], k[1]));
    row.append(top, el("div", "desk-head", r.headline || ""), el("div", "desk-body", r.body || ""));
    if (r.unread) {
      const mark = btn("desk-mini", "Mark read", () => { const u = setLocal(r, "unread", false); rerender(); save({ action: "recap_read", ids: [r.id], read: true }, u); });
      row.append(mark);
    }
    row.addEventListener("click", () => {
      if (r.unread) save({ action: "recap_read", ids: [r.id], read: true }, setLocal(r, "unread", false));
      openChat(r.session);
    });
    return row;
  }
  function catchupCard() {
    const card = el("div", "desk-card desk-catch");
    const unread = ((S.data || {}).recaps || []).filter((r) => r.unread);
    // F-0111 (D15): unread recaps the phone doesn't list (the Mac sends how many) count too
    const older = (S.data || {}).older_unread || 0, total = unread.length + older;
    const head = el("div", "row");
    head.append(el("span", "name", total ? total + " new since you last looked" + (older ? " (showing " + unread.length + ")" : "")
                                         : "You're caught up"));
    card.append(head);
    const buttons = el("div", "desk-buttons");
    if (unread.length) {
      buttons.append(btn("desk-btn primary", S.busy === "catchup" ? "Summarizing…" : "Catch me up", () => {
        if (S.busy) return;
        S.catchup = null;
        act({ action: "catchup" }).then((out) => { if (out && out.ok !== false) { S.catchup = out; rerender(); } });
      }));
    }
    if (total) {
      buttons.append(btn("desk-btn", "Mark all read", () => {
        const ids = unread.map((r) => r.id);
        // read up to the newest recap listed, so every older one is read too, listed or not (D15)
        // (the Mac's mark_upto: the newest recap it has, even when the phone lists none of the newest)
        const upto = Math.max(Number((S.data || {}).mark_upto) || 0, ...((S.data || {}).recaps || []).map((r) => Number(r.at) || 0)) || undefined;
        const us = unread.map((r) => setLocal(r, "unread", false)).concat(older ? [setLocal(S.data, "older_unread", 0)] : []);
        rerender();
        save({ action: "recap_read", ids, read: true, upto }, () => us.map((u) => u()).some((x) => x === true)); // every undo runs; applied if any did
      }));
    }
    if (total) card.append(buttons);
    if (S.busy === "catchup") card.append(el("div", "desk-dim", "Hermes is summarizing the unread recaps. About 10-20 seconds."));
    if (S.catchup && Array.isArray(S.catchup.items)) {
      const ol = el("ol", "desk-catchlist");
      for (const it of S.catchup.items) {
        const li = el("li", (it.chats || []).length ? "go" : "", it.text || "");
        if ((it.chats || []).length) {
          li.append(el("div", "desk-dim", it.chats.map((c) => c.source).join(" · ") + " ›"));
          li.addEventListener("click", () => {
            save({ action: "recap_read", ids: it.ids || [], read: true });
            li.classList.add("opened");
            openChat(it.chats[0].session);
          });
        }
        ol.append(li);
      }
      card.append(ol);
    }
    return card;
  }
  function renderRecaps(root) {
    root.append(catchupCard());
    const rs = (S.data || {}).recaps || [];
    const unread = rs.filter((r) => r.unread), read = rs.filter((r) => !r.unread);
    if (unread.length) { root.append(el("div", "desk-group", "Unread")); unread.forEach((r) => root.append(recapRow(r))); }
    if (read.length) { root.append(el("div", "desk-group", "Earlier")); read.slice(0, 40).forEach((r) => root.append(recapRow(r))); }
    // nothing listed can still mean unread recaps the phone doesn't list (F-0111): the header above counts them
    if (!rs.length && !((S.data || {}).older_unread > 0)) root.append(el("div", "empty", "No recaps yet."));
    const cards = (S.data || {}).phone_cards || [];
    if (cards.length && typeof statusCard === "function") {
      root.append(el("div", "desk-group", "This phone app"));
      cards.forEach((c) => root.append(statusCard(c)));
    }
  }

  // ------------------------------------------------------------ chats
  const CG = [["needs", "Needs you"], ["working", "Working"], ["background", "In background"], ["paused", "Paused"], ["done", "Finished, not seen"]];
  function chatLabel(c) {
    if (c.status === "needs") return (c.block === "approval" ? "Approval" : c.block === "question" ? "Question" : c.failed ? "Turn failed" : "Waiting") + " · " + age(c.since);
    if (c.status === "working") return "Working · " + age(c.since);
    if (c.status === "background") return "Background · " + c.procs;
    if (c.status === "paused") return "Paused · " + age(c.since);
    return "Done " + age(c.since) + " ago";
  }
  function bar(code) {
    const b = el("div", "desk-bar");
    for (const ch of code || "") b.append(el("span", ch === "." ? "" : "s-" + ch));
    return b;
  }
  function chatRow(c) {
    const row = el("div", "session desk-chat st-" + c.status);
    row.setAttribute("role", "button");
    row.tabIndex = 0;
    const top = el("div", "row");
    top.append(el("span", "name", c.title || ""), el("span", "desk-state", chatLabel(c)));
    row.append(top);
    if (c.status !== "done" && c.bar) row.append(bar(c.bar));
    let step = "";
    if (c.status === "needs") step = "Your step: " + (c.block === "approval" ? "answer the approval" : c.block === "question" ? "answer the question" : (c.failed ? "check the chat; send it again if you still need it" : (c.waiting_step || c.step || "")));
    else if (c.step && c.status !== "done") step = (c.status === "paused" ? "Stopped at: " : "Now: ") + c.step;
    if (step) row.append(el("div", "desk-step", step));
    if (c.said) row.append(el("div", "preview", c.said));
    row.addEventListener("click", () => openChat(c.id));
    return row;
  }
  function renderChats(root) {
    const d = S.data || {};
    if (d.gateway === false) root.append(el("div", "note-line", "The Hermes gateway didn't answer, so Working can't be shown."));
    const cs = d.chats || [];
    for (const [k, label] of CG) {
      const xs = cs.filter((c) => c.status === k);
      if (!xs.length) continue;
      root.append(el("div", "desk-group g-" + k, label + " · " + xs.length));
      xs.forEach((c) => root.append(chatRow(c)));
    }
    if (!cs.length) root.append(el("div", "empty", "No chats waiting or running."));
    if (d.quiet) root.append(el("div", "desk-dim desk-pad", d.quiet + " quiet chats (nothing pending, already seen) are in Sessions."));
  }

  // ------------------------------------------------------------ my list
  function due(t) {
    if (!t.due) return null;
    const d = new Date(t.due), n = new Date();
    if (isNaN(d)) return null;
    if (d < n && !t.done) {
      const days = Math.floor((n - d) / 86400e3);
      return { text: days >= 1 ? days + "d late" : "late", cls: "late" };
    }
    const days = Math.round((new Date(d.toDateString()) - new Date(n.toDateString())) / 86400e3);
    if (days === 0) return { text: d.toLocaleTimeString([], Object.assign({ hour: "numeric", minute: "2-digit" }, clockOpts())), cls: "due" };
    if (days === 1) return { text: "tomorrow", cls: "" };
    if (days < 7) return { text: d.toLocaleDateString([], { weekday: "short" }), cls: "" };
    return { text: d.toLocaleDateString([], { month: "short", day: "numeric" }), cls: "" };
  }
  function taskRow(t) {
    const row = el("div", "session desk-task" + (t.done ? " done" : ""));
    const top = el("div", "row");
    const box = btn("desk-check", "", () => { const u = setLocal(t, "done", !t.done); rerender(); save({ action: "task_update", id: t.id, done: t.done }, u); });
    box.setAttribute("aria-label", t.done ? "Mark not done" : "Mark done");
    top.append(box, el("span", "name", t.title || ""));
    const steps = t.steps || [];
    if (steps.length) top.append(el("span", "desk-pill", steps.filter((s) => s.ok).length + "/" + steps.length));
    const du = due(t);
    if (du) top.append(el("span", "desk-pill " + du.cls, du.text));
    const star = btn("desk-star" + (t.myday ? " on" : ""), t.myday ? "★" : "☆", () => { const u = setLocal(t, "myday", !t.myday); rerender(); save({ action: "task_update", id: t.id, myday: t.myday }, u); });
    star.setAttribute("aria-label", t.myday ? "Remove from My Day" : "Add to My Day");
    top.append(star);
    row.append(top);
    if (S.open === "t:" + t.id) {
      steps.forEach((s, i) => {
        const st = btn("desk-substep" + (s.ok ? " ok" : ""), s.t || "", () => { const u = setLocal(s, "ok", !s.ok); rerender(); save({ action: "task_update", id: t.id, step: i, ok: s.ok }, u); }); // the value shown, not a toggle (F-0139)
        row.append(st);
      });
      if (t.note) row.append(el("div", "desk-dim desk-note", t.note));
      if (!steps.length && !t.note) row.append(el("div", "desk-dim desk-note", "No steps or note. Add them in Hermes Desk on the Mac."));
    }
    row.addEventListener("click", () => { S.open = S.open === "t:" + t.id ? "" : "t:" + t.id; rerender(); });
    return row;
  }
  function renderList(root) {
    const form = el("form", "desk-add");
    const input = el("input");
    input.placeholder = "Add a task";
    input.enterKeyHint = "done";
    input.maxLength = 300;
    form.append(input);
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const title = input.value.trim();
      if (!title) return;
      input.value = "";
      act({ action: "task_add", title, myday: !S.listAll });
    });
    root.append(form);
    const chips = el("div", "desk-chips");
    chips.append(btn("desk-chip" + (!S.listAll ? " on" : ""), "My Day", () => { S.listAll = false; rerender(); }));
    chips.append(btn("desk-chip" + (S.listAll ? " on" : ""), "All", () => { S.listAll = true; rerender(); }));
    root.append(chips);
    const xs = ((S.data || {}).list || []).filter((t) => S.listAll || t.myday);
    xs.forEach((t) => root.append(taskRow(t)));
    if (!xs.length) root.append(el("div", "empty", S.listAll ? "No tasks." : "Nothing in My Day. Add one above, or star one under All."));
  }

  // ------------------------------------------------------------ focus
  const SRC = { mail: "Outlook", teams: "Teams", board: "Board", hchat: "Hermes", cal: "Calendar" };
  function focusRow(f) {
    const row = el("div", "session desk-focus");
    const top = el("div", "row");
    top.append(el("span", "desk-srcchip src-" + (f.src || "x"), SRC[f.src] || f.src || ""), el("span", "name", f.title || ""));
    const pill = f.pill || {};
    if (pill.text) top.append(el("span", "desk-pill " + (pill.cls === "red" ? "late" : pill.cls === "amber" ? "due" : ""), pill.text));
    row.append(top, el("div", "preview", f.why || ""));
    if (S.open === "f:" + f.id) {
      const b = el("div", "desk-buttons");
      const o = f.open || {};
      if (o.kind === "session" && o.session) b.append(btn("desk-btn primary", "Open chat", () => openChat(o.session)));
      else if (o.url) b.append(btn("desk-btn primary", o.label || "Open", () => window.open(o.url, "_blank", "noopener")));
      b.append(btn("desk-btn", "Done", () => act({ action: "focus", id: f.id, do: "done" })));
      b.append(btn("desk-btn", "Snooze 3h", () => act({ action: "focus", id: f.id, do: "snooze" })));
      row.append(b);
    }
    row.addEventListener("click", () => { S.open = S.open === "f:" + f.id ? "" : "f:" + f.id; rerender(); });
    return row;
  }
  // A system dialog may blur the window without leaving the app; counted as
  // prompting (LOCK lives in app.js) so the privacy cover doesn't flash. The
  // count drops a moment later, after any blur/focus the dialog queued.
  function askFirst(text) {
    const lock = typeof LOCK !== "undefined" ? LOCK : null;
    if (lock) lock.prompting++;
    try { return confirm(text); }
    finally { if (lock) setTimeout(() => { lock.prompting = Math.max(0, lock.prompting - 1); }, 300); }
  }
  function renderFocus(root) {
    const fo = (S.data || {}).focus || {};
    const rr = fo.rerank || {};
    const running = rr.at && !rr.done;
    const head = el("div", "desk-buttons desk-pad");
    head.append(btn("desk-btn", running ? "Re-ranking · " + rr.left + " of " + rr.total + " left" : "Re-rank all", () => {
      if (running) return;
      if (!askFirst("Have Hermes judge every Focus item again? It takes several minutes and uses tokens.")) return;
      act({ action: "rerank" });
    }));
    root.append(head);
    const items = fo.items || [];
    for (const [g, label] of fo.groups || []) {
      const xs = items.filter((f) => f.group === g).sort((a, b) => (+a.order || 0) - (+b.order || 0));
      if (!xs.length) continue;
      root.append(el("div", "desk-group g-" + g, label + " · " + xs.length));
      xs.forEach((f) => root.append(focusRow(f)));
    }
    if (!items.length) root.append(el("div", "empty", "Focus list is empty."));
  }

  // ------------------------------------------------------------ render
  function render(root) {
    ROOT = root;
    const scroll = root.scrollTop;
    root.textContent = "";
    root.append(tabs());
    if (S.note) root.append(el("div", "note-line", S.note));
    if (!S.data) { root.append(el("div", "empty", S.loaded ? "Nothing to show." : "Loading…")); return; }
    const body = el("div", "desk-pane");
    ({ recaps: renderRecaps, chats: renderChats, list: renderList, focus: renderFocus }[S.tab] || renderRecaps)(body);
    root.append(body);
    if (S.refreshedAt) root.append(el("div", "status-when", "Refreshed " + new Date(S.refreshedAt).toLocaleTimeString([], Object.assign({ hour: "numeric", minute: "2-digit", second: "2-digit" }, clockOpts()))));
    root.scrollTop = scroll;
  }

  return { load, render, rerender, counts, state: S };
})();
