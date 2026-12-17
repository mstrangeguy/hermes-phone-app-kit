// Chat-screen rules for the phone page, after the Hermes desktop app:
// task lists (apps/desktop/src/lib/todos.ts and the composer status stack),
// tapback reactions (store/reactions.ts), and search filtering. No DOM and no
// fetch here, so tests/chat_test.py runs these exact functions in node.
(function (root) {
  "use strict";

  // The task tool is `todo_list` on the wire; `todo` survives in older transcripts.
  const TODO_TOOLS = ["todo_list", "todo"];
  const TODO_STATUSES = ["pending", "in_progress", "completed", "cancelled"];

  function isTodoTool(name) {
    return TODO_TOOLS.indexOf(String(name || "")) >= 0;
  }

  function isRecord(v) {
    return Boolean(v) && typeof v === "object" && !Array.isArray(v);
  }

  // A tool result (string or object) to [{id, content, status, parent?}], or
  // null when it is not a task list. Bad items are skipped, as on the desktop.
  function parseTodos(value, depth) {
    const d = depth || 0;
    if (d > 2) return null;
    if (Array.isArray(value)) {
      const out = [];
      for (const item of value) {
        if (!isRecord(item) || TODO_STATUSES.indexOf(item.status) < 0) continue;
        const id = String(item.id == null ? "" : item.id).trim();
        const content = String(item.content == null ? "" : item.content).trim();
        const parent = String(item.parent == null ? "" : item.parent).trim();
        if (!id || !content) continue;
        const row = { id, content, status: item.status };
        if (parent && parent !== id) row.parent = parent;
        // Weighted progress (Hermes core patch): relative effort 1-100, and a
        // flag for an in-progress step that waits on you.
        const weight = typeof item.weight === "number" ? item.weight
          : typeof item.weight === "string" && item.weight.trim() ? Number(item.weight) : NaN;
        if (isFinite(weight)) row.weight = Math.max(1, Math.min(100, Math.round(weight)));
        if (item.waiting === true && item.status === "in_progress") row.waiting = true;
        // Per-step error (Hermes core S53): the step hit an error while the job
        // went on. Any status but cancelled (a cancelled step drops it).
        if (item.error === true && item.status !== "cancelled") row.error = true;
        out.push(row);
      }
      return out;
    }
    if (typeof value === "string" && value.trim()) {
      try { return parseTodos(JSON.parse(value), d + 1); } catch (e) { return null; }
    }
    if (isRecord(value) && Object.prototype.hasOwnProperty.call(value, "todos")) return parseTodos(value.todos, d + 1);
    return null;
  }

  // Parents before children: [[item, depth]]. Dangling or cyclic parents sit at depth 0.
  function todoTree(todos) {
    const list = Array.isArray(todos) ? todos : [];
    const ids = new Set(list.map((t) => t.id));
    const kids = new Map();
    const roots = [];
    for (const t of list) {
      if (t.parent && ids.has(t.parent) && t.parent !== t.id) {
        if (!kids.has(t.parent)) kids.set(t.parent, []);
        kids.get(t.parent).push(t);
      } else {
        roots.push(t);
      }
    }
    const out = [];
    const seen = new Set();
    const walk = (t, depth) => {
      if (seen.has(t.id)) return;
      seen.add(t.id);
      out.push([t, depth]);
      for (const k of kids.get(t.id) || []) walk(k, depth + 1);
    };
    for (const t of roots) walk(t, 0);
    for (const t of list) if (!seen.has(t.id)) walk(t, 0);
    return out;
  }

  // An item's share of the job for the bar: its weight, 1 when unset.
  function todoWeight(t) {
    const w = Number(t && t.weight);
    return isFinite(w) && w >= 1 ? Math.min(100, Math.round(w)) : 1;
  }

  // {done, total, open, current, percent}: done counts completed; cancelled
  // items leave the total (they are not left to do); current is the
  // in-progress item; percent is completed weight over all counted weight.
  function todoProgress(todos) {
    const list = Array.isArray(todos) ? todos : [];
    const counted = list.filter((t) => t.status !== "cancelled");
    const done = counted.filter((t) => t.status === "completed").length;
    const current = list.find((t) => t.status === "in_progress") || null;
    let all = 0;
    let finished = 0;
    for (const t of counted) {
      all += todoWeight(t);
      if (t.status === "completed") finished += todoWeight(t);
    }
    const percent = all ? Math.round(100 * finished / all) : 0;
    return { done, total: counted.length, open: counted.length - done, current, percent };
  }

  // The card's colour, after the desktop's task bar (sync row S68):
  // "done" (green), "failed"/"stopped" (red, from how the reply ended),
  // "waiting" (amber "Waiting on you": a step is flagged waiting, or a prompt
  // card - approval or question - blocks this chat: `blocking`), "running"
  // while a reply works, "paused" (slate) when the reply ended with steps
  // still open and nothing waits on you. "idle" only for an empty list.
  // The desktop's violet "In background" has no signal on the phone.
  function todoTone(todos, outcome, working, blocking) {
    const prog = todoProgress(todos);
    if (prog.total > 0 && prog.open === 0) return "done";
    if (outcome === "failed" || outcome === "stopped") return outcome;
    if (prog.open > 0 && (blocking || (prog.current && prog.current.waiting))) return "waiting";
    if (working) return "running";
    return prog.open > 0 ? "paused" : "idle";
  }

  // Tones that mark one step (the in-progress one, else the first pending).
  const HELD_TONES = ["waiting", "paused"];

  // A kept list from an earlier turn: its `waiting` flags are stale once you
  // have sent a message since, so it comes back Paused, not Waiting (S68).
  function dropWaiting(todos) {
    return (Array.isArray(todos) ? todos : []).map((t) => {
      if (!t || !t.waiting) return t;
      const copy = Object.assign({}, t);
      delete copy.waiting;
      return copy;
    });
  }

  // How long a held list has been held, the desktop's formatTodoAge:
  // "<1m", "6m", "2h", "3d".
  function heldAge(ms) {
    const minutes = Math.floor(Math.max(0, Number(ms) || 0) / 60000);
    if (minutes < 1) return "<1m";
    if (minutes < 60) return minutes + "m";
    const hours = Math.floor(minutes / 60);
    return hours < 24 ? hours + "h" : Math.floor(hours / 24) + "d";
  }

  // The tag beside the count: "Waiting on you", "Paused", "Stopped",
  // "Failed", with the age after waiting / paused when one is known.
  function toneTag(tone, ageText) {
    const tag = { failed: "Failed", stopped: "Stopped", waiting: "Waiting on you", paused: "Paused" }[tone] || "";
    if (!tag) return "";
    return ageText && HELD_TONES.indexOf(tone) >= 0 ? tag + " \u00b7 " + ageText : tag;
  }

  // The step a held list ("waiting" or "paused") is held on: the in-progress
  // one, or the first pending one when none is in progress. Null otherwise.
  function waitedOnId(todos, tone) {
    if (HELD_TONES.indexOf(tone) < 0) return null;
    const list = Array.isArray(todos) ? todos : [];
    const step = list.find((t) => t.status === "in_progress") || list.find((t) => t.status === "pending");
    return step ? step.id : null;
  }

  // The step the card names on its line under the bar (S53, item 3c): running,
  // the in-progress step (none between steps); waiting / stopped / failed, the
  // in-progress step, else the first pending one; finished, nothing. Returns
  // the step's text or null.
  function stepName(todos, tone) {
    const list = (Array.isArray(todos) ? todos : []).filter((t) => t.status !== "cancelled");
    if (!list.some((t) => t.status === "pending" || t.status === "in_progress")) return null;
    const running = list.find((t) => t.status === "in_progress");
    if (running) return running.content || null;
    if (tone === "waiting" || tone === "paused" || tone === "stopped" || tone === "failed") {
      const next = list.find((t) => t.status === "pending");
      return next ? next.content || null : null;
    }
    return null;
  }

  // One bar segment's look, after the desktop's TodoProgressBar (S53):
  // {halt, error}. halt is "waiting" (yellow outline, only the step waited on),
  // "failed"/"stopped" (red outline: the step a stopped or failed list halted
  // on, or an errored step not yet done), or null. error is true for a step
  // marked error while the list is not already all red; a completed one fills
  // red. Finished steps otherwise keep the accent colour (green when done).
  function segLook(todo, tone, waitingId) {
    const listRed = tone === "failed" || tone === "stopped";
    const error = Boolean(todo && todo.error) && todo.status !== "cancelled" && !listRed;
    let halt = null;
    if (todo && waitingId != null && todo.id === waitingId) halt = HELD_TONES.indexOf(tone) >= 0 ? tone : "waiting";
    else if (todo && todo.status === "in_progress") halt = listRed ? tone : error ? "failed" : null;
    else if (todo && todo.status === "pending" && error) halt = "failed";
    return { halt, error };
  }

  // A task row's mark: "failed"/"stopped" (red ✕), "waiting" (yellow ‖) or
  // null (its normal mark). An errored step shows the red ✕ whatever its
  // status (the desktop's row rule), the step waited on the yellow ‖.
  function rowHalt(todo, tone, waitingId) {
    if (!todo || todo.status === "cancelled") return null;
    if (todo.error) return "failed";
    if (waitingId != null && todo.id === waitingId) return HELD_TONES.indexOf(tone) >= 0 ? tone : "waiting";
    if (todo.status === "in_progress" && (tone === "failed" || tone === "stopped" || tone === "waiting")) return tone;
    return null;
  }

  // Steps that turned completed since the last paint (they get the 1 s fill).
  // prevDone is the list of completed ids last painted, or null on the first
  // paint of a list, when nothing animates.
  function freshlyDone(prevDone, todos) {
    const out = [];
    if (!Array.isArray(prevDone)) return out;
    const before = new Set(prevDone);
    for (const t of Array.isArray(todos) ? todos : []) {
      if (t.status === "completed" && !before.has(t.id)) out.push(t.id);
    }
    return out;
  }

  // How a phone-run ending maps to the card: failed is red Failed; a Stop or
  // an interruption is red Stopped; a finished reply clears it.
  function runOutcome(eventName) {
    const name = String(eventName || "");
    if (name.indexOf("failed") >= 0) return "failed";
    if (name.indexOf("cancelled") >= 0 || name.indexOf("interrupted") >= 0) return "stopped";
    return null;
  }

  // The newest task list in a transcript page: {todos, rowId} or null.
  // Rows are Hermes messages (role "tool", tool_name, content, id).
  function latestTodos(messages) {
    const rows = Array.isArray(messages) ? messages : [];
    for (let i = rows.length - 1; i >= 0; i--) {
      const m = rows[i];
      if (!m || m.role !== "tool" || !isTodoTool(m.tool_name)) continue;
      const todos = parseTodos(m.content);
      if (todos) return { todos, rowId: Number(m.id) || 0 };
    }
    return null;
  }

  // Whether the plan card shows. Only the latest turn's list: written after
  // the last message you sent (lastUserRowId), and after floorRowId, the list
  // on screen when you sent from this page (your new message is not loaded
  // yet then). Idle, it stays until you close it; while working it always shows.
  function planVisible(plan, opts) {
    if (!plan || !Array.isArray(plan.todos) || !plan.todos.length) return false;
    const o = opts || {};
    if (plan.rowId <= (Number(o.floorRowId) || 0)) return false;
    if (plan.rowId <= (Number(o.lastUserRowId) || 0)) return false;
    return Boolean(o.working) || !o.dismissed;
  }

  // What the card shows (S53 sticky bar):
  //   "live"     this turn's list (as planVisible);
  //   "planning" a reply runs and this turn has no list yet (grey stripes,
  //              elapsed time), unless closed for this turn;
  //   "previous" the reply is over and wrote no list: the newest earlier
  //              list comes back, folded, unless that list was closed;
  //   "hidden"   nothing to show.
  function planState(plan, opts) {
    const o = opts || {};
    const hasList = Boolean(plan) && Array.isArray(plan.todos) && plan.todos.length > 0;
    if (hasList && plan.rowId > (Number(o.floorRowId) || 0) && plan.rowId > (Number(o.lastUserRowId) || 0)) {
      return o.working || !o.dismissed ? "live" : "hidden";
    }
    if (o.working) return o.planningDismissed ? "hidden" : "planning";
    return hasList && !o.dismissed ? "previous" : "hidden";
  }

  // The six iOS Tapbacks, in Apple's order (the desktop's QUICK_REACTIONS).
  const QUICK_REACTIONS = ["\u2764\ufe0f", "\ud83d\udc4d", "\ud83d\udc4e", "\ud83d\ude02", "\u203c\ufe0f", "\u2753"];

  // One reaction per author; the same emoji again (or null) removes it.
  function applyReaction(reactions, emoji, author) {
    const current = Array.isArray(reactions) ? reactions : [];
    const previous = current.find((r) => r.author === author);
    const without = current.filter((r) => r.author !== author);
    if (!emoji || (previous && previous.emoji === emoji)) return without;
    return without.concat([{ emoji, author }]);
  }

  function mine(reactions) {
    const r = (Array.isArray(reactions) ? reactions : []).find((x) => x.author === "user");
    return r ? r.emoji : null;
  }

  // Double tap: a second tap within `ms` and `px` of the first. Returns a
  // function fed (x, y, timeMs) per tap; true on the second tap of a pair.
  function tapDetector(ms, px) {
    const gap = ms || 320;
    const near = px || 30;
    let last = null;
    const detect = function (x, y, t) {
      if (last && t - last.t <= gap && Math.abs(x - last.x) <= near && Math.abs(y - last.y) <= near) {
        last = null;
        return true;
      }
      last = { x, y, t };
      return false;
    };
    // A touch that does not count also ends any half-made double tap.
    detect.reset = function () { last = null; };
    return detect;
  }

  // Does this pointerup count toward a double tap? Not while text was already
  // selected when the finger went down (a touch on a selection handle, or the
  // tap that clears it), and not when it ends a long press (that made the
  // selection; pressMs is pointerdown to pointerup).
  const LONG_PRESS_MS = 450;
  function tapCounts(info) {
    const i = info || {};
    if (i.selectedBefore) return false;
    return !(Number(i.pressMs) > (i.longPressMs || LONG_PRESS_MS));
  }

  // Should a transcript render wait? While text in the transcript is selected,
  // for at most holdMs from when the selection started: replacing or moving
  // nodes under an iOS selection drops it or freezes its handles. The reply
  // keeps streaming into memory; only the drawing waits.
  const SELECT_HOLD_MS = 60000;
  function renderWait(info) {
    const i = info || {};
    if (!i.selecting || !(i.since > 0) || !Number.isFinite(i.now)) return false;
    const held = i.now - i.since;
    return held >= 0 && held < (i.holdMs || SELECT_HOLD_MS);
  }

  // Composer while typing. The quick-reply row shows only with nothing typed
  // or attached AND the box not focused: hiding it on the first keystroke
  // changed the composer's height under the keyboard (a bounce each time).
  function quickRowShown(info) {
    const i = info || {};
    return Boolean(i.onChat && i.sessionId && !i.running && !String(i.draft || "").trim() &&
      !i.pics && !i.loadingEarlier && !i.focused);
  }

  // The message box's new height in px for content of contentPx, or null
  // when it would not change (no write, no relayout under the keyboard).
  function draftHeight(contentPx, currentPx, minPx, maxPx) {
    const lo = minPx || 40;
    const hi = maxPx || 120;
    const want = Math.round(Math.min(Math.max(Number(contentPx) || 0, lo), hi));
    return Math.abs(want - (Number(currentPx) || 0)) < 1 ? null : want;
  }

  // May a stream or poll render scroll the chat to its end? Not typing: as
  // before, when it was pinned to the end. Typing with the keyboard up: only
  // when pinned AND the content really grew (app.js also keeps it to one
  // write per frame), so the keyboard and the stream don't fight.
  function stickWrite(info) {
    const i = info || {};
    if (!i.pinned) return false;
    return !i.typing || Number(i.grew) > 0;
  }

  // Is the composer outside what the keyboard leaves visible? Positions in
  // layout-viewport px; viewTop/viewBottom from visualViewport.
  function composerOutside(top, bottom, viewTop, viewBottom) {
    return bottom > viewBottom + 2 || top < viewTop - 2;
  }

  // Face ID grace period: the page left the screen at hiddenAt and is back at
  // now. True only while the page's own away time is within graceMs (exactly
  // at counts). No grace, unknown times or a clock that jumped backwards mean
  // locked: Face ID again, as with no grace at all.
  function graceResume(hiddenAt, now, graceMs) {
    const grace = Number(graceMs);
    if (!(grace > 0) || !Number.isFinite(hiddenAt) || !Number.isFinite(now)) return false;
    const away = now - hiddenAt;
    return away >= 0 && away <= grace;
  }

  // App-switcher privacy cover. iOS takes the switcher's picture around the
  // time the page is hidden, so the cover goes up on the first leave signal
  // (window blur, pagehide, then visibilitychange). Up only while unlocked
  // with Face ID on, and never while a sheet the page opened itself is up
  // (Face ID, notifications, photo picker: LOCK.prompting).
  const COVER_SIGNALS = ["blur", "pagehide", "hidden"];
  function coverUp(s) {
    return Boolean(s && s.faceid && s.unlocked && !(Number(s.prompting) > 0) && !s.covered);
  }

  // Down again only when the page never really left (Control Center, a
  // notification pulled down): visible and not away. A real leave is undone
  // by the grace return or the lock.
  function coverDown(s) {
    return Boolean(s && s.covered && s.visible && !s.away);
  }

  // The first signal of a leave wins; later ones don't overwrite it.
  function coverNote(prev, reason, now) {
    if (prev && prev.reason) return prev;
    return { reason: COVER_SIGNALS.includes(reason) ? reason : "hidden", at: Number(now) || 0 };
  }

  // Query for /phone-api/auth/away: which signal came first and how many ms
  // before the page was hidden (0-60000), so serve.log shows what iOS sends.
  function coverQuery(cover, now) {
    const via = cover && COVER_SIGNALS.includes(cover.reason) ? cover.reason : "hidden";
    let ms = cover ? Math.round(Number(now) - Number(cover.at)) : 0;
    if (!Number.isFinite(ms) || ms < 0) ms = 0;
    return "?via=" + via + "&ms=" + Math.min(ms, 60000);
  }

  // Search hits the main list may show: cron runs only with the View setting on.
  function searchRows(rows, showAll) {
    const list = Array.isArray(rows) ? rows : [];
    return showAll ? list.slice() : list.filter((r) => r && (r.pinned || String(r.source || "").toLowerCase() !== "cron"));
  }

  // Chats started on a Desktop, on Hermes v0.22+. Hermes refuses a phone turn
  // on /v1/runs there unless the chat's source is api_server or bot_room, so
  // the page sends through the gateway instead (/phone-api/desktop-send). An
  // unknown source keeps the /v1/runs path.
  const RUN_SOURCES = ["api_server", "bot_room"];

  function gatewayRoute(canSend, source) {
    const s = String(source || "").trim().toLowerCase();
    return canSend === true && s !== "" && RUN_SOURCES.indexOf(s) < 0;
  }

  function rowText(content) {
    if (typeof content === "string") return content;
    if (Array.isArray(content)) {
      return content.map((p) => typeof p === "string" ? p : (p && typeof p.text === "string" ? p.text : "")).join("\n");
    }
    return content && typeof content.text === "string" ? content.text : "";
  }

  // A user row the person wrote. Hermes v0.23 saves a message sent through
  // /v1/runs (this page) with display_kind "internal_notification", the kind
  // it also gives its own notices (cron output, background reports), and the
  // field that tells them apart (display_metadata.submission_id) is not in the
  // messages API. Hermes's notices are machine text: they open with a
  // bracketed tag ("[Cronjob ...", "[SYSTEM: ...") or carry its INTERNAL
  // NOTIFICATION footer. A picture-only message opening with the gateway's
  // picture line is still the person's.
  const NOTICE_FOOTER = "[INTERNAL NOTIFICATION";
  const PICTURE_LINE = /^\[(Image attached at:|screenshot\])/;
  function typedUser(row) {
    if (!row || typeof row !== "object" || row.role !== "user") return false;
    if (!row.display_kind) return true;
    if (row.display_kind !== "internal_notification") return false;
    const text = rowText(row.content).trim();
    if (!text || text.includes(NOTICE_FOOTER)) return false;
    return text[0] !== "[" || PICTURE_LINE.test(text);
  }

  // A user row's words without its picture lines: the gateway saves a picture
  // as "[Image attached at: <path>]" plus "[screenshot]", the phone as @image:.
  function coreText(text) {
    return String(text || "").split("\n").filter((line) => {
      const t = line.trim();
      return t !== "[screenshot]" && !/^\[Image attached at: .+\]$/.test(t) && !/^@image:\S/.test(t);
    }).join("\n").trim();
  }

  // Where a gateway send stands in the saved rows (newest rows, oldest first):
  // saved = its own user row is there (newer than afterRowId: the same words,
  // else the first user row since the send, in case Hermes saved the words
  // differently); replied = an assistant row with text follows it. When the
  // reply's steps pushed the user row out of the window, every row shown is
  // newer than the send, and an assistant row among them counts as saved.
  function gatewayProgress(rows, sent) {
    const list = (Array.isArray(rows) ? rows : []).filter((r) => r && typeof r === "object");
    const floor = Number(sent && sent.afterRowId) || 0;
    const want = coreText(sent && sent.text);
    const fresh = list.filter((r) => Number(r.id) > floor);
    const isUser = typedUser;
    const said = (r) => r.role === "assistant" && rowText(r.content).trim() !== "";
    let at = fresh.findIndex((r) => isUser(r) && coreText(rowText(r.content)) === want);
    if (at < 0) at = fresh.findIndex(isUser);
    if (at >= 0) return { saved: true, replied: fresh.slice(at + 1).some(said) };
    const scrolled = list.length > 0 && fresh.length === list.length && !fresh.some(isUser);
    return { saved: scrolled && fresh.some(said), replied: scrolled && fresh.some(said) };
  }

  // One look at a gateway send. busy: the chat's turn lease is held. prev:
  // the last step's {seenBusy, quiet, idleSince} ({} at first). Done once the
  // lease is gone and the message's row is saved, and either a reply follows,
  // the lease was seen while it was saved, or 3 looks in a row found no lease.
  // "stalled": not saved and no lease for stallMs; the gateway still holds it.
  function gatewayStep(progress, busy, prev, now, stallMs) {
    const p = prev || {};
    const seenBusy = Boolean(p.seenBusy || (busy && progress.saved));
    if (busy) return { state: "working", seenBusy, quiet: 0, idleSince: null };
    if (progress.saved) {
      const quiet = (p.quiet || 0) + 1;
      const done = progress.replied || seenBusy || quiet >= 3;
      return { state: done ? "done" : "working", seenBusy, quiet, idleSince: null };
    }
    const idleSince = p.idleSince || now;
    return { state: now - idleSince >= (stallMs || 120000) ? "stalled" : "queued", seenBusy, quiet: 0, idleSince };
  }

  // One-tap answers. When the chat's last visible row is Hermes asking a
  // plain yes/no question ("Should I make it?", "Say go and I'll start"),
  // the page offers two buttons that send exactly this text, as if typed.
  // Never for anything touching a lock, the alarm, the thermostat, a garage
  // door, a siren or a camera: those answers are typed by hand.
  const QUICK_ANSWERS = ["Yes, go ahead", "Not now"];
  const QUICK_SENSITIVE = /\b(?:un)?lock(?:s|ed|ing)?\b|\balarm|\bthermostat|\bhvac\b|\bset ?points?\b|\bgarage|\bsiren|\bcamera|\bdisarm|\barm(?:ed|ing)?\b|\bheat(?:ing)?\b|\bcool(?:ing)?\b/i;
  const QUICK_YESNO = /^(?:so,?\s+|and\s+|ok(?:ay)?,?\s+)?(?:should|shall|do|does|did|can|could|would|will|want|is|are|was|ok(?:ay)?|ready|go ahead|proceed|may)\b/i;
  const QUICK_SAY_GO = /\bsay (?:go|yes)\b/i;

  function quickLastLine(text) {
    const noCode = String(text || "").replace(/```[\s\S]*?(?:```|$)/g, " ");
    const lines = noCode.split("\n").map((l) => l.replace(/[*_`>#]+/g, "").trim()).filter(Boolean);
    return lines.length ? lines[lines.length - 1] : "";
  }

  // rows: the transcript, oldest first. Returns {rowId, answers} or null.
  function quickReplies(rows) {
    const list = Array.isArray(rows) ? rows : [];
    for (let i = list.length - 1; i >= 0; i--) {
      const r = list[i];
      if (!r || typeof r !== "object" || r.display_kind === "hidden" || r.role === "system" || r.role === "tool") continue;
      if (r.role === "user") return null;
      if (r.role !== "assistant") continue;
      const text = rowText(r.content).trim();
      if (!text) continue;  // a tool-call-only step
      if (QUICK_SENSITIVE.test(text)) return null;
      const last = quickLastLine(text);
      const sentences = last.split(/(?<=[.!?])\s+/).filter(Boolean);
      const ask = sentences.length ? sentences[sentences.length - 1] : "";
      const yesNo = (/\?\s*$/.test(ask) && QUICK_YESNO.test(ask) && !/\bor\b/i.test(ask)) || QUICK_SAY_GO.test(last);
      return yesNo ? { rowId: r.id, answers: QUICK_ANSWERS.slice() } : null;
    }
    return null;
  }

  // Long messages you sent fold to a few lines, like the desktop's user
  // bubbles (styles.css .sticky-human-clamp: 4 lines and a bottom fade).
  // fullHeight: the text's whole height (scrollHeight); lineHeight: its line
  // height in px. A message that fits gets no fold and no button. Bad sizes
  // never fold: a broken measure must not hide a message.
  const CLAMP_LINES = 4;
  const CLAMP_SLACK = 0.5;  // scrollHeight is a rounded whole pixel

  function clampState(fullHeight, lineHeight, maxLines, open) {
    const lines = Number.isFinite(maxLines) && maxLines >= 1 ? Math.floor(maxLines) : CLAMP_LINES;
    const ok = Number.isFinite(fullHeight) && fullHeight > 0 && Number.isFinite(lineHeight) && lineHeight > 0;
    const over = ok && fullHeight > lineHeight * lines + CLAMP_SLACK;
    if (!over) return { over: false, clamped: false, button: "" };
    return { over: true, clamped: !open, button: open ? "Show less" : "Show all" };
  }

  // Copy, from the double-tap bar: the whole message, folded or not. Your own
  // message as it shows (picture and file lines are not words you typed:
  // shown is the bubble's text); a reply as Hermes wrote it, in Markdown, as
  // the desktop's copy button does. "" when there is nothing to copy.
  function copyText(message, shown) {
    if (!message || typeof message !== "object") return "";
    if (message.role === "user") return String(typeof shown === "string" ? shown : rowText(message.content)).trim();
    if (message.role === "assistant") return rowText(message.content).trim();
    return "";
  }

  // Date dividers (sync row S56, after the desktop's thread/date-divider.tsx):
  // a dated line above the first message of each local day.
  // A row's send time in ms: Hermes saves `timestamp` in Unix seconds (a
  // number or a numeric string). Null when missing or not a time.
  function messageMs(message) {
    const raw = message && typeof message === "object" ? message.timestamp : null;
    const n = typeof raw === "number" ? raw : typeof raw === "string" && raw.trim() ? Number(raw) : NaN;
    if (!isFinite(n) || n <= 0) return null;
    return n > 1e12 ? n : n * 1000;
  }

  // "YYYY-MM-DD" of the local calendar day, or null.
  function dayKey(ms) {
    if (typeof ms !== "number" || !isFinite(ms) || ms <= 0) return null;
    const d = new Date(ms);
    const two = (v) => (v < 10 ? "0" : "") + v;
    return d.getFullYear() + "-" + two(d.getMonth() + 1) + "-" + two(d.getDate());
  }

  // {prefix, date, text}: "Mon, Nov 2" (", 2025" only when not this year);
  // prefix "Today" / "Yesterday" against nowMs, so call it at paint time.
  function dividerLabel(key, nowMs) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(key || ""));
    if (!m) return { prefix: "", date: "", text: "" };
    const day = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    const now = new Date(typeof nowMs === "number" && isFinite(nowMs) ? nowMs : Date.now());
    let date = day.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
    if (day.getFullYear() !== now.getFullYear()) date += ", " + day.getFullYear();
    const today = dayKey(now.getTime());
    const yesterday = dayKey(new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1, 12).getTime());
    const prefix = key === today ? "Today" : key === yesterday ? "Yesterday" : "";
    return { prefix, date, text: prefix ? prefix + " \u00b7 " + date : date };
  }

  // For the shown rows (oldest first), the day each one opens, or null. A
  // divider goes above the first shown row when it has a time, and above a
  // message you sent that starts a new local day. Replies never open one, so
  // a turn that runs past midnight stays under the day it started. Rows with
  // no time get none and leave the running day alone. A day opens once.
  function dayBreaks(rows) {
    const list = Array.isArray(rows) ? rows : [];
    const seen = new Set();
    let running = null;
    return list.map((row, i) => {
      const key = dayKey(messageMs(row));
      if (!key) return null;
      const mineRow = typedUser(row);
      if (i !== 0 && !mineRow) return null;
      const open = key !== running && !seen.has(key);
      running = key;
      if (!open) return null;
      seen.add(key);
      return key;
    });
  }

  // Which day's line is pinned at the top of the transcript (S57), and how far
  // it is pushed up. `openers` are the day lines in transcript order, each
  // {day, top} with top measured from the transcript's visible top; `line` is
  // where a line counts as having reached the top; `height` is the pinned
  // band's height. `day` is the last line at or above `line` ("" when none, so
  // nothing pins at the very top of a chat). While the next line is closer than
  // `height` below `line`, `shift` (negative) moves the pinned one up and off,
  // so two are never pinned at once.
  function resolveDatePin(openers, line, height) {
    const list = Array.isArray(openers) ? openers : [];
    const at = typeof line === "number" && isFinite(line) ? line : 0;
    const tall = typeof height === "number" && isFinite(height) && height > 0 ? height : 0;
    let index = -1;
    for (let i = 0; i < list.length; i++) {
      const top = list[i] && typeof list[i].top === "number" ? list[i].top : NaN;
      if (isFinite(top) && top <= at) index = i;
    }
    if (index < 0) return { day: "", shift: 0 };
    let shift = 0;
    const next = list[index + 1];
    if (next && typeof next.top === "number" && isFinite(next.top) && next.top - at < tall) shift = next.top - at - tall;
    return { day: String(list[index].day || ""), shift };
  }

  // Message times, after the desktop's thread/message-hover-time.tsx and
  // timestamp.ts. The desktop shows them on hover; a phone has no hover, so
  // the page shows them under every message you sent and under the end of
  // each reply. `setting` is config.json "clock": "24h", "12h", or "" for the
  // phone's own default.
  function clockOptions(setting) {
    if (setting === "24h") return { hourCycle: "h23" };
    if (setting === "12h") return { hour12: true };
    return {};
  }

  // Desktop formatMessageTimestamp: "15:27" today, "Yesterday, 15:27", older
  // (or a clock ahead of the Mac's) "Nov 6, 15:27". Days are compared as
  // local midnights, so a DST change can't make today read as yesterday.
  function stampLabel(ms, nowMs, setting) {
    if (typeof ms !== "number" || !isFinite(ms) || ms <= 0) return "";
    const date = new Date(ms);
    const now = new Date(typeof nowMs === "number" && isFinite(nowMs) ? nowMs : Date.now());
    const midnight = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    const days = Math.round((midnight(now) - midnight(date)) / 86400000);
    const cycle = clockOptions(setting);
    const clock = date.toLocaleTimeString(undefined, Object.assign({ hour: "numeric", minute: "2-digit" }, cycle));
    if (days === 0) return clock;
    if (days === 1) return "Yesterday, " + clock;
    return date.toLocaleString(undefined, Object.assign({ month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }, cycle));
  }

  // The desktop's hover tip: the full date, after "5 min ago · " within a day.
  // Shown on the phone when the time is tapped.
  function stampDetail(ms, nowMs, setting) {
    if (typeof ms !== "number" || !isFinite(ms) || ms <= 0) return "";
    const now = typeof nowMs === "number" && isFinite(nowMs) ? nowMs : Date.now();
    const full = new Date(ms).toLocaleString(undefined, Object.assign({ dateStyle: "full", timeStyle: "short" }, clockOptions(setting)));
    if (now - ms >= 86400000) return full;
    // The desktop's relativeTime: coarsest unit, Intl short style ("5 min ago").
    const diff = ms - now;
    const abs = Math.abs(diff);
    const sign = diff < 0 ? -1 : 1;
    const [n, unit] = abs < 60000 ? [Math.round(abs / 1000), "second"] : abs < 3600000 ? [Math.round(abs / 60000), "minute"]
      : abs < 86400000 ? [Math.round(abs / 3600000), "hour"] : [Math.round(abs / 86400000), "day"];
    let ago = "";
    try {
      ago = new Intl.RelativeTimeFormat(undefined, { numeric: "auto", style: "short" }).format(sign * n, unit);
    } catch (e) {
      ago = "";
    }
    return ago ? ago + " \u00b7 " + full : full;
  }

  // For the shown rows (oldest first): "user" under a message you sent,
  // "reply" under the last reply row of each turn (the desktop counts a reply
  // from when it finished), else null. Rows with no time get nothing. While
  // `open` is true the newest turn is still running, so its reply gets none yet.
  function messageStamps(rows, open) {
    const list = Array.isArray(rows) ? rows : [];
    const out = list.map(() => null);
    let last = -1;
    const close = (running) => {
      if (last >= 0 && !running) out[last] = "reply";
      last = -1;
    };
    list.forEach((row, i) => {
      if (!row || typeof row !== "object") return;
      if (typedUser(row)) {
        close(false);
        if (messageMs(row) !== null) out[i] = "user";
      } else if (row.role === "assistant" && messageMs(row) !== null) {
        last = i;
      }
    });
    close(Boolean(open));
    return out;
  }

  // A phone run's open prompts, from a run status or one stream event. Hermes
  // v0.23+ reports them as `pending_controls` (kind "approval" or "clarify",
  // `prompt_id`, `execution_generation`); older Hermes as one `approval` on a
  // "waiting_for_approval" status. Returns {approvals, questions, known}:
  // `known` is false when the status says nothing either way (an old status
  // that is not waiting), so the caller keeps what it has from the stream.
  function controlApproval(c) {
    if (!isRecord(c)) return null;
    const id = String(c.prompt_id || c.request_id || "");
    const gen = Number.isInteger(c.execution_generation) ? c.execution_generation : null;
    return {
      request_id: id,
      generation: gen,
      command: String(c.command || ""),
      description: String(c.description || ""),
      choices: Array.isArray(c.choices) && c.choices.length ? c.choices.map(String) : ["once", "deny"],
      smart_denied: Boolean(c.smart_denied)
    };
  }

  function controlQuestion(c) {
    if (!isRecord(c)) return null;
    const id = String(c.prompt_id || c.request_id || "");
    if (!id) return null;
    const gen = Number.isInteger(c.execution_generation) ? c.execution_generation : null;
    return {
      kind: "clarify",
      request_id: id,
      generation: gen,
      questions: [{
        qid: id,
        question: String(c.question || ""),
        choices: Array.isArray(c.choices) ? c.choices.map(String) : [],
        multi_select: Boolean(c.multi_select)
      }]
    };
  }

  function runControls(status) {
    const out = { approvals: [], questions: [], known: false };
    if (!isRecord(status)) return out;
    if (Array.isArray(status.pending_controls)) {
      out.known = true;
      for (const c of status.pending_controls) {
        if (!isRecord(c)) continue;
        if (c.kind === "clarify") {
          const q = controlQuestion(c);
          if (q) out.questions.push(q);
        } else if (c.kind === "approval") {
          const a = controlApproval(c);
          if (a) out.approvals.push(a);
        }
      }
      return out;
    }
    if (status.status === "waiting_for_approval") {
      out.known = true;
      const a = controlApproval(status.approval);
      if (a) out.approvals.push(a);
    }
    return out;
  }

  // The body Hermes takes for an answer. v0.23+ (a prompt with a generation)
  // needs exactly {request_id, execution_generation, <field>}; older Hermes
  // takes {choice} plus request_id when known. `field` is "choice" or "answer".
  function runAnswerBody(item, field, value) {
    const body = {};
    if (item && Number.isInteger(item.generation)) {
      body.request_id = String(item.request_id || "");
      body.execution_generation = item.generation;
      body[field] = value;
      return body;
    }
    body[field] = value;
    if (item && item.request_id) body.request_id = item.request_id;
    return body;
  }

  // One clarify answer as Hermes reads it: text, or a JSON array of labels
  // for a multi-select question (tools/clarify_gateway.py decodes that).
  function clarifyAnswerText(q, answer) {
    if (answer == null) return "";
    if (q && q.multi_select) return JSON.stringify(Array.isArray(answer) ? answer : [answer]);
    return String(answer);
  }

  root.PhoneParts = {
    controlApproval, controlQuestion, runControls, runAnswerBody, clarifyAnswerText,
    messageMs, dayKey, dividerLabel, dayBreaks, resolveDatePin,
    clockOptions, stampLabel, stampDetail, messageStamps,
    CLAMP_LINES, clampState, copyText,
    TODO_TOOLS, isTodoTool, parseTodos, todoTree, todoProgress, todoWeight, todoTone, runOutcome, freshlyDone,
    HELD_TONES, dropWaiting, heldAge, toneTag,
    latestTodos, planVisible, planState, waitedOnId, stepName, segLook, rowHalt,
    QUICK_REACTIONS, applyReaction, mine, tapDetector, searchRows, graceResume,
    COVER_SIGNALS, coverUp, coverDown, coverNote, coverQuery,
    LONG_PRESS_MS, tapCounts, SELECT_HOLD_MS, renderWait,
    quickRowShown, draftHeight, stickWrite, composerOutside,
    typedUser, gatewayRoute, coreText, gatewayProgress, gatewayStep,
    QUICK_ANSWERS, quickReplies
  };
})(typeof window !== "undefined" ? window : globalThis);
