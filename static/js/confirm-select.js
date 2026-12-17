/* A select that saves a global Hermes setting on "change" (the Model card's
   model, the chat's reasoning effort) asks before it saves.

     <select id="chat-effort-select" name="effort" hx-post="/chat/effort"
             hx-trigger="change" hx-confirm="Set the reasoning effort to {value}? …">

   The question names the chosen value in place of {value}. Declining puts
   back the choice the select had: one confirmed while a save is in flight
   (below), else the one that save is saving, else the saved one, the option
   the server rendered as selected (as a form reset would). Declining during a
   save showed the model from before it. Without this script htmx still asks
   its hx-confirm question, just with {value} unfilled.

   Only a pick from the open list counts. A focused, closed native select
   also changes, and fires "change", on one keystroke: type-ahead, or an arrow
   key on Windows and Linux. That asked, and the native dialog's default
   button is OK, so Tab, typing "hello" and Enter set the effort to high; and
   arrowing to a level asked about each level on the way. Such a change is put
   back without a question. The list opens on a click or tap, Space, Alt+Down
   or F4 (an arrow key on a Mac), and keys pressed in an open list are the
   list's, not the select's.

   Enter on a select in a form no longer submits it: Chromium does, so Enter
   on the chat's effort select sent the draft in the chat box.

   A choice confirmed while the select's previous save is still in flight is
   saved after it, without asking again. htmx queues it on the select and
   sends it once that save ends, unless the save's response re-rendered the
   select: htmx drops a request queued on a removed element. So the choice is
   kept and, once that response's swap has settled, put on the new select and
   sent, even if the new select no longer offers it: the Model select offers a
   current model with no sessions yet (one set with "+ Add Model") only while
   it is current, so the save replacing it took it off the list. A select torn
   down any other way (hx-boost navigation away) takes its choice with it:
   loading the page again never saves anything.

   A save that fails (no answer, or an HTTP error, which chat.js reports beside
   the select) puts back the saved choice, or the one confirmed meanwhile,
   which htmx sends next. The select used to keep showing the unsaved choice.

   A save still in flight when its page is left (hx-boost navigation) swaps
   its response into the old page. If the page is back by the time the save
   ends (Home, then Hermes), its box (#chat-effort, #sec-model) loaded before
   the save landed and shows the setting from before it, so it loads again.

   While a save is in flight the select is aria-busy, and looks busy (htmx's
   .htmx-request: see app.css). */
(function () {
  // Select id -> { select, value, label, change, box }: the newest choice
  // confirmed during a save, the "change" htmx queued its request for, and the
  // element the select's saves swap into.
  var confirmedDuringSave = {};
  // Select -> { value, box }: the choice its save in flight is saving, and
  // the element that save swaps into.
  var saving = new WeakMap();
  // The select whose keystroke is being handled: a "change" it fires meanwhile
  // comes from the key (type-ahead, an arrow), not from its list.
  var keyedSelect = null;

  function isSettingSelect(element) {
    return !!element && element.tagName === "SELECT" && element.hasAttribute("hx-confirm");
  }

  function showChoice(select) {
    var queued = confirmedDuringSave[select.id];
    if (queued && queued.select === select) {
      select.value = queued.value;
      return;
    }
    var inFlight = saving.get(select);
    if (inFlight) {
      select.value = inFlight.value;
      return;
    }
    Array.prototype.forEach.call(select.options, function (option) {
      option.selected = option.defaultSelected;
    });
  }

  function onKey(event) {
    var select = event.target;
    if (!isSettingSelect(select)) return;
    if (event.key === "Enter" && select.form) event.preventDefault();
    keyedSelect = select;
    // Runs after the key's default action, and any change it fired.
    setTimeout(function () { keyedSelect = null; });
  }
  // Type-ahead runs on keypress, arrow keys on keydown.
  document.addEventListener("keydown", onKey, true);
  document.addEventListener("keypress", onKey, true);

  document.addEventListener("change", function (event) {
    var select = event.target;
    if (select !== keyedSelect || !event.isTrusted) return;
    event.stopPropagation();  // htmx never sees it
    showChoice(select);
  }, true);

  document.addEventListener("htmx:confirm", function (event) {
    var select = event.detail.elt;
    var question = event.detail.question;
    if (!question || !select || select.tagName !== "SELECT") return;
    event.preventDefault();
    var change = event.detail.triggeringEvent;
    var queued = change && confirmedDuringSave[select.id];
    if (queued && queued.change === change) {
      // htmx sends the choice it queued: it was confirmed when it was made.
      delete confirmedDuringSave[select.id];
      event.detail.issueRequest(true);
      return;
    }
    if (!window.confirm(question.replace("{value}", select.value))) {
      showChoice(select);
      return;
    }
    if (select.id && select.classList.contains("htmx-request")) {
      // Queued by htmx until the save in flight ends.
      confirmedDuringSave[select.id] = {
        select: select, value: select.value, label: select.options[select.selectedIndex].text,
        change: change, box: event.detail.target,
      };
    }
    event.detail.issueRequest(true);
  });

  document.addEventListener("htmx:afterSettle", function (event) {
    var trigger = event.detail.requestConfig && event.detail.requestConfig.triggeringEvent;
    var savedFrom = trigger && trigger.target;
    Object.keys(confirmedDuringSave).forEach(function (id) {
      var queued = confirmedDuringSave[id];
      // While the select that queued it is still there, htmx sends it.
      if (queued.select.isConnected) return;
      if (!queued.box.isConnected) {
        // Torn down with its page (hx-boost navigation away).
        delete confirmedDuringSave[id];
        return;
      }
      // Only the settle of the save whose response re-rendered the select.
      if (savedFrom !== queued.select || event.target !== queued.box) return;
      delete confirmedDuringSave[id];
      var select = document.getElementById(id);
      if (!select || !queued.box.contains(select) || select.value === queued.value) return;
      select.value = queued.value;
      if (select.value !== queued.value) {
        // No longer offered: the current model this save replaced (above). It
        // was offered when it was picked and confirmed; the server checks it
        // as it checks any choice.
        select.prepend(new Option(queued.label, queued.value));
        select.value = queued.value;
      }
      queued = confirmedDuringSave[id] = {
        select: select, value: queued.value, label: queued.label,
        change: new CustomEvent("change", { bubbles: true }), box: queued.box,
      };
      select.dispatchEvent(queued.change);
    });
  });

  // The box a save swaps into is gone when it ends: the page was left, and
  // the response went into the old one. The box now on the page, if any, loads
  // again, unless a save of its own is in flight: its response re-renders it.
  function reloadBox(box) {
    var current = box.id ? document.getElementById(box.id) : null;
    if (!current || !current.hasAttribute("hx-get") || current.querySelector(".htmx-request")) return;
    // A failed load is shown like any load's; the promise needs no handling.
    htmx.ajax("GET", current.getAttribute("hx-get"), { source: current }).catch(function () {});
  }

  // A select's save ended, however it ended. htmx fires htmx:afterRequest on
  // the select, also once the select is gone (re-rendered by the response, or
  // left with its page), so it is heard on the select itself.
  function saveEnded(event) {
    var select = event.currentTarget;
    var save = saving.get(select);
    if (event.target !== select || !save) return;
    saving.delete(select);
    select.removeAttribute("aria-busy");
    if (!save.box.isConnected) reloadBox(save.box);
    else if (!event.detail.successful && select.isConnected) showChoice(select);
  }

  // aria-busy follows htmx's .htmx-request on the select: set just before a
  // save is sent, cleared when its response lands (a select that response
  // re-renders starts idle).
  document.addEventListener("htmx:beforeSend", function (event) {
    var select = event.target;
    if (!isSettingSelect(select)) return;
    select.setAttribute("aria-busy", "true");
    saving.set(select, { value: select.value, box: event.detail.target });
    // Added once: adding the same listener again does nothing.
    select.addEventListener("htmx:afterRequest", saveEnded);
  });
})();
