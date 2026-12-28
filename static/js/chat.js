/* Streams assistant responses into chat bubbles via SSE.
   HTMX inserts a bubble carrying data-stream-url; this module opens the
   EventSource, types out chunks, then swaps in the server-rendered markdown. */
(function () {
  var CHAT_BOTTOM_THRESHOLD = 96;
  var initializedInputs = new WeakSet();
  var initializedMenus = new WeakSet();
  var catalogsByNode = new WeakMap();

  function chatMessages() {
    return document.getElementById("chat-msgs");
  }

  // Whether the chat follows a run's new output to its end. Near the end
  // alone wasn't enough: a reader scrolling up a little at a time stayed
  // within CHAT_BOTTOM_THRESHOLD, so every streamed chunk snapped them back
  // down. Any scroll up (wheel, touch, keys, scrollbar) stops following, and
  // only scrolling back down to the end resumes it (see trackChatFollow).
  var chatFollow = true;
  var CHAT_END_SLACK = 8;
  // Where the chat box was last scrolled to: scroll events come once a frame,
  // so the box's own moves to its end (scrollBottom) are recorded as made.
  var chatScrolled = { box: null, top: 0 };

  function trackChatFollow(msgs) {
    var fromEnd = msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight;
    var movedUp = chatScrolled.box === msgs && msgs.scrollTop < chatScrolled.top;
    // At the end it follows again; a box that shrank under a reader there (a
    // run panel closing) is clamped up by the browser, and still at its end.
    // Short of the end, the browser keeping the reader's place while output
    // grows above it moves the box down: that is no reason to follow again.
    if (fromEnd <= CHAT_END_SLACK) chatFollow = true;
    else if (movedUp) chatFollow = false;
    chatScrolled = { box: msgs, top: msgs.scrollTop };
  }

  function isNearChatBottom() {
    var msgs = chatMessages();
    if (!msgs) return true;
    return chatFollow && (msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight) <= CHAT_BOTTOM_THRESHOLD;
  }

  function scrollBottom() {
    var msgs = chatMessages();
    if (!msgs) return;
    msgs.scrollTop = msgs.scrollHeight;
    chatFollow = true;
    chatScrolled = { box: msgs, top: msgs.scrollTop };
  }

  function isChatSwapTarget(root) {
    var msgs = chatMessages();
    if (!root || !msgs) return false;
    if (root === msgs) return true;
    if (root.closest && root.closest("#chat-msgs")) return true;
    if (root.querySelector && root.querySelector("#chat-msgs")) return true;
    return false;
  }

  function markChatPinnedState(root, forcePinned) {
    if (!isChatSwapTarget(root) || !root.dataset) return;
    root.dataset.chatWasNearBottom = (forcePinned || isNearChatBottom()) ? "1" : "0";
  }

  // A chat send, or a failed turn's Retry: both post the user's message.
  function postsChatMessage(elt) {
    return !!(elt && elt.matches && elt.matches(
      "form.chat-input, [data-run-retry] button, [data-command-confirm] button"));
  }

  function isChatFormRequest(detail) {
    return postsChatMessage(detail && detail.requestConfig && detail.requestConfig.elt);
  }

  // HTMX never swaps error responses, which left failing sections as
  // shimmering skeletons. The server marks the small error cards it renders
  // for HX requests (see app/main.py) and those are swapped in like content.
  function allowDashboardErrorSwap(detail) {
    var xhr = detail && detail.xhr;
    if (!xhr || xhr.status < 400 || !xhr.getResponseHeader("X-Dashboard-Error")) return;
    // A request that swaps in one piece of its answer (hx-select: a Daily
    // suggestion's status, the project rows) finds nothing in an error card,
    // and swapping that nothing in deleted what it refreshes. It keeps what
    // it shows instead, and its next poll or event tries again.
    var elt = detail.requestConfig && detail.requestConfig.elt;
    if (elt && elt.closest && elt.closest("[hx-select]")) return;
    // An action's error is said where it was sent from (showActionError).
    if (isAction(detail.requestConfig)) return;
    // Swap, but leave isError alone: it drives event.detail.successful, and
    // a failed chat send must not clear the text the user typed.
    detail.shouldSwap = true;
  }

  // An action: a request that changes something (a project's task tick, add,
  // rename or remove, a widget's ✕, Delete project, Quick create, a setting),
  // other than a chat send or Retry, whose failures the chat itself shows.
  function isAction(requestConfig) {
    var verb = requestConfig && requestConfig.verb;
    return !!verb && verb !== "get" && !postsChatMessage(requestConfig.elt);
  }

  // A failed action used to swap the section error card into its target, in
  // place of the card, the modal or the whole /projects grid it was sent from:
  // "Couldn't load this section", with no Retry, focus on <body> and the
  // typed task gone. A failed tick (it swaps nothing) said nothing at all.
  // Now all of it stays as it was, focus and text included, and the failure
  // is said where the action's errors go: its form's .form-error (Quick
  // create, Add widget, Add Model), the error slot of its own card or modal
  // ([data-action-error]: a project's task edits, widget ✕, Delete), or else
  // right after its control (the Model and effort selects, a cron button).
  function actionErrorSlot(elt) {
    var form = elt.closest("form");
    var formError = form && form.querySelector(".form-error");
    if (formError) return formError;
    // The slot of that card or modal, not of one inside it: the Projects
    // card holds the project modal.
    var box = elt.closest(".modal, .card");
    var slots = box ? box.querySelectorAll("[data-action-error]") : [];
    return Array.prototype.find.call(slots, function (slot) {
      return slot.closest(".modal, .card") === box;
    }) || null;
  }

  // The server's note on its error (partials/action_error.html), or one
  // about an answer it didn't give: to `what` ("save", the default, or "load").
  function actionErrorNote(xhr, what) {
    if (xhr && xhr.status >= 400 && xhr.getResponseHeader("X-Dashboard-Error")) {
      var template = document.createElement("template");
      template.innerHTML = xhr.responseText;
      if (template.content.firstElementChild) return template.content.firstElementChild;
    }
    var note = document.createElement("div");
    note.className = "badge badge-red";
    note.setAttribute("role", "alert");
    note.setAttribute("style", "margin: 6px 0;");
    note.textContent = "Couldn't " + (what || "save") + ": " + (xhr && xhr.status ?
      "the dashboard answered HTTP " + xhr.status : "the dashboard could not be reached") + ". Try again.";
    return note;
  }

  // A ticked box shows its tick before it is saved: one whose save failed
  // goes back to the state saved last, its default (see checkedOfRequest).
  function showActionError(detail) {
    var elt = detail.requestConfig && detail.requestConfig.elt;
    if (!isAction(detail.requestConfig) || !elt || !elt.closest) return;
    if (elt.matches('input[type="checkbox"]')) elt.checked = elt.defaultChecked;
    var note = actionErrorNote(detail.xhr);
    note.setAttribute("data-action-note", "");
    var slot = actionErrorSlot(elt);
    if (slot) {
      slot.replaceChildren(note);
      return;
    }
    var shown = elt.nextElementSibling;
    if (shown && shown.hasAttribute("data-action-note")) shown.replaceWith(note);
    else elt.after(note);
  }

  // A card's own loads (a Repos or Projects card's expand and "▾ collapse",
  // a repo's Overview / Bugs, a widget's chart or calculator) said nothing
  // when the dashboard couldn't be reached: the card stayed as it was, and
  // only the console knew. A load that swaps the whole card says so where
  // the card's errors go (an expanded project card's slot); any other, in
  // its target, after the part holding the control (in a collapsed card,
  // the card itself), so the next answer that target gets takes it away.
  // An answer with an error has its own card (allowDashboardErrorSwap).
  function showLoadError(detail) {
    var config = detail.requestConfig;
    var elt = config && config.elt;
    var target = detail.target;
    if (!config || config.verb !== "get" || !elt || !elt.closest || !target || !target.contains) return;
    var card = elt.closest(".repo-card, .project-card");
    if (!card || !target.contains(elt) || isPoll(elt)) return;
    var note = actionErrorNote(null, "load");
    note.setAttribute("data-load-note", "");
    var slot = target === card && actionErrorSlot(elt);
    if (slot) {
      slot.replaceChildren(note);
      return;
    }
    // A second failure says so again, in place of the first.
    Array.prototype.filter.call(target.children, function (child) {
      return child.hasAttribute("data-load-note");
    }).forEach(function (shown) { target.removeChild(shown); });
    var row = elt;
    while (row !== target && row.parentElement !== target) row = row.parentElement;
    target.insertBefore(note, row === target ? null : row.nextSibling);
  }

  // A section that keeps failing while it polls swapped its error in again on
  // every poll (Tasks every 20 s, Cost every 45 s), and screen readers read
  // each new role=alert out again. A poll that brings back the very answer
  // that put the error up would change nothing, so it isn't swapped in: an
  // unchanged error is announced once. A Retry or any other click still
  // swaps, so it is answered out loud.
  var shownErrors = new WeakMap();

  function isPoll(elt) {
    return !!(elt && elt.getAttribute && /\bevery\b/.test(elt.getAttribute("hx-trigger") || ""));
  }

  function keepUnchangedError(detail) {
    var target = detail.target;
    if (!detail.shouldSwap || !target || !detail.xhr || !shownErrors.has(target)) return;
    if (!isPoll(detail.requestConfig && detail.requestConfig.elt)) return;
    if (shownErrors.get(target) === detail.xhr.responseText && target.querySelector('[role="alert"]')) {
      detail.shouldSwap = false;
    }
  }

  function rememberShownError(target, xhr) {
    if (!xhr || !target.querySelector) return;
    if (target.querySelector('[role="alert"]')) shownErrors.set(target, xhr.responseText);
    else shownErrors.delete(target);
  }

  // Buttons that pick what their hx-target shows (data-pick: the Activity
  // filters, the Memory store toggle, a price chart's range) don't abort each
  // other's requests: htmx 1.9 logs every abort as two console errors. The
  // last pick is remembered on the target, which holds the buttons and
  // outlives their swap, and a response for any other path there (an earlier
  // pick, or the target's first load) is not swapped. htmx:trigger fires once
  // per click htmx acts on, and not again when htmx sends a click it queued
  // behind the same button's request. An error card's Retry asks for the
  // failed path, so it still swaps; a new page or card brings a new target
  // with nothing remembered.
  function pickTarget(elt) {
    var selector = (elt.getAttribute("hx-target") || "").replace(/^closest\s+/, "");
    return selector ? elt.closest(selector) : null;
  }

  function rememberPick(elt) {
    var target = elt && elt.matches && elt.matches("[data-pick]") && pickTarget(elt);
    if (target) target.dataset.picked = elt.getAttribute("hx-get");
  }

  function isSupersededPick(detail) {
    var target = detail && detail.target;
    var picked = target && target.dataset && target.dataset.picked;
    return !!picked && !!detail.pathInfo && detail.pathInfo.requestPath !== picked;
  }

  // A card's agent switch (macros.html agent_switch): a pick that fails (an
  // error, or no answer at all) leaves the card on the agent it shows, and
  // the card's own poll asks for that one. The pick falls back to the agent
  // shown, or every later poll was dropped as superseded and the card froze.
  // With no switch left on the card (an error card took its place), nothing
  // is held back.
  function revertFailedAgentPick(detail) {
    var elt = detail && detail.elt;
    var target = detail && detail.target;
    if (!elt || !elt.matches || !elt.matches("[data-agent-pick]") || !target || !target.dataset) return;
    if (target.dataset.picked !== elt.getAttribute("hx-get")) return;
    var shown = target.querySelector('[data-agent-pick][aria-pressed="true"]');
    if (shown) target.dataset.picked = shown.getAttribute("hx-get");
    else delete target.dataset.picked;
  }

  // A card whose own poll asks again for what it shows marks that poll
  // data-pick-shown (partials/economics_mining.html). A pick there that fails
  // (an error the card doesn't swap in, or no answer at all: a restart or a
  // tunnel blip) leaves the card as it was, so the pick falls back to the
  // address the poll asks for, or every later poll was dropped as superseded
  // and the card froze until a reload. Only the pick made last falls back:
  // an earlier one failing leaves a newer pick standing. A target without
  // the mark keeps its pick, as before.
  function revertFailedPick(detail) {
    var elt = detail && detail.elt;
    var target = detail && detail.target;
    if (!elt || !elt.matches || !elt.matches("[data-pick]") || !target || !target.querySelector) return;
    if (!target.dataset || target.dataset.picked !== elt.getAttribute("hx-get")) return;
    var shown = target.querySelector("[data-pick-shown]");
    if (shown) target.dataset.picked = shown.getAttribute("hx-get");
  }

  // Home Cost card: the period picked last wins. A pick used to abort the
  // request in flight (hx-sync replace), and htmx logs every abort as two
  // console errors. Now each request runs to the end, and a response for any
  // other period than the one picked last is dropped before it swaps in; the
  // 45 s poll asks for the period shown, so a poll that lands while a newer
  // pick is loading is dropped too.
  function rememberCostPeriodPick(detail) {
    var period = detail && detail.elt && detail.elt.dataset && detail.elt.dataset.costPeriod;
    if (period && detail.target && detail.target.dataset) detail.target.dataset.costPeriodPicked = period;
  }

  function requestedCostPeriod(detail) {
    var path = (detail.pathInfo && detail.pathInfo.requestPath) || "";
    return new URLSearchParams(path.split("?")[1] || "").get("period") || "day";
  }

  function dropStaleCostPeriod(detail) {
    var picked = detail.target && detail.target.dataset && detail.target.dataset.costPeriodPicked;
    if (!picked) return;
    if (requestedCostPeriod(detail) !== picked) detail.shouldSwap = false;
  }

  // A pick that fails (an error the card doesn't swap in, or no answer at
  // all: a restart or a tunnel blip) leaves the card on the period it shows,
  // and the 45 s poll asks for that one. The pick falls back to the period
  // shown, or every later poll was dropped as stale and the card froze. With
  // no period shown (the shared error card), nothing is held back.
  function revertFailedCostPeriodPick(detail) {
    var target = detail && detail.target;
    var picked = target && target.dataset && target.dataset.costPeriodPicked;
    if (!picked || requestedCostPeriod(detail) !== picked) return;
    var shown = target.querySelector('[data-cost-period][aria-pressed="true"]');
    if (shown) target.dataset.costPeriodPicked = shown.dataset.costPeriod;
    else delete target.dataset.costPeriodPicked;
  }

  // A section's Retry is swapped out with its error card, which dropped
  // keyboard focus to <body>. When the section fails again, htmx puts focus on
  // the new Retry (same id); once it loads, focus moves to the section itself.
  function rememberRetryFocus(detail) {
    var target = detail.target;
    var active = document.activeElement;
    if (!detail.shouldSwap || !target || !target.dataset || !active || !active.matches) return;
    if (active.matches("[data-retry]") && target.contains(active)) target.dataset.retryHadFocus = "1";
  }

  function restoreRetryFocus(target, swappedIn) {
    if (!target.dataset || !target.dataset.retryHadFocus) return;
    delete target.dataset.retryHadFocus;
    if (document.activeElement && document.activeElement !== document.body) return;
    // A Retry in place swapped its own card out (main.py unhandled_error):
    // focus goes to the first thing that came in instead.
    if (target.isConnected === false) target = swappedIn;
    if (!target || !target.hasAttribute) return;
    focusInPlace(target);
  }

  // Focus that leaves every scroll where it is. An element that takes no
  // focus of its own holds it until focus moves on.
  function focusInPlace(target) {
    if (!target.hasAttribute("tabindex")) {
      target.setAttribute("tabindex", "-1");
      target.addEventListener("blur", function () { target.removeAttribute("tabindex"); }, { once: true });
    }
    target.focus({ preventScroll: true });
  }

  // htmx puts focus back on the element with the focused one's id after a
  // swap. When none comes back (a note that expired, as Connections' "Gateway
  // restarted" does on a poll), focus fell to <body>: it goes to the section's
  // [data-focus-fallback] (its card title) instead.
  function rememberSectionFocus(detail) {
    var target = detail.target;
    var active = document.activeElement;
    if (!detail.shouldSwap || !target || !target.dataset || !target.contains) return;
    if (active && active !== document.body && target.contains(active)) target.dataset.focusWasInside = "1";
  }

  function restoreSectionFocus(root) {
    if (!root.dataset || !root.dataset.focusWasInside) return;
    delete root.dataset.focusWasInside;
    if (document.activeElement && document.activeElement !== document.body) return;
    var fallback = root.querySelector("[data-focus-fallback]");
    if (fallback) fallback.focus({ preventScroll: true });
  }

  // A section's sideways scroller ([data-keep-scroll-x], the Tasks table)
  // keeps its scroll across the swap that replaces it: the 20 s poll used to
  // jump it back to the start, away from the buttons at its end.
  function rememberSideScroll(detail) {
    var target = detail.target;
    if (!detail.shouldSwap || !target || !target.querySelector || !target.dataset) return;
    var scroller = target.querySelector("[data-keep-scroll-x]");
    if (scroller && scroller.scrollLeft) target.dataset.keptScrollX = String(scroller.scrollLeft);
  }

  function restoreSideScroll(root) {
    if (!root.dataset || !root.dataset.keptScrollX) return;
    var left = Number(root.dataset.keptScrollX);
    delete root.dataset.keptScrollX;
    var scroller = root.querySelector("[data-keep-scroll-x]");
    if (scroller) scroller.scrollLeft = left;
  }

  function shouldScrollAfterChatSwap(root) {
    return isChatSwapTarget(root) && (!root.dataset || root.dataset.chatWasNearBottom !== "0");
  }

  function parseEventData(e) {
    try { return JSON.parse(e.data); }
    catch (_err) { return e.data; }
  }

  function setText(root, selector, value) {
    var node = root.querySelector(selector);
    if (node) node.textContent = value == null ? "" : String(value);
  }

  function formatElapsed(milliseconds) {
    var seconds = Math.max(0, Math.floor((milliseconds || 0) / 1000));
    var minutes = Math.floor(seconds / 60);
    return String(minutes).padStart(2, "0") + ":" + String(seconds % 60).padStart(2, "0");
  }

  function formatToolDuration(milliseconds) {
    if (milliseconds == null) return "";
    if (milliseconds < 1000) return milliseconds + "ms";
    return (milliseconds / 1000).toFixed(1) + "s";
  }

  function toolStatusIcon(status) {
    return ({ completed: "✓", failed: "✕", cancelled: "⊘", denied: "⊘" })[status] || "●";
  }

  var FINISHED_TOOL_STATUSES = ["completed", "failed", "cancelled", "denied"];

  // The run summary while a turn has no tool calls to count, by run phase
  // (turn.dataset.runPhase, set as the run's events arrive).
  var RUN_PHASE_SUMMARIES = {
    connecting: "Connecting to Hermes…",
    thinking: "Hermes is thinking…",
    streaming: "Streaming response…",
    finished: "No tool calls"
  };

  function toolRows(turn) {
    return Array.prototype.slice.call(turn.querySelectorAll(".tool-event"));
  }

  function setRunPhase(turn, phase) {
    turn.dataset.runPhase = phase;
    // A run that ended without calling a tool stops waiting for activity.
    if (phase === "finished" && !toolRows(turn).length) {
      setText(turn, "[data-tool-empty-text]", RUN_PHASE_SUMMARIES.finished);
    }
    updateToolCount(turn);
  }

  function updateToolCount(turn) {
    var rows = toolRows(turn);
    var completed = rows.filter(function (row) { return row.dataset.status === "completed"; }).length;
    var failed = rows.filter(function (row) { return ["failed", "cancelled", "denied"].indexOf(row.dataset.status) >= 0; }).length;
    var running = rows.length - completed - failed;
    setText(turn, "[data-tool-count]", rows.length + " tool call" + (rows.length === 1 ? "" : "s"));
    // An approval or a queued retry says what the run waits for until it moves on.
    var panel = turn.querySelector(".agent-run-panel");
    if (panel && ["approval", "waiting", "removed", "stopped"].indexOf(panel.dataset.state) >= 0) return updateWorkingStrip();
    if (!rows.length) {
      setText(turn, "[data-run-summary]", RUN_PHASE_SUMMARIES[turn.dataset.runPhase] || RUN_PHASE_SUMMARIES.connecting);
      return updateWorkingStrip();
    }
    var bits = [];
    // While the run works, what Hermes is doing right now leads: the newest
    // tool call still running. A run that is over reads like its saved turn.
    var working = !panel || panel.dataset.state === "working";
    var current = working && rows.filter(function (row) { return FINISHED_TOOL_STATUSES.indexOf(row.dataset.status) < 0; }).pop();
    var currentTitle = current ? current.querySelector(".tool-title").textContent.trim() : "";
    if (currentTitle) bits.push(currentTitle);
    if (completed) bits.push(completed + " complete");
    if (running) bits.push(running + " running");
    if (failed) bits.push(failed + " failed");
    bits.push(rows.length + " total");
    setText(turn, "[data-run-summary]", bits.join(" · "));
    updateWorkingStrip();
  }

  function upsertToolRow(turn, data) {
    if (!data || !data.id) return;
    var timeline = turn.querySelector(".tool-timeline");
    if (!timeline) return;
    var row = toolRows(turn).find(function (candidate) { return candidate.dataset.toolId === String(data.id); });
    if (!row) {
      row = document.createElement("details");
      row.className = "tool-event";
      row.dataset.toolId = String(data.id);
      row.innerHTML = [
        "<summary>",
          "<span class=\"tool-index\"></span>",
          "<span class=\"tool-status-icon\"></span>",
          "<span class=\"tool-kind\"></span>",
          "<span class=\"tool-title\"></span>",
          "<span class=\"tool-duration\"></span>",
        "</summary>",
        "<pre class=\"tool-detail\"></pre>"
      ].join("");
      timeline.appendChild(row);
      var empty = timeline.querySelector("[data-tool-empty]");
      if (empty) empty.hidden = true;
    }

    var status = data.status || row.dataset.status || "in_progress";
    row.dataset.status = status;
    // An update that leaves out the kind keeps the one the row already has.
    row.dataset.kind = data.kind || row.dataset.kind || "other";
    row.className = "tool-event status-" + status + " kind-" + row.dataset.kind;
    setText(row, ".tool-index", "[" + String(toolRows(turn).indexOf(row) + 1).padStart(2, "0") + "]");
    setText(row, ".tool-status-icon", toolStatusIcon(status));
    setText(row, ".tool-kind", row.dataset.kind.toUpperCase());
    if (data.title) setText(row, ".tool-title", data.title);
    if (data.detail) setText(row, ".tool-detail", data.detail);
    // Later updates may omit elapsed_ms; keep the duration already shown.
    if (data.elapsed_ms != null) setText(row, ".tool-duration", formatToolDuration(data.elapsed_ms));
    updateToolCount(turn);
  }

  // What Hermes said before a tool call ("Let me check…"): narration on the
  // timeline, like a saved turn's .tool-note, not part of its final response.
  // noteHtml is the server's sanitised rendering of the same text, as a saved
  // turn shows it; without it the note is shown as plain text.
  function appendTimelineNote(turn, note, noteHtml) {
    var timeline = turn.querySelector(".tool-timeline");
    note = String(note || "").trim();
    if (!timeline || !note) return;
    var row = document.createElement("div");
    row.className = "tool-note";
    appendTextElement(row, "span", "terminal-prompt", "›");
    var body = appendTextElement(row, "div", "tool-note-body markdown-body", noteHtml ? "" : note);
    if (noteHtml) body.innerHTML = noteHtml;
    timeline.appendChild(row);
    var empty = timeline.querySelector("[data-tool-empty]");
    if (empty) empty.hidden = true;
  }

  // A failed run ends the tool calls it left unfinished: none is running now.
  function cancelUnfinishedTools(turn) {
    toolRows(turn).forEach(function (row) {
      if (FINISHED_TOOL_STATUSES.indexOf(row.dataset.status) >= 0) return;
      upsertToolRow(turn, { id: row.dataset.toolId, status: "cancelled" });
    });
  }

  function updateRunMeta(turn, data) {
    data = data || {};
    turn.dataset.runModel = data.model_display || data.model || turn.dataset.runModel || "unknown";
    turn.dataset.runProvider = data.provider_display || data.provider || turn.dataset.runProvider || "unknown";
    setText(turn, "[data-run-model]", turn.dataset.runModel);
    setText(turn, "[data-run-provider]", turn.dataset.runProvider);
    setText(turn, "[data-run-reasoning]", data.reasoning || "off");
    var sessionId = data.session_id || "new";
    setText(turn, "[data-run-session]", sessionId.length > 15 ? sessionId.slice(0, 12) + "…" : sessionId);
    if (data.edit_mode) showEditMode(turn, data.edit_mode);
    if (data.usage) showContextUsage(turn, data.usage);
  }

  // How Hermes takes the session's file edits (its ACP mode: Default, Accept
  // Edits, Don't Ask), as the run_meta or a later edit_mode event says.
  function showEditMode(turn, mode) {
    if (!mode || !mode.mode) return;
    setText(turn, "[data-run-edits]", String(mode.name || mode.mode));
    var cell = turn.querySelector("[data-run-edits]");
    if (cell) cell.title = String(mode.note || "");
  }

  function formatTokens(count) {
    count = Number(count) || 0;
    if (count >= 1000000) return (count / 1000000).toFixed(count >= 10000000 ? 0 : 1) + "M";
    if (count >= 1000) return (count / 1000).toFixed(count >= 10000 ? 0 : 1) + "k";
    return String(count);
  }

  // How full the session's context window is (Hermes's usage_update).
  function showContextUsage(turn, usage) {
    var size = Number(usage && usage.size) || 0;
    if (size <= 0) return;
    var used = Math.max(0, Number(usage.used) || 0);
    setText(turn, "[data-run-context]", Math.round(used / size * 100) + "% · " + formatTokens(used) + " / " + formatTokens(size));
  }

  // Hermes's todo list for the run (its plan update, the whole list each time).
  var PLAN_MARKS = { completed: "✓", in_progress: "●", pending: "○" };

  function showPlan(turn, data) {
    var section = turn.querySelector("[data-run-plan]");
    var list = turn.querySelector("[data-run-plan-list]");
    var entries = data && Array.isArray(data.entries) ? data.entries : [];
    if (!section || !list) return;
    list.innerHTML = "";
    entries.forEach(function (entry) {
      var status = String(entry && entry.status || "pending");
      var item = document.createElement("li");
      item.className = "run-plan-entry status-" + safeClassToken(status);
      appendTextElement(item, "span", "run-plan-mark", PLAN_MARKS[status] || "○");
      appendTextElement(item, "span", "run-plan-text", String(entry && entry.content || ""));
      list.appendChild(item);
    });
    section.hidden = !entries.length;
    var done = entries.filter(function (entry) { return entry && entry.status === "completed"; }).length;
    setText(turn, "[data-run-plan-count]", done + " of " + entries.length + " done");
  }

  // The model's reasoning, streamed: the newest MAX_REASONING_CHARS of it.
  var MAX_REASONING_CHARS = 6000;

  // The THINKING row says "live" while the run streams, and how the run
  // ended once it has: done, stopped or ended (a failed run).
  function endReasoning(turn, label) {
    setText(turn, "[data-run-thinking-state]", label);
  }

  function appendReasoning(turn, text) {
    var block = turn.querySelector("[data-run-thinking]");
    var pre = turn.querySelector("[data-run-thinking-text]");
    if (!block || !pre || !text) return;
    block.hidden = false;
    var follow = isNearElementBottom(pre, 24);
    var all = pre.textContent + String(text);
    pre.textContent = all.length > MAX_REASONING_CHARS ? "…" + all.slice(all.length - MAX_REASONING_CHARS) : all;
    if (follow) pre.scrollTop = pre.scrollHeight;
  }

  // The final response's model line, and the turn's token counts once its
  // done event brings them (PromptResponse.usage).
  function finalMeta(turn, usage) {
    var bits = [turn.dataset.runModel, turn.dataset.runProvider].filter(Boolean);
    // Hermes's counters for the whole session, not this turn alone.
    if (usage && (usage.input_tokens || usage.output_tokens)) {
      bits.push("session " + formatTokens(usage.input_tokens) + " in / " + formatTokens(usage.output_tokens) + " out");
    }
    return bits.join(" · ");
  }

  function setRunState(turn, state, label) {
    var panel = turn.querySelector(".agent-run-panel");
    if (panel) panel.dataset.state = state;
    var icon = state === "completed" ? "✓" : state === "failed" ? "✕" : state === "approval" ? "⚠" :
      state === "removed" ? "–" : state === "stopped" ? "■" : "●";
    // A run asked to stop (markStopping) says so until it has ended.
    if (state === "working" && turn.dataset.stopping) label = "STOPPING";
    // The icon and the label are set apart: writing the whole state as text
    // dropped the dot's element, so WORKING never pulsed again after an
    // approval or a queued Retry's wait.
    setText(turn, "[data-run-state-icon]", icon);
    setText(turn, "[data-run-state-label]", label);
    updateWorkingStrip();
  }

  // The chat's run in progress, if one is on screen: the newest turn that is
  // still streaming and has not ended. One at work (or waiting on an
  // approval) comes first: a turn queued after it waits for it, so the strip
  // said "Queued" while a Retry of an earlier turn ran.
  function runningTurnOnScreen() {
    var msgs = chatMessages();
    if (!msgs) return null;
    var turns = Array.prototype.slice.call(msgs.querySelectorAll(".agent-turn[data-streaming]")).reverse();
    function newestIn(states) {
      return turns.filter(function (turn) {
        var panel = turn.querySelector(".agent-run-panel");
        return panel && states.indexOf(panel.dataset.state) >= 0;
      })[0] || null;
    }
    return newestIn(["working", "approval"]) || newestIn(["waiting"]);
  }

  var WORKING_STRIP_LABELS = {
    working: "Hermes is working",
    approval: "Hermes needs your approval",
    waiting: "Queued"
  };

  // The strip above the chat box: what the chat's run is doing right now,
  // with its pulsing dot, wherever the run panel itself has scrolled to.
  function updateWorkingStrip() {
    var strip = document.getElementById("chat-working");
    if (!strip) return;
    var turn = runningTurnOnScreen();
    if (!turn) {
      strip.hidden = true;
      return;
    }
    var state = turn.querySelector(".agent-run-panel").dataset.state;
    strip.hidden = false;
    strip.dataset.state = state;
    // A question from Hermes waits for an answer, not an approval.
    var asks = state === "approval" && (turn.querySelector("[data-run-state-label]") || {}).textContent === "HERMES ASKS";
    setText(strip, "[data-working-label]", asks ? "Hermes asks you something" :
      WORKING_STRIP_LABELS[state] || WORKING_STRIP_LABELS.working);
    var summary = turn.querySelector("[data-run-summary]");
    setText(strip, "[data-working-activity]", summary ? summary.textContent : "");
    var elapsed = turn.querySelector("[data-run-elapsed]");
    setText(strip, "[data-working-elapsed]", elapsed ? elapsed.textContent : "");
  }

  function filterPermissionOptions(options) {
    return (Array.isArray(options) ? options : []).filter(function (option) {
      if (!option) return false;
      var kind = String(option.kind || "");
      var id = String(option.id || "");
      return ["reject_always", "deny_always"].indexOf(kind) < 0 &&
        ["reject_always", "deny_always"].indexOf(id) < 0;
    });
  }

  function isPersistentPermissionChoice(option) {
    return !!(option && option.kind === "allow_always");
  }

  // How a card ends: an approval allowed or denied, a question from Hermes
  // answered or skipped, or either closed without a decision.
  var PERMISSION_END_PHASES = ["allowed", "denied", "answered", "skipped", "cancelled", "expired"];

  function initialPermissionState(id) {
    return { id: String(id || ""), phase: "pending", optionId: "", optionKind: "", optionName: "", error: "" };
  }

  function transitionPermissionState(state, action) {
    state = state || initialPermissionState("");
    action = action || {};
    if (action.type === "submit") {
      if (state.phase !== "pending") return state;
      return Object.assign({}, state, {
        phase: "submitting",
        optionId: String(action.optionId || ""),
        optionKind: String(action.optionKind || ""),
        optionName: String(action.optionName || ""),
        error: ""
      });
    }
    if (action.type === "retryable_error") {
      if (state.phase !== "submitting") return state;
      return Object.assign({}, state, {
        phase: "pending",
        optionId: "",
        optionKind: "",
        optionName: "",
        error: String(action.message || "Could not submit this decision. Try again.")
      });
    }
    if (action.type === "transport_error") {
      if (state.phase !== "submitting") return state;
      return Object.assign({}, state, {
        error: String(action.message || "Decision status unknown — waiting for Hermes.")
      });
    }
    if (action.type === "resolved") {
      if (PERMISSION_END_PHASES.indexOf(state.phase) >= 0) return state;
      var phase = PERMISSION_END_PHASES.indexOf(action.state) >= 0 ? action.state :
        (state.optionKind === "reject_once" ? "denied" : state.optionKind ? "allowed" : "cancelled");
      // Why a card nobody answered closed, when the server or the run says.
      return Object.assign({}, state, {
        phase: phase,
        optionId: String(action.optionId || state.optionId || ""),
        optionName: String(action.optionName || state.optionName || ""),
        error: String(action.reason || "")
      });
    }
    return state;
  }

  function canSubmitPermission(state) {
    return !!state && state.phase === "pending";
  }

  function hasPendingPermissions(states) {
    return (states || []).some(function (state) {
      return state && (state.phase === "pending" || state.phase === "submitting");
    });
  }

  function terminalizePermissionStates(states, phase) {
    return (states || []).map(function (state) {
      if (!state || ["pending", "submitting"].indexOf(state.phase) < 0) return state;
      return transitionPermissionState(state, { type: "resolved", state: phase || "cancelled" });
    });
  }

  function classifyPermissionSubmitFailure(httpStatus, brokerStatus) {
    if (httpStatus === 422 && brokerStatus === "invalid_option") return "retryable";
    if ((httpStatus === 404 && brokerStatus === "unknown") ||
        (httpStatus === 410 && brokerStatus === "expired")) return "expired";
    return "uncertain";
  }

  // A question's typed answer goes with its "answer" option.
  function buildPermissionDecisionBody(optionId, answer) {
    var body = new URLSearchParams();
    body.set("option_id", String(optionId || ""));
    if (answer != null && answer !== "") body.set("answer", String(answer));
    return body;
  }

  window.__chatPermissions = {
    filterOptions: filterPermissionOptions,
    isPersistentChoice: isPersistentPermissionChoice,
    initialState: initialPermissionState,
    transition: transitionPermissionState,
    canSubmit: canSubmitPermission,
    hasPending: hasPendingPermissions,
    terminalize: terminalizePermissionStates,
    classifyFailure: classifyPermissionSubmitFailure,
    buildDecisionBody: buildPermissionDecisionBody
  };

  var permissionStatesByTurn = new WeakMap();

  function permissionStore(turn) {
    var store = permissionStatesByTurn.get(turn);
    if (!store) {
      store = {};
      permissionStatesByTurn.set(turn, store);
    }
    return store;
  }

  function permissionCard(turn, id) {
    var cards = turn.querySelectorAll(".permission-card");
    return Array.prototype.slice.call(cards).find(function (candidate) {
      return candidate.dataset.permissionId === String(id || "");
    }) || null;
  }

  // What an allow covers. Hermes's option ids say it; the ACP kind is the
  // fallback, since Hermes sends "Allow for session" with kind allow_always too.
  var PERMISSION_ALLOW_SCOPES = {
    allow_once: { resolved: "Allowed once" },
    allow_session: {
      resolved: "Allowed for this session",
      confirm: "Hermes will run commands like this one without asking again for the rest of this chat session."
    },
    allow_always: {
      resolved: "Allowed always",
      confirm: "Hermes will add this command's pattern to its permanent allowlist (command_allowlist in config.yaml). " +
        "Matching commands will then run without asking, in every chat and session, until you remove that entry."
    }
  };

  function permissionAllowScope(optionId, optionKind) {
    return PERMISSION_ALLOW_SCOPES[optionId] || PERMISSION_ALLOW_SCOPES[optionKind] || {};
  }

  function persistentPermissionConfirmText(option) {
    var scope = permissionAllowScope(option.id, option.kind).confirm;
    return "Confirm: " + String(option.name || "Allow this permission") + "?" + (scope ? "\n\n" + scope : "");
  }

  function permissionPhaseLabel(state, chosenKind) {
    if (state.phase === "allowed") {
      return permissionAllowScope(state.optionId, chosenKind || state.optionKind).resolved || "Allowed";
    }
    if (state.phase === "answered") return state.optionName ? "Answered: " + state.optionName : "Answered";
    return ({
      skipped: "Skipped",
      pending: "Awaiting your decision",
      submitting: "Submitting decision…",
      denied: "Denied",
      cancelled: "Cancelled",
      expired: "Expired"
    })[state.phase] || "Awaiting your decision";
  }

  function renderPermissionState(turn, id) {
    var store = permissionStore(turn);
    var state = store[id];
    var card = permissionCard(turn, id);
    if (!state || !card) return;
    var buttons = Array.prototype.slice.call(card.querySelectorAll("[data-permission-option]"));
    var picked = state.optionId ? buttons.find(function (button) { return button.dataset.optionId === state.optionId; }) : null;
    // Only a decision Hermes took marks its button; an expired submit does not.
    var decided = ["allowed", "denied", "answered", "skipped"].indexOf(state.phase) >= 0;
    card.dataset.state = state.phase;
    // A decided or closed card is history: it no longer asks for a decision.
    var asking = hasPendingPermissions([state]);
    if (card.dataset.question !== undefined) setText(card, ".permission-kicker", asking ? "HERMES ASKS" : "QUESTION");
    else setText(card, ".permission-kicker", asking ? "APPROVAL REQUIRED" : "APPROVAL");
    Array.prototype.forEach.call(card.querySelectorAll("[data-question-input]"), function (input) {
      input.disabled = state.phase !== "pending";
    });
    setText(card, "[data-permission-status]", permissionPhaseLabel(state, picked && picked.dataset.optionKind));
    setText(card, "[data-permission-error]", state.error || "");
    buttons.forEach(function (button) {
      button.disabled = state.phase !== "pending";
      var original = button.dataset.originalLabel || button.textContent || "Decision";
      button.dataset.originalLabel = original;
      var chosen = decided && button === picked;
      if (chosen) button.dataset.chosen = "";
      else delete button.dataset.chosen;
      button.textContent = state.phase === "submitting" && button === picked ? "Submitting…" :
        chosen ? "✓ " + original : original;
    });
  }

  // Answering disables the card's buttons, which drops keyboard focus to
  // <body>; the card's own status goes too once the run panel collapses. Move
  // focus on to the next decision in this turn, or back to the chat input.
  function focusAfterPermissionDecision(turn) {
    var store = permissionStore(turn);
    var nextId = Object.keys(store).find(function (id) { return canSubmitPermission(store[id]); });
    var nextCard = nextId ? permissionCard(turn, nextId) : null;
    var target = (nextCard && nextCard.querySelector("[data-permission-option]")) || chatInput();
    if (target) target.focus();
  }

  function syncRunPermissionState(turn) {
    var store = permissionStore(turn);
    var states = Object.keys(store).map(function (id) { return store[id]; });
    var waiting = hasPendingPermissions(states);
    var panel = turn.querySelector(".agent-run-panel");
    // Like a card's kicker, the section asks for a decision only while one
    // is waiting; then it counts its requests, as ACTIVITY counts tool calls.
    setText(turn, "[data-permission-hint]", waiting ? "Choose before Hermes can continue" :
      states.length + " request" + (states.length === 1 ? "" : "s"));
    if (waiting) {
      if (panel) panel.open = true;
      // A question from Hermes waits for an answer, an approval for a decision.
      var asks = Object.keys(store).some(function (id) {
        var card = permissionCard(turn, id);
        return hasPendingPermissions([store[id]]) && card && card.dataset.question !== undefined;
      });
      setRunState(turn, "approval", asks ? "HERMES ASKS" : "APPROVAL REQUIRED");
      setText(turn, "[data-run-summary]", asks ? "Hermes is waiting for your answer" : "Hermes is waiting for your decision");
    } else if (panel && panel.dataset.state === "approval") {
      setRunState(turn, "working", "WORKING");
      updateToolCount(turn);
    }
  }

  function terminalizePendingPermissions(turn, phase, message) {
    var store = permissionStore(turn);
    Object.keys(store).forEach(function (id) {
      var state = store[id];
      if (!state || ["pending", "submitting"].indexOf(state.phase) < 0) return;
      store[id] = transitionPermissionState(state, { type: "resolved", state: phase || "cancelled", reason: message });
      renderPermissionState(turn, id);
    });
    syncRunPermissionState(turn);
  }

  function submitPermissionDecision(turn, card, option, fromKeyboard) {
    var id = card.dataset.permissionId;
    var store = permissionStore(turn);
    var current = store[id];
    if (!canSubmitPermission(current)) return;
    if (isPersistentPermissionChoice(option)) {
      var confirmed = window.confirm(persistentPermissionConfirmText(option));
      if (!confirmed) return;
    }
    store[id] = transitionPermissionState(current, {
      type: "submit",
      optionId: option.id,
      optionKind: option.kind,
      optionName: option.name
    });
    renderPermissionState(turn, id);
    syncRunPermissionState(turn);
    if (fromKeyboard) focusAfterPermissionDecision(turn);

    window.fetch("/chat/permissions/" + encodeURIComponent(id), {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
      body: buildPermissionDecisionBody(option.id, option.answer).toString()
    }).then(function (response) {
      if (response.ok) return;
      return response.json().catch(function () { return {}; }).then(function (payload) {
        var latest = store[id];
        var status = String(payload.status || "");
        var failureClass = classifyPermissionSubmitFailure(response.status, status);
        if (failureClass === "expired") {
          store[id] = transitionPermissionState(latest, { type: "resolved", state: "expired" });
        } else if (failureClass === "retryable") {
          store[id] = transitionPermissionState(latest, {
            type: "retryable_error",
            message: "The decision was not accepted. Choose an available option."
          });
        } else {
          store[id] = transitionPermissionState(latest, {
            type: "transport_error",
            message: status === "duplicate" ?
              "This request was already resolved. Waiting for Hermes to confirm the result." :
              "Decision status unknown — waiting for Hermes. Do not submit a different choice."
          });
        }
        renderPermissionState(turn, id);
        syncRunPermissionState(turn);
      });
    }).catch(function () {
      var latest = store[id];
      store[id] = transitionPermissionState(latest, {
        type: "transport_error",
        message: "Decision status unknown — waiting for Hermes. Do not submit a different choice."
      });
      renderPermissionState(turn, id);
      syncRunPermissionState(turn);
    });
  }

  function renderPermissionRequest(turn, data) {
    data = data || {};
    var id = String(data.id || "");
    if (!id || permissionCard(turn, id)) return permissionCard(turn, id);
    var options = filterPermissionOptions(data.options);
    var list = turn.querySelector("[data-permission-list]");
    var region = turn.querySelector("[data-permission-region]");
    if (!list || !region) return null;
    region.hidden = false;
    var empty = list.querySelector("[data-permission-empty]");
    if (empty) empty.hidden = true;

    var card = document.createElement("article");
    card.className = "permission-card";
    card.dataset.permissionId = id;
    card.dataset.state = "pending";

    var header = document.createElement("div");
    header.className = "permission-header";
    appendTextElement(header, "span", "permission-kicker", "APPROVAL REQUIRED");
    appendTextElement(header, "span", "permission-status", "Awaiting your decision").setAttribute("data-permission-status", "");
    card.appendChild(header);
    var question = data.question && typeof data.question === "object" ? data.question : null;
    var titleNode = appendTextElement(card, "h3", "permission-title",
      question ? String(question.text || data.title || "Hermes has a question") : data.title || "Hermes requests permission");
    titleNode.id = "permission-title-" + safeClassToken(id);
    card.setAttribute("aria-labelledby", titleNode.id);
    appendTextElement(card, "span", "permission-kind", String(data.kind || "other").toUpperCase());
    if (question) card.dataset.question = "";
    if (data.detail) appendTextElement(card, "pre", "permission-detail", data.detail);

    var locations = Array.isArray(data.locations) ? data.locations : [];
    if (locations.length) {
      var locationList = document.createElement("ul");
      locationList.className = "permission-locations";
      locations.forEach(function (location) {
        var suffix = location && location.line != null ? ":" + String(location.line) : "";
        appendTextElement(locationList, "li", "", String(location && location.path || "") + suffix);
      });
      card.appendChild(locationList);
    }

    var actions = document.createElement("div");
    actions.className = "permission-actions";
    if (question) renderQuestionInput(turn, card, question, actions);
    options.forEach(function (option) {
      var button = document.createElement("button");
      button.type = "button";
      button.className = "permission-option option-" + safeClassToken(option.kind);
      button.dataset.permissionOption = "";
      button.dataset.optionId = String(option.id || "");
      button.dataset.optionKind = String(option.kind || "");
      button.dataset.originalLabel = String(option.name || option.id || "Decision");
      button.textContent = button.dataset.originalLabel;
      // Enter and Space click with a click count (detail) of 0. Only then is
      // focus moved on: a tap must not open the phone's keyboard.
      button.addEventListener("click", function (event) {
        submitPermissionDecision(turn, card, option, event.detail === 0);
      });
      actions.appendChild(button);
    });
    card.appendChild(actions);
    appendTextElement(card, "div", "permission-error", "").setAttribute("data-permission-error", "");
    list.appendChild(card);

    permissionStore(turn)[id] = initialPermissionState(id);
    if (!options.length) {
      permissionStore(turn)[id] = transitionPermissionState(permissionStore(turn)[id], {
        type: "resolved",
        state: "cancelled",
        reason: "No supported one-time decision was provided. The request was closed safely."
      });
    }
    renderPermissionState(turn, id);
    syncRunPermissionState(turn);
    return card;
  }

  // A question from Hermes (its clarify tool, see chat_permissions.py): its
  // choices are the card's buttons, and Skip. One that takes a typed answer,
  // or several of its choices at once, gets a field and a Send button, which
  // answer with the "answer" option.
  function renderQuestionInput(turn, card, question, actions) {
    var choices = Array.isArray(question.choices) ? question.choices : [];
    var picks = [];
    var field = null;
    if (question.multi) {
      var group = document.createElement("div");
      group.className = "question-choices";
      choices.forEach(function (choice, index) {
        var label = document.createElement("label");
        label.className = "question-choice";
        var box = document.createElement("input");
        box.type = "checkbox";
        // Picked by its option id: the card shows a cleaned copy of the
        // choice (trimmed, redacted, cut short), which may not be Hermes's text.
        box.value = "choice-" + index;
        box.dataset.questionInput = "";
        box.id = "question-" + safeClassToken(card.dataset.permissionId) + "-" + index;
        label.appendChild(box);
        appendTextElement(label, "span", "", String(choice));
        group.appendChild(label);
        picks.push(box);
      });
      card.appendChild(group);
    } else if (question.free_text) {
      field = document.createElement("textarea");
      field.className = "question-answer";
      field.rows = 2;
      field.maxLength = 4000;
      field.placeholder = "Type your answer";
      field.dataset.questionInput = "";
      field.setAttribute("aria-label", "Your answer");
      card.appendChild(field);
    } else if (!choices.length) {
      appendTextElement(card, "p", "question-note",
        "Hermes asked for a typed answer, which it takes only from a chat that shows forms: Skip is the only answer here.");
    }
    if (!field && !question.multi) return;
    var send = document.createElement("button");
    send.type = "button";
    send.className = "permission-option option-allow_once";
    send.dataset.permissionOption = "";
    send.dataset.optionId = "answer";
    send.dataset.optionKind = "allow_once";
    send.dataset.originalLabel = "Send answer";
    send.textContent = "Send answer";
    send.addEventListener("click", function (event) {
      var answer = field ? String(field.value || "").trim() :
        JSON.stringify(picks.filter(function (box) { return box.checked; }).map(function (box) { return box.value; }));
      if (!answer || answer === "[]") {
        setText(card, "[data-permission-error]", field ? "Type an answer first, or Skip." : "Pick at least one, or Skip.");
        return;
      }
      submitPermissionDecision(turn, card, { id: "answer", kind: "allow_once", name: "Send answer", answer: answer },
        event.detail === 0);
    });
    if (field) {
      // Enter sends, Shift+Enter starts a new line, as in the chat box.
      field.addEventListener("keydown", function (event) {
        if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
          event.preventDefault();
          send.click();
        }
      });
    }
    actions.appendChild(send);
  }

  function resolvePermissionRequest(turn, data) {
    data = data || {};
    var id = String(data.id || "");
    var store = permissionStore(turn);
    if (!id || !store[id]) return;
    store[id] = transitionPermissionState(store[id], {
      type: "resolved",
      state: data.state,
      optionId: data.option_id,
      optionName: data.option_name,
      reason: data.reason
    });
    renderPermissionState(turn, id);
    syncRunPermissionState(turn);
  }

  // The turn the "New Hermes response ↓" pill points at. Opening a past
  // session, "/new" and "Plan with Hermes" swap it out of the chat, and an
  // emptied #chat-msgs fires no scroll event, so chat swaps check it.
  var newResponseTurn = null;

  function hideNewResponseIndicator() {
    newResponseTurn = null;
    var indicator = document.getElementById("chat-new-response");
    if (indicator) indicator.hidden = true;
  }

  function showNewResponseIndicator(turn, target) {
    var indicator = document.getElementById("chat-new-response");
    if (!indicator) return;
    newResponseTurn = turn;
    indicator.hidden = false;
    indicator.onclick = function () {
      revealNewResponse(target || turn.querySelector(".final-response"));
      hideNewResponseIndicator();
    };
  }

  // What the pill points at comes into the chat box from its start (a tall
  // answer's header and Copy button, not its middle). The chat box scrolls,
  // and the page only when that leaves it out of sight (keepBelowNav). Focus
  // moves to it: the hidden pill would otherwise drop focus to <body>.
  function revealNewResponse(target) {
    var msgs = chatMessages();
    if (!msgs || !target || !target.isConnected) return;
    // An answer still sliding in (.just-arrived) would settle a few pixels
    // above where it was measured: it is shown settled.
    if (target.getAnimations) target.getAnimations().forEach(function (animation) { animation.finish(); });
    revealInRunBody(target);
    var top = target.getBoundingClientRect().top;
    var from = msgs.scrollTop;
    var offset = top - msgs.getBoundingClientRect().top;
    // Where it lands: the box scrolls only as far as its content goes (and
    // smoothly, so it is measured now).
    var to = Math.max(0, Math.min(from + offset, msgs.scrollHeight - msgs.clientHeight));
    msgs.scrollTo({ top: from + offset, behavior: "smooth" });
    keepBelowNav(top - (to - from));
    focusInPlace(target);
  }

  // On a phone scrolled down to the chat box (its input tapped), the box's
  // top is above the screen, so what the pill or the working strip brought
  // to it took focus out of sight, under the sticky nav. The page then
  // scrolls too, to put it just below the nav (as revealChat does); also
  // when it is below the screen, with less than a line of it showing.
  var MIN_SHOWN_PX = 48;

  function keepBelowNav(top) {
    var nav = document.querySelector(".nav");
    var navBottom = nav ? nav.getBoundingClientRect().bottom : 0;
    var belowScreen = !!window.innerHeight && top > window.innerHeight - MIN_SHOWN_PX;
    if (top >= navBottom && !belowScreen) return;
    window.scrollBy({ top: top - navBottom - 8, behavior: "smooth" });
  }

  // The working strip shows the run it describes: its panel, opened, at the
  // top of the chat box.
  document.addEventListener("click", function (event) {
    var strip = event.target && event.target.closest && event.target.closest("#chat-working");
    var turn = strip && runningTurnOnScreen();
    if (!turn) return;
    var panel = turn.querySelector(".agent-run-panel");
    if (panel) panel.open = true;
    revealNewResponse(turn.querySelector(".agent-run-summary") || turn);
  });

  // On phones the run panel's body scrolls on its own (app.css). An approval
  // card in it is shown whole there, decision buttons and all, or from its
  // top when it is taller than the body.
  function revealInRunBody(element) {
    var body = element.closest(".agent-run-body");
    if (!body || body.scrollHeight <= body.clientHeight) return;
    var box = body.getBoundingClientRect();
    var rect = element.getBoundingClientRect();
    if (rect.top < box.top) body.scrollTop -= box.top - rect.top;
    else if (rect.bottom > box.bottom) body.scrollTop += Math.min(rect.bottom - box.bottom, rect.top - box.top);
  }

  // Scroll events don't bubble, so listen in the capture phase: #chat-msgs is
  // replaced on hx-boost navigation.
  document.addEventListener("scroll", function (event) {
    if (event.target && event.target.id === "chat-msgs") trackChatFollow(event.target);
    if (event.target && event.target.id === "chat-msgs" && isNearChatBottom()) {
      hideNewResponseIndicator();
    }
    // Page scrolls move the input; keep an open slash menu within the room above it.
    if (event.target === document) fitMenuToViewport(chatInput(), commandMenu());
  }, true);

  // Resizing or rotating the window, or the on-screen keyboard coming or
  // going, moves the input without a scroll event: an open menu stayed where
  // it had been fitted, off-screen or opened below the input over Send.
  // Bound once, when the page first has a slash menu.
  var menuRefitsOnResize = false;
  function refitMenuOnResize() {
    if (menuRefitsOnResize) return;
    menuRefitsOnResize = true;
    // A new width wraps the box's text anew: its height is measured again.
    var refit = function () {
      fitChatInput(chatInput());
      fitMenuToViewport(chatInput(), commandMenu());
    };
    window.addEventListener("resize", refit);
    if (window.visualViewport) window.visualViewport.addEventListener("resize", refit);
  }

  function isNearElementBottom(element, threshold) {
    return (element.scrollHeight - element.scrollTop - element.clientHeight) <= threshold;
  }

  // Lets the past-sessions lists pick up a new or updated session (and the
  // running-jobs view, which listens too).
  function notifySessionsUpdated() {
    document.body.dispatchEvent(new CustomEvent("chat-session-updated"));
  }

  // Lets the running-jobs view alone pick up a run that started.
  function notifyJobsUpdated() {
    document.body.dispatchEvent(new CustomEvent("chat-jobs-updated"));
  }

  // Every run a stream is following: its job id, its turn, whether that turn
  // has left the screen, and the function that stops following it. Every
  // stream holds one of the browser's six connections to the dashboard (it
  // is plain HTTP/1.1), and runs followed off screen used up enough of them,
  // with other tabs, that the page's own requests stalled and it looked
  // frozen. So a run that leaves the screen lets its stream go: the
  // past-sessions dots (pollSessionStates) say when it ends, and opening its
  // session again follows it from there.
  var liveRuns = [];
  var MAX_BACKGROUND_RUNS = 0;
  // Turns that left the screen mid-run, without a stream: a send answered
  // after its chat was left joins its session from here once that session
  // is opened again (attachKeptOutRuns). Its run still ends in a new or
  // updated session.
  var parkedTurns = [];
  // Turns on screen that wait in their chat's queue. They hold no stream
  // either: a run at work with five messages queued behind it was six
  // streams, and no connection was left for Stop, an approval, a send or a
  // reload until a run ended. A queued turn's stream says so once it has
  // replayed the turn ("queued") and is let go; the turn stays as it is,
  // waiting, with its Stop. /chat/sessions/state says when it has left the
  // queue (pollSessionStates), and its stream then replays it from the start.
  var queuedTurns = [];
  // The page holds this many streams open at most, whatever asks for one:
  // half of the browser's six connections, so three are always left for its
  // own requests. A chat follows one run at a time; the other two are for
  // streams that only look in (a queued turn's, until it is told "queued").
  // A turn over the limit waits in line for one to close.
  var MAX_OPEN_STREAMS = 3;
  var streamLine = [];

  function streamJobId(turn) {
    return new URLSearchParams(turn.dataset.streamUrl.split("?")[1] || "").get("job") || "";
  }

  function streamNextInLine() {
    while (streamLine.length && liveRuns.length < MAX_OPEN_STREAMS) {
      var turn = streamLine.shift();
      // One that left the screen meanwhile is shown, and followed, again
      // when its session is opened.
      if (turn.isConnected) streamInto(turn);
    }
  }

  // The queued turns still on screen: one whose chat was left is rendered
  // anew, and looks in again, when its session is opened.
  function queuedTurnsOnScreen() {
    queuedTurns = queuedTurns.filter(function (turn) { return turn.isConnected; });
    return queuedTurns;
  }

  // Something may have moved a queue on (a run ended, a Stop, a /queue
  // command, a message that interrupted the run): ask now, not at the next
  // poll.
  function checkQueuedTurns() {
    if (queuedTurnsOnScreen().length) pollSessionStates();
  }

  // These jobs have left their queue: they run or are about to, were removed,
  // or the dashboard no longer has them. Their turns are followed again, and
  // each stream says which it is.
  function followQueuedTurns(jobIds) {
    queuedTurnsOnScreen().slice().forEach(function (turn) {
      if (jobIds.indexOf(streamJobId(turn)) < 0) return;
      queuedTurns = queuedTurns.filter(function (queued) { return queued !== turn; });
      turn.removeAttribute("data-streaming");
      streamInto(turn);
    });
  }

  function followParkedTurn() {
    var followed = liveRuns.filter(function (run) { return run.inBackground; }).length;
    if (followed >= MAX_BACKGROUND_RUNS || !parkedTurns.length) return;
    var turn = parkedTurns.shift();
    delete turn.dataset.streamDone;
    streamInto(turn);
  }

  // What /chat/stream says about a job the dashboard no longer has (it was
  // restarted, or the job was pruned): there is nothing left to retry.
  var EXPIRED_JOB_FAILURE = "This chat job has expired";
  // What it says about a turn Hermes refused (REFUSED_TURN_ERROR in
  // services/chat.py): Hermes can't continue this chat's session, so the
  // server refuses a Retry of it too.
  var REFUSED_TURN_FAILURE = "Hermes returned an error: Hermes refused this turn";
  // What it says when the dashboard's own Hermes process went away mid-run,
  // as it does when the dashboard restarts: the turn lives on in Hermes's
  // gateway, which owns it.
  var BRIDGE_LOST_FAILURE = "HermesExited:";

  // A failed run that can't be retried, only sent again: in this chat for an
  // expired job, in a new one for a refused turn.
  function isUnretryableFailure(message) {
    message = String(message);
    return message.indexOf(EXPIRED_JOB_FAILURE) === 0 || message.indexOf(REFUSED_TURN_FAILURE) === 0;
  }

  // A run that can't be retried hands its message (the user bubble above its
  // turn) back to the chat box, so sending it again is one Enter away. A
  // draft already in the box is left alone.
  function restoreTurnText(turn) {
    var input = chatInput();
    var bubble = turn && turn.previousElementSibling;
    var body = bubble && bubble.matches(".msg.user") ? bubble.querySelector(".msg-body") : null;
    if (input && body && !input.value.trim()) fillChatInput(input, body.textContent);
  }

  // A turn's Stop row ([data-run-stop]), shown while its run streams. Stop
  // ends the run in Hermes (POST /chat/stop), or takes a queued turn out of
  // the chat's queue; the turn's stream then says how it ended ("stopped",
  // or job_state "cancelled"). A second press, or one that races the run's
  // end, sends nothing more.
  var STOP_HINTS = {
    running: "Ends this run in Hermes. Anything it already did stays done.",
    waiting: "Takes this message out of the chat's queue before it runs.",
    stopping: "Asking Hermes to stop this run…"
  };

  function showStopControl(turn, shown) {
    var row = turn.querySelector("[data-run-stop]");
    if (row) row.hidden = !shown;
  }

  function setStopButton(turn, label, hint, disabled) {
    var button = turn.querySelector("[data-run-stop-btn]");
    if (button) button.disabled = !!disabled;
    setText(turn, "[data-run-stop-label]", label);
    setText(turn, "[data-run-stop-hint]", hint);
  }

  // The run was asked to stop, from this tab or another (its "stopping"
  // event): it says so until Hermes has ended it.
  function markStopping(turn) {
    turn.dataset.stopping = "1";
    setStopButton(turn, "Stopping…", STOP_HINTS.stopping, true);
    var panel = turn.querySelector(".agent-run-panel");
    if (panel && panel.dataset.state === "working") setRunState(turn, "working", "WORKING");
  }

  function stopTurn(turn) {
    if (turn.dataset.stopRequested || turn.dataset.stopping || turn.dataset.streamDone) return;
    var jobId = streamJobId(turn);
    if (!jobId || !window.fetch) return;
    turn.dataset.stopRequested = "1";
    setStopButton(turn, "Stopping…", STOP_HINTS.stopping, true);
    // Refused (an adopted /steer Hermes already has), or never sent: the
    // run goes on, and Stop can be pressed again.
    function refused(message) {
      delete turn.dataset.stopRequested;
      if (turn.dataset.stopping || turn.dataset.streamDone) return;
      setStopButton(turn, "Stop", message, false);
    }
    window.fetch("/chat/stop", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
      body: new URLSearchParams({ job_id: jobId }).toString()
    }).then(function (response) {
      // A queued turn has no stream to hear that it was taken out.
      if (response.ok) return checkQueuedTurns();
      return response.json().catch(function () { return {}; }).then(function (payload) {
        refused(String(payload.message || "The dashboard didn't stop this run. Try again."));
      });
    }).catch(function () {
      refused("Couldn't reach the dashboard, so the run wasn't stopped. Try again.");
    });
  }

  document.addEventListener("click", function (event) {
    var button = event.target && event.target.closest && event.target.closest("[data-run-stop-btn]");
    var turn = button && button.closest(".agent-turn");
    if (turn) stopTurn(turn);
  });

  function streamInto(turn) {
    // data-stream-done is permanent: every chat swap re-scans #chat-msgs for
    // [data-stream-url], and a finished turn must never replay its job.
    if (!turn.dataset.streamUrl || turn.dataset.streaming || turn.dataset.streamDone) return;
    // A turn kept out of the chat never holds a stream (it is parked below).
    if (turn.isConnected && liveRuns.length >= MAX_OPEN_STREAMS) {
      if (streamLine.indexOf(turn) < 0) streamLine.push(turn);
      return;
    }
    turn.dataset.streaming = "1";
    // A run Hermes started itself (data-owner-turn) isn't the dashboard's to
    // stop or send again: nobody sent it from here.
    var ownerTurn = turn.dataset.ownerTurn !== undefined;
    showStopControl(turn, !ownerTurn);
    var runPanel = turn.querySelector(".agent-run-panel");
    var output = turn.querySelector("[data-run-output]");
    var finalCard = turn.querySelector(".final-response");
    var finalBody = turn.querySelector("[data-final-body]");
    var retry = turn.querySelector("[data-run-retry]");
    var es = new EventSource(turn.dataset.streamUrl);
    var text = "";
    // The text since the last tool call: narration once another call follows.
    var sinceTool = "";
    var started = false;
    // LIVE OUTPUT is redrawn once a frame, not once a chunk: a reconnect
    // replays a run's whole backlog at once, and rewriting all of its text
    // (and measuring the chat) per chunk kept the page too busy to scroll.
    var outputQueued = false;
    var outputSticks = false;

    function renderOutput() {
      if (!outputQueued) return;
      outputQueued = false;
      if (output) {
        // LIVE OUTPUT scrolls on its own; follow new text unless the user
        // scrolled up inside it to read.
        var followOutput = isNearElementBottom(output, 24);
        output.textContent = text;
        if (followOutput) output.scrollTop = output.scrollHeight;
      }
      if (outputSticks) scrollBottom();
      outputSticks = false;
    }

    // Until Hermes sends text, LIVE OUTPUT says what it is doing: the tool
    // call running now (ACTIVITY lists them all), not "preparing the run".
    function showToolActivity() {
      if (started || !output) return;
      var rows = toolRows(turn);
      if (!rows.length) return;
      var current = rows.filter(function (row) {
        return FINISHED_TOOL_STATUSES.indexOf(row.dataset.status) < 0;
      }).pop();
      var title = current ? current.querySelector(".tool-title").textContent.trim() : "";
      output.textContent = title ? "Running " + title + "…" :
        "Hermes is working: " + rows.length + " tool call" + (rows.length === 1 ? "" : "s") + " so far.";
      setText(turn, "[data-output-state]", "tools");
    }

    function queueOutput(shouldStick) {
      outputSticks = outputSticks || shouldStick;
      if (outputQueued) return;
      outputQueued = true;
      if (window.requestAnimationFrame && !document.hidden) window.requestAnimationFrame(renderOutput);
      else renderOutput();
    }
    // A turn shown again after leaving the page mid-run counts from its start
    // (data-elapsed-ms: how long it has run so far).
    var startedAt = Date.now() - (Number(turn.dataset.elapsedMs) || 0);
    var timer = window.setInterval(function () {
      if (detached()) return;
      showElapsed();
    }, 1000);

    // A Retry queued behind the chat's run in progress isn't running yet: its
    // time starts when it leaves the queue (job_state "running").
    function showElapsed() {
      if (runPanel && runPanel.dataset.state === "waiting") return;
      setText(turn, "[data-run-elapsed]", formatElapsed(Date.now() - startedAt));
      updateWorkingStrip();
    }

    // The chat this run was sent from: a send or Retry answered after its
    // chat was left (and its session not opened again) never reaches the
    // screen (see keepOutOfChat). A new chat only learns its session id once
    // the run has created it; until then the chat names this run, so a
    // follow-up stays in the same session instead of starting another one.
    var sessionInput = document.getElementById("chat-session-id");
    var chatSessionAtSend = sessionInput ? sessionInput.value : "";
    var jobId = streamJobId(turn);
    if (turn.isConnected && sessionInput && !chatSessionAtSend) sessionInput.dataset.pendingJob = jobId;
    // Its session was reopened: this turn's stream follows the run from now on.
    // A turn that left the screen only notices on its next tick or event, so
    // its stream is let go now; otherwise every quick reopen (or double-click
    // on the session) would leave one more stream open on this job.
    parkedTurns = parkedTurns.filter(function (parked) { return streamJobId(parked) !== jobId; });
    liveRuns.filter(function (other) {
      return other.jobId === jobId && !other.turn.isConnected;
    }).forEach(function (other) { other.finish(); });
    var run = { jobId: jobId, turn: turn, finish: finish, inBackground: false };
    liveRuns.push(run);
    // A turn kept out of the chat is followed in the background from the start.
    if (!turn.isConnected) detached();

    // Adopt the session this run resolved, but only into the chat it was sent
    // from: "/new", "Plan with Hermes" and opening a past session replace the
    // field, and a newer new-chat run owns an empty chat. Otherwise the chat
    // would flip to whichever run finishes last.
    function adoptSessionId(sid) {
      var input = document.getElementById("chat-session-id");
      if (!sid || !input || input !== sessionInput || input.value !== chatSessionAtSend) return;
      if (!chatSessionAtSend && input.dataset.pendingJob !== jobId) return;
      input.value = sid;
      delete input.dataset.pendingJob;
      markOpenSession();
    }

    function finish() {
      es.close();
      window.clearInterval(timer);
      showStopControl(turn, false);
      turn.removeAttribute("data-streaming");
      turn.dataset.streamDone = "1";
      liveRuns = liveRuns.filter(function (other) { return other !== run; });
      if (run.inBackground) followParkedTurn();
      updateWorkingStrip();
      streamNextInLine();
      // The turn queued behind this one starts now.
      checkQueuedTurns();
    }

    // The turn waits in its chat's queue (the stream's "queued"): nothing
    // more comes until it starts, so the stream is let go. Unlike finish(),
    // the turn isn't over: it keeps data-streaming and its Stop, and
    // followQueuedTurns streams it again.
    function rest() {
      es.close();
      window.clearInterval(timer);
      liveRuns = liveRuns.filter(function (other) { return other !== run; });
      queuedTurns.push(turn);
      streamNextInLine();
    }

    // "+ New chat", /new, opening a past session or navigating away removes
    // the turn. Its run must not keep writing into (or re-pointing) whatever
    // chat is on screen now. It still ends in a new or updated session, so
    // its stream stays open, unread, until the run ends (see endDetached).
    function detached() {
      if (turn.isConnected) return false;
      if (!run.inBackground) {
        run.inBackground = true;
        window.clearInterval(timer);
        var inBackground = liveRuns.filter(function (other) { return other.inBackground; });
        if (inBackground.length > MAX_BACKGROUND_RUNS) park();
      }
      return true;
    }

    // Too many runs are followed already: wait, without a stream, for one of
    // them to end (followParkedTurn).
    function park() {
      finish();
      parkedTurns.push(turn);
    }

    // The detached run is over: refresh the lists. Its end may be what shows
    // the turn has left the screen, after detached() already let its stream
    // go, so it counts once by its own flag.
    var endedDetached = false;
    function endDetached() {
      if (endedDetached) return;
      endedDetached = true;
      finish();
      // A run that is over has nothing left to join (attachKeptOutRuns).
      parkedTurns = parkedTurns.filter(function (parked) { return parked !== turn; });
      notifySessionsUpdated();
    }

    function failRun(message) {
      var shouldStick = isNearChatBottom();
      finish();
      terminalizePendingPermissions(turn, "cancelled", "This request is no longer actionable because the Hermes run failed.");
      showElapsed();
      setRunState(turn, "failed", "RUN FAILED");
      cancelUnfinishedTools(turn);
      setRunPhase(turn, "finished");
      if (runPanel) runPanel.open = true;
      outputQueued = false;
      // Keep whatever answer had already streamed; append the error below it.
      if (output) output.textContent = started && text ? text + "\n\n— " + message : message;
      setText(turn, "[data-output-state]", "error");
      endReasoning(turn, "ended");
      // A job the dashboard no longer has, or a turn Hermes refused, can
      // only be sent again: its failure says where. Nor can a turn Hermes
      // lost or may have run (fail_info), which must not run twice.
      var unretryable = isUnretryableFailure(message) || !!(failInfo && failInfo.retry === false);
      if (retry) retry.hidden = unretryable || ownerTurn;
      // Unless the dashboard restarted (or lost its Hermes process) under a
      // run Hermes had the prompt of: Hermes's gateway owns the turn and may
      // still be finishing it, so a Retry or sending it again would run it
      // twice. The chat is shown from Hermes's history now, and again once
      // Hermes is done with it (pollSessionStates). A turn still queued, or
      // still setting up its session, never reached Hermes: it fails like any
      // other, with its Retry or its message back in the box.
      var runSession = resolvedSession || chatSessionAtSend;
      var lostLiveView = message.indexOf(EXPIRED_JOB_FAILURE) === 0 || message.indexOf(BRIDGE_LOST_FAILURE) >= 0;
      var outlived = lostLiveView && hermesHasPrompt && runSession && openSessionId() === runSession;
      if (outlived) {
        if (retry) retry.hidden = true;
        if (output) output.textContent = "The dashboard lost this run's live view (it restarted, or its Hermes " +
          "process stopped). Hermes may still be finishing it: this chat shows Hermes's history, and its " +
          "answer when it lands.";
        reopenOnceFinished = { session: runSession, since: hermesStartedAt };
        // Unless another chat was opened meanwhile: it stays on screen.
        window.setTimeout(function () {
          if (openSessionId() === runSession) openChatSession(runSession);
        }, 1500);
      } else if (failInfo && typeof failInfo.fill === "string") {
        // What Hermes needs next instead of the message (a lost turn's
        // "/discard <id>"), or nothing: the message may have run.
        var box = chatInput();
        if (failInfo.fill && box && !box.value.trim()) fillChatInput(box, failInfo.fill);
      } else if (unretryable) restoreTurnText(turn);
      // The failure and its Retry come into view like an answer would.
      if (shouldStick) scrollBottom();
      else showNewResponseIndicator(turn, retry && !retry.hidden ? retry : runPanel);
      // The jobs view shows the failure now, and the run may have stored its session.
      notifySessionsUpdated();
    }

    // The run was stopped (its Stop, /stop, a message that interrupted it,
    // Hermes, or the dashboard): what streamed stays, with why it stopped (the
    // server's stopped_turn_note), and Retry sends the message again, unless
    // the note says it can't (a Board card, sent only from the Board).
    function stopRun(data) {
      var shouldStick = isNearChatBottom();
      finish();
      terminalizePendingPermissions(turn, "cancelled", "This request closed when the run was stopped.");
      showElapsed();
      setRunState(turn, "stopped", "STOPPED");
      cancelUnfinishedTools(turn);
      setRunPhase(turn, "finished");
      setText(turn, "[data-run-summary]", String(data.summary || "Stopped"));
      if (runPanel) runPanel.open = true;
      outputQueued = false;
      var message = String(data.message || "Stopped.");
      if (output) {
        output.textContent = started && text ? text + "\n\n— " + message : message;
        // Why it stopped is the last line of LIVE OUTPUT, in view.
        output.scrollTop = output.scrollHeight;
      }
      setText(turn, "[data-output-state]", "stopped");
      endReasoning(turn, "stopped");
      if (retry) retry.hidden = data.retry === false;
      adoptSessionId(data.session_id);
      showsChatUpTo(data.session_id, data.seen_at);
      markChatSeen(data.session_id, data.seen_at);
      if (shouldStick) scrollBottom();
      else showNewResponseIndicator(turn, retry && !retry.hidden ? retry : runPanel);
      notifySessionsUpdated();
    }

    // The session the run was sent to ("" for a new chat), from its first
    // run_meta. One a later run_meta resolves in its place is new, and the
    // past-sessions lists can't show it before Hermes has stored some of it,
    // which it does for a tool call before running it. They are refreshed
    // then, not only when the run ends: a new chat left mid-run is listed.
    var sentToSession = null;
    var unlistedSession = false;
    var resolvedSession = "";
    // Whether Hermes has the prompt (the run_meta sent once the session is
    // set up says so), and when the turn started there, by state.db's clock.
    var hermesHasPrompt = false;
    var hermesStartedAt = 0;
    // How Hermes failed the run, sent just before its "fail": { retry: false,
    // fill: what goes in the chat box in place of the message }.
    var failInfo = null;

    es.addEventListener("run_meta", function (e) {
      var meta = parseEventData(e);
      var sid = (meta && meta.session_id) || "";
      if (sentToSession === null) sentToSession = sid;
      else if (sid && sid !== sentToSession) unlistedSession = true;
      if (sid) resolvedSession = sid;
      if (meta && meta.session_resolved) {
        hermesHasPrompt = true;
        hermesStartedAt = Number(meta.started_at) || 0;
      }
      if (detached()) return;
      updateRunMeta(turn, meta);
      adoptSessionId(meta && meta.session_id);
      // Sent once the session is set up and Hermes has the prompt.
      if (meta && meta.session_resolved) setRunPhase(turn, "thinking");
    });
    // A retry sent while its chat is busy waits for the run in progress.
    es.addEventListener("job_state", function (e) {
      if (detached()) return;
      var state = parseEventData(e);
      if (state === "waiting") {
        setRunState(turn, "waiting", "WAITING");
        setText(turn, "[data-run-summary]", "Queued behind the run in progress in this chat");
        if (output && !started) output.textContent = "Waiting for the current run in this chat to finish…";
        if (!turn.dataset.stopping && !turn.dataset.stopRequested) setText(turn, "[data-run-stop-hint]", STOP_HINTS.waiting);
      } else if (state === "cancelled") {
        // Removed from the chat's queue before it ran (/queue rm, /queue clear).
        finish();
        setRunState(turn, "removed", "REMOVED");
        setRunPhase(turn, "finished");
        setText(turn, "[data-run-summary]", "Removed from this chat's queue before it ran");
        setText(turn, "[data-tool-empty-text]", "Removed before it ran");
        setText(turn, "[data-output-state]", "removed");
        if (output) output.textContent = "Removed from the queue: nothing was sent to Hermes.";
      } else if (state === "running" && runPanel && runPanel.dataset.state === "waiting") {
        setRunState(turn, "working", "WORKING");
        if (!turn.dataset.stopping && !turn.dataset.stopRequested) setText(turn, "[data-run-stop-hint]", STOP_HINTS.running);
        updateToolCount(turn);
        if (output && !started) output.textContent = "Hermes is preparing the run…";
        // Live, it starts now; replayed to a reopened turn, it started
        // data-elapsed-ms ago (0 for one reopened while it waited).
        startedAt = Date.now() - (Number(turn.dataset.elapsedMs) || 0);
        showElapsed();
      }
    });
    // Sent after a queued turn's replay, while it still waits (chat_stream).
    es.addEventListener("queued", function () {
      if (detached()) return;
      rest();
    });
    es.addEventListener("stopping", function () {
      if (detached()) return;
      markStopping(turn);
    });
    es.addEventListener("stopped", function (e) {
      if (detached()) {
        endDetached();
        return;
      }
      stopRun(parseEventData(e) || {});
    });
    es.addEventListener("permission_request", function (e) {
      if (detached()) return;
      var shouldStick = isNearChatBottom();
      var card = renderPermissionRequest(turn, parseEventData(e));
      if (shouldStick) {
        if (card) revealInRunBody(card);
        scrollBottom();
      } else if (card) showNewResponseIndicator(turn, card);
    });
    // A pinned chat stays pinned as the run panel grows (a closed card's
    // reason, tool rows arriving back to back); one scrolled up stays put.
    es.addEventListener("permission_resolved", function (e) {
      if (detached()) return;
      var shouldStick = isNearChatBottom();
      resolvePermissionRequest(turn, parseEventData(e));
      if (shouldStick) scrollBottom();
    });
    es.addEventListener("tool_start", function (e) {
      if (unlistedSession) {
        unlistedSession = false;
        notifySessionsUpdated();
      }
      if (detached()) return;
      var shouldStick = isNearChatBottom();
      // The server leaves this text out of the final response too.
      var data = parseEventData(e);
      appendTimelineNote(turn, sinceTool, data && data.note_html);
      sinceTool = "";
      upsertToolRow(turn, data);
      showToolActivity();
      if (shouldStick) scrollBottom();
    });
    // Its message was reworded while it waited (/queue edit, maybe in another
    // tab): the bubble above the turn says what Hermes is sent.
    es.addEventListener("user_text", function (e) {
      var data = parseEventData(e) || {};
      var user = turn.previousElementSibling;
      var body = user && user.matches && user.matches(".msg.user") ? user.querySelector(".msg-body") : null;
      if (body && typeof data.text === "string") body.textContent = data.text;
    });
    // A /steer sent while this run works: Hermes has it, and reads it after
    // the run's next tool call. The timeline shows where it went in.
    es.addEventListener("steer", function (e) {
      if (detached()) return;
      var shouldStick = isNearChatBottom();
      var data = parseEventData(e) || {};
      appendTimelineNote(turn, "⏩ Steered: " + String(data.text || ""));
      if (shouldStick) scrollBottom();
    });
    // Hermes's own words during the run (a chunk without a messageId): a
    // notice such as "Editor MCP tools changed…", or the answer of a command
    // that then ran a turn. The timeline's, never the final response's.
    es.addEventListener("notice", function (e) {
      if (detached()) return;
      var shouldStick = isNearChatBottom();
      var data = parseEventData(e) || {};
      // Streamed as the run's text already: it is no narration of the next call.
      if (data.streamed) sinceTool = "";
      appendTimelineNote(turn, data.text, data.html);
      if (shouldStick) scrollBottom();
    });
    es.addEventListener("fail_info", function (e) {
      failInfo = parseEventData(e) || null;
    });
    // The model's reasoning as it streams: shown apart, never the answer.
    es.addEventListener("thought", function (e) {
      if (detached()) return;
      if (!started) setRunPhase(turn, "thinking");
      appendReasoning(turn, parseEventData(e));
    });
    // Hermes's todo list for the run, whole each time.
    es.addEventListener("plan", function (e) {
      if (detached()) return;
      var shouldStick = isNearChatBottom();
      showPlan(turn, parseEventData(e));
      if (shouldStick) scrollBottom();
    });
    // How full the session's context is, after each model call.
    es.addEventListener("usage", function (e) {
      if (detached()) return;
      showContextUsage(turn, parseEventData(e));
    });
    // The session's edit mode changed (here, or in another Hermes app).
    es.addEventListener("edit_mode", function (e) {
      if (detached()) return;
      showEditMode(turn, parseEventData(e));
    });
    es.addEventListener("tool_update", function (e) {
      if (detached()) return;
      var shouldStick = isNearChatBottom();
      upsertToolRow(turn, parseEventData(e));
      showToolActivity();
      if (shouldStick) scrollBottom();
    });
    es.addEventListener("message", function (e) {
      if (detached()) return;
      var shouldStick = isNearChatBottom();
      if (!started) {
        started = true;
        text = "";
        setRunPhase(turn, "streaming");
      }
      var chunk = parseEventData(e);
      text += chunk;
      sinceTool += chunk;
      setText(turn, "[data-output-state]", "streaming");
      queueOutput(shouldStick);
    });
    es.addEventListener("html", function (e) {
      if (detached()) return;
      renderOutput();
      var shouldStick = isNearChatBottom();
      if (finalBody) finalBody.innerHTML = parseEventData(e);
      if (finalCard) {
        finalCard.hidden = false;
        finalCard.classList.add("just-arrived");
        // When the answer came in (/timestamps).
        if (finalCard.dataset && !finalCard.dataset.at) finalCard.dataset.at = new Date().toISOString();
        if (timestampsShown()) showMessageTimes();
      }
      setText(turn, "[data-final-meta]", finalMeta(turn));
      if (shouldStick) scrollBottom();
      else showNewResponseIndicator(turn);
    });
    es.addEventListener("done", function (e) {
      if (detached()) {
        endDetached();
        return;
      }
      renderOutput();
      finish();
      terminalizePendingPermissions(turn, "cancelled", "This request closed when the Hermes run completed.");
      var ended = parseEventData(e) || {};
      // A run Hermes started itself that this view stopped following before
      // it was over (the timeline's last note says why): not "completed".
      var unfollowed = !!ended.owner_end && ended.owner_end !== "finished";
      setRunState(turn, "completed", unfollowed ? "NO LONGER FOLLOWED" : "COMPLETED");
      showElapsed();
      setText(turn, "[data-output-state]", unfollowed ? "not followed" : "complete");
      setRunPhase(turn, "finished");
      endReasoning(turn, "done");
      // A run that sent no text at all ended after its tool calls.
      if (!started && output && toolRows(turn).length) {
        output.textContent = "No text from Hermes in this run: what it did is under ACTIVITY.";
      }
      if (ended.usage) setText(turn, "[data-final-meta]", finalMeta(turn, ended.usage));
      // A turn that ended on a tool call has no final response (no html
      // event): its run panel, narration included, stays open instead.
      // One the reader is scrolled away from (the pill points at its answer)
      // closes at once: the pill then lands on the answer where it stays.
      if (finalCard && !finalCard.hidden && runPanel) {
        if (newResponseTurn === turn) runPanel.open = false;
        else window.setTimeout(function () { runPanel.open = false; }, 550);
      }
      adoptSessionId(parseEventData(e).session_id);
      showsChatUpTo(ended.session_id, ended.seen_at);
      markChatSeen(ended.session_id, ended.seen_at);
      notifySessionsUpdated();
      fillRemovedMessage(parseEventData(e));
      reloadAfterHistoryCommand(turn, parseEventData(e).session_id);
    });
    es.addEventListener("fail", function (e) {
      // A failed run may still have stored its session.
      if (detached()) {
        endDetached();
        return;
      }
      failRun(String(parseEventData(e)));
    });
    es.onerror = function () {
      // EventSource reconnects automatically after a dropped connection, and
      // the server-side event cursor prevents repeated tool rows. It gives up
      // for good (CLOSED) on an HTTP error, which never sends "fail".
      if (es.readyState !== EventSource.CLOSED || turn.dataset.streamDone) return;
      if (detached()) {
        endDetached();
        return;
      }
      failRun("Lost the live connection to this run. If Hermes finished, the answer is in the session history.");
    };
  }

  // Which chat is on screen, as a number that changes whenever another chat
  // takes its place: "+ New chat" counts it up, and so does every swap that
  // brings in a new #chat-session-id (opening a past session, "/new", "Plan
  // with Hermes").
  var chatGeneration = 0;
  var chatSessionField = null;

  function currentChat() {
    var field = document.getElementById("chat-session-id");
    if (field !== chatSessionField) {
      chatSessionField = field;
      chatGeneration += 1;
    }
    return chatGeneration;
  }

  // The conversation a send from the chat on screen continues, as the send
  // names it to the server: its session id, or until the chat's first run
  // has one, that run (pending_job). A new chat with no run has no name.
  function chatConversation() {
    var field = document.getElementById("chat-session-id");
    if (!field) return "";
    return field.value || (field.dataset.pendingJob ? "job:" + field.dataset.pendingJob : "");
  }

  // The chat a send or Retry is posted from (see chatOfRequest), and the
  // past session picked last when it was (see dropEarlierSessionPick).
  function chatAtSend() {
    return { chat: currentChat(), conversation: chatConversation(), pick: sessionPick };
  }

  // Whether a send or Retry came from the chat on screen: it still is that
  // chat, or the user left it and opened its session again (the turn is in
  // that session). Two new chats are never the same conversation.
  function sentFromChatOnScreen(sentFrom) {
    if (sentFrom.chat === currentChat()) return true;
    return !!sentFrom.conversation && sentFrom.conversation === chatConversation();
  }

  // The session each chat had last while it was on screen, by its number: a
  // new chat's first run gives it one (markOpenSession).
  var sessionOfChat = {};

  // Whether the chat with this number is on screen again after its page was
  // left. One that never got a session can't be opened again: a new chat is
  // another one (its notes come along instead, see carryNotes).
  function isOpenAgain(chat) {
    return !!sessionOfChat[chat] && sessionOfChat[chat] === chatSessionId();
  }

  // An answer's HTML, parsed off the page.
  function parseAnswer(html) {
    var answer = document.createElement("template");
    answer.innerHTML = html || "";
    return answer.content;
  }

  // The runs the chat on screen shows: the turns it follows, and the turns
  // its history holds that the dashboard sent (their user message names the
  // job, data-job-id: chat_messages.html).
  function jobsShownInChat() {
    var msgs = chatMessages();
    if (!msgs) return [];
    var sent = Array.prototype.map.call(msgs.querySelectorAll("[data-job-id]"), function (message) {
      return message.dataset.jobId;
    });
    return Array.prototype.map.call(msgs.querySelectorAll("[data-stream-url]"), streamJobId).concat(sent);
  }

  // Whether the answer to a send or Retry goes into the chat on screen. Its
  // session, opened again before the answer came, shows the turns still
  // running in it and those that ran there since (chat_messages.html), which
  // may include the answer's run.
  function answerGoesOnScreen(sentFrom, detail) {
    if (sentFrom.chat === currentChat()) return true;
    if (!sentFromChatOnScreen(sentFrom)) return false;
    var shown = jobsShownInChat();
    return !Array.prototype.some.call(parseAnswer(detail.serverResponse).querySelectorAll("[data-stream-url]"), function (turn) {
      return shown.indexOf(streamJobId(turn)) >= 0;
    });
  }

  // What a chat reset swaps out of band (chat_session_reset.html): the chat
  // itself, not the page around it. A Daily Overview hand-off token belongs
  // to the chat it was handed to, like a project context.
  var CHAT_PART_IDS = ["chat-msgs", "chat-session-id", "chat-project-context", "chat-project-badge", "chat-daily-action"];

  // A send or Retry answered after the user left the chat it was sent from,
  // or after its session, opened again, already shows its run. None of it
  // may reach the chat on screen now: its turn would re-point that chat at
  // the run's session (or show the run twice), and a "/new" would reset it.
  // The run still ends in a new or updated session, so it is followed in the
  // background like a turn whose chat was closed, unless the chat on screen
  // shows it. The answer's updates outside the chat (the model card) are
  // still swapped in.
  function keepOutOfChat(detail, sentFrom) {
    var answer = parseAnswer(detail.serverResponse);
    var shown = jobsShownInChat();
    // What it brings to the chat: the user's message and the run's turn.
    var chatPart = Array.prototype.filter.call(answer.children, function (part) {
      return !part.hasAttribute("hx-swap-oob");
    }).map(function (part) { return part.outerHTML; }).join("");
    answer.querySelectorAll("[data-stream-url]").forEach(function (turn) {
      // Its session may have been reopened meanwhile, with the run on screen.
      var jobId = streamJobId(turn);
      if (shown.indexOf(jobId) >= 0 || liveRuns.some(function (run) { return run.jobId === jobId; })) return;
      keptOutAnswers.set(turn, { conversation: sentFrom.conversation, html: chatPart, at: Date.now() });
      streamInto(turn);
    });
    var outsideChat = Array.prototype.filter.call(answer.querySelectorAll("[hx-swap-oob]"), function (part) {
      return CHAT_PART_IDS.indexOf(part.id) < 0;
    });
    detail.serverResponse = outsideChat.map(function (part) { return part.outerHTML; }).join("");
    detail.shouldSwap = detail.shouldSwap && outsideChat.length > 0;
    // Swapped aside: the out-of-band parts still land, #chat-msgs is untouched.
    detail.target = document.createElement("div");
  }

  // The answers kept out of the chat, by the turn followed in the background:
  // the conversation they were sent in, what they bring to the chat, and when
  // they came.
  var keptOutAnswers = new WeakMap();

  // A send answered while its session, opened again, was still loading is
  // kept out of the chat, and that session's history, rendered before the
  // run existed, lands without it: the chat hid the run its next send waits
  // for (a 409 out of nowhere). Such a run's turn joins the history once it
  // lands, after it like a running turn the server shows, and is followed
  // there from now on.
  function attachKeptOutRuns(msgs) {
    var conversation = chatConversation();
    if (!conversation) return;
    var shown = jobsShownInChat();
    liveRuns.map(function (run) { return run.turn; }).concat(parkedTurns).forEach(function (turn) {
      var kept = keptOutAnswers.get(turn);
      if (!kept || kept.conversation !== conversation || shown.indexOf(streamJobId(turn)) >= 0) return;
      keptOutAnswers.delete(turn);
      var part = parseAnswer(kept.html);
      var attached = part.querySelector("[data-stream-url]");
      // Its timer counts from the answer, as a reopened turn's from its start.
      attached.dataset.elapsedMs = String(Date.now() - kept.at);
      Array.prototype.slice.call(part.children).forEach(function (node) {
        msgs.appendChild(node);
        window.htmx.process(node);
      });
      streamInto(attached);
    });
  }

  // Past sessions (the side list and the phone's "Past sessions" list): the
  // session picked last wins. Each row has its own hx-sync slot, so loads of
  // different sessions never cancel each other, and aborting them would log
  // console errors. A load is swapped in only while it is the last pick and
  // the chat on screen is still the one it was picked from: a load answering
  // after another pick, "+ New chat", "/new" or "Plan with Hermes" (each puts
  // another chat on screen, see currentChat), or after a message the chat
  // took (see dropEarlierSessionPick), would bring its transcript back, and
  // its #chat-session-id would send the next message into its session.
  // Picking again a session whose load is still in flight makes that load
  // the one that lands; its error card's Retry is a pick of the same session.
  var sessionPick = null;

  function isSessionLoad(target, path) {
    return !!target && target.id === "chat-msgs" && typeof path === "string" &&
      path.indexOf("/partials/chat/session/") === 0;
  }

  // The session a load of one asks for.
  function sessionOfLoad(path) {
    return decodeURIComponent(path.split("/").pop());
  }

  function rememberSessionPick(detail) {
    if (!detail || !isSessionLoad(detail.target, detail.path)) return;
    sessionPick = { path: detail.path, chat: currentChat() };
  }

  function isStaleSessionLoad(detail) {
    var path = detail.pathInfo && detail.pathInfo.requestPath;
    if (!isSessionLoad(detail.target, path)) return false;
    return !sessionPick || sessionPick.path !== path || sessionPick.chat !== currentChat();
  }

  // A send or Retry the chat on screen took moves that chat on: a session
  // picked before it was sent, still loading, would replace its turn and send
  // the next message into the picked session. Only a pick made since lands.
  function dropEarlierSessionPick(sentFrom) {
    if (sessionPick === sentFrom.pick) sessionPick = null;
  }

  // A session that failed to load shows its error card, whose Retry loads it
  // again. The chat it replaced has left the screen, so until then the chat
  // is a new one, as on "+ New chat": the next message must not go into the
  // session shown before, under an error about another one.
  function isFailedSessionLoad(detail) {
    var path = detail.pathInfo && detail.pathInfo.requestPath;
    return isSessionLoad(detail.target, path) && !!detail.xhr && detail.xhr.status >= 400;
  }

  // A session neither Hermes nor the dashboard knows (it was deleted, or the
  // chat remembered for coming back is gone) answers 404, and nothing is
  // swapped in: the chat on screen stays. It is not opened again next time,
  // unless the chat on screen continues it (a run Hermes hasn't stored yet),
  // and the lists are shown anew, without its row. Handled here, so htmx
  // doesn't log it as an error.
  function dropMissingSessionLoad(detail) {
    var path = detail.pathInfo && detail.pathInfo.requestPath;
    if (!isSessionLoad(detail.target, path) || !detail.xhr || detail.xhr.status !== 404) return false;
    detail.shouldSwap = false;
    detail.isError = false;
    var sessionId = sessionOfLoad(path);
    if (chatSessionId() !== sessionId) forgetOpenChat(sessionId);
    notifySessionsUpdated();
    return true;
  }

  // A session Hermes can't continue (Discord, cron) opens view only: its
  // transcript ends in a note carrying data-view-only (chat_messages.html),
  // and a send from it starts a new chat with none of that history.
  function viewOnlyNote() {
    var msgs = chatMessages();
    return msgs ? msgs.querySelector("[data-view-only]") : null;
  }

  // So once that send has started its turn, the old transcript leaves the
  // screen, as on "+ New chat": the chat shows what its new session holds,
  // not a turn that reads as a reply in the old conversation.
  function clearViewOnlyTranscript(detail) {
    if (!isChatFormRequest(detail) || detail.target !== chatMessages() || !viewOnlyNote()) return;
    if (!parseAnswer(detail.serverResponse).querySelector("[data-stream-url]")) return;
    chatMessages().innerHTML = "";
    hideNewResponseIndicator();
  }

  // The session the chat on screen continues ("" for a new or view-only one).
  function chatSessionId() {
    var field = document.getElementById("chat-session-id");
    return (field && field.value) || "";
  }

  // The session on screen: the one the chat continues, or a view-only one
  // it shows.
  function openSessionId() {
    var continued = chatSessionId();
    if (continued) return continued;
    var note = viewOnlyNote();
    return note ? note.dataset.viewOnly : "";
  }

  // Whether a Past sessions row shows the chat on screen: by its id, or by
  // the live tip of its compression chain, which is how Hermes lists a chat
  // the page holds by its first id (one started here, reopened, or linked).
  // The state poll says which rows those are (chat_rows, for the chat it
  // asked about).
  function isOpenRow(sessionId) {
    var open = openSessionId();
    if (!open || !sessionId) return false;
    if (sessionId === open) return true;
    var rows = sessionStates.chat === open && sessionStates.chat_rows;
    return Array.isArray(rows) && rows.indexOf(sessionId) >= 0;
  }

  // Its row is marked in both Past sessions lists. Every refresh renders the
  // lists anew, and opening a session, "+ New chat", "/new" or a new chat's
  // first run getting its session changes which one is on screen, so the mark
  // is put back after each of them, and after a state poll that found the
  // chat's row.
  function markOpenRows() {
    Array.prototype.forEach.call(document.querySelectorAll(".sess[data-session-id]"), function (row) {
      var isOpen = isOpenRow(row.dataset.sessionId);
      row.classList.toggle("is-open", isOpen);
      if (isOpen) row.setAttribute("aria-current", "true");
      else row.removeAttribute("aria-current");
    });
    roveAllSessions();
  }

  function markOpenSession() {
    markOpenRows();
    rememberOpenChat();
    sessionOfChat[currentChat()] = chatSessionId();
  }

  function startNewChat() {
    var msgs = chatMessages();
    if (msgs) msgs.innerHTML = "";
    leaveChat();
  }

  // Whatever the chat shows now, it is a new one: it continues no session
  // and carries no project context, and no Past sessions row is marked.
  function leaveChat() {
    chatGeneration += 1;
    var sessionInput = document.getElementById("chat-session-id");
    if (sessionInput) {
      sessionInput.value = "";
      delete sessionInput.dataset.pendingJob;
      delete sessionInput.dataset.seenAt;
    }
    clearProjectContext();
    // A Daily Overview hand-off's token stays for as long as the box holds a
    // text, which may be its prompt: /chat/send takes it with that prompt only.
    var dailyAction = document.getElementById("chat-daily-action");
    var box = chatInput();
    if (dailyAction && !(box && box.value.trim())) dailyAction.value = "";
    hideNewResponseIndicator();
    markOpenSession();
    // Files an /undo put back stay with the chat they are for
    // (chat_files.js): with no swap here, only this says it was left.
    if (window.HermesChatFiles && window.HermesChatFiles.render) window.HermesChatFiles.render();
  }

  // Hidden project context belongs to the chat it was opened for; it must not
  // be prepended to a fresh chat or to a past session opened from the list.
  function clearProjectContext() {
    var context = document.getElementById("chat-project-context");
    if (context) context.value = "";
    var badge = document.getElementById("chat-project-badge");
    if (badge) badge.hidden = true;
    forgetProjectInUrl();
  }

  // A session's load empties the project field and hides the badge out of
  // band (chat_messages.html): they were for the chat it takes the place of.
  // But the chat on screen loaded anew (after /undo or /retry, or a run that
  // outlived the dashboard's view of it) is still the chat they are for: it
  // keeps them, and with them ?project= (see htmx:afterSwap).
  var PROJECT_PART_IDS = ["chat-project-context", "chat-project-badge"];
  var sameChatLands = false;

  document.body.addEventListener("htmx:beforeSwap", function (e) {
    var detail = e.detail || {};
    var path = detail.pathInfo && detail.pathInfo.requestPath;
    sameChatLands = isSessionLoad(detail.target, path) && sessionOfLoad(path) === chatSessionId();
  });

  document.body.addEventListener("htmx:oobBeforeSwap", function (e) {
    if (sameChatLands && PROJECT_PART_IDS.indexOf(e.target.id) >= 0) e.detail.shouldSwap = false;
  });

  // /hermes?project=<slug> is what loads the context. Once the chat has
  // dropped it, drop the parameter too, or a reload brings the context back.
  function forgetProjectInUrl() {
    forgetUrlParams(["project"]);
  }

  // What a page opened to send something carries (?prefill=: "Ask Hermes to
  // fix", "Chat about this project", a Daily Overview "Do it"). A send uses
  // it up: left in the address, a reload or Back filled the same prompt in
  // again, one Enter from running it twice.
  var ONE_SHOT_PARAMS = ["prefill", "autosend", "auto", "source", "daily_action", "sig"];

  // The address keeps its history entry (htmx's state on it included).
  function forgetUrlParams(names) {
    var params = new URLSearchParams(location.search);
    if (!names.some(function (name) { return params.has(name); })) return;
    names.forEach(function (name) { params.delete(name); });
    var query = params.toString();
    history.replaceState(history.state, "", location.pathname + (query ? "?" + query : "") + location.hash);
  }

  // Deleting the project whose context the chat carries (from its row in
  // Projects (Full) on this page) drops the context too, or every later send
  // would still carry the deleted project. The delete answers 200 with the
  // refreshed list, also when the project was already gone. A refused one
  // answers 200 too, but puts the project back in its dialog (HX-Retarget):
  // the chat's own, changed since, or another one made under its slug after
  // the chat's was deleted elsewhere. X-Project-Deleted-At tells them apart:
  // the chat's was there when this page read it (#chat-project-seen).
  document.body.addEventListener("htmx:afterRequest", function (e) {
    var detail = e.detail || {};
    var config = detail.requestConfig;
    var slug = new URLSearchParams(location.search).get("project");
    if (!slug || !detail.successful || !config || config.verb !== "post") return;
    if (config.path !== "/actions/projects/" + slug + "/delete") return;
    if (!detail.xhr || !detail.xhr.getResponseHeader("HX-Retarget")) {
      clearProjectContext();
      return;
    }
    var seen = document.getElementById("chat-project-seen");
    var deletedAt = parseFloat(detail.xhr.getResponseHeader("X-Project-Deleted-At"));
    if (seen && deletedAt > parseFloat(seen.value)) clearProjectContext();
  });

  window.startNewChat = startNewChat;

  // A starter prompt of an empty chat (hermes.html #chat-empty): it goes into
  // the message box, to be changed or sent. Nothing is sent by the press.
  // What the box held (a first message, a ?prefill= being read or edited) is
  // kept whole in a note under it, as Put it back keeps a draft
  // (showUnsentNote), unless it was blank or a starter's own text: its
  // button still offers that. While a send is in flight the box may still
  // hold its text, which the send keeps itself if it fails (the chat form's
  // htmx:afterRequest): a note would be a second copy, or a copy of a
  // message that went in. So until it is answered (its answer fills the
  // chat, and the starters go), a press leaves a box with text in it alone.
  document.addEventListener("click", function (event) {
    var starter = event.target && event.target.closest ? event.target.closest("[data-chat-starter]") : null;
    if (!starter) return;
    var input = document.querySelector("form.chat-input [name=text]");
    if (!input) return;
    var draft = input.value;
    var form = input.closest("form.chat-input");
    if (!BLANK_TEXT.test(draft) && form && form.classList.contains("htmx-request")) return;
    fillChatInput(input, starter.textContent.trim());
    if (!BLANK_TEXT.test(draft) && !isStarterText(draft)) keepDraft(draft);
    input.focus();
  });

  // Whether *text* is what a starter's press puts in the box.
  function isStarterText(text) {
    return Array.prototype.some.call(document.querySelectorAll("[data-chat-starter]"), function (starter) {
      return starter.textContent.trim() === text;
    });
  }

  function parseSlashCommandCatalogNode(node) {
    try {
      if (!node) return [];
      var catalog = JSON.parse(node.textContent || "");
      return Array.isArray(catalog) ? catalog : [];
    } catch (_err) {
      return [];
    }
  }

  function readSlashCommandCatalog(doc) {
    var node = doc && doc.getElementById ? doc.getElementById("chat-command-catalog") : null;
    return parseSlashCommandCatalogNode(node);
  }

  function commandAliases(command) {
    return Array.isArray(command && command.aliases) ? command.aliases : [];
  }

  function findSlashCommand(token, catalog) {
    var wanted = String(token || "").toLowerCase();
    return (Array.isArray(catalog) ? catalog : []).find(function (command) {
      if (String(command.command || "").toLowerCase() === wanted) return true;
      return commandAliases(command).some(function (alias) {
        return String(alias || "").toLowerCase() === wanted;
      });
    }) || null;
  }

  function argumentDependenciesMet(argument, values) {
    // An argument is ruled out once any argument it excludes has a value
    // (e.g. `/model --refresh` takes no model ID).
    var excludes = Array.isArray(argument && argument.excludes) ? argument.excludes : [];
    var excluded = excludes.some(function (name) {
      return values[name] != null && String(values[name]) !== "";
    });
    if (excluded) return false;
    var dependencies = Array.isArray(argument && argument.depends_on) ? argument.depends_on : [];
    if (!dependencies.length) return true;
    return dependencies.some(function (dependency) {
      if (!Array.isArray(dependency) || dependency.length < 2) return false;
      var actual = values[dependency[0]];
      if (String(dependency[1]) === "*") {
        return actual != null && String(actual) !== "";
      }
      return String(actual) === String(dependency[1]);
    });
  }

  function isUsableFlag(argument, values, usedFlags) {
    return !!argument && argument.kind === "flag" && usedFlags.indexOf(argument.name) < 0 &&
      argumentDependenciesMet(argument, values);
  }

  // Arguments that take any text, an option-looking "--word" included.
  var FREE_TEXT_KINDS = ["text", "path", "remainder"];
  // Stands in for the argument of an "Invalid option" row.
  var OPTION_ARGUMENT = { name: "option" };
  // Stands in for the argument of a value no argument is left to take.
  var EXTRA_ARGUMENT = { name: "argument" };

  function takesFreeText(argument) {
    return !!argument && FREE_TEXT_KINDS.indexOf(argument.kind) >= 0;
  }

  function usableOptions(argumentsList, values, usedFlags) {
    return argumentsList.filter(function (argument) {
      return isUsableFlag(argument, values, usedFlags);
    }).map(function (argument) { return String(argument.value || ""); });
  }

  // Why an option-looking *token* can't be used where it was typed, e.g.
  // "/model --global" before a model ID. A partial token is matched against
  // the start of each option.
  function optionError(token, argumentsList, values, usedFlags, partial) {
    var flags = argumentsList.filter(function (argument) { return argument && argument.kind === "flag"; });
    var flag = flags.find(function (argument) {
      var flagValue = String(argument.value || "");
      return partial ? flagValue.indexOf(token) === 0 : flagValue === token;
    });
    if (!flag) {
      var usable = usableOptions(argumentsList, values, usedFlags);
      return "Unknown option." + (usable.length ? " Options here: " + usable.join(", ") + "." : "");
    }
    var option = String(flag.value || "");
    if (usedFlags.indexOf(flag.name) >= 0) return option + " is already set.";
    var excludes = Array.isArray(flag.excludes) ? flag.excludes : [];
    var blocker = excludes.find(function (name) {
      return values[name] != null && String(values[name]) !== "";
    });
    if (blocker) return option + " can't be used with " + blocker + ".";
    var needs = (Array.isArray(flag.depends_on) ? flag.depends_on : []).map(function (dependency) {
      return String(dependency[1]) === "*" ? "a " + dependency[0] : dependency[0] + " " + dependency[1];
    });
    return needs.length ? option + " only works after " + needs.join(" or ") + "." : option + " can't be used here.";
  }

  // Why a value can't follow when no argument is left to take it: one is
  // ruled out by an option ("/model --refresh gpt-5.5"), or the rest are set
  // ("/insights 7 8", "/commands 2 3").
  function extraValueError(argumentsList, values, usedFlags) {
    var reason = "";
    argumentsList.some(function (argument) {
      if (!argument || argument.kind === "flag" || values[argument.name] != null) return false;
      var blocker = (Array.isArray(argument.excludes) ? argument.excludes : []).find(function (name) {
        return values[name] != null && String(values[name]) !== "";
      });
      if (!blocker) return false;
      var option = argumentsList.find(function (other) { return other && other.name === blocker; });
      reason = argument.name + " can't be used with " +
        (option && option.kind === "flag" ? String(option.value || blocker) : blocker) + ".";
      return true;
    });
    if (reason) return reason;
    var usable = usableOptions(argumentsList, values, usedFlags);
    return "Too many arguments." + (usable.length ? " Options here: " + usable.join(", ") + "." : "");
  }

  // Why the word being typed (*token*) can't follow when no argument is left
  // to take it, or "" while it may still become an option the command takes
  // ("/insights 7 -"). A command that lists no arguments ignores trailing
  // text ("/status now"), as the server does.
  function extraTokenError(token, argumentsList, values, usedFlags) {
    var opensOption = !!token && argumentsList.some(function (argument) {
      return isUsableFlag(argument, values, usedFlags) && String(argument.value || "").indexOf(token) === 0;
    });
    if (opensOption) return "";
    if (token.indexOf("--") === 0) return optionError(token, argumentsList, values, usedFlags, true);
    return argumentsList.length ? extraValueError(argumentsList, values, usedFlags) : "";
  }

  // Python's whitespace (str.isspace()). The server strips the message and
  // splits off the command, and most commands' arguments, on exactly these.
  // JS's \s differs: it lacks \x1c-\x1f and \x85 and has U+FEFF, so
  // "\x1f/model x" set the model with the menu closed, and "\uFEFF/model x"
  // went to Hermes as a prompt with the /model menu open.
  var PY_SPACE = "\\t\\n\\x0b\\x0c\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
  var PY_SPACE_CHAR = new RegExp("^[" + PY_SPACE + "]$");
  var PY_LEADING_SPACE = new RegExp("^[" + PY_SPACE + "]*");
  var PY_TRAILING_SPACE = new RegExp("[" + PY_SPACE + "]*$");
  var PY_COMMAND = new RegExp("^/[^" + PY_SPACE + "]*");
  var PY_SPACE_RUN = new RegExp("[" + PY_SPACE + "]+");
  // shlex.split's whitespace: all that separates shell-quoted arguments.
  var SHELL_SPACE = " \t\r\n";

  function isPythonSpace(character) {
    return !!character && PY_SPACE_CHAR.test(character);
  }

  function leadingPythonSpace(text) {
    return text.match(PY_LEADING_SPACE)[0];
  }

  function stripPythonSpace(text) {
    return text.replace(PY_LEADING_SPACE, "").replace(PY_TRAILING_SPACE, "");
  }

  // The words of a command's argument text, with their offsets in it, read
  // the way the server reads them: split on Python's whitespace (str.split),
  // or, for a command whose arguments it reads with shlex.split
  // (shell_quoting), split on shlex's whitespace with quotes grouping a word
  // and dropped: '--source "cli"' is --source, cli. The words shlex rejects,
  // an unclosed quote or a trailing backslash, carry an error.
  function argumentWords(text, shellQuoting) {
    var words = [];
    if (!shellQuoting) {
      var matcher = new RegExp("[^" + PY_SPACE + "]+", "g");
      var match;
      while ((match = matcher.exec(text))) {
        words.push({ text: match[0], start: match.index, end: matcher.lastIndex });
      }
      return words;
    }
    // shlex gets the text the server stripped.
    var index = leadingPythonSpace(text).length;
    var end = Math.max(index, text.length - text.match(PY_TRAILING_SPACE)[0].length);
    while (index < end) {
      if (SHELL_SPACE.indexOf(text.charAt(index)) >= 0) {
        index += 1;
        continue;
      }
      var word = { text: "", start: index, end: end };
      var quote = "";
      for (; index < end; index += 1) {
        var character = text.charAt(index);
        if (!quote && SHELL_SPACE.indexOf(character) >= 0) break;
        if (quote ? character === quote : character === '"' || character === "'") {
          quote = quote ? "" : character;
        } else if (character === "\\" && quote !== "'") {
          var escaped = text.charAt(index + 1);
          if (index + 1 >= end) {
            word.error = "Add a character after the backslash, or remove it.";
          } else if (quote && escaped !== '"' && escaped !== "\\") {
            // In double quotes only \" and \\ are escapes.
            word.text += character;
          } else {
            word.text += escaped;
            index += 1;
          }
        } else {
          word.text += character;
        }
      }
      if (quote) word.error = "Close the quote.";
      word.end = index;
      words.push(word);
    }
    return words;
  }

  function nextPositionalArgument(argumentsList, startIndex, values) {
    for (var index = startIndex; index < argumentsList.length; index += 1) {
      var argument = argumentsList[index];
      if (!argument || argument.kind === "flag") continue;
      if (argumentDependenciesMet(argument, values)) {
        return { argument: argument, index: index };
      }
    }
    return null;
  }

  function hasLaterRequiredPositional(state, argumentsList) {
    var values = state && state.values || {};
    var startIndex = state && Number.isFinite(state.argumentIndex) ? state.argumentIndex + 1 : 0;
    for (var index = startIndex; index < argumentsList.length; index += 1) {
      var argument = argumentsList[index];
      if (!argument || argument.kind === "flag" || argument.optional) continue;
      if (argumentDependenciesMet(argument, values)) return true;
    }
    return false;
  }

  function slashArgumentState(value, rawCommand, command, commandStart) {
    var argumentsList = Array.isArray(command.arguments) ? command.arguments : [];
    var commandEnd = commandStart + rawCommand.length;
    var separatorLength = isPythonSpace(value.charAt(commandEnd)) ? 1 : 0;
    var argumentStart = commandEnd + separatorLength;
    var argumentText = value.slice(argumentStart);
    var trailingSpace = isPythonSpace(argumentText.charAt(argumentText.length - 1));
    var lexemes = argumentWords(argumentText, command.shell_quoting === true);

    var currentLexeme = !trailingSpace && lexemes.length ? lexemes[lexemes.length - 1] : null;
    var completed = currentLexeme ? lexemes.slice(0, -1) : lexemes.slice();
    // The word being typed: its value (unquoted), and the text it was typed as.
    var currentToken = currentLexeme ? currentLexeme.text : "";
    var currentText = currentLexeme ? argumentText.slice(currentLexeme.start, currentLexeme.end) : "";
    var replaceStart = currentLexeme ? argumentStart + currentLexeme.start : value.length;
    var values = {};
    var usedFlags = [];
    var positionalIndex = 0;
    var waitingFlag = null;

    function invalidAt(argument, argumentIndex, lexeme, invalidReason) {
      return {
        phase: "invalid",
        value: value,
        raw: rawCommand,
        command: command,
        argument: argument,
        argumentIndex: argumentIndex,
        currentToken: "",
        replaceStart: argumentStart + lexeme.start,
        replaceEnd: argumentStart + lexeme.end,
        values: values,
        usedFlags: usedFlags,
        flagValue: false,
        invalidReason: invalidReason
      };
    }

    // The argument a word was to fill, or a stand-in when none is left.
    function invalidWord(lexeme, slot, invalidReason) {
      var standIn = lexeme.text.indexOf("--") === 0 ? OPTION_ARGUMENT : EXTRA_ARGUMENT;
      return invalidAt(slot ? slot.argument : standIn, slot ? slot.index : argumentsList.length, lexeme, invalidReason);
    }

    for (var tokenIndex = 0; tokenIndex < completed.length; tokenIndex += 1) {
      var lexeme = completed[tokenIndex];
      if (lexeme.error) {
        // An unclosed quote: only the last word can have one.
        return invalidWord(lexeme, waitingFlag || nextPositionalArgument(argumentsList, positionalIndex, values),
          lexeme.error);
      }
      if (waitingFlag) {
        // "/insights --source my.bot " must not offer Done for a value the
        // server rejects.
        var flagError = argumentValueError(waitingFlag.argument, lexeme.text);
        if (flagError) return invalidAt(waitingFlag.argument, waitingFlag.index, lexeme, flagError);
        values[waitingFlag.argument.name] = lexeme.text;
        waitingFlag = null;
        continue;
      }

      var flagIndex = -1;
      for (var candidateIndex = 0; candidateIndex < argumentsList.length; candidateIndex += 1) {
        var candidate = argumentsList[candidateIndex];
        if (isUsableFlag(candidate, values, usedFlags) && String(candidate.value || "") === lexeme.text) {
          flagIndex = candidateIndex;
          break;
        }
      }
      if (flagIndex >= 0) {
        var flag = argumentsList[flagIndex];
        usedFlags.push(flag.name);
        if (Array.isArray(flag.choices) && flag.choices.length) {
          waitingFlag = { argument: flag, index: flagIndex };
        } else {
          values[flag.name] = true;
        }
        continue;
      }

      var positional = nextPositionalArgument(argumentsList, positionalIndex, values);
      // An option the command can't take here ("/model --global" before a
      // model ID, "--refresh" after one, an unknown "--session") is not a
      // value either, unless the argument takes free text.
      if (lexeme.text.indexOf("--") === 0 && !takesFreeText(positional && positional.argument)) {
        return invalidAt(
          OPTION_ARGUMENT,
          positional ? positional.index : argumentsList.length,
          lexeme,
          optionError(lexeme.text, argumentsList, values, usedFlags, false)
        );
      }
      if (!positional) {
        // A command that lists no arguments ignores trailing text, as the
        // server does; one that lists them takes no more than those.
        if (!argumentsList.length) continue;
        return invalidWord(lexeme, null, extraValueError(argumentsList, values, usedFlags));
      }
      if (positional.argument.kind === "remainder") {
        return {
          phase: positional.argument.optional ? "optional" : "argument",
          value: value,
          raw: rawCommand,
          command: command,
          argument: positional.argument,
          argumentIndex: positional.index,
          currentToken: argumentText.slice(lexeme.start),
          replaceStart: argumentStart + lexeme.start,
          replaceEnd: value.length,
          values: values,
          usedFlags: usedFlags,
          flagValue: false
        };
      }
      values[positional.argument.name] = lexeme.text;

      // Validate completed positional values so trailing whitespace cannot
      // bypass schema checks (e.g. /num nope<space>).
      var invalidReason = argumentValueError(positional.argument, lexeme.text);
      if (invalidReason) return invalidAt(positional.argument, positional.index, lexeme, invalidReason);

      positionalIndex = positional.index + 1;
    }

    var next = waitingFlag ? null : nextPositionalArgument(argumentsList, positionalIndex, values);
    if (currentLexeme) {
      // The word being typed must fit as well: "/model --refresh --global"
      // and "/insights 7 8" are no more sendable than with a space after
      // them. Nor is an unclosed quote, or a quoted "" its argument can't take.
      var slot = waitingFlag || next;
      var currentError = currentLexeme.error || (slot ?
        (currentToken ? "" : argumentValueError(slot.argument, "")) :
        extraTokenError(currentToken, argumentsList, values, usedFlags));
      if (currentError) return invalidWord(currentLexeme, slot, currentError);
    }

    if (waitingFlag) {
      return {
        phase: "argument",
        value: value,
        raw: rawCommand,
        command: command,
        argument: waitingFlag.argument,
        argumentIndex: waitingFlag.index,
        currentToken: currentToken,
        currentText: currentText,
        replaceStart: replaceStart,
        replaceEnd: value.length,
        values: values,
        usedFlags: usedFlags,
        flagValue: true
      };
    }

    if (next && next.argument.kind === "remainder") {
      var remainderStart = currentLexeme ? currentLexeme.start : argumentText.length;
      currentToken = currentText = argumentText.slice(remainderStart);
      replaceStart = argumentStart + remainderStart;
    }

    var hasAvailableFlags = argumentsList.some(function (argument) {
      return isUsableFlag(argument, values, usedFlags);
    });
    var phase = next ? (next.argument.optional ? "optional" : "argument") :
      (hasAvailableFlags ? "optional" : "complete");

    return {
      phase: phase,
      value: value,
      raw: rawCommand,
      command: command,
      argument: next ? next.argument : null,
      argumentIndex: next ? next.index : argumentsList.length,
      currentToken: currentToken,
      currentText: currentText,
      replaceStart: replaceStart,
      replaceEnd: value.length,
      values: values,
      usedFlags: usedFlags,
      flagValue: false
    };
  }

  function parseSlashCommandState(value, catalog) {
    if (typeof value !== "string") return null;
    // The server strips the message before its slash check, so "  /model x"
    // runs /model: read it the same way. Positions stay offsets into *value*.
    var commandStart = leadingPythonSpace(value).length;
    var text = value.slice(commandStart);
    if (!text || text.charAt(0) !== "/" || text.indexOf("//") === 0) {
      return null;
    }
    var match = text.match(PY_COMMAND);
    if (!match) return null;
    var rawCommand = match[0];
    var command = findSlashCommand(rawCommand, catalog);
    if (rawCommand.slice(1).indexOf("/") >= 0 && !command) return null;
    if (text.length === rawCommand.length) {
      return {
        phase: "command",
        value: value,
        raw: rawCommand,
        query: rawCommand.slice(1).toLowerCase(),
        command: command
      };
    }
    if (!command || !isPythonSpace(text.charAt(rawCommand.length))) return null;
    return slashArgumentState(value, rawCommand, command, commandStart);
  }

  function choiceDetails(choice) {
    if (choice && typeof choice === "object") {
      return {
        value: String(choice.value == null ? "" : choice.value),
        label: String(choice.label == null ? choice.value : choice.label),
        description: String(choice.description || ""),
        isCurrent: !!choice.is_current
      };
    }
    return { value: String(choice == null ? "" : choice), label: String(choice), description: "", isCurrent: false };
  }

  function baseArgumentSuggestion(state, argument, details) {
    var suggestion = {
      type: details.type,
      value: details.value,
      label: details.label,
      description: details.description || "",
      argumentName: argument.name,
      argumentIndex: state.argumentIndex,
      replaceStart: state.replaceStart,
      replaceEnd: state.replaceEnd,
      submit: false
    };
    if (details.isCurrent) suggestion.isCurrent = true;
    // An argument without a default must not mark the empty skip/keep-typing rows.
    var defaultValue = String(argument.default == null ? "" : argument.default);
    if (defaultValue && defaultValue === String(details.value)) suggestion.isDefault = true;
    return suggestion;
  }

  function optionalSkipSuggestion(state, argument) {
    var argumentsList = Array.isArray(state.command && state.command.arguments) ? state.command.arguments : [];
    var advances = hasLaterRequiredPositional(state, argumentsList);
    var suggestion = baseArgumentSuggestion(state, argument, {
      type: "skip",
      value: advances ? '\"\"' : "",
      label: "Skip " + argument.name,
      description: advances ? "Skip this optional argument and continue" : "Optional argument"
    });
    if (advances) {
      suggestion.addTrailingSpace = true;
      suggestion.advances = true;
    }
    return suggestion;
  }

  function invalidArgumentSuggestion(state, argument, description) {
    var token = String(state.currentToken || "");
    var suggestion = baseArgumentSuggestion(state, argument, {
      type: "invalid",
      value: token,
      label: "Invalid " + String(argument.name || "value"),
      description: description
    });
    suggestion.blocksSubmission = true;
    suggestion.keepOpen = true;
    suggestion.executable = false;
    return suggestion;
  }

  function integerValidationGuidance(argument, token) {
    var validation = argument.validation || {};
    if (!/^-?\d+$/.test(token)) return "Enter a whole integer.";
    var number = Number(token);
    if (validation.min != null && number < Number(validation.min)) {
      return "Enter a value of at least " + String(validation.min) + ".";
    }
    if (validation.max != null && number > Number(validation.max)) {
      return "Enter a value of at most " + String(validation.max) + ".";
    }
    return "Enter a valid integer.";
  }

  // validation.pattern mirrors a server-side rule for the value's form (the
  // /insights --source slug); validation.message says what it accepts.
  function patternError(argument, value) {
    var validation = argument.validation || {};
    if (!validation.pattern) return null;
    var pattern;
    try {
      pattern = new RegExp("^(?:" + String(validation.pattern) + ")$");
    } catch (_err) {
      return null;
    }
    return pattern.test(value) ? null : String(validation.message || "Enter a valid value.");
  }

  function argumentValueError(argument, value) {
    if (!argument || value == null) return null;
    var v = String(value);
    // The skip placeholder for an optional argument. A quoted "" is a real
    // empty value to a command that reads its arguments with shlex.
    if (v === '""') return null;
    var formError = patternError(argument, v);
    if (formError) return formError;
    if (argument.kind === "integer") {
      var validation = argument.validation || {};
      if (!/^-?\d+$/.test(v)) return "Enter a whole integer.";
      var number = Number(v);
      if (validation.min != null && number < Number(validation.min)) {
        return "Enter a value of at least " + String(validation.min) + ".";
      }
      if (validation.max != null && number > Number(validation.max)) {
        return "Enter a value of at most " + String(validation.max) + ".";
      }
    }
    // An integer that takes no custom value is one of its listed numbers as
    // written: "/commands 01" is page 1 to Number(), but the server takes only
    // the page numbers it lists ("Invalid /commands page").
    if ((argument.kind === "choice" || argument.kind === "integer") && !argument.allow_custom) {
      var choices = Array.isArray(argument.choices) ? argument.choices : [];
      if (choices.length && !choices.some(function (c) {
        return String(c.value || c) === v;
      })) {
        var allowed = choices.map(function (c) { return String(c.value || c); });
        return "Choose one of: " + allowed.join(", ") + ".";
      }
    }
    return null;
  }

  function valueSuggestions(state, argument, type) {
    var token = String(state.currentToken || "");
    // Check a typed number before matching presets: "/insights 0" must say
    // why 0 is invalid, not complete to the "30 days" preset that contains it.
    var integerError = type === "integer" && token ? argumentValueError(argument, token) : null;
    if (integerError) return [invalidArgumentSuggestion(state, argument, integerError)];

    var query = token.toLowerCase();
    // Choices that start with the token come first, then those whose label
    // only contains it: "--source i" completes to imessage, not cli.
    var prefixMatches = [];
    var labelMatches = [];
    var choices = Array.isArray(argument.choices) ? argument.choices : [];
    choices.forEach(function (rawChoice) {
      var choice = choiceDetails(rawChoice);
      var label = choice.label.toLowerCase();
      var isPrefix = !query || choice.value.toLowerCase().indexOf(query) === 0 || label.indexOf(query) === 0;
      if (!isPrefix && label.indexOf(query) < 0) return;
      (isPrefix ? prefixMatches : labelMatches).push(baseArgumentSuggestion(state, argument, {
        type: type,
        value: choice.value,
        label: choice.label,
        description: choice.description,
        isCurrent: choice.isCurrent
      }));
    });
    var suggestions = prefixMatches.concat(labelMatches);

    var isKnown = choices.some(function (rawChoice) {
      return choiceDetails(rawChoice).value === token;
    });
    var customError = null;
    if (type === "integer" && /^-?\d+$/.test(token) && !isKnown) {
      suggestions.push(baseArgumentSuggestion(state, argument, {
        type: "integer", value: token, label: token, description: "Custom value"
      }));
    } else if (type !== "integer" && argument.allow_custom && token && !isKnown) {
      // A custom value the server would reject is not offered ("--source my.bot").
      customError = patternError(argument, token);
      if (!customError) {
        suggestions.push(baseArgumentSuggestion(state, argument, {
          type: "custom", value: token, label: token, description: "Use custom value"
        }));
      }
    }

    // A valid value typed in full (an exact listed choice or a valid integer)
    // outranks longer presets that merely start with it, so Enter keeps
    // "/insights 1" instead of swapping in 14. The custom row always echoes
    // the token, so it stays below the listed choices: "/model gpt" + Tab
    // completes to the listed id instead of sending the partial "gpt".
    var exactIndex = token ? suggestions.findIndex(function (suggestion) {
      return suggestion.type !== "custom" && suggestion.value === token;
    }) : -1;
    if (exactIndex > 0) suggestions.unshift(suggestions.splice(exactIndex, 1)[0]);

    // A row for the value as typed keeps how it was typed ('--source "cli"'
    // stays quoted), so Enter sends the text instead of rewriting it.
    var typed = String(state.currentText == null ? token : state.currentText);
    if (token && typed !== token) {
      suggestions.forEach(function (suggestion) {
        if (suggestion.value === token) suggestion.value = typed;
      });
    }

    if (token && !suggestions.length) {
      var invalidDescription;
      if (type === "integer") {
        invalidDescription = integerValidationGuidance(argument, token);
      } else if (customError) {
        invalidDescription = customError;
      } else {
        var allowedValues = choices.map(function (rawChoice) {
          return choiceDetails(rawChoice).value;
        });
        invalidDescription = allowedValues.length ?
          "Choose one of: " + allowedValues.join(", ") + "." :
          "Enter a valid value.";
      }
      suggestions.push(invalidArgumentSuggestion(state, argument, invalidDescription));
    }

    // A flag's value can't be skipped once the flag is typed: "Skip source"
    // sent a bare "/insights --source".
    if (argument.optional && !token && !state.flagValue) {
      suggestions.push(optionalSkipSuggestion(state, argument));
    }
    return suggestions;
  }

  function availableFlagSuggestions(state, argumentsList) {
    var query = String(state.currentToken || "").toLowerCase();
    var usedFlags = Array.isArray(state.usedFlags) ? state.usedFlags : [];
    return argumentsList.filter(function (argument) {
      if (!isUsableFlag(argument, state.values || {}, usedFlags)) return false;
      return !query || String(argument.value || "").toLowerCase().indexOf(query) === 0;
    }).map(function (argument, index) {
      return {
        type: "flag",
        value: String(argument.value || ""),
        label: String(argument.value || argument.name),
        description: String(argument.description || ""),
        argumentName: argument.name,
        argumentIndex: index,
        replaceStart: state.replaceStart,
        replaceEnd: state.replaceEnd,
        addTrailingSpace: Array.isArray(argument.choices) && argument.choices.length > 0,
        submit: false
      };
    });
  }

  // The server takes any value of some arguments but can't vouch for one that
  // isn't listed: "/model gpt5" writes a typo as the global model. Such an
  // argument carries unlisted_warning, returned here while the text holds an
  // unlisted value for it (completed, or being typed).
  function unlistedValueWarning(state) {
    var argumentsList = Array.isArray(state && state.command && state.command.arguments) ?
      state.command.arguments : [];
    var values = state && state.values || {};
    var token = String(state && state.currentToken || "");
    var warning = "";
    argumentsList.some(function (argument) {
      if (!argument || !argument.unlisted_warning) return false;
      var value = values[argument.name];
      // An option being typed ("/model --refresh") is not a value.
      if (value == null && state.argument === argument && token.indexOf("--") !== 0) value = token;
      if (value == null || value === true || value === "" || value === '""') return false;
      var listed = (Array.isArray(argument.choices) ? argument.choices : []).some(function (rawChoice) {
        return choiceDetails(rawChoice).value === String(value);
      });
      if (!listed) warning = String(argument.unlisted_warning);
      return !listed;
    });
    return warning;
  }

  function completionSuggestion(state, description) {
    var unavailable = state.command && state.command.executable === false;
    var warning = unavailable ? "" : unlistedValueWarning(state);
    var suggestion = {
      type: unavailable ? "unavailable" : "done",
      value: "",
      label: unavailable ? "Unavailable here" : (warning ? "Send anyway" : "Done"),
      description: unavailable ? String(state.command.availability_note || "Command unavailable here") :
        (warning || description),
      availability: unavailable ? String(state.command.availability || "unavailable") : "",
      availabilityNote: unavailable ? String(state.command.availability_note || "") : "",
      executable: !unavailable,
      replaceStart: state.replaceStart,
      replaceEnd: state.replaceEnd,
      submit: false
    };
    // Enter or Send moves to this row before an unlisted value is sent.
    if (warning) suggestion.confirmsUnlisted = true;
    return suggestion;
  }

  // The first word of the arguments when it makes the text a form web chat
  // answers itself rather than send (the catalog's unsupported_subcommands,
  // e.g. "/queue list"), read as the server does (unsupported_subcommand):
  // as Hermes reads /queue, the word is that form only when nothing follows,
  // or a number does for a form that takes one (unsupported_numbered_
  // subcommands). "/queue clear the build cache" is a prompt.
  function unsupportedSubcommand(state) {
    var forms = Array.isArray(state.command && state.command.unsupported_subcommands) ?
      state.command.unsupported_subcommands : [];
    if (!forms.length) return "";
    var numbered = Array.isArray(state.command.unsupported_numbered_subcommands) ?
      state.command.unsupported_numbered_subcommands : [];
    var words = stripPythonSpace(String(state.value || "")).split(PY_SPACE_RUN);
    var word = String(words[1] || "").toLowerCase();
    if (forms.indexOf(word) < 0) return "";
    if (words.length < 3) return word;
    return numbered.indexOf(word) >= 0 && /^[0-9]+$/.test(words[2]) ? word : "";
  }

  function unsupportedSubcommandSuggestion(state, subcommand) {
    return {
      type: "unavailable",
      value: "",
      label: "Unavailable here",
      description: String(state.command.command || "") + " " + subcommand + " isn't supported in web chat.",
      availability: "unsupported",
      availabilityNote: String(state.command.unsupported_subcommand_note || ""),
      executable: false,
      replaceStart: state.replaceStart,
      replaceEnd: state.replaceEnd,
      submit: false
    };
  }

  // Among equal matches, the order /commands lists commands in (the server's
  // _LISTING_ORDER): the ones web chat runs, then the guidance-only ones it
  // answers with what to use instead, then the ones it can't run. So "/st"
  // highlights /steer, not gateway-only /start, and "/u" /usage, not /undo.
  // A command that stops the run in progress (/stop: the catalog's
  // interrupts) comes after the ones that run here, so a prefix never
  // highlights it over them ("/st" is /steer): taken by mistake, and the
  // rest of a steer typed after it, it would stop the run.
  function slashCommandListingOrder(command) {
    if (command.executable === false) return 2;
    return command.availability === "guidance" || command.interrupts === true ? 1 : 0;
  }

  function buildSlashCommandSuggestions(state, catalog) {
    if (!state) return [];
    if (state.phase === "command") {
      var query = String(state.query || "").toLowerCase();
      return (Array.isArray(catalog) ? catalog : []).map(function (command, order) {
        var name = String(command.command || "").replace(/^\//, "").toLowerCase();
        var aliases = commandAliases(command).map(function (alias) {
          return String(alias || "").replace(/^\//, "");
        });
        var aliasExact = name === query ? "" : aliases.find(function (alias) {
          return alias.toLowerCase() === query;
        }) || "";
        var aliasPrefix = aliases.some(function (alias) {
          return alias.toLowerCase().indexOf(query) === 0;
        });
        // Exact command/alias matches must outrank prefix and fuzzy matches so
        // accepting the top suggestion never swaps in a different command
        // (previously "/model" + Tab selected "/moa" via a description match).
        var rank = 3;
        if (name === query || aliasExact) rank = 0;
        else if (name.indexOf(query) === 0) rank = 1;
        else if (aliasPrefix) rank = 2;
        var matches = !query || rank < 3 ||
          String(command.description || "").toLowerCase().indexOf(query) >= 0 ||
          String(command.category || "").toLowerCase().indexOf(query) >= 0;
        return {
          command: command, order: order, rank: rank, listing: slashCommandListingOrder(command),
          matches: matches, alias: aliasExact
        };
      }).filter(function (item) {
        return item.matches;
      }).sort(function (a, b) {
        return (a.rank - b.rank) || (a.listing - b.listing) || (a.order - b.order);
      }).map(function (item) {
        var command = item.command;
        var suggestion = {
          type: "command",
          command: String(command.command || ""),
          value: String(command.command || ""),
          label: String(command.command || ""),
          description: String(command.description || ""),
          category: String(command.category || ""),
          signature: String(command.signature || ""),
          availability: String(command.availability || ""),
          availabilityNote: String(command.availability_note || ""),
          executable: command.executable !== false,
          hasArguments: Array.isArray(command.arguments) && command.arguments.length > 0,
          // False for a row only its description or category matched
          // ("/background" lists /stop): one to browse, never taken unasked.
          matchesName: item.rank < 3,
          submit: false
        };
        // An alias typed in full ("/reset", "/v") is kept: the server resolves it.
        if (item.alias) suggestion.alias = "/" + item.alias;
        return suggestion;
      });
    }

    // Web chat can't run this command whatever its arguments, so say so as
    // soon as it is recognised instead of inviting a prompt for it.
    if (state.command && state.command.executable === false) {
      return [completionSuggestion(state, "")];
    }

    // Nor can it send this form of it: "/queue list" was offered as a prompt
    // "Sent to Hermes", and the server answered that it isn't supported.
    var subcommand = unsupportedSubcommand(state);
    if (subcommand) return [unsupportedSubcommandSuggestion(state, subcommand)];

    if (state.phase === "invalid" && state.argument && state.invalidReason) {
      return [invalidArgumentSuggestion(state, state.argument, state.invalidReason)];
    }

    if (state.phase === "complete") {
      return [completionSuggestion(state, "Command ready to send")];
    }

    if (["argument", "optional"].indexOf(state.phase) < 0 || !state.command) return [];
    var argumentsList = Array.isArray(state.command.arguments) ? state.command.arguments : [];
    var argument = state.argument;
    if (state.flagValue && argument) {
      return valueSuggestions(state, argument, "choice");
    }

    var suggestions = [];
    var token = String(state.currentToken || "");
    var isOption = token.indexOf("--") === 0;
    var flagSuggestions = isOption ? availableFlagSuggestions(state, argumentsList) : [];
    if (flagSuggestions.length) {
      suggestions = flagSuggestions;
    } else if (isOption && !takesFreeText(argument)) {
      suggestions = [invalidArgumentSuggestion(state, OPTION_ARGUMENT, optionError(
        token, argumentsList, state.values || {}, state.usedFlags || [], true
      ))];
    } else if (argument) {
      if (argument.kind === "choice") {
        suggestions = valueSuggestions(state, argument, "choice");
      } else if (argument.kind === "integer") {
        suggestions = valueSuggestions(state, argument, "integer");
      } else if (takesFreeText(argument)) {
        var keepTyping = baseArgumentSuggestion(state, argument, {
          type: "keep-typing",
          value: String(state.currentToken || ""),
          label: state.currentToken ? "Keep typing" : String(argument.description || argument.name),
          description: String(argument.description || "")
        });
        // A required text that is still empty has nothing to send: a bare
        // "/queue " started a Hermes turn on no prompt.
        if (!argument.optional && !state.currentToken) {
          keepTyping.description = "Required. Usage: " + String(state.command.signature || state.command.command || "");
          keepTyping.blocksSubmission = true;
        }
        suggestions.push(keepTyping);
        if (argument.optional) {
          suggestions.push(optionalSkipSuggestion(state, argument));
        }
      }
      suggestions = suggestions.concat(availableFlagSuggestions(state, argumentsList));
    } else {
      suggestions = availableFlagSuggestions(state, argumentsList);
    }

    var hasLaterRequired = hasLaterRequiredPositional(state, argumentsList);
    if (state.phase === "optional" && !hasLaterRequired && !suggestions.some(function (suggestion) {
      return suggestion.blocksSubmission === true;
    })) {
      var completion = completionSuggestion(state, "Send without more optional arguments");
      var hasTypedCompletion = String(state.currentToken || "") && suggestions.some(function (suggestion) {
        return ["choice", "integer", "custom", "flag"].indexOf(suggestion.type) >= 0;
      });
      if (hasTypedCompletion) suggestions.push(completion);
      else suggestions.unshift(completion);
    }
    return suggestions;
  }

  // Rows that describe the command instead of filling it in: picking one
  // leaves the text as it is.
  function isPassiveSlashCommandSuggestion(suggestion) {
    return ["done", "unavailable", "keep-typing", "invalid"].indexOf(suggestion.type) >= 0 ||
      (suggestion.type === "skip" && !suggestion.advances);
  }

  function applySlashCommandSuggestion(value, suggestion) {
    if (!suggestion) return value;
    if (suggestion.type === "command") {
      // Leading whitespace stays, so "  /status" counts as typed in full.
      return leadingPythonSpace(value) + String(suggestion.alias || suggestion.command || suggestion.value || "") +
        (suggestion.hasArguments ? " " : "");
    }
    if (isPassiveSlashCommandSuggestion(suggestion)) return value;
    var start = Number.isFinite(suggestion.replaceStart) ? suggestion.replaceStart : value.length;
    var end = Number.isFinite(suggestion.replaceEnd) ? suggestion.replaceEnd : value.length;
    return value.slice(0, start) + String(suggestion.value == null ? "" : suggestion.value) +
      (suggestion.addTrailingSpace ? " " : "") + value.slice(end);
  }

  // The stage after *candidate*: the text that opens it, whether it has rows
  // to show (to fill in, or a Done row warning about an unlisted value), and
  // whether the command can already be sent (a Done row).
  function nextSlashCommandStage(candidate, catalog) {
    var activeCatalog = Array.isArray(catalog) ? catalog : readDynamicSlashCommandCatalog();
    var probeValue = isPythonSpace(candidate.charAt(candidate.length - 1)) ? candidate : candidate + " ";
    var probeSuggestions = buildSlashCommandSuggestions(parseSlashCommandState(probeValue, activeCatalog), activeCatalog);
    return {
      value: probeValue,
      hasRows: probeSuggestions.some(function (item) {
        return ["done", "unavailable"].indexOf(item.type) < 0 || item.confirmsUnlisted === true;
      }),
      ready: probeSuggestions.some(function (item) { return item.type === "done"; })
    };
  }

  // Enter or Send takes the highlighted row only when that changes the text
  // ("/sta" -> "/status") or opens an argument the command still needs
  // ("/queue" -> "/queue ", "/two one" -> "/two one "). A command already
  // typed in full is sent as it is ("/status", "/reset", "/commands",
  // "/cron list", "/insights 7"): a row that only adds the space before its
  // optional arguments doesn't count, and Tab or a space opens those. An
  // unlisted value is sent from the Done row that warns about it, so the
  // first press moves there ("/model gpt5" -> "/model gpt5 ").
  function shouldAcceptSlashCommandSuggestion(value, suggestion, catalog) {
    if (!suggestion || isPassiveSlashCommandSuggestion(suggestion)) return false;
    var candidate = applySlashCommandSuggestion(value, suggestion);
    if (candidate !== value && candidate !== value + " ") return true;
    var activeCatalog = Array.isArray(catalog) ? catalog : readDynamicSlashCommandCatalog();
    if (unlistedValueWarning(parseSlashCommandState(value, activeCatalog))) return true;
    var next = nextSlashCommandStage(value, activeCatalog);
    return next.hasRows && !next.ready;
  }

  // The row Enter, Send and Tab take without the arrow keys: the first, unless
  // it is a command no name or alias of matches what was typed. Then none is
  // highlighted and "/background" is sent as typed (the server answers
  // "Unknown slash command") instead of becoming /stop.
  function defaultSlashCommandSuggestionIndex(suggestions) {
    var first = suggestions && suggestions[0];
    if (!first) return -1;
    return first.type === "command" && first.matchesName === false ? -1 : 0;
  }

  // Rows the menu marks unavailable (Invalid, Unavailable here, a command web
  // chat can't run) never submit.
  function shouldBlockSlashCommandSuggestion(suggestion) {
    return !!(suggestion && (suggestion.blocksSubmission === true || suggestion.executable === false));
  }

  // Tab, a click or a tap applies the row and moves on to the next stage, if
  // the command has one.
  function advanceSlashCommandSuggestion(value, suggestion, catalog) {
    var candidate = applySlashCommandSuggestion(value, suggestion);
    if (shouldBlockSlashCommandSuggestion(suggestion)) {
      return { value: candidate, keepOpen: suggestion.keepOpen !== false };
    }
    if (!suggestion || isPassiveSlashCommandSuggestion(suggestion)) {
      return { value: candidate, keepOpen: false };
    }
    var next = nextSlashCommandStage(candidate, catalog);
    return {
      value: next.hasRows ? next.value : candidate,
      keepOpen: next.hasRows
    };
  }

  window.__slashCommandAutocomplete = {
    readCatalog: readSlashCommandCatalog,
    readRuntimeCatalog: readDynamicSlashCommandCatalog,
    parseState: parseSlashCommandState,
    buildSuggestions: buildSlashCommandSuggestions,
    applySuggestion: applySlashCommandSuggestion,
    advanceSuggestion: advanceSlashCommandSuggestion,
    shouldAcceptSuggestion: shouldAcceptSlashCommandSuggestion,
    shouldBlockSuggestion: shouldBlockSlashCommandSuggestion,
    defaultIndex: defaultSlashCommandSuggestionIndex,
    refreshStaleCatalog: refreshStaleCommandCatalog
  };

  function chatInput() {
    return document.querySelector("form.chat-input [name=text]");
  }

  var slashAutocomplete = window.__slashCommandAutocomplete;

  function commandMenu() {
    return document.getElementById("chat-command-menu");
  }

  function commandStatus() {
    return document.getElementById("chat-command-status");
  }

  function commandOptions(menu) {
    if (!menu) return [];
    return Array.prototype.slice.call(menu.querySelectorAll("[data-chat-command]"));
  }

  function placeCaretAtEnd(input) {
    if (!input || !input.setSelectionRange) return;
    var end = input.value.length;
    input.setSelectionRange(end, end);
    // A grown box scrolls to the caret's line, not back to its first.
    if (input.tagName === "TEXTAREA") input.scrollTop = input.scrollHeight;
  }

  // The box is a <textarea> (hermes.html): a long message wraps onto new
  // lines and the box grows with it, up to its CSS max-height (about eight
  // lines), then scrolls. Measured on every "input" event, which every
  // setter of its text sends too (setChatInputValue, fillChatInput, the
  // clear after a send).
  function fitChatInput(input) {
    if (!input || input.tagName !== "TEXTAREA" || !input.style) return;
    input.style.height = "auto";
    var borders = input.offsetHeight - input.clientHeight;
    input.style.height = (input.scrollHeight + borders) + "px";
  }

  // Its width changes without a window resize too (the effort select loads in
  // beside it, a scrollbar comes or goes): the text wraps anew, so the box is
  // measured again. Only on a new width, so setting its height never loops.
  function refitChatInputOnWidthChange(input) {
    if (!input || input.tagName !== "TEXTAREA" || typeof ResizeObserver !== "function") return;
    var lastWidth = input.clientWidth;
    new ResizeObserver(function () {
      if (input.clientWidth === lastWidth) return;
      lastWidth = input.clientWidth;
      fitChatInput(input);
    }).observe(input);
  }

  // A phone or tablet with no mouse: its on-screen return key makes a new
  // line, and Send sends, as in Discord's app.
  function touchKeyboard() {
    return !!(window.matchMedia && window.matchMedia("(hover: none) and (pointer: coarse)").matches);
  }

  // Enter sends, as in Discord: Shift+Enter (or Alt+Enter) starts a new line
  // instead, Ctrl/Cmd+Enter sends anywhere. An Enter the slash menu took
  // (a row filled in, an unavailable row holding the text back) or an IME
  // composition's own Enter never sends. On a touch keyboard return is a new
  // line, except in a slash command, where a line break means nothing.
  function enterSends(input, event) {
    if (!input || input.tagName !== "TEXTAREA") return false;  // an <input> submits by itself
    if (event.key !== "Enter" || event.defaultPrevented) return false;
    if (event.isComposing || event.keyCode === 229) return false;
    if (event.shiftKey || event.altKey) return false;
    if (event.ctrlKey || event.metaKey) return true;
    return !touchKeyboard() || !!slashCommandState(input.value);
  }

  function readDynamicSlashCommandCatalog(doc) {
    var sourceDocument = doc && doc.getElementById ? doc : document;
    var node = sourceDocument.getElementById("chat-command-catalog");
    if (!node) return [];
    if (catalogsByNode.has(node)) return catalogsByNode.get(node);
    var catalog = parseSlashCommandCatalogNode(node);
    catalogsByNode.set(node, catalog);
    return catalog;
  }

  // The catalog is rendered with the page, so after a model change /model
  // still offered the old IDs and called the model just set "Not a current or
  // recently used model". The Model card lists them as they are now each time
  // it renders (a /model reply, its select, "+ Add Model").
  function takeModelCommandChoices(root) {
    var node = root && root.querySelector ? root.querySelector("script.model-command-choices") : null;
    var catalogNode = document.getElementById("chat-command-catalog");
    if (!node || !catalogNode) return;
    var choices = parseSlashCommandCatalogNode(node);
    catalogsByNode.set(catalogNode, readDynamicSlashCommandCatalog().map(function (command) {
      if (!command || command.command !== "/model" || !Array.isArray(command.arguments)) return command;
      return Object.assign({}, command, {
        arguments: command.arguments.map(function (argument) {
          return argument && argument.name === "model" ? Object.assign({}, argument, { choices: choices }) : argument;
        })
      });
    }));
  }

  document.body.addEventListener("htmx:load", function (e) {
    takeModelCommandChoices(e.detail && e.detail.elt);
  });

  function slashCommandState(value, catalog) {
    return slashAutocomplete.parseState(
      value,
      Array.isArray(catalog) ? catalog : readDynamicSlashCommandCatalog()
    );
  }

  function visibleOptions(menu) {
    return commandOptions(menu).filter(function (option) { return !option.hidden; });
  }

  function scrollActiveOptionIntoView(menu, option) {
    if (!menu || !option) return;
    var menuRect = menu.getBoundingClientRect();
    var optionRect = option.getBoundingClientRect();
    if (optionRect.top < menuRect.top) {
      menu.scrollTop -= (menuRect.top - optionRect.top);
    } else if (optionRect.bottom > menuRect.bottom) {
      menu.scrollTop += (optionRect.bottom - menuRect.bottom);
    }
  }

  // Less room than this above the input (and more below) opens the menu downwards.
  var MENU_MIN_ROOM = 120;
  // Space kept between the menu and the edge of the room it fits into.
  var MENU_EDGE_GAP = 16;
  // Space kept between a scrolled-to input and the sticky nav or the keyboard.
  var INPUT_EDGE_GAP = 8;

  // The part of the viewport not under the sticky nav or, on phones, the
  // on-screen keyboard (it shrinks the visual viewport, not innerHeight).
  function viewportBand() {
    var nav = document.querySelector(".nav");
    var visual = window.visualViewport;
    return {
      top: nav ? nav.getBoundingClientRect().bottom : 0,
      bottom: visual ? visual.offsetTop + visual.height : window.innerHeight
    };
  }

  // The box every ancestor that clips overflow leaves the menu (on phones the
  // chat column is a scroll container and the card clips, so both clip it).
  function menuClipBand(menu) {
    var band = { top: -Infinity, bottom: Infinity };
    for (var node = menu.parentElement; node && node !== document.body; node = node.parentElement) {
      if (window.getComputedStyle(node).overflowY === "visible") continue;
      var rect = node.getBoundingClientRect();
      band.top = Math.max(band.top, rect.top);
      band.bottom = Math.min(band.bottom, rect.bottom);
    }
    return band;
  }

  // Where the menu can actually be seen.
  function menuVisibleBand(menu) {
    var view = viewportBand();
    var clip = menuClipBand(menu);
    return { top: Math.max(view.top, clip.top), bottom: Math.min(view.bottom, clip.bottom) };
  }

  // On phones Send (and the effort select) sit under the input, so a menu
  // opened below it covered them and the first tap on Send picked a row.
  function controlsBelow(anchor) {
    var send = document.getElementById("chat-send-btn");
    return !!send && send.getBoundingClientRect().top >= anchor.getBoundingClientRect().bottom;
  }

  // The status line grows the form, and with a short chat that pushes the
  // input up: under the sticky nav when it sat just below it. Scroll the page
  // so the input is in view and, when the menu can only open above it, so the
  // menu gets room there, but never so far that the input leaves the screen.
  function revealSlashInput(input, menu, anchor, cssMax, aboveOnly) {
    var view = viewportBand();
    var inputBox = input.getBoundingClientRect();
    var shift = view.top + INPUT_EDGE_GAP - inputBox.top;
    if (aboveOnly) {
      var clip = menuClipBand(menu);
      var top = anchor.getBoundingClientRect().top;
      var wanted = Math.min(cssMax, menu.scrollHeight || cssMax);
      var roomAbove = top - Math.max(view.top, clip.top) - MENU_EDGE_GAP;
      if (roomAbove < Math.min(wanted, MENU_MIN_ROOM)) {
        // Scrolling adds room only until the clipping chat column's top
        // comes down to the nav.
        shift = Math.max(shift, Math.min(view.top + MENU_EDGE_GAP + wanted - top, view.top - clip.top));
      }
    }
    shift = Math.min(shift, view.bottom - INPUT_EDGE_GAP - inputBox.bottom);
    if (shift > 0) window.scrollBy(0, -Math.ceil(shift));
  }

  // The menu opens upwards from the input. With the input in the upper part of
  // the screen its CSS max-height ran it under the sticky nav and off the top,
  // so cap it to the room that is actually there, and open it below the input
  // (and status line) when there is too little room above and more below.
  // *reveal* (a change made by typing, not a page scroll) may first scroll the
  // page to keep the input and the menu in view.
  function fitMenuToViewport(input, menu, reveal) {
    if (!input || !menu || menu.hidden) return;
    var anchor = menu.parentElement || input;
    // Measuring with the cap lifted clamps the list's scroll position to the
    // taller box, which hid the highlighted last row after a page scroll.
    var listScroll = menu.scrollTop;
    menu.classList.remove("opens-below");
    menu.style.maxHeight = "";
    var cssMax = parseFloat(window.getComputedStyle(menu).maxHeight) || 360;
    var aboveOnly = controlsBelow(anchor);
    if (reveal) revealSlashInput(input, menu, anchor, cssMax, aboveOnly);
    var band = menuVisibleBand(menu);
    var box = anchor.getBoundingClientRect();
    var roomAbove = Math.floor(box.top - band.top - MENU_EDGE_GAP);
    var roomBelow = Math.floor(band.bottom - box.bottom - MENU_EDGE_GAP);
    var below = !aboveOnly && roomAbove < Math.min(cssMax, MENU_MIN_ROOM) && roomBelow > roomAbove;
    var room = below ? roomBelow : roomAbove;
    menu.classList.toggle("opens-below", below);
    if (room < cssMax) menu.style.maxHeight = Math.max(room, 0) + "px";
    menu.scrollTop = listScroll;
  }

  function setMenuOpen(input, menu, open) {
    if (!menu) return;
    menu.hidden = !open;
    menu.classList.toggle("is-open", !!open);
    if (input) input.setAttribute("aria-expanded", open ? "true" : "false");
    if (!open && input) input.removeAttribute("aria-activedescendant");
    if (open) fitMenuToViewport(input, menu);
  }

  function setActiveOption(input, menu, index) {
    var options = visibleOptions(menu);
    var active = null;
    options.forEach(function (option, visibleIndex) {
      if (!option.id) option.id = "chat-command-option-" + option.dataset.chatCommand.slice(1);
      var isActive = visibleIndex === index;
      option.classList.toggle("is-active", isActive);
      option.setAttribute("aria-selected", isActive ? "true" : "false");
      if (isActive) active = option;
    });
    menu.dataset.activeIndex = active ? String(index) : "-1";
    if (input) {
      if (active) input.setAttribute("aria-activedescendant", active.id);
      else input.removeAttribute("aria-activedescendant");
    }
    if (active) scrollActiveOptionIntoView(menu, active);
    return active;
  }

  function activeOption(menu) {
    var options = visibleOptions(menu);
    var index = parseInt(menu && menu.dataset.activeIndex || "0", 10);
    if (!Number.isFinite(index)) index = 0;
    // -1: no row is highlighted (see defaultSlashCommandSuggestionIndex).
    if (index < 0) return null;
    if (index >= options.length) index = options.length - 1;
    return options[index] || null;
  }

  function appendTextElement(parent, tagName, className, value) {
    var element = document.createElement(tagName);
    if (className) element.className = className;
    element.textContent = value == null ? "" : String(value);
    parent.appendChild(element);
    return element;
  }

  function appendMetaElement(parent, className, value) {
    if (value == null || String(value) === "") return null;
    if (parent.firstChild) appendTextElement(parent, "span", "chat-command-separator", " · ");
    return appendTextElement(parent, "span", className, value);
  }

  function safeClassToken(value) {
    return String(value || "unknown").toLowerCase()
      .replace(/[^a-z0-9_-]+/g, "-")
      .replace(/^-+|-+$/g, "") || "unknown";
  }

  function stableSuggestionId(suggestion) {
    var identity = [
      suggestion.type,
      suggestion.command,
      suggestion.argumentName,
      suggestion.value,
      suggestion.label
    ].map(function (part) { return String(part == null ? "" : part); }).join("|");
    var hash = 0;
    for (var index = 0; index < identity.length; index += 1) {
      hash = ((hash << 5) - hash + identity.charCodeAt(index)) | 0;
    }
    return "chat-command-option-" + String(hash >>> 0);
  }

  function commandForSuggestion(state, suggestion) {
    if (suggestion.command) return String(suggestion.command);
    if (state && state.command && state.command.command) return String(state.command.command);
    return "";
  }

  function suggestionAvailability(state, suggestion) {
    if (suggestion.availability) return String(suggestion.availability);
    if (state && state.command && state.command.availability) return String(state.command.availability);
    return "";
  }

  function suggestionAvailabilityNote(state, suggestion) {
    if (suggestion.availabilityNote) return String(suggestion.availabilityNote);
    if (state && state.command && state.command.availability_note) {
      return String(state.command.availability_note);
    }
    return "";
  }

  // A signature without the command it starts with: "/insights [days]" -> "[days]".
  function argumentHint(signature, command) {
    var text = String(signature || "");
    if (!command || (text !== command && text.indexOf(command + " ") !== 0)) return text;
    return text.slice(command.length).trim();
  }

  function renderSuggestionOption(menu, state, suggestion, usedIds) {
    var option = document.createElement("button");
    var typeClass = safeClassToken(suggestion.type);
    var availability = suggestionAvailability(state, suggestion);
    var command = commandForSuggestion(state, suggestion);
    var optionId = stableSuggestionId(suggestion);
    var duplicate = usedIds[optionId] || 0;
    usedIds[optionId] = duplicate + 1;
    if (duplicate) optionId += "-" + String(duplicate + 1);

    option.type = "button";
    option.className = "chat-command-option chat-command-option-" + typeClass;
    if (availability) option.classList.add("availability-" + safeClassToken(availability));
    if (suggestion.executable === false) option.classList.add("is-unavailable");
    option.id = optionId;
    option.style.display = "";
    option.setAttribute("data-chat-command", command);
    option.setAttribute("data-chat-suggestion-type", String(suggestion.type || ""));
    option.setAttribute("role", "option");
    // The arrow keys move through the rows (aria-activedescendant), not Tab:
    // Shift+Tab from the input walked back through every row first.
    option.setAttribute("tabindex", "-1");
    option.setAttribute("aria-selected", "false");
    if (suggestion.executable === false) option.setAttribute("aria-disabled", "true");
    option._slashSuggestion = suggestion;

    var isCommand = suggestion.type === "command";
    var primaryValue = isCommand ? command : (suggestion.label || suggestion.value || "");
    appendTextElement(
      option,
      "span",
      isCommand ? "slash-command-name chat-command-name" : "slash-command-name chat-command-argument-value",
      primaryValue
    );

    var signature = String(suggestion.signature || "");
    if (isCommand) signature = argumentHint(signature, command);
    if (!signature && suggestion.argumentName) signature = String(suggestion.argumentName);
    appendTextElement(option, "span", "slash-command-args chat-command-signature", signature);

    var details = document.createElement("span");
    details.className = "slash-command-desc chat-command-details";
    appendMetaElement(details, "chat-command-description", suggestion.description || "");
    appendMetaElement(details, "chat-command-category", suggestion.category || "");
    if (suggestion.isCurrent) appendMetaElement(details, "chat-command-marker is-current", "Current");
    if (suggestion.isDefault) appendMetaElement(details, "chat-command-marker is-default", "Default");
    var availabilityText = suggestionAvailabilityNote(state, suggestion) || availability;
    // The "Unavailable here" row already uses the note as its description.
    if (availability && availabilityText !== String(suggestion.description || "")) {
      appendMetaElement(
        details,
        "chat-command-availability availability-" + safeClassToken(availability),
        availabilityText
      );
    }
    option.appendChild(details);
    menu.appendChild(option);
  }

  function renderCommandSuggestions(input, menu, state, suggestions) {
    while (menu.firstChild) menu.removeChild(menu.firstChild);
    menu._slashState = state;
    menu._slashSuggestions = suggestions;
    var usedIds = {};
    suggestions.forEach(function (suggestion) {
      renderSuggestionOption(menu, state, suggestion, usedIds);
    });
    menu.classList.toggle("is-empty", suggestions.length === 0);
    setMenuOpen(input, menu, true);
    setActiveOption(input, menu, slashAutocomplete.defaultIndex(suggestions));
  }

  function clearCommandStatus() {
    var status = commandStatus();
    if (!status) return;
    while (status.firstChild) status.removeChild(status.firstChild);
    status.textContent = "";
    status.hidden = true;
  }

  var COMMAND_STATUS_LABELS = { command: "Command", done: "Ready", unavailable: "Unavailable", invalid: "Invalid" };

  function updateCommandStatus(input, menu, state) {
    renderCommandStatus(input, menu, state);
    // The status line sits under the input, so showing or resizing it moves
    // the input without a scroll event; refit the open menu to where it is now.
    fitMenuToViewport(input, menu, true);
    // The refit can shrink the menu: measured before it, the highlighted row
    // ended up clipped (ArrowUp wrapping to the last command).
    if (menu && !menu.hidden) scrollActiveOptionIntoView(menu, activeOption(menu));
  }

  function renderCommandStatus(input, menu, state) {
    var status = commandStatus();
    if (!status) return;
    if (!state) {
      clearCommandStatus();
      return;
    }

    while (status.firstChild) status.removeChild(status.firstChild);
    var option = activeOption(menu);
    if (!option) {
      status.hidden = false;
      appendTextElement(status, "span", "chat-command-status-label", "No command matches");
      appendTextElement(status, "code", "chat-command-status-value", state.currentToken || state.raw || input.value);
      appendTextElement(
        status,
        "span",
        "muted",
        " — keep typing, press Send for command help, or start with // to chat normally."
      );
      return;
    }

    var suggestion = option._slashSuggestion || {};
    var command = commandForSuggestion(state, suggestion);
    var invalid = suggestion.type === "invalid";
    var statusValue = suggestion.value || suggestion.label || "";
    if (suggestion.type === "command") {
      statusValue = command;
    } else if (suggestion.type === "done" || suggestion.type === "unavailable") {
      // These rows have no value of their own: show what Send would submit.
      statusValue = stripPythonSpace(String(state.value || ""));
    } else if (invalid && Number.isFinite(suggestion.replaceStart) && Number.isFinite(suggestion.replaceEnd)) {
      // The word that is wrong, also when more follows it ("/insights 0 ").
      statusValue = String(state.value || "").slice(suggestion.replaceStart, suggestion.replaceEnd);
    }
    var signature = suggestion.signature || (state.command && state.command.signature) || "";
    // The value already shows the command ("/start", "/insights 7"), so only
    // its argument hint follows: "Command /start /start" named it twice.
    if (statusValue === command || statusValue.indexOf(command + " ") === 0) {
      signature = argumentHint(signature, command);
    }
    // A command web chat can't run has no argument to ask for, and an Invalid
    // row's label names its argument.
    var argument = ["argument", "optional"].indexOf(state.phase) >= 0 &&
      suggestion.type !== "unavailable" && !invalid ? state.argument : null;
    var availability = suggestionAvailability(state, suggestion);
    var availabilityNote = suggestionAvailabilityNote(state, suggestion);
    var label = suggestion.confirmsUnlisted ? "Confirm" : COMMAND_STATUS_LABELS[suggestion.type] || "Argument";
    if (invalid && suggestion.argumentName) label += " " + suggestion.argumentName;
    status.hidden = false;
    appendTextElement(status, "span", "chat-command-status-label" + (invalid ? " is-invalid" : ""), label);
    appendTextElement(status, "code", "chat-command-status-value", statusValue);
    // Why Enter and Send hold the text back ("Invalid days 0: Enter a value
    // of at least 1.", or why an unlisted model ID asks to be confirmed): the
    // menu row says so, but a screen reader hears only this line, and on
    // phones the row shows one line of it.
    if ((invalid || suggestion.confirmsUnlisted) && suggestion.description) {
      appendTextElement(status, "span", "chat-command-invalid-reason", suggestion.description);
    }
    if (signature) appendTextElement(status, "span", "slash-command-args chat-command-status-signature", signature);
    if (argument && argument.name) {
      appendTextElement(status, "span", "chat-command-current-argument", "Current argument: " + argument.name);
      if (argument.default != null && String(argument.default) !== "") {
        appendTextElement(status, "span", "chat-command-default", "Default: " + String(argument.default));
      }
    }
    if (availability || availabilityNote) {
      appendTextElement(
        status,
        "span",
        "chat-command-availability availability-" + safeClassToken(availability),
        availabilityNote || availability
      );
    }
  }

  function updateSlashCommandMenu(input, menu) {
    if (!input || !menu) return;
    var catalog = readDynamicSlashCommandCatalog();
    var state = slashCommandState(input.value, catalog);
    if (!state) {
      setMenuOpen(input, menu, false);
      commandOptions(menu).forEach(function (option) {
        option.style.display = "";
        option.classList.remove("is-active");
        option.setAttribute("aria-selected", "false");
      });
      updateCommandStatus(input, menu, null);
      return;
    }

    var suggestions = slashAutocomplete.buildSuggestions(state, catalog);
    renderCommandSuggestions(input, menu, state, suggestions);
    updateCommandStatus(input, menu, state);
  }

  function setChatInputValue(input, value) {
    input.value = value == null ? "" : String(value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.focus();
    placeCaretAtEnd(input);
  }

  function acceptSuggestion(input, menu, suggestion) {
    if (!input || !suggestion) return false;
    var result = slashAutocomplete.advanceSuggestion(
      input.value,
      suggestion,
      readDynamicSlashCommandCatalog()
    );
    setChatInputValue(input, result.value);
    // Clicking "Send anyway" confirms the unlisted value: the send the click
    // makes (or a later Send) goes through.
    if (suggestion.confirmsUnlisted) input._confirmedUnlisted = input.value;
    if (!result.keepOpen) {
      setMenuOpen(input, menu, false);
      updateCommandStatus(input, menu, null);
    }
    return true;
  }

  function fillChatCommand(commandOrOption) {
    var input = chatInput();
    var menu = commandMenu();
    if (!input || !commandOrOption) return;
    if (typeof commandOrOption === "string") {
      setChatInputValue(input, commandOrOption);
      return;
    }
    if (commandOrOption._slashSuggestion) {
      acceptSuggestion(input, menu, commandOrOption._slashSuggestion);
      return;
    }
    setChatInputValue(
      input,
      commandOrOption.dataset.chatFill || commandOrOption.dataset.chatCommand || ""
    );
  }

  window.fillChatCommand = fillChatCommand;

  // Enter and Send on the row that marks the typed command unavailable
  // ("/voice ", "/queue edit 1") send it anyway: the server answers why web
  // chat doesn't run it, in the chat, and the box is cleared. Held back, only
  // the menu said why, and the next command typed was added to the text.
  function shouldBlockHighlightedCommand(input, option) {
    if (!input || !option || !option._slashSuggestion) return false;
    if (!slashCommandState(input.value)) return false;
    if (option._slashSuggestion.type === "unavailable") return false;
    return slashAutocomplete.shouldBlockSuggestion(option._slashSuggestion);
  }

  function blockHighlightedCommandSubmission(input, option, event) {
    if (!shouldBlockHighlightedCommand(input, option)) return false;
    event.preventDefault();
    fillChatCommand(option);
    return true;
  }

  function shouldAcceptHighlightedCommand(input, option) {
    if (!input || !option) return false;
    var state = slashCommandState(input.value);
    if (!state) return false;
    var suggestion = option._slashSuggestion;
    if (!suggestion) {
      var fill = option.dataset.chatFill || option.dataset.chatCommand || "";
      return fill !== input.value;
    }
    return slashAutocomplete.shouldAcceptSuggestion(input.value, suggestion, readDynamicSlashCommandCatalog());
  }

  // An unlisted value ("/model gpt5") is sent only by an Enter or Send after
  // the one that showed its "Send anyway" row, or by a click on that row:
  // typed with a trailing space, or with the menu closed by Esc, one Enter
  // wrote a typo as the global model. input._confirmedUnlisted is the text
  // that showed it, until the text changes.
  function rememberShownUnlistedConfirm(input, menu) {
    var option = menu && !menu.hidden ? activeOption(menu) : null;
    var suggestion = option && option._slashSuggestion;
    input._confirmedUnlisted = suggestion && suggestion.confirmsUnlisted ? input.value : null;
  }

  function awaitsUnlistedConfirm(input) {
    var state = slashCommandState(input.value);
    return !!state && !!unlistedValueWarning(state) && input._confirmedUnlisted !== input.value;
  }

  // Enter and Send: a highlighted row marked unavailable holds the text back,
  // one that changes it is taken first, and an unlisted value first moves on
  // to the row that warns about it ("/model gpt5" -> "/model gpt5 ").
  function holdBackSlashCommandSubmission(input, menu, option, event) {
    if (blockHighlightedCommandSubmission(input, option, event)) return;
    if (shouldAcceptHighlightedCommand(input, option)) {
      event.preventDefault();
      fillChatCommand(option);
    } else if (awaitsUnlistedConfirm(input)) {
      event.preventDefault();
      var value = input.value;
      setChatInputValue(input, isPythonSpace(value.charAt(value.length - 1)) ? value : value + " ");
    } else {
      return;
    }
    rememberShownUnlistedConfirm(input, menu);
  }

  // Tab fills the highlighted row in. One that would leave the text as it is
  // ("/status", a Done, Invalid or Unavailable row) lets Tab move on to the
  // effort select and Send instead.
  function fillChangesText(input, option) {
    var suggestion = option._slashSuggestion;
    var filled = suggestion ?
      slashAutocomplete.advanceSuggestion(input.value, suggestion, readDynamicSlashCommandCatalog()).value :
      option.dataset.chatFill || option.dataset.chatCommand || "";
    return filled !== input.value;
  }

  function eventCommandOption(event) {
    var target = event.target;
    if (target && target.nodeType === 3) target = target.parentElement;
    return target && target.closest ? target.closest("[data-chat-command]") : null;
  }

  // A click or tap fills a row in as Tab does. A Done or "Send anyway" row
  // has nothing to fill in, so it sends the text, as Enter on it does (a
  // click there only closed the menu). Picking a row that completes the
  // command still leaves sending to Done, Enter or Send.
  function pickCommandOption(option) {
    var suggestion = option._slashSuggestion;
    fillChatCommand(option);
    if (!suggestion || suggestion.type !== "done") return;
    var input = chatInput();
    var form = input && input.closest("form.chat-input");
    if (form) form.requestSubmit();
  }

  // Focus moving from the input or the list to the rest of the page
  // (Shift+Tab, Tab past the input) closes the menu, as a click outside the
  // form does. Clicking Send focuses it before the submit guard runs, and the
  // guard needs the highlighted row, so Send keeps it. With nothing taking
  // focus (another window, a click on text), the document click handler decides.
  function closeMenuWhenFocusLeaves(input, menu, next) {
    if (!input || !menu || !next || next === input || menu.contains(next)) return;
    if (next === document.getElementById("chat-send-btn")) return;
    setMenuOpen(input, menu, false);
    clearCommandStatus();
  }

  function initChatCommandAutofill(root) {
    var scope = root && root.querySelector ? root : document;
    var menu = document.getElementById("chat-command-menu") || scope.querySelector("#chat-command-menu");
    var input = chatInput();
    if (!menu || !input) return;
    refreshStaleCommandCatalog();
    // Every htmx swap on the page (stats/connections polls included) lands
    // here. Only a newly rendered input/menu needs syncing; re-rendering an
    // existing one re-opened a closed menu and reset the highlighted row.
    var needsSync = !initializedMenus.has(menu) || !initializedInputs.has(input);
    refitMenuOnResize();

    if (!initializedMenus.has(menu)) {
      initializedMenus.add(menu);
      var touchStart = null;
      // A press anywhere in the list leaves focus in the input. On the list's
      // padding it focused the list, where Esc, the arrow keys, Enter and
      // typing did nothing.
      menu.addEventListener("mousedown", function (event) {
        event.preventDefault();
      });
      menu.addEventListener("touchstart", function (event) {
        var touch = event.touches && event.touches[0];
        touchStart = touch ? { x: touch.clientX, y: touch.clientY } : null;
      }, { passive: true });
      menu.addEventListener("touchend", function (event) {
        var option = eventCommandOption(event);
        if (!option) return;
        var touch = event.changedTouches && event.changedTouches[0];
        // A swipe that scrolls the list is not a tap on the row it began on.
        if (touchStart && touch &&
            Math.abs(touch.clientX - touchStart.x) + Math.abs(touch.clientY - touchStart.y) > 10) return;
        event.preventDefault();
        pickCommandOption(option);
      });
      menu.addEventListener("click", function (event) {
        var option = eventCommandOption(event);
        if (!option) return;
        event.preventDefault();
        pickCommandOption(option);
      });
      // The list is out of the Tab order, not unfocusable: should it get focus
      // anyway, Shift+Tab from there must not leave the menu open.
      menu.addEventListener("focusout", function (event) {
        closeMenuWhenFocusLeaves(chatInput(), menu, event.relatedTarget);
      });
    }

    if (!initializedInputs.has(input)) {
      initializedInputs.add(input);
      input.addEventListener("input", function () {
        input._confirmedUnlisted = null;
        updateSlashCommandMenu(input, commandMenu() || menu);
      });
      input.addEventListener("focus", function () {
        updateSlashCommandMenu(input, commandMenu() || menu);
      });
      input.addEventListener("blur", function (event) {
        closeMenuWhenFocusLeaves(input, commandMenu() || menu, event.relatedTarget);
      });
      input.addEventListener("keydown", function (event) {
        // Enter/arrows while an IME composition is open belong to the IME.
        if (event.isComposing || event.keyCode === 229) return;
        var currentMenu = commandMenu() || menu;
        var state = slashCommandState(input.value);
        if (!state) return;
        if ((event.key === "ArrowDown" || event.key === "ArrowUp") && currentMenu.hidden) {
          updateSlashCommandMenu(input, currentMenu);
        }
        var options = visibleOptions(currentMenu);
        var currentIndex = parseInt(currentMenu.dataset.activeIndex || "0", 10);
        if (!Number.isFinite(currentIndex)) currentIndex = 0;

        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          if (!options.length) return;
          var delta = event.key === "ArrowDown" ? 1 : -1;
          // With no row highlighted, ArrowDown starts at the first, ArrowUp at the last.
          if (currentIndex < 0) currentIndex = delta > 0 ? -1 : 0;
          var nextIndex = (currentIndex + delta + options.length) % options.length;
          setActiveOption(input, currentMenu, nextIndex);
          updateCommandStatus(input, currentMenu, state);
          return;
        }

        if (event.key === "Escape") {
          event.preventDefault();
          setMenuOpen(input, currentMenu, false);
          updateCommandStatus(input, currentMenu, null);
          return;
        }

        if (event.key === "Tab") {
          if (event.shiftKey) return;  // Shift+Tab keeps moving focus backwards
          var tabOption = currentMenu.hidden ? null : activeOption(currentMenu);
          if (tabOption && fillChangesText(input, tabOption)) {
            event.preventDefault();
            fillChatCommand(tabOption);
          }
          return;
        }

        if (event.key === "Enter") {
          var enterOption = currentMenu.hidden ? null : activeOption(currentMenu);
          holdBackSlashCommandSubmission(input, currentMenu, enterOption, event);
        }
      });
      // After the slash menu's own keydown (above), which may have taken the
      // Enter: a textarea has no implicit submission, so Enter sends here.
      // requestSubmit runs the form's checks and htmx's submit, as the
      // one-line box's Enter did.
      input.addEventListener("keydown", function (event) {
        if (!enterSends(input, event)) return;
        event.preventDefault();
        var sendForm = input.closest("form.chat-input");
        if (sendForm && sendForm.requestSubmit) sendForm.requestSubmit();
      });
      input.addEventListener("input", function () { fitChatInput(input); });
      fitChatInput(input);
      refitChatInputOnWidthChange(input);

      var form = input.closest("form.chat-input");
      if (form) {
        // htmx sends the request from its own submit listener, which runs
        // first and ignores preventDefault on "submit" — so clicking Send
        // bypassed this guard. Cancelling htmx:beforeRequest stops the request.
        form.addEventListener("htmx:beforeRequest", function (event) {
          if (!event.detail || event.detail.elt !== form) return;
          var currentMenu = commandMenu() || menu;
          var state = slashCommandState(input.value);
          if (!state) return;
          var option = currentMenu.hidden ? null : activeOption(currentMenu);
          holdBackSlashCommandSubmission(input, currentMenu, option, event);
        });
      }
    }

    if (needsSync) updateSlashCommandMenu(input, menu);
  }

  function fallbackCopyText(text) {
    // Selecting the textarea focuses it, and removing it drops focus to
    // <body>: a modal's Esc and Tab handlers, on its backdrop, then stopped
    // hearing keys. Focus goes back to the Copy button (or what had it).
    var previousFocus = document.activeElement;
    var textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.left = "-9999px";
    document.body.appendChild(textarea);
    textarea.select();
    try {
      // execCommand reports failure by returning false (e.g. iOS Safari),
      // not by throwing.
      return document.execCommand("copy") ? Promise.resolve() : Promise.reject(new Error("copy failed"));
    } catch (err) {
      return Promise.reject(err);
    } finally {
      document.body.removeChild(textarea);
      if (previousFocus && previousFocus !== document.body && previousFocus.focus) {
        previousFocus.focus({ preventScroll: true });
      }
    }
  }

  // Plain text of a rendered response without the code boxes' own toolbar
  // labels ("Text box · 3 lines", "Copy"). innerText skips display:none
  // content and keeps table/paragraph layout; the class is removed again
  // before the browser can paint.
  function responsePlainText(body) {
    body.classList.add("is-copying");
    try {
      return (body.innerText || body.textContent || "").trim();
    } finally {
      body.classList.remove("is-copying");
    }
  }

  function copyTextToClipboard(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      // writeText rejects where the clipboard-write permission is denied (an
      // embedded browser pane, some insecure contexts); execCommand can still copy.
      return navigator.clipboard.writeText(text).catch(function () {
        return fallbackCopyText(text);
      });
    }
    return fallbackCopyText(text);
  }

  function showCopyResult(button, ok) {
    var original = button.dataset.copyOriginalText || button.textContent || "Copy";
    button.dataset.copyOriginalText = original;
    button.textContent = ok ? "Copied" : "Failed";
    button.classList.toggle("copied", !!ok);
    window.setTimeout(function () {
      button.textContent = button.dataset.copyOriginalText || "Copy";
      button.classList.remove("copied");
    }, 1400);
  }

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (target && target.nodeType === 3) target = target.parentElement;

    var responseButton = target && target.closest ? target.closest("[data-copy-response]") : null;
    if (responseButton) {
      event.preventDefault();
      var responseCard = responseButton.closest(".final-response");
      var responseBody = responseCard && responseCard.querySelector("[data-final-body]");
      if (!responseBody) return;
      copyTextToClipboard(responsePlainText(responseBody))
        .then(function () { showCopyResult(responseButton, true); })
        .catch(function () { showCopyResult(responseButton, false); });
      return;
    }

    var button = target && target.closest ? target.closest("[data-copy-button]") : null;
    if (button) {
      event.preventDefault();
      var box = button.closest("[data-copy-box]");
      var code = box && box.querySelector("code");
      if (!code) return;
      copyTextToClipboard(code.textContent || "")
        .then(function () { showCopyResult(button, true); })
        .catch(function () { showCopyResult(button, false); });
      return;
    }

    var menu = commandMenu();
    var input = chatInput();
    var form = input && input.closest("form.chat-input");
    // The menu's own click handler has already re-rendered its rows, so a
    // clicked row is detached by now; the dispatch path still includes the menu.
    var path = event.composedPath ? event.composedPath() : [target];
    // Clicks inside the chat form (Send included) keep the menu: the submit
    // guard runs after this handler and needs the highlighted suggestion.
    if (menu && input && path.indexOf(menu) < 0 && !(form && form.contains(target))) {
      setMenuOpen(input, menu, false);
      clearCommandStatus();
    }
  });

  // Clickable rows and cards (past sessions, projects, skills, daily-overview
  // headers, platform switches) carry role="button"/"switch" + tabindex="0";
  // Enter and Space activate them like real buttons.
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Enter" && event.key !== " ") return;
    var target = event.target;
    if (!target || !target.matches) return;
    if (!target.matches('[role="button"][tabindex], [role="switch"][tabindex]')) return;
    if (target.matches("button, a, input, select, textarea")) return;
    event.preventDefault();
    target.click();
  });

  // The chat list is one Tab stop: of its rows only one takes Tab (the row
  // with focus, else the chat on screen, else the first), and the arrow
  // keys, Home and End move between them. Thirty rows were thirty stops
  // between the nav and the message box. Without this script every row
  // still takes Tab (chat_sessions.html renders tabindex="0").
  function sessionRows(list) {
    return Array.prototype.slice.call(list.querySelectorAll(".sess[data-session-id]"));
  }
  function roveSessions(list, focused) {
    var rows = sessionRows(list);
    if (!rows.length) return;
    var stop = rows.indexOf(focused) !== -1 ? focused
      : rows.indexOf(document.activeElement) !== -1 ? document.activeElement
      : list.querySelector(".sess.is-open[data-session-id]") || rows[0];
    rows.forEach(function (row) { row.setAttribute("tabindex", row === stop ? "0" : "-1"); });
  }
  function roveAllSessions() {
    ["chat-sessions", "chat-sessions-mobile"].forEach(function (id) {
      var list = document.getElementById(id);
      if (list) roveSessions(list);
    });
  }
  document.addEventListener("focusin", function (event) {
    var row = event.target;
    if (row && row.matches && row.matches(".sess[data-session-id]")) roveSessions(row.parentNode, row);
  });
  document.addEventListener("keydown", function (event) {
    var row = event.target;
    if (!row || !row.matches || !row.matches(".sess[data-session-id]")) return;
    var rows = sessionRows(row.parentNode);
    var at = rows.indexOf(row);
    var to = event.key === "ArrowDown" ? at + 1
      : event.key === "ArrowUp" ? at - 1
      : event.key === "Home" ? 0
      : event.key === "End" ? rows.length - 1
      : null;
    if (to === null) return;
    event.preventDefault();
    if (rows[to]) rows[to].focus();
  });

  // On phones the past sessions are a <details> above the chat (hermes.html),
  // and its open list kept the chat picked from it below the fold. Picking a
  // session or "+ New chat" there closes it and brings the messages box up to
  // just below the sticky nav, with the input under it.
  document.addEventListener("click", function (event) {
    var target = event.target;
    if (target && target.nodeType === 3) target = target.parentElement;
    var picked = target && target.closest ? target.closest(".chat-mobile-sessions [data-opens-chat]") : null;
    if (!picked) return;
    var sessions = picked.closest("details");
    var hadFocus = picked.contains(document.activeElement);
    sessions.open = false;
    // The picked row is hidden now; keyboard focus stays on the disclosure,
    // and so it comes up with the chat: just above it, it was left under the
    // nav.
    var summary = sessions.querySelector("summary");
    if (hadFocus) summary.focus({ preventScroll: true });
    var msgs = chatMessages();
    if (!msgs) return;
    var top = msgs.getBoundingClientRect().top;
    if (hadFocus) top = Math.min(top, summary.getBoundingClientRect().top);
    var nav = document.querySelector(".nav");
    var navBottom = nav ? nav.getBoundingClientRect().bottom : 0;
    window.scrollBy(0, top - navBottom - 8);
  });

  // Scrolls the page to the chat: its messages box just below the sticky
  // nav, with the chat box under it. When both don't fit, the chat box goes
  // to the bottom of the screen, under the newest messages (the messages box
  // keeps its end in view).
  function revealChat() {
    var msgs = chatMessages();
    var input = chatInput();
    var form = input && input.closest("form.chat-input");
    if (!msgs || !form) return;
    var nav = document.querySelector(".nav");
    var navBottom = nav ? nav.getBoundingClientRect().bottom : 0;
    var toTop = msgs.getBoundingClientRect().top - navBottom - 8;
    var toBottom = form.getBoundingClientRect().bottom + 8 - window.innerHeight;
    window.scrollBy(0, Math.max(toTop, toBottom));
  }

  // A page opened on the chat (?prefill=: a Daily Overview "Do it", "Chat
  // about this project") brings it into view at once, but the section above
  // it (Connections) loads after the page and pushes it down. So the chat is
  // held in view: each time the page's layout changes (a section or the
  // chat's own turn swaps in), it is brought back, until the user scrolls or
  // acts on the page outside the chat box.
  var chatHold = null;
  // The sections above the chat have loaded well before this: the hold ends
  // on its own then, so a page scrolled some way the release events below
  // don't see (dragging its scrollbar) is never pulled back for good.
  var CHAT_HOLD_MAX_MS = 12000;
  var chatHoldTimer = null;

  function holdChatInView() {
    revealChat();
    if (chatHold || !window.ResizeObserver) return;
    chatHold = new ResizeObserver(function () { revealChat(); });
    chatHold.observe(document.body);
    chatHoldTimer = window.setTimeout(endChatHold, CHAT_HOLD_MAX_MS);
  }

  function endChatHold() {
    if (!chatHold) return;
    chatHold.disconnect();
    chatHold = null;
    window.clearTimeout(chatHoldTimer);
  }

  function releaseChat(event) {
    if (!chatHold) return;
    // Typing in the chat box, or clicking in it (Send), keeps the chat held;
    // scrolling the page from over it doesn't.
    var target = event.target;
    var inChatBox = !!(target && target.closest && target.closest("form.chat-input"));
    if (inChatBox && (event.type === "keydown" || event.type === "mousedown" || event.type === "pointerdown")) return;
    endChatHold();
  }

  ["wheel", "touchmove", "mousedown", "pointerdown", "keydown"].forEach(function (type) {
    document.addEventListener(type, releaseChat, { capture: true, passive: true });
  });

  // The chat each send or Retry was sent from, and a send's text as the box
  // showed it. htmx hands this event's detail (the request config) to
  // htmx:beforeSwap and htmx:afterRequest as detail.requestConfig.
  var chatOfRequest = new WeakMap();
  // The box's last send (hx-sync lets one go at a time).
  var lastSend = null;

  document.body.addEventListener("htmx:configRequest", function (e) {
    var elt = e.detail && e.detail.elt;
    if (!postsChatMessage(elt)) return;
    var sentFrom = chatAtSend();
    var input = elt.matches("form.chat-input") && chatInput();
    if (input) {
      sentFrom.text = input.value;
      nameSubmission(sentFrom, e.detail.parameters);
      lastSend = sentFrom;
    }
    chatOfRequest.set(e.detail, sentFrom);
  });

  // Each send from the box has a name of its own (submission_id), and
  // /chat/send runs a name once. A send that got no answer, or a server
  // error, may have gone in all the same: these keep their names, so the same
  // message sent again (text, files and chat) is known there as that send.
  // Only for a short while, and only until the chat answers another send: the
  // same words after that are a new message.
  var lostSends = [];
  var LOST_SEND_MS = 2 * 60 * 1000;
  // A /stop stops what runs when it is sent: each one is a new one.
  var STOP_COMMAND = /^\s*\/stop(?:\s|$)/i;

  function randomName() {
    var name = "";
    // crypto.randomUUID needs HTTPS, which the dashboard may not have.
    var random = window.crypto && window.crypto.getRandomValues ? window.crypto.getRandomValues(new Uint8Array(16)) : null;
    for (var i = 0; i < 16; i++) {
      var byte = random ? random[i] : Math.floor(Math.random() * 256);
      name += (byte < 16 ? "0" : "") + byte.toString(16);
    }
    return name;
  }

  function nameSubmission(sentFrom, parameters) {
    var uploads = window.HermesChatFiles ? window.HermesChatFiles.uploads(sentFrom.text) : [];
    sentFrom.files = uploads.map(function (upload) { return upload.id; }).join(" ");
    var lost = !STOP_COMMAND.test(sentFrom.text) && lostSends.filter(function (send) {
      return Date.now() - send.lostAt < LOST_SEND_MS && send.text === sentFrom.text && send.files === sentFrom.files &&
        sentFromChatOnScreen(send);
    })[0];
    sentFrom.submission = lost ? lost.submission : randomName();
    parameters.submission_id = sentFrom.submission;
  }

  document.body.addEventListener("htmx:afterRequest", function (e) { settleSubmission(e.detail || {}); });

  // No htmx event about a send whose page was left meanwhile (hx-boost)
  // reaches the body: its own request says how it ended.
  document.body.addEventListener("htmx:beforeRequest", function (e) {
    var detail = e.detail || {};
    if (!detail.xhr || !detail.requestConfig || !chatOfRequest.has(detail.requestConfig)) return;
    detail.xhr.addEventListener("loadend", function () { settleSubmission(detail); });
  });

  // Whether the dashboard answered a send, taken or refused. With no answer
  // (status 0), or a server error, it may have gone in all the same.
  function isAnswered(xhr) {
    return !!xhr && xhr.status > 0 && xhr.status < 500;
  }

  function settleSubmission(detail) {
    var sentFrom = detail.requestConfig && chatOfRequest.get(detail.requestConfig);
    if (!sentFrom || !sentFrom.submission) return;
    var answered = isAnswered(detail.xhr);
    lostSends = lostSends.filter(function (send) {
      var sameChat = send.chat === sentFrom.chat || (!!send.conversation && send.conversation === sentFrom.conversation);
      return send.submission !== sentFrom.submission && !(answered && sameChat);
    });
    if (answered) return;
    sentFrom.lostAt = Date.now();
    lostSends.push(sentFrom);
  }

  // A note about a send, in the status line under the chat box, where it
  // takes the place of the slash command menu. The next command status (a
  // keystroke, focusing the box) replaces it.
  function showSendNote(label, note) {
    var status = commandStatus();
    if (!status) return;
    setMenuOpen(chatInput(), commandMenu(), false);
    clearCommandStatus();
    status.hidden = false;
    appendTextElement(status, "span", "chat-command-status-label", label).dataset.sendNote = "";
    appendTextElement(status, "span", "muted", note);
  }

  function clearSendNote() {
    var status = commandStatus();
    if (status && status.querySelector("[data-send-note]")) clearCommandStatus();
  }

  function unsentNotes() {
    return document.getElementById("chat-unsent");
  }

  // A message a send did not deliver, or may not have, whose text the box no
  // longer holds for it (its chat was left, or the box was changed while it
  // was sending) is kept in a note under the box: the only copy left. The
  // slash status and the next send leave it; it goes when it is put back in
  // the box or dismissed. Its text shows clamped (app.css); "Put it back"
  // puts all of it (shown: as the box showed it) back, and a draft the box
  // held then takes its place in a note of its own, so neither is lost.
  // Its files come and go with it (HermesChatFiles.setAside): *message* has
  // the ids its send named, or none for a draft, whose files are those beside
  // the box, and the number of the chat it is for. They show beside the box
  // of that chat again once the note is gone with its page (see carryNotes).
  function showUnsentNote(label, message, reason) {
    var notes = unsentNotes();
    if (!notes) return;
    var chatFiles = window.HermesChatFiles;
    var files = chatFiles && chatFiles.setAside ? chatFiles.setAside(message.files, function () {
      return unsentNotes() !== notes && isOpenAgain(message.chat);
    }, message.filesStay) : null;
    if (files && !message.filesStay) {
      reason += (files.names.length === 1 ? " Its file goes" : " Its files go") + " back with it: " +
        files.names.join(", ") + ".";
    }
    var note = document.createElement("div");
    note.className = "chat-unsent-note";
    appendTextElement(note, "span", "chat-command-status-label", label);
    appendTextElement(note, "code", "chat-unsent-text", message.shown);
    appendTextElement(note, "span", "chat-unsent-reason muted", reason);
    var putBack = appendTextElement(note, "button", "copy-btn chat-unsent-put-back", "Put it back in the box");
    putBack.type = "button";
    var dismiss = appendTextElement(note, "button", "copy-btn chat-unsent-dismiss", "✕");
    dismiss.type = "button";
    dismiss.setAttribute("aria-label", "Dismiss this message");
    putBack.addEventListener("click", function () {
      var input = chatInput();
      if (!input) return;
      var draft = isOnItsWay(input.value) ? "" : input.value;
      fillChatInput(input, message.text);
      var isOther = !BLANK_TEXT.test(draft) && draft !== input.value;
      // Files alone are a draft too, when this message has its own.
      var makesRoom = isOther || (files && files.meetOthers());
      // Files of its own that stayed beside the box don't go with the draft,
      // unless the draft is this message reworded.
      if (files && !(isOther && isReworded(message.text, draft))) files.hide();
      if (makesRoom) keepDraft(draft);
      if (files) files.putBack();
      dropUnsentNote(note);
    });
    dismiss.addEventListener("click", function () {
      if (files) files.remove();
      dropUnsentNote(note);
    });
    notes.appendChild(note);
    notes.hidden = false;
    keptNotes.push({ note: note, chat: message.chat });
  }

  // The notes made here, each with the number of the chat it is for.
  var keptNotes = [];

  // Another Hermes page comes without the notes of the one that was left. No
  // page can open a chat again that never got a session, so a note for one
  // comes along, with its files: on their own, those showed in any new chat,
  // and went with a message they were not meant for.
  function carryNotes() {
    var notes = unsentNotes();
    if (!notes) return;
    keptNotes = keptNotes.filter(function (kept) {
      if (!kept.note.parentElement) return false;  // put back or dismissed
      if (kept.note.parentElement === notes) return true;
      if (sessionOfChat[kept.chat]) return false;
      notes.appendChild(kept.note);
      notes.hidden = false;
      return true;
    });
  }

  document.body.addEventListener("htmx:afterSwap", carryNotes);

  // What the box held, its text and the files beside it, when another message
  // takes its place there.
  function keepDraft(draft) {
    showUnsentNote("Draft", { shown: draft, text: draft, chat: currentChat() }, " — moved out of the box to make room.");
  }

  // Focus goes back to the box, not to <body> with the note's button.
  function dropUnsentNote(note) {
    var notes = unsentNotes();
    if (notes && note.parentElement === notes) notes.removeChild(note);
    if (notes && !notes.firstChild) notes.hidden = true;
    var input = chatInput();
    if (!input) return;
    input.focus();
    placeCaretAtEnd(input);
  }

  // While a send is in flight (htmx marks the form htmx-request), hx-sync
  // drops another from the form, so a second Enter never sends twice. The
  // dropped send's text stays in the box (see below), and this says why
  // nothing happened. htmx:confirm fires before hx-sync drops a request. A
  // blank one would not have been sent anyway (see BLANK_TEXT): nothing to say.
  document.body.addEventListener("htmx:confirm", function (e) {
    var form = e.detail && e.detail.elt;
    if (!form || !form.matches || !form.matches("form.chat-input")) return;
    var input = form.querySelector("[name=text]");
    if (form.classList.contains("htmx-request") && input && !BLANK_TEXT.test(input.value)) {
      showSendNote("Still sending", " — your previous message is on its way. Send this one once it's in.");
    }
  });

  // Whether *text*, in the box, is that of a send still on its way. It is no
  // draft: the send keeps it itself if it fails (see below).
  function isOnItsWay(text) {
    var form = document.querySelector("form.chat-input");
    return !!form && form.classList.contains("htmx-request") && !!lastSend && lastSend.text === text;
  }

  // Whether the box still holds a send's text, as it showed it when sent.
  function sentTextInBox(sentFrom) {
    var input = chatInput();
    return !!input && input.value === sentFrom.text;
  }

  // Whether *now*, in the box, is the message *sent* reworded there: all of it
  // still stands, with more around it, or more than half of it does, at the
  // text's start and end. An edit in place leaves that; another message typed
  // over it does not. Of files alone (no text), any text is another message.
  function isReworded(sent, now) {
    sent = sent.toLowerCase();
    now = now.toLowerCase();
    if (!BLANK_TEXT.test(sent) && now.indexOf(sent) >= 0) return true;
    var room = Math.min(sent.length, now.length);
    var start = 0;
    while (start < room && sent[start] === now[start]) start += 1;
    var end = 0;
    while (end < room - start && sent[sent.length - 1 - end] === now[now.length - 1 - end]) end += 1;
    return (start + end) * 2 > sent.length;
  }

  // What lostSends is good for, as the user is told it.
  var REPEAT_IS_SAFE = " If it is the next message you send here, within 2 minutes, it won't run twice.";

  // A send or Retry the dashboard never answered, or answered with a server
  // error (its card reads "Couldn't load this section"), says so in the chat
  // the way a busy chat's 409 does. A message the box no longer holds is in
  // the note under it (see the chat form's htmx:afterRequest).
  function showSendFailure(detail, problem, when) {
    var msgs = chatMessages();
    if (!msgs) return;
    var bubble = document.createElement("div");
    bubble.className = "msg hermes failed";
    bubble.setAttribute("role", "alert");
    var sentFrom = chatOfRequest.get(detail.requestConfig);
    var what = !detail.requestConfig.elt.matches("form.chat-input") ?
      " The retry may not have been sent. Use Retry again " + when + ": it is safe to." : sentTextInBox(sentFrom) ?
      " Your message may not have been sent. It's still in the box: send it again " + when + "." + REPEAT_IS_SAFE :
      " Your message may not have been sent. It's in the note under the box: put it back and send it again " + when +
        "." + REPEAT_IS_SAFE;
    appendTextElement(bubble, "div", "msg-body", problem + what);
    msgs.appendChild(bubble);
    scrollBottom();
  }

  document.body.addEventListener("htmx:trigger", function (e) {
    rememberPick(e.target);
  });

  // htmx:confirm fires on every trigger, before hx-sync or an element's own
  // request in flight can hold the request back, so a pick counts at once.
  document.body.addEventListener("htmx:confirm", function (e) {
    rememberCostPeriodPick(e.detail);
    rememberSessionPick(e.detail);
  });

  // htmx:afterRequest fires however a request ends (an answer, no answer, an
  // abort); detail.successful is true only for an answer that isn't an error.
  document.body.addEventListener("htmx:afterRequest", function (e) {
    if (e.detail && !e.detail.successful) {
      revertFailedCostPeriodPick(e.detail);
      revertFailedAgentPick(e.detail);
      revertFailedPick(e.detail);
    }
  });

  document.body.addEventListener("htmx:beforeSwap", function (e) {
    var detail = e.detail || {};
    allowDashboardErrorSwap(detail);
    if (isSupersededPick(detail)) detail.shouldSwap = false;
    dropStaleCostPeriod(detail);
    keepUnchangedError(detail);
    // Its out-of-band parts (#chat-session-id) are dropped with it.
    if (isStaleSessionLoad(detail)) {
      detail.shouldSwap = false;
      return;
    }
    if (dropMissingSessionLoad(detail)) return;
    var sentFrom = detail.requestConfig && chatOfRequest.get(detail.requestConfig);
    if (sentFrom && !answerGoesOnScreen(sentFrom, detail)) {
      keepOutOfChat(detail, sentFrom);
      return;
    }
    if (sentFrom && detail.xhr && detail.xhr.status >= 500) {
      detail.shouldSwap = false;
      showSendFailure(detail, "The dashboard hit an error (HTTP " + detail.xhr.status + ").", "in a moment");
      return;
    }
    if (sentFrom && detail.shouldSwap) clearViewOnlyTranscript(detail);
    if (sentFrom && detail.shouldSwap && !detail.isError) dropEarlierSessionPick(sentFrom);
    rememberRetryFocus(detail);
    rememberSectionFocus(detail);
    rememberSideScroll(detail);
    // Your own message should come into view even if you'd scrolled up.
    markChatPinnedState(detail.target, isChatFormRequest(detail));
  });

  document.body.addEventListener("htmx:sendError", function (e) {
    var detail = e.detail || {};
    var sentFrom = detail.requestConfig && chatOfRequest.get(detail.requestConfig);
    if (sentFrom && sentFromChatOnScreen(sentFrom)) {
      showSendFailure(detail, "The dashboard could not be reached.", "once it is back");
    }
  });

  // What a task box sent, by request. A saved toggle swaps nothing
  // (partials/project_task.html), so the box's default (its checked
  // attribute) is moved on to the state it saved.
  var checkedOfRequest = new WeakMap();

  document.body.addEventListener("htmx:configRequest", function (e) {
    var box = e.detail && e.detail.elt;
    if (box && box.matches && box.matches('input[type="checkbox"]')) checkedOfRequest.set(e.detail, box.checked);
  });

  document.body.addEventListener("htmx:afterRequest", function (e) {
    var detail = e.detail || {};
    if (detail.successful && checkedOfRequest.has(detail.requestConfig)) {
      detail.requestConfig.elt.defaultChecked = checkedOfRequest.get(detail.requestConfig);
    }
  });

  // An action's error answer (swapped nowhere: see allowDashboardErrorSwap),
  // or no answer at all.
  document.body.addEventListener("htmx:responseError", function (e) {
    showActionError(e.detail || {});
  });

  document.body.addEventListener("htmx:sendError", function (e) {
    showActionError(e.detail || {});
    showLoadError(e.detail || {});
  });

  document.body.addEventListener("htmx:afterSwap", function (e) {
    var root = e.detail.target;
    if (!root || !root.querySelectorAll) return;
    // The Hermes nav link (hx-boost) swaps the page in without a
    // DOMContentLoaded: the chat to come back to is read here, before
    // markOpenSession below remembers the new, empty chat in its place.
    if (bringsInNewChat(root)) readChatToRestore();
    restoreRetryFocus(root, e.target);
    restoreSectionFocus(root);
    rememberShownError(root, e.detail.xhr);
    restoreSideScroll(root);
    root.querySelectorAll("[data-stream-url]").forEach(streamInto);
    if (isFailedSessionLoad(e.detail)) leaveChat();
    else if (isSessionLoad(root, e.detail.pathInfo && e.detail.pathInfo.requestPath)) {
      attachKeptOutRuns(root);
      // Its replies are seen once they are on screen (a load dropped for a
      // later pick never shows them), and only in a chat it continues. htmx
      // fires afterSwap on each element the swap put in, out-of-band ones
      // included: this says so once, for the chat box itself.
      if (e.target === root) markChatSeen(chatSessionId(), chatShownUpTo());
    }
    initChatCommandAutofill(root);
    if (shouldScrollAfterChatSwap(root)) scrollBottom();
    if (root.dataset) delete root.dataset.chatWasNearBottom;
    // Opening a past session, /new and "Plan with Hermes" clear the project
    // context out-of-band (chat_messages.html, chat_session_reset.html).
    var context = document.getElementById("chat-project-context");
    if (isChatSwapTarget(root) && context && !context.value) forgetProjectInUrl();
    // They also take the turn the pill points at off the screen.
    if (newResponseTurn && !newResponseTurn.isConnected) hideNewResponseIndicator();
    markOpenSession();
    updateWorkingStrip();
    applySessionStates();
    if (chatToRestore !== null && root.querySelector && root.querySelector(".sess")) restoreOpenChat();
  });

  // Until the chat's first run reports its session id, a send names that run,
  // so the server answers 409 while it is busy (or continues its session once
  // it is over) instead of starting a second session. A Retry names it too:
  // a turn that failed before it got a session is retried in the chat's.
  document.body.addEventListener("htmx:configRequest", function (e) {
    var elt = e.detail && e.detail.elt;
    if (!elt || !elt.matches) return;
    if (!elt.matches("form.chat-input") && !elt.matches("[data-run-retry] button") &&
        !elt.matches("[data-command-confirm] button")) return;
    var sessionInput = document.getElementById("chat-session-id");
    var pendingJob = sessionInput && !sessionInput.value && sessionInput.dataset.pendingJob;
    if (pendingJob) e.detail.parameters.pending_job = pendingJob;
  });

  // What Python's str.strip() strips (JS's \s differs: it takes U+FEFF and
  // leaves U+001C-U+001F and U+0085). /chat/send answers a message of
  // nothing else with 204 and starts nothing.
  var BLANK_TEXT = /^[\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$/;

  // So a blank send ("required" lets spaces through) is not sent at all.
  // Files alone are a message (chat_files.js names them in `attachment`).
  document.body.addEventListener("htmx:beforeRequest", function (e) {
    var detail = e.detail || {};
    var form = detail.elt;
    var parameters = detail.requestConfig && detail.requestConfig.parameters;
    if (!form || !form.matches || !form.matches("form.chat-input") || !parameters) return;
    var files = parameters.attachment && parameters.attachment.length;
    if (BLANK_TEXT.test(parameters.text || "") && !files) e.preventDefault();
  });

  // An accepted send or Retry that started a run, or reset the chat's
  // session: the running-jobs view shows it now rather than at its next
  // poll, and so do the past-sessions lists when the chat's session changed.
  // A run that started changes no row yet (Hermes hasn't stored the prompt):
  // the state poll lights its dot, and its end refreshes the lists. A reply
  // web chat gives itself (/status, /help, /cron) changed neither, nor did a
  // 204. The answer counts as it came, also when the chat it was sent from
  // has been left.
  document.body.addEventListener("htmx:afterRequest", function (e) {
    var detail = e.detail || {};
    if (!detail.successful || !isChatFormRequest(detail) || !detail.xhr) return;
    var answer = parseAnswer(detail.xhr.responseText);
    if (answer.querySelector("#chat-session-id")) notifySessionsUpdated();
    else if (answer.querySelector("[data-stream-url]")) notifyJobsUpdated();
    // It may have changed the chat's queue (/queue rm or clear, /stop, a
    // message that interrupted the run): the turns waiting in it have no
    // stream to say so.
    checkQueuedTurns();
  });

  // Where focus goes once the Retry it was on hides: the new attempt's run
  // summary (the chat stays pinned to its end), else the chat box.
  function focusAfterRetry(newAttempt) {
    var msgs = chatMessages();
    var summaries = newAttempt && msgs ? msgs.querySelectorAll(".agent-turn .agent-run-summary") : [];
    if (summaries.length) {
      summaries[summaries.length - 1].focus({ preventScroll: true });
      return;
    }
    var input = chatInput();
    if (!input) return;
    input.focus();
    placeCaretAtEnd(input);
  }

  // A Retry turned down for good: a 410 means the run is gone (the dashboard
  // restarted, or it was pruned), and a 409 names why (X-Retry-Rejected): it
  // was refused, already retried, or never failed. Only a busy chat's 409
  // can work later.
  function isRetryTurnedDown(xhr) {
    if (!xhr) return false;
    if (xhr.status === 410) return true;
    return xhr.status === 409 && (xhr.getResponseHeader("X-Retry-Rejected") || "busy") !== "busy";
  }

  // A Retry turned down because its message was sent again since hands
  // nothing back: sent from the box as well, it would run once more. That is
  // one already retried ("retried": in another tab, or here, when the first
  // Retry's answer got lost), or one whose Daily Overview hand-off is
  // running again or done: a suggestion runs once, and its prompt would only
  // be refused. chat_send takes a refused hand-off's prompt out of the box
  // (X-Chat-Clear-Text) for the same reason.
  var SENT_AGAIN_REJECTIONS = ["retried", "handoff_running", "handoff_done"];

  function retryHandsTextBack(xhr) {
    return SENT_AGAIN_REJECTIONS.indexOf(xhr.getResponseHeader("X-Retry-Rejected")) < 0;
  }

  // A retried turn's new attempt is below it: one retry per failed run. A
  // Retry turned down for good is not offered again (each click only added
  // the same error): the message goes back in the box instead, unless it was
  // sent again since (see retryHandsTextBack).
  document.body.addEventListener("htmx:afterRequest", function (e) {
    var detail = e.detail || {};
    var button = detail.elt;
    var retry = button && button.closest && button.closest("[data-run-retry]");
    var turnedDown = isRetryTurnedDown(detail.xhr);
    if (!retry || !(detail.successful || turnedDown)) return;
    var hadFocus = document.activeElement === button;
    retry.hidden = true;
    if (turnedDown && retryHandsTextBack(detail.xhr)) restoreTurnText(retry.closest(".agent-turn"));
    // Keyboard focus moves on rather than falling to <body> with the button.
    if (hadFocus) focusAfterRetry(!turnedDown);
  });

  // A ?prefill= (the daily overview "Do it" prompt: paragraphs and a fenced
  // JSON payload), a retry's or an unsent message's text goes into the box as
  // written, line breaks and all: the box is a textarea, and sends what it shows.
  function fillChatInput(input, text) {
    input.value = text;
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }

  // Text taller than the grown box (about eight lines) or wider than it.
  function textOverflowsBox(input) {
    return input.scrollHeight > input.clientHeight + 1 || input.scrollWidth > input.clientWidth + 1;
  }

  // A ?prefill= the box can't show whole ("Ask Hermes to fix" is ~800
  // characters, more than the box's eight lines on a phone) is shown in full
  // above it (#chat-prefill), as Send will send it, to read first. It follows
  // the box as it is edited, and goes once the box is emptied or the send
  // goes in.
  var prefillPreviewOn = false;

  function showPrefillPreview(input) {
    if (!document.getElementById("chat-prefill")) return;
    if (!textOverflowsBox(input)) return;
    prefillPreviewOn = true;
    updatePrefillPreview(input);
  }

  function updatePrefillPreview(input) {
    var preview = document.getElementById("chat-prefill");
    if (!prefillPreviewOn || !preview) return;
    if (BLANK_TEXT.test(input.value)) {
      dropPrefillPreview();
      return;
    }
    preview.querySelector("[data-prefill-text]").textContent = input.value;
    preview.hidden = false;
  }

  function dropPrefillPreview() {
    prefillPreviewOn = false;
    var preview = document.getElementById("chat-prefill");
    if (preview) preview.hidden = true;
  }

  document.addEventListener("input", function (event) {
    if (prefillPreviewOn && event.target === chatInput()) updatePrefillPreview(event.target);
  });

  // A send that went in clears its text from the box, and only its own text:
  // a draft typed while it was in flight (a slow /insights), in a chat opened
  // meanwhile, or dropped by hx-sync stays. A send that was not sent keeps
  // its text, as its error says, in the chat it was meant for. Text sent from
  // a chat the user has since left does not stay either way: Enter would send
  // it into the chat on screen. That chat shows nothing of the failure (see
  // keepOutOfChat). Nor does the prompt of a Daily Overview hand-off refused
  // because its suggestion runs or is done (X-Chat-Clear-Text): sent again,
  // it would only be refused again.
  // A message that was not sent and is not in the box for it (its chat was
  // left, or the box was changed while it was sending) is kept in a note
  // under the box, to put back (showUnsentNote). Its files wait there too:
  // beside the box, the next message would take them along. Only in its own
  // chat, with the same message reworded in the box (isReworded), or nothing
  // yet, they stay beside it. The note calls a message "not sent" only when
  // the dashboard said so: any other may have gone in, and sent again it can
  // run twice (lostSends knows it for a while, and only in its own chat).
  // A send that went in also takes the page's ?prefill= out of the address
  // (ONE_SHOT_PARAMS): a reload or Back then comes back to this chat, not to
  // a new one with the prompt in the box again.
  document.body.addEventListener("htmx:afterRequest", function (e) {
    var detail = e.detail || {};
    var form = detail.elt;
    if (!form || !form.matches || !form.matches("form.chat-input")) return;
    var spent = detail.successful || !!(detail.xhr && detail.xhr.getResponseHeader("X-Chat-Clear-Text"));
    if (spent) {
      forgetUrlParams(ONE_SHOT_PARAMS);
      dropPrefillPreview();
    }
    clearSendNote();
    var sentFrom = detail.requestConfig && chatOfRequest.get(detail.requestConfig);
    if (!sentFrom) return;
    var leftChat = !sentFromChatOnScreen(sentFrom);
    var inBox = sentTextInBox(sentFrom);
    var input = form.querySelector("[name=text]");
    if (input && inBox && (spent || leftChat)) {
      input.value = "";
      input.dispatchEvent(new Event("input", { bubbles: true }));
      setMenuOpen(input, commandMenu(), false);
    }
    if (spent || (inBox && !leftChat)) return;
    var parameters = detail.requestConfig.parameters || {};
    var why = leftChat ? "it was meant for the chat you left." : "it is no longer in the box.";
    var refused = isAnswered(detail.xhr);
    showUnsentNote(refused ? "Not sent" : "Unsure", {
      shown: sentFrom.text,
      text: parameters.text || sentFrom.text,  // as it was sent, line breaks and all
      files: parameters.attachment || [],
      filesStay: !leftChat && !!input && (BLANK_TEXT.test(input.value) || isReworded(sentFrom.text, input.value)),
      chat: sentFrom.chat
    }, refused ? " — " + why :
      " — it may not have been sent, and " + why + " Look in Past sessions first: it may have gone in.");
  });


  // ---- Commands web chat does in Hermes's place (round 14) ----

  // /hermes?session=<id>: the chat a link names (see readChatToRestore).
  function linkedChatSession() {
    return new URLSearchParams(location.search).get("session") || "";
  }

  // A link to a chat in a command's answer (/sessions, /resume, /agents,
  // /bg, /branch: partials/chat_command_view.html) opens it here, as its
  // Past sessions row does. A click that asks for another tab or window is
  // the browser's: the link's href opens the chat on a page of its own.
  document.addEventListener("click", function (event) {
    var link = event.target && event.target.closest && event.target.closest("a[data-open-session]");
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey || !chatMessages()) return;
    event.preventDefault();
    openChatSession(link.dataset.openSession);
  });

  // What a command's answer does once it is in the chat (data-command-view):
  // /resume and /branch open the chat they name, /save starts its download,
  // /queue edit and move show the chat's queue as it is now, and /copy,
  // /paste, /image and /timestamps do their part in the browser
  // (data-client). Each answer does so once. One answered after its chat was
  // left never lands here (keepOutOfChat), so it does nothing.
  function runCommandViews(root) {
    var msgs = chatMessages();
    if (!msgs || !root || (root !== msgs && !(root.closest && root.closest("#chat-msgs")))) return;
    Array.prototype.forEach.call(msgs.querySelectorAll("[data-command-view]"), function (view) {
      if (view.dataset.commandViewDone) return;
      view.dataset.commandViewDone = "1";
      if (view.dataset.queueSync) {
        try { syncQueuedTurns(JSON.parse(view.dataset.queueSync)); }
        catch (_err) { /* an answer from another dashboard version: the bubbles stay */ }
      }
      if (view.dataset.client) {
        var client = null;
        try { client = JSON.parse(view.dataset.client); }
        catch (_err) { client = null; }
        if (client) runBrowserCommand(view, client);
      }
      var download = view.querySelector("a[data-save-download]");
      if (download && download.click) download.click();
      var open = view.dataset.autoOpenSession;
      if (open) {
        openChatSession(open);
        notifySessionsUpdated();
      }
    });
  }

  document.body.addEventListener("htmx:beforeSwap", function (e) {
    noteNewMessages(e.detail);
  });

  document.body.addEventListener("htmx:afterSwap", function (e) {
    stampNewMessages();
    runCommandViews(e.detail && e.detail.target);
    if (timestampsShown()) showMessageTimes();
  });


  // ---- Commands done in the browser: /copy, /paste, /image, /timestamps ----

  // Hermes's replies on screen, oldest first: the final response of each of
  // its turns, live or from the chat's history. Not a command's answer (web
  // chat's own, or Hermes's to one of its commands: data-command-turn), nor
  // a turn still running (its card is hidden until its answer is in).
  function hermesReplyBodies() {
    var msgs = chatMessages();
    if (!msgs) return [];
    return Array.prototype.filter.call(msgs.querySelectorAll(".final-response [data-final-body]"), function (body) {
      var card = body.closest(".final-response");
      if (!card || card.hidden || body.closest(".agent-turn[data-command-turn], .command-output")) return false;
      return /\S/.test(body.textContent || "");
    });
  }

  // /copy [N]: Hermes's Nth-last reply to the clipboard, as its Copy
  // response copies it. {ok, message} for the answer's status line.
  function copyHermesReply(number) {
    var bodies = hermesReplyBodies();
    var count = bodies.length;
    if (!count) return Promise.resolve({ ok: false, message: "Hermes hasn't replied in this chat yet." });
    if (number > count) {
      return Promise.resolve({ ok: false, message: "This chat shows " + count + " " +
        (count === 1 ? "reply" : "replies") + " from Hermes: /copy " + count + " is its first." });
    }
    var text = responsePlainText(bodies[count - number]);
    return copyTextToClipboard(text).then(function () {
      return { ok: true, message: "Copied to your clipboard (" + text.length + " characters)." };
    }, function () {
      return { ok: false, message: "Your browser didn't let the page copy without a click: press Copy reply." };
    });
  }

  function canReadClipboard() {
    return !!(navigator.clipboard && navigator.clipboard.read && window.HermesChatFiles &&
      window.HermesChatFiles.pasteFromClipboard);
  }

  function runBrowserCommand(view, client) {
    var status = view.querySelector("[data-client-status]");
    function say(message) { if (status) status.textContent = message; }
    if (client.copy) {
      copyHermesReply(Number(client.copy) || 1).then(function (result) { say(result.message); });
    }
    if (client.paste) {
      var box = chatInput();
      if (box && box.focus) box.focus();
      var paste = view.querySelector("[data-paste-image]");
      if (paste && canReadClipboard()) paste.hidden = false;
    }
    if (client.pick_file) {
      // Opens where the browser still counts the send as the user's click;
      // else the answer's Choose a file does (chat_files.js).
      var picker = document.getElementById("chat-file-input");
      if (picker && picker.click) {
        try { picker.click(); } catch (_err) { /* the button is there */ }
      }
    }
    if (client.timestamps) say(setTimestamps(String(client.timestamps)));
  }

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (target && target.nodeType === 3) target = target.parentElement;
    var button = target && target.closest ? target.closest("[data-copy-reply], [data-paste-image]") : null;
    if (!button) return;
    event.preventDefault();
    var view = button.closest("[data-command-view]");
    var status = view && view.querySelector("[data-client-status]");
    function say(message) { if (status) status.textContent = message; }
    if (button.hasAttribute("data-copy-reply")) {
      copyHermesReply(Number(button.getAttribute("data-copy-reply")) || 1).then(function (result) {
        showCopyResult(button, result.ok);
        say(result.message);
      });
    } else if (window.HermesChatFiles && window.HermesChatFiles.pasteFromClipboard) {
      window.HermesChatFiles.pasteFromClipboard().then(say);
    }
  });

  // /timestamps: each message's time, kept per browser. A page that can't
  // keep it (a private window) keeps it until it is left.
  var TIMESTAMPS_KEY = "hermes-os.chatTimestamps";
  var timestampsChoice = false;

  function timestampsShown() {
    try {
      var kept = window.localStorage.getItem(TIMESTAMPS_KEY);
      if (kept === "on" || kept === "off") return kept === "on";
    } catch (_err) { /* no storage here: this page's choice */ }
    return timestampsChoice;
  }

  function applyTimestamps() {
    var body = document.body;
    if (body && body.classList) body.classList.toggle("chat-timestamps", timestampsShown());
    if (timestampsShown()) showMessageTimes();
  }

  // What /timestamps <mode> did, for its answer: "on", "off", "toggle" or
  // "status" (which changes nothing).
  function setTimestamps(mode) {
    if (mode === "on" || mode === "off" || mode === "toggle") {
      var on = mode === "toggle" ? !timestampsShown() : mode === "on";
      timestampsChoice = on;
      try { window.localStorage.setItem(TIMESTAMPS_KEY, on ? "on" : "off"); }
      catch (_err) { /* kept for this page only */ }
      applyTimestamps();
    }
    return timestampsShown() ?
      "On: each message shows its time, in this browser. /timestamps off hides them." :
      "Off: messages don't show their time. /timestamps on shows them, in this browser.";
  }

  function clockText(when) {
    var now = new Date();
    var time = when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (when.toDateString() === now.toDateString()) return time;
    return when.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + time;
  }

  // Each message's time (data-at: when it was sent, or Hermes's answer came;
  // chat_history.html, stampNewMessages) as a <time> in it, shown while
  // timestamps are on (.chat-timestamps, app.css).
  function showMessageTimes() {
    var msgs = chatMessages();
    if (!msgs) return;
    Array.prototype.forEach.call(msgs.querySelectorAll("[data-at]"), function (node) {
      if (node.dataset.timeShown) return;
      var when = new Date(node.dataset.at);
      if (isNaN(when.getTime())) return;
      node.dataset.timeShown = "1";
      var time = document.createElement("time");
      time.className = "msg-time";
      time.dateTime = node.dataset.at;
      time.title = when.toLocaleString();
      time.textContent = clockText(when);
      var actions = node.querySelector(".final-response-actions");
      if (actions) actions.insertBefore(time, actions.firstChild);
      else node.appendChild(time);
    });
  }

  // A send's answer (the message, a command's reply) is stamped with the
  // time it came in: noted before its swap, stamped after. A chat's history
  // carries its own times (chat_history.html).
  var newMessagesFrom = null;

  function noteNewMessages(detail) {
    var msgs = chatMessages();
    newMessagesFrom = msgs && detail && detail.target === msgs && isChatFormRequest(detail) ?
      (msgs.children || []).length : null;
  }

  function stampNewMessages() {
    var msgs = chatMessages();
    if (!msgs || newMessagesFrom === null) return;
    var at = new Date().toISOString();
    Array.prototype.slice.call(msgs.children || [], newMessagesFrom).forEach(function (node) {
      if (node.matches && node.matches(".msg") && node.dataset && !node.dataset.at) node.dataset.at = at;
    });
    newMessagesFrom = null;
  }

  // A browser that keeps timestamps on shows them from the first page.
  if (timestampsShown()) applyTimestamps();

  // The waiting bubbles (a user message and its queued turn) show the
  // chat's queue as /queue edit or move left it: each says its message, in
  // the queue's order, in the places the queued turns had in the chat.
  function syncQueuedTurns(spec) {
    var msgs = chatMessages();
    var jobs = spec && Array.isArray(spec.jobs) ? spec.jobs : [];
    if (!msgs) return;
    var children = Array.prototype.slice.call(msgs.children || []);
    var pairs = [];
    jobs.forEach(function (item) {
      var job = String((item && item.job) || "");
      if (!/^[0-9a-f]+$/.test(job)) return;
      var turn = msgs.querySelector('.agent-turn[data-stream-url="/chat/stream?job=' + job + '"]');
      if (!turn || children.indexOf(turn) < 0) return;
      var user = turn.previousElementSibling;
      if (!user || !user.matches || !user.matches(".msg.user")) user = null;
      var body = user && user.querySelector(".msg-body");
      if (body && typeof item.text === "string") body.textContent = item.text;
      pairs.push({ turn: turn, user: user, at: children.indexOf(turn) });
    });
    if (pairs.length < 2) return;
    // Each takes the place of the one now where it goes.
    var places = pairs.slice().sort(function (a, b) { return a.at - b.at; }).map(function (pair) {
      var place = document.createComment("queued turn");
      msgs.insertBefore(place, pair.user || pair.turn);
      return place;
    });
    pairs.forEach(function (pair, index) {
      if (pair.user) msgs.insertBefore(pair.user, places[index]);
      msgs.insertBefore(pair.turn, places[index]);
    });
    places.forEach(function (place) { msgs.removeChild(place); });
  }

  // /undo: Hermes names the message it took out ("Removed message: …"), and
  // the turn's done says which (fill): it goes back in the chat box to edit
  // and send again, as in Hermes's own apps, unless the box holds a draft or
  // another chat is on screen by now. Its files go back beside the box, in
  // this chat only (also once it is loaded anew, as it is right after this):
  // they were never meant for another one.
  function fillRemovedMessage(data) {
    if (!data || typeof data.fill !== "string") return;
    var files = Array.isArray(data.files) ? data.files : [];
    if (!data.fill && !files.length) return;
    if (!data.session_id || chatSessionId() !== data.session_id) return;
    var box = chatInput();
    if (!box || !BLANK_TEXT.test(box.value)) return;
    if (files.length && window.HermesChatFiles) {
      var undoneIn = chatAtSend();
      window.HermesChatFiles.restore(files, function () { return sentFromChatOnScreen(undoneIn); });
    }
    if (!data.fill) return;
    fillChatInput(box, data.fill);
    showPrefillPreview(box);
  }


  // ---- What each chat is doing, unread replies, and coming back ----

  // Past sessions rows (chat_sessions.html) and the nav's Hermes link carry
  // a dot: a chat running here, waiting on an approval or queued, one
  // running in another Hermes app (the CLI, TUI or desktop), or a reply the
  // user hasn't seen. /chat/sessions/state says which; it is asked every few
  // seconds while the page is visible. Runs that left the screen hold no
  // stream (MAX_BACKGROUND_RUNS), so this is also how the lists learn that
  // one has ended.
  var SESSION_POLL_MS = 5000;
  var NAV_POLL_MS = 15000;
  // Past sessions' first page (sessions.SESSIONS_PAGE).
  var SESSIONS_PAGE = 30;
  var SESSION_STATE_WORDS = {
    running: "running",
    approval: "needs your approval",
    queued: "queued",
    elsewhere: "running in another Hermes app"
  };
  var sessionStates = { list_key: null, sessions: {}, running: 0, approval: 0, unread: 0 };
  var sessionPollTimer = null;
  var BUSY_STATES = ["running", "approval", "queued", "elsewhere"];
  // A chat whose live view ended with the dashboard under a run Hermes had
  // (see failRun), as { session, since }: it is opened again once Hermes has
  // finished a turn in it since the run started. Waiting only until it wasn't
  // busy reloaded it with no answer when a tool call ran over 2 minutes:
  // "elsewhere" only counts what Hermes stored that recently.
  var reopenOnceFinished = null;

  function applySessionStates() {
    Array.prototype.forEach.call(document.querySelectorAll(".sess[data-session-id]"), function (row) {
      if (!row.dataset || !row.classList) return;
      var entry = sessionStates.sessions[row.dataset.sessionId] || {};
      var state = BUSY_STATES.indexOf(entry.state) >= 0 ? entry.state : "";
      if (state) row.dataset.state = state;
      else delete row.dataset.state;
      // The chat on screen is the one being read.
      var unread = !!entry.unread && !isOpenRow(row.dataset.sessionId);
      row.classList.toggle("is-unread", unread);
      var words = [SESSION_STATE_WORDS[state] || "", unread ? "new reply" : ""].filter(Boolean).join(", ");
      var said = row.querySelector && row.querySelector("[data-sess-state-text]");
      if (said) said.textContent = words ? "(" + words + ") " : "";
    });
    // The chat on screen is being read: it counts for no unread mark.
    var unreadCount = Object.keys(sessionStates.sessions).filter(function (sid) {
      return sessionStates.sessions[sid].unread && !isOpenRow(sid);
    }).length;
    var navState = sessionStates.approval ? "approval" : sessionStates.running ? "running" : unreadCount ? "unread" : "";
    var dot = document.querySelector("[data-nav-chat-dot]");
    if (dot) {
      dot.hidden = !navState;
      dot.dataset.state = navState;
    }
    var navText = document.querySelector("[data-nav-chat-text]");
    if (navText) {
      navText.textContent = ({
        approval: " (a chat needs your approval)",
        running: " (a chat is running)",
        unread: " (new replies)"
      })[navState] || "";
    }
    var title = String(document.title || "").replace(/^\(\d+\) /, "");
    document.title = unreadCount ? "(" + unreadCount + ") " + title : title;
  }

  function pollSessionStates() {
    var onChatPage = !!document.getElementById("chat-sessions");
    // Only a page with something to show it on asks (both lists, or the nav).
    if (!window.fetch || (!onChatPage && !document.querySelector("[data-nav-chat-dot]"))) return;
    window.clearTimeout(sessionPollTimer);
    sessionPollTimer = window.setTimeout(pollSessionStates, onChatPage ? SESSION_POLL_MS : NAV_POLL_MS);
    // The turns waiting in a queue on screen have no stream (queuedTurns):
    // this is how they learn that they started, in a hidden tab too, where a
    // run that started unseen would be over, and forgotten by the dashboard,
    // before its turn came for it.
    var queued = queuedTurnsOnScreen().map(streamJobId);
    if (document.hidden && !queued.length) return;
    // Opening another chat ends the wait: that one shows Hermes's answer
    // whenever it is opened again.
    if (reopenOnceFinished && openSessionId() !== reopenOnceFinished.session) reopenOnceFinished = null;
    var awaited = reopenOnceFinished;
    var query = [];
    if (awaited) {
      query.push("session=" + encodeURIComponent(awaited.session), "since=" + encodeURIComponent(awaited.since));
    }
    // As many chats as Past sessions shows ("Show older chats" brings more).
    var listed = document.getElementById("chat-sessions-limit");
    if (listed && listed.value && listed.value !== String(SESSIONS_PAGE)) {
      query.push("limit=" + encodeURIComponent(listed.value));
    }
    // The chat on screen also hears of the runs Hermes starts in it itself.
    var open = onChatPage ? chatSessionId() : "";
    if (open) query.push("chat=" + encodeURIComponent(open));
    if (queued.length) query.push("queued=" + encodeURIComponent(queued.join(",")));
    var url = "/chat/sessions/state" + (query.length ? "?" + query.join("&") : "");
    window.fetch(url, { headers: { Accept: "application/json" } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        if (!data || !data.sessions) return;
        if (Array.isArray(data.left_queue)) followQueuedTurns(data.left_queue);
        var before = sessionStates;
        sessionStates = data;
        if (onChatPage && listOutOfDate(before, data)) notifySessionsUpdated();
        if (awaited && awaited === reopenOnceFinished && data.finished) {
          reopenOnceFinished = null;
          if (openSessionId() === awaited.session) openChatSession(awaited.session);
        }
        if (open && Array.isArray(data.owner_turns)) showOwnerTurns(open, data.owner_turns);
        if (onChatPage) markOpenRows();
        applySessionStates();
      })
      .catch(function () {});
  }

  // What the lists on screen showed when they were rendered
  // (chat_sessions.html): their list_key, "" for a search's results, and the
  // chats that were busy then; null before the first list is in.
  function renderedSessionList() {
    var marker = document.getElementById("chat-sessions-rendered");
    if (!marker || !marker.dataset || marker.dataset.listKey === undefined) return null;
    return {
      key: marker.dataset.listKey || "",
      busy: String(marker.dataset.busy || "").split(" ").filter(Boolean)
    };
  }

  // Whether the lists must be rendered anew for what this poll found: a run
  // that ended changes its row (order, count and time), and a chat new to
  // the list, a reorder or a new title change the list_key. Compared with
  // the list on screen, not with the last poll, so a list rendered since
  // (a run's end on screen refreshes it at once) isn't fetched again: that
  // was 2-3 fetches of Past sessions per turn.
  function listOutOfDate(before, data) {
    var busyNow = function (sid) {
      return !!data.sessions[sid] && BUSY_STATES.indexOf(data.sessions[sid].state) >= 0;
    };
    var rendered = renderedSessionList();
    if (rendered) {
      var ended = rendered.busy.some(function (sid) { return !busyNow(sid); });
      // A search's results have no list_key to compare: the polls' keys are.
      var changed = rendered.key ? rendered.key !== data.list_key
        : before.list_key !== null && before.list_key !== data.list_key;
      return ended || changed;
    }
    if (before.list_key === null) return false;
    var endedSincePoll = Object.keys(before.sessions).some(function (sid) {
      var was = before.sessions[sid].state;
      return BUSY_STATES.indexOf(was) >= 0 && !(data.sessions[sid] && data.sessions[sid].state === was);
    });
    return endedSincePoll || before.list_key !== data.list_key;
  }

  // Runs Hermes started itself in the chat on screen (a /goal or /loop
  // continuation, a heartbeat: /chat/sessions/state's owner_turns): each one
  // the chat doesn't show yet is added at its end, and streams from its start.
  // Its history already shows the ones that were over when it was opened
  // (their data-owner-job markers).
  var ownerTurnsLoading = {};

  function ownerTurnShown(jobId) {
    var msgs = chatMessages();
    if (!msgs) return true;
    var marked = Array.prototype.some.call(msgs.querySelectorAll("[data-owner-job]"), function (node) {
      return node.dataset.ownerJob === jobId;
    });
    return marked || jobsShownInChat().indexOf(jobId) >= 0;
  }

  function showOwnerTurns(sessionId, jobIds) {
    if (!window.fetch) return;
    jobIds.forEach(function (jobId) {
      jobId = String(jobId || "");
      if (!jobId || ownerTurnsLoading[jobId] || ownerTurnShown(jobId)) return;
      ownerTurnsLoading[jobId] = true;
      window.fetch("/partials/chat/owner-turn/" + encodeURIComponent(jobId), { headers: { "HX-Request": "true" } })
        .then(function (response) { return response.ok ? response.text() : ""; })
        .then(function (html) {
          delete ownerTurnsLoading[jobId];
          var msgs = chatMessages();
          // Another chat took the screen meanwhile, or this one shows the run by now.
          if (!html || !msgs || chatSessionId() !== sessionId || ownerTurnShown(jobId)) return;
          var shouldStick = isNearChatBottom();
          var part = parseAnswer(html);
          var turn = part.querySelector("[data-stream-url]");
          Array.prototype.slice.call(part.children).forEach(function (node) {
            msgs.appendChild(node);
            if (window.htmx) window.htmx.process(node);
          });
          if (turn) streamInto(turn);
          if (shouldStick) scrollBottom();
          else if (turn) showNewResponseIndicator(turn);
        }, function () { delete ownerTurnsLoading[jobId]; });
    });
  }

  window.__chatOwnerTurns = { show: showOwnerTurns };

  // Up to when the chat on screen shows its replies, by the server's clock:
  // its history's time (data-seen-at, chat_messages.html), then the end of
  // each run that ended on screen. Kept on #chat-session-id, so it goes with
  // the chat.
  function chatShownUpTo() {
    var field = document.getElementById("chat-session-id");
    return (field && field.dataset.seenAt) || "";
  }

  function showsChatUpTo(sessionId, at) {
    if (!sessionId || !at || chatSessionId() !== sessionId) return;
    if (at > Number(chatShownUpTo())) document.getElementById("chat-session-id").dataset.seenAt = String(at);
  }

  // Says so to the server: a promise, done once it is answered or failed, or
  // null when there is nothing to say.
  function postChatSeen(sessionId, at) {
    if (!sessionId || !window.fetch || document.hidden) return null;
    var options = { method: "POST" };
    if (at) options.body = new URLSearchParams({ at: String(at) });
    return window.fetch("/chat/sessions/" + encodeURIComponent(sessionId) + "/seen", options).catch(function () {});
  }

  // The user has seen the chat on screen, up to *at*: its unread mark goes,
  // also from the row that lists it by its compression tip.
  function markChatSeen(sessionId, at) {
    if (!postChatSeen(sessionId, at)) return;
    var rows = sessionStates.chat === sessionId && Array.isArray(sessionStates.chat_rows) ? sessionStates.chat_rows : [];
    var cleared = 0;
    [sessionId].concat(rows).forEach(function (sid) {
      var entry = sessionStates.sessions[sid];
      if (!entry || !entry.unread) return;
      entry.unread = false;
      cleared += 1;
    });
    if (cleared) {
      sessionStates.unread = Math.max(0, (sessionStates.unread || cleared) - cleared);
      applySessionStates();
    }
  }

  function openChatSession(sessionId) {
    if (!sessionId || !window.htmx || !chatMessages()) return;
    return window.htmx.ajax("GET", "/partials/chat/session/" + encodeURIComponent(sessionId),
      { target: "#chat-msgs", swap: "innerHTML" });
  }

  // A command Hermes rewound the chat's session for (/undo, /retry: the turn
  // carries data-reload-history) reloads the chat once it ends, so what
  // Hermes removed leaves the screen too. The command's own exchange (its
  // answer: "Undid 1 turn…") goes back after the history, unless the history
  // now shows its turn: a /retry's new message names its job (data-job-id).
  // The other command answers the history never has stay (keptCommandExchanges).
  function reloadAfterHistoryCommand(turn, sessionId) {
    if (!turn.dataset || turn.dataset.reloadHistory === undefined || !turn.isConnected) return;
    if (!sessionId || chatSessionId() !== sessionId) return;
    var user = turn.previousElementSibling;
    var exchange = [user && user.matches && user.matches(".msg.user") ? user : null, turn].filter(Boolean);
    var jobId = streamJobId(turn);
    var kept = keptCommandExchanges(chatMessages(), turn);
    Promise.resolve(openChatSession(sessionId)).then(function () {
      var msgs = chatMessages();
      // Another chat (or the same one picked again) took the screen meanwhile.
      if (!msgs || chatSessionId() !== sessionId || turn.isConnected) return;
      restoreCommandExchanges(msgs, kept);
      var shown = jobsShownInChat().indexOf(jobId) >= 0;
      if (!shown) exchange.forEach(function (node) { msgs.appendChild(node); });
      if (!shown || kept.length) scrollBottom();
    }, function () {});
  }

  // The answers in the chat that its history doesn't have, so a reload
  // (reloadAfterHistoryCommand) would take them off the screen: those web
  // chat gave itself (/queue list, /status, a steer's note: a .msg.hermes
  // under the command) and the commands Hermes answered in its own words
  // (/context, /version: data-command-turn), none of which Hermes stores.
  // Each goes back after the turn it followed (restoreCommandExchanges): the
  // turns before it, newest first, by their job, else by their text.
  function isUserBubble(node) {
    return !!node && !!node.matches && node.matches(".msg.user");
  }

  function isCommandAnswer(node) {
    return !!node && !!node.matches && (node.matches(".msg.hermes") || node.matches(".agent-turn[data-command-turn]"));
  }

  function bubbleText(node) {
    var body = node.querySelector && node.querySelector(".msg-body");
    return ((body || node).textContent || "").trim();
  }

  function keptCommandExchanges(msgs, reloading) {
    var nodes = msgs ? Array.prototype.slice.call(msgs.children || []) : [];
    var kept = [];
    var turns = [];
    var seen = {};
    for (var i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      var next = nodes[i + 1];
      if (!isUserBubble(node)) continue;
      if (next === reloading) {
        i++;
        continue;
      }
      if (isCommandAnswer(next)) {
        kept.push({ nodes: [node, next], after: turns.slice() });
        i++;
        continue;
      }
      var text = bubbleText(node);
      seen[text] = (seen[text] || 0) + 1;
      var job = node.dataset && node.dataset.jobId ||
        (next && next.dataset && next.dataset.streamUrl ? streamJobId(next) : "");
      turns.unshift({ job: job, text: text, nth: seen[text] });
    }
    return kept;
  }

  var restoredExchanges = new WeakSet();

  // Where turn *mark* is in the reloaded chat (*nodes*): its user message's
  // index, or -1 when Hermes removed it (or shows it otherwise).
  function findTurn(nodes, mark) {
    var i;
    for (i = 0; mark.job && i < nodes.length; i++) {
      var dataset = nodes[i].dataset || {};
      if (dataset.jobId === mark.job) return i;
      if (dataset.streamUrl && streamJobId(nodes[i]) === mark.job) return isUserBubble(nodes[i - 1]) ? i - 1 : i;
    }
    var seen = 0;
    for (i = 0; i < nodes.length; i++) {
      if (isUserBubble(nodes[i]) && !restoredExchanges.has(nodes[i]) && bubbleText(nodes[i]) === mark.text &&
          ++seen === mark.nth) return i;
    }
    return -1;
  }

  function restoreCommandExchanges(msgs, kept) {
    kept.forEach(function (exchange) {
      var nodes = Array.prototype.slice.call(msgs.children || []);
      var at = -1;
      for (var t = 0; t < exchange.after.length && at < 0; t++) at = findTurn(nodes, exchange.after[t]);
      // Past that turn, and past the answers already put back after it.
      var before = null;
      for (var i = at + 1; i < nodes.length && !before; i++) {
        if (isUserBubble(nodes[i]) && !restoredExchanges.has(nodes[i])) before = nodes[i];
      }
      exchange.nodes.forEach(function (node) {
        restoredExchanges.add(node);
        if (before) msgs.insertBefore(node, before);
        else msgs.appendChild(node);
      });
    });
  }

  // A command web chat asks about first (/yolo, /debug that uploads): the
  // answer's button sends it once; afterwards it says so, and takes no click.
  document.body.addEventListener("htmx:afterRequest", function (e) {
    var elt = e.detail && e.detail.elt;
    if (!elt || !elt.matches || !elt.matches("[data-command-confirm] button")) return;
    if (!e.detail.successful) return;
    elt.disabled = true;
    elt.textContent = "Sent";
  });

  // A page rendered with a stale command list (the registry is being read
  // again: data-stale, see main.py) takes the fresh one once it is in, so
  // the menu doesn't offer what Hermes had days ago. Asked once, and only
  // on a page with a chat menu.
  function refreshStaleCommandCatalog() {
    var node = document.getElementById("chat-command-catalog");
    if (!node || !node.dataset || node.dataset.stale === undefined || !window.fetch) return;
    delete node.dataset.stale;
    window.fetch("/chat/commands", { headers: { Accept: "application/json" } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (catalog) {
        if (!Array.isArray(catalog) || !catalog.length || !node.isConnected) return;
        node.textContent = JSON.stringify(catalog);
        catalogsByNode.delete(node);
        var input = chatInput();
        var menu = commandMenu();
        if (input && menu && !menu.hidden) updateSlashCommandMenu(input, menu);
      })
      .catch(function () {});
  }

  // The chat on screen is remembered, so coming back to the dashboard (a
  // reload, a closed tab, another device's tab left open) brings it back,
  // with its run if one is still going. "+ New chat" is remembered too.
  // Each tab remembers its own (sessionStorage: a reload or the nav link
  // brings back the chat THIS tab showed, not the one another tab opened
  // last); a tab that has none yet, opened anew, takes the chat open last in
  // any tab (localStorage).
  var OPEN_CHAT_KEY = "hermes-os.openChat";
  var chatToRestore = null;

  // Each store on its own: private mode or blocked storage throws, and the
  // other may still work.
  function chatStores() {
    var stores = [];
    ["sessionStorage", "localStorage"].forEach(function (name) {
      try { if (window[name]) stores.push(window[name]); }
      catch (_err) { /* blocked: not remembered there */ }
    });
    return stores;
  }

  // *shared*: localStorage too, as the chat open last in any tab. Where the
  // tab's own store is blocked, localStorage is the only one: always written.
  function storeOpenChat(open, shared) {
    chatStores().forEach(function (store, index) {
      if (index > 0 && !shared) return;
      try { store.setItem(OPEN_CHAT_KEY, open); }
      catch (_err) { /* full or blocked: not remembered there */ }
    });
  }

  // A remembered chat that is gone isn't opened again, in this tab or a new one.
  function forgetOpenChat(sessionId) {
    chatStores().forEach(function (store) {
      try { if (store.getItem(OPEN_CHAT_KEY) === sessionId) store.setItem(OPEN_CHAT_KEY, ""); }
      catch (_err) { /* blocked: nothing was remembered there */ }
    });
  }

  // This tab's chat ("" for a new one) if it has one, else the one open
  // last in any tab; null for none.
  function storedOpenChat() {
    var stores = chatStores();
    for (var i = 0; i < stores.length; i++) {
      try {
        var open = stores[i].getItem(OPEN_CHAT_KEY);
        if (open !== null) return open;
      } catch (_err) { /* blocked: try the next store */ }
    }
    return null;
  }


  // The chat this tab last remembered (null: none yet). Only a change of the
  // tab's chat (one opened, started or left here) makes it the chat a new tab
  // takes: the rows are marked again after every Past sessions refresh, in
  // every tab, and each of those rewrote the shared key with that tab's chat,
  // so a new tab opened whichever chat a list refreshed in last.
  var rememberedHere = null;

  function rememberOpenChat() {
    if (chatToRestore !== null || !chatMessages()) return;
    // A page opened to send something starts a new chat, which isn't one to
    // come back to until it is sent: the chat remembered before it stays.
    var open = openSessionId();
    if (!open && new URLSearchParams(location.search).get("prefill")) return;
    storeOpenChat(open, open !== rememberedHere);
    rememberedHere = open;
  }

  // The chat to come back to, read when the Hermes page comes up: on its
  // first load, or on a boosted visit (bringsInNewChat). It is opened once
  // the Past sessions list is in (restoreOpenChat). A page opened to send
  // something (?prefill=) starts a new chat instead.
  function readChatToRestore() {
    if (!chatMessages() || new URLSearchParams(location.search).get("prefill")) return;
    // A link to a chat (/hermes?session=<id>: a /sessions, /agents or /bg
    // answer opened in a tab of its own) opens that chat. It is used up: a
    // reload then comes back to the chat on screen, as for any other.
    var linked = linkedChatSession();
    if (linked) {
      chatToRestore = linked;
      rememberedHere = null;  // opening a link is opening a chat
      forgetUrlParams(["session"]);
      return;
    }
    // Coming back to it (or to a new chat) opens nothing new: no other
    // tab's choice is undone.
    rememberedHere = storedOpenChat();
    chatToRestore = rememberedHere || null;
  }

  // A swap that brings in the chat box itself, new and empty: a boosted
  // visit to the Hermes page, such as its nav link.
  function bringsInNewChat(root) {
    var msgs = chatMessages();
    return !!msgs && root !== msgs && !!root.querySelector && root.querySelector("#chat-msgs") === msgs &&
      !chatSessionId();
  }

  function restoreOpenChat() {
    var saved = chatToRestore;
    chatToRestore = null;
    if (saved && !openSessionId() && chatMessages() && !chatMessages().children.length) openChatSession(saved);
  }

  // Past sessions has a search box in the side list and in the phone's list
  // (hermes.html): what is typed in one is in the other, so a refresh of the
  // lists (which reads the side one) keeps the search, whichever was used.
  document.addEventListener("input", function (event) {
    var box = event.target;
    if (!box || !box.matches || !box.matches("[data-sessions-q]")) return;
    Array.prototype.forEach.call(document.querySelectorAll("[data-sessions-q]"), function (other) {
      if (other !== box) other.value = box.value;
    });
  });

  // Only a chat it continues: a view-only one is never tracked for unread
  // replies (the server refuses it too).
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) return;
    // What came while the tab was away is not in the transcript on screen:
    // the server hears only of what is, and says itself what is unread.
    // Asked before it has heard, it would call what is on screen unread.
    var told = postChatSeen(chatSessionId(), chatShownUpTo());
    if (told) told.then(pollSessionStates);
    else pollSessionStates();
  });

  document.addEventListener("DOMContentLoaded", function () {
    readChatToRestore();
    pollSessionStates();
  });

  document.addEventListener("DOMContentLoaded", function () {
    initChatCommandAutofill(document);
    document.querySelectorAll("[data-stream-url]").forEach(streamInto);

    // ?prefill= support: used by "Chat about this project" and daily-overview
    // suggestion dispatch. ?autosend=1 submits the prefilled message right
    // after the page opens, for a link the dashboard made (below).
    var params = new URLSearchParams(location.search);
    var prefill = params.get("prefill");
    var autosend = params.get("autosend") === "1" || params.get("auto") === "1";
    var input = document.querySelector("form.chat-input [name=text]");
    var form = input && input.closest("form.chat-input");
    // Only a link the dashboard made sends by itself: /hermes marks the form
    // for one (data-autosend, app/services/autosend.py). Any other ?prefill=
    // (a link from another page) waits in the box for Send.
    autosend = autosend && !!form && form.getAttribute("data-autosend") === "1";
    if (prefill && input) {
      fillChatInput(input, prefill);
      // Sent at once, it is in the chat to read.
      if (!autosend) showPrefillPreview(input);
      holdChatInView();
      input.focus({ preventScroll: true });
      placeCaretAtEnd(input);
    }
    if (prefill && autosend && form) {
      // Remove the one-shot params before submitting so refresh/back doesn't
      // accidentally run the same suggestion a second time.
      forgetUrlParams(ONE_SHOT_PARAMS);
      setTimeout(function () {
        if (form.requestSubmit) form.requestSubmit();
        else form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      }, 150);
    }
  });
})();
