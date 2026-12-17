/* Expanded project cards (/projects) and project modals (Home, Hermes). Their
   controls sit in a <fieldset class="card-fields">, and their requests share
   one htmx queue (hx-sync on the card or modal), so they run one at a time, in
   click order. A task toggle swaps nothing (partials/project_task.html), so
   quick ticks of several boxes queue behind each other and all land.

   An action marked data-rerenders (add, rename or remove a task, a widget's
   ✕, Add widget, Delete project, the card's "▾ collapse") replaces the whole
   card or modal, and htmx drops a request whose element is gone when its turn
   comes. So from the moment such an action is triggered until its response is
   in, the fieldset is locked (aria-busy): every control outside the action's
   own form or button is disabled, and any other request from it is refused.
   Disabling only once htmx sent the action was too late: behind a toggle
   still in flight it waited in the queue, a box ticked meanwhile queued
   behind it, and was dropped with the old card, its tick undone. Collapse
   too: the collapsed card shows no tasks, but a box ticked while it waited
   was dropped all the same.

   The action's own form stays enabled, so the field you pressed Enter in
   keeps focus: a disabled field drops it to <body>, where the Add widget
   modal's Esc and Tab handlers no longer reach, and keystrokes typed right
   after Enter in "Add a task…" went nowhere. Enter sends the text the field
   held then, also when the action waits in the queue while typing goes on.

   "Add a task…" (data-adds) gives up its text as the add goes out, so what is
   typed next starts the next task (it read "Task ATask B" until the swap).
   Enter pressed there again while the add is pending is not refused: that
   text is taken too, and added once the add is in, from the re-rendered card,
   as if Enter were pressed there. What was typed after the last Enter is put
   into the re-rendered card's field, found by its id (which also lets htmx
   keep focus there). The server gives a refused add's text back in that
   field (actions.py), so it can be fixed and sent again: what was typed after
   it goes after it, and nothing more is sent. An add that failed, or was
   dropped with the old card before it went out, puts everything back.

   An action's hx-confirm question is asked here, when it is triggered (htmx
   would ask only once its turn came), so declining locks nothing.

   Delete project on /projects takes out only its own card, so focus is moved
   here to the card now in its place; and a price chart's range and the
   mining calculator's hashrate outlive a re-render of their card (below). */
(function () {
  var FIELDS = "fieldset.card-fields";
  // fieldset -> the action that locked it: { etc, elt, locked, sent, out,
  // next }. htmx hands the same `etc` to every htmx:confirm of one trigger,
  // also when it fires again as the queued request gets its turn. `sent` is
  // the text field Enter was pressed in and what it held then, `out` whether
  // the request went out, and `next` the texts of later Enters in an add's
  // field, still to be added.
  var pending = new WeakMap();
  // What each text field of a card being re-rendered gets back in the new
  // card, by id: { id, text, next }.
  var carried = [];

  function isTextField(el) {
    return !!el && ((el.tagName === "INPUT" && el.type === "text") || el.tagName === "TEXTAREA");
  }

  function fieldsOf(el) {
    return el && el.closest ? el.closest(FIELDS) : null;
  }

  // An "Add a task…" form's add.
  function adds(action) {
    return !!action.sent && action.elt.hasAttribute("data-adds");
  }

  // What was typed into an add's field after its last Enter: the field, less
  // the add's own text while that has not gone out.
  function typedAfter(action) {
    var value = action.sent.field.value;
    var text = action.sent.value;
    return !action.out && value.indexOf(text) === 0 ? value.slice(text.length) : value;
  }

  // Everything typed into an add's field that was not added, in order.
  function untaken(action) {
    return action.sent.value + action.next.join("") + typedAfter(action);
  }

  function lock(fields, detail) {
    var action = detail.elt;
    var focused = document.activeElement;
    // An add form's own field also when its Add button was clicked, or the
    // add was sent from a card that had no focus yet (sendNext).
    var field = isTextField(focused) && action.contains(focused) ? focused
      : action.hasAttribute("data-adds") ? action.querySelector('input[type="text"]') : null;
    var locked = Array.prototype.filter.call(fields.elements, function (control) {
      return !control.disabled && !action.contains(control);
    });
    locked.forEach(function (control) { control.disabled = true; });
    fields.setAttribute("aria-busy", "true");
    pending.set(fields, {
      etc: detail.etc,
      elt: action,
      locked: locked,
      sent: field && field.name ? { field: field, name: field.name, value: field.value } : null,
      out: false,
      next: [],
    });
  }

  function unlock(fields) {
    var action = pending.get(fields);
    if (!action) return;
    pending.delete(fields);
    fields.removeAttribute("aria-busy");
    action.locked.forEach(function (control) { control.disabled = false; });
  }

  // Enter pressed again in an add's field while the add is pending: its text
  // is taken now, to be added once the add is in. The field keeps only the
  // add's own text, while that waits to go out.
  function addLater(action) {
    var text = typedAfter(action);
    if (!text.trim()) return;
    action.next.push(text);
    action.sent.field.value = action.out ? "" : action.sent.value;
  }

  // The next add goes out from the re-rendered card's field, as if Enter were
  // pressed there, with the rest waiting behind it; what was typed after the
  // last Enter stays in the field.
  function sendNext(field, next, typed) {
    var form = field.closest("form");
    field.value = next[0];
    window.htmx.ajax("POST", form.getAttribute("hx-post"), { source: form }).then(null, function () {});
    var action = pending.get(fieldsOf(form));
    if (action) action.next = next.slice(1);
    field.value += typed;
  }

  document.addEventListener("htmx:confirm", function (event) {
    var detail = event.detail;
    var fields = fieldsOf(detail.elt);
    if (!fields) return;
    var action = pending.get(fields);
    if (action) {
      if (detail.etc !== action.etc) {
        // The card is about to be re-rendered: this would be lost with it.
        event.preventDefault();
        if (detail.elt === action.elt && adds(action)) addLater(action);
      } else if (detail.question) {
        // Its turn in the queue: it was confirmed when it was triggered.
        event.preventDefault();
        detail.issueRequest(true);
      }
      return;
    }
    if (!detail.elt.hasAttribute("data-rerenders")) return;
    if (!detail.question) {
      lock(fields, detail);
      return;
    }
    event.preventDefault();
    if (!window.confirm(detail.question)) return;
    lock(fields, detail);
    detail.issueRequest(true);
  });

  // The text the field held when Enter was pressed, not when htmx sent it.
  document.addEventListener("htmx:configRequest", function (event) {
    var detail = event.detail;
    var action = pending.get(fieldsOf(detail.elt));
    if (action && action.elt === detail.elt && action.sent) {
      detail.parameters[action.sent.name] = action.sent.value;
    }
  });

  // An add takes its text out of the field as it goes out.
  document.addEventListener("htmx:beforeSend", function (event) {
    var detail = event.detail;
    var action = pending.get(fieldsOf(detail.elt));
    if (!action || action.etc !== detail.etc) return;
    action.out = true;
    if (!adds(action)) return;
    var field = action.sent.field;
    if (field.value.indexOf(action.sent.value) === 0) field.value = field.value.slice(action.sent.value.length);
  });

  // The action is over and its card is still there (a rejected Add widget
  // shows its error in the modal; a failed request swaps nothing): an add
  // that failed puts back what it took. A re-rendered card replaced the
  // locked fieldset.
  function settle(event) {
    var fields = fieldsOf(event.target);
    var action = fields && pending.get(fields);
    if (!action || action.elt !== event.target) return;
    unlock(fields);
    if (adds(action)) action.sent.field.value = untaken(action);
  }
  document.addEventListener("htmx:afterRequest", settle);
  document.addEventListener("htmx:validation:halted", settle);

  document.addEventListener("htmx:beforeSwap", function (event) {
    var detail = event.detail;
    var target = detail.target;
    carried = [];
    if (!target || !target.querySelectorAll) return;
    Array.prototype.forEach.call(target.querySelectorAll(FIELDS), function (fields) {
      var action = pending.get(fields);
      if (!action || !adds(action) || !action.sent.field.id) return;
      carried.push(action.etc === detail.etc
        // Its own response: the adds Entered since, and what was typed after.
        ? { id: action.sent.field.id, text: typedAfter(action), next: action.next }
        // Another's (a refused toggle) re-renders the card while the add
        // waits behind it, and htmx drops the add with the old card.
        : { id: action.sent.field.id, text: untaken(action), next: [] });
    });
    // A text field being typed in.
    var field = document.activeElement;
    if (!isTextField(field) || !field.id || !fieldsOf(field) || !target.contains(field)) return;
    if (carried.some(function (item) { return item.id === field.id; })) return;
    carried.push({ id: field.id, text: field.value, next: [] });
  });

  // A link to one project (/projects#proj-toggle-<slug>: a Board card's
  // Project link) opens that project's card once the page's list is in. The
  // hash is dropped, so closing the card or a reload doesn't open it again.
  // afterSettle: htmx has wired the new cards by then, so the click loads one.
  document.addEventListener("htmx:afterSettle", function (event) {
    if (!event.target || event.target.id !== "sec-projects-page") return;
    if (location.hash.indexOf("#proj-toggle-") !== 0) return;
    var card = document.getElementById(decodeURIComponent(location.hash.slice(1)));
    history.replaceState(history.state, "", location.pathname + location.search);
    if (!card) return;
    card.scrollIntoView({ block: "start" });
    card.click();
  });

  document.addEventListener("htmx:afterSwap", function () {
    var items = carried;
    carried = [];
    items.forEach(function (item) {
      var field = document.getElementById(item.id);
      if (!isTextField(field)) return;
      // Added (its field is empty): the next add goes out.
      if (item.next.length && !field.value) {
        sendNext(field, item.next, item.text);
        return;
      }
      // A refused add is back in the field: the rest goes after it.
      var text = item.next.join("") + item.text;
      if (text) field.value += text;
    });
  });

  // Delete project on /projects (data-deletes-card) takes out its card and
  // swaps in nothing (partials_projects.render_project_removed): the other
  // cards stay as they are, open or not, with what was typed in them. So
  // htmx has nothing to focus, and focus goes to the card now in its place,
  // found by the project the next card named (data-project): proj-toggle-<slug>
  // is a collapsed card itself or an open one's "▾ collapse". After the last
  // card, it goes to "+ New Project".
  var deleting = new WeakMap(); // request -> the card, and the project after it

  document.addEventListener("htmx:beforeSwap", function (event) {
    var detail = event.detail;
    var elt = detail.requestConfig && detail.requestConfig.elt;
    var card = elt && elt.hasAttribute && elt.hasAttribute("data-deletes-card") ? elt.closest(".project-card") : null;
    if (!card) return;
    var next = card.nextElementSibling;
    deleting.set(detail.requestConfig, { card: card, next: next && next.getAttribute("data-project") });
  });

  // htmx fires this once more on the grid when the card is out of the page.
  document.addEventListener("htmx:afterRequest", function (event) {
    var config = event.detail && event.detail.requestConfig;
    var deleted = config && deleting.get(config);
    if (!deleted || deleted.card.isConnected) return;
    deleting.delete(config);
    var control = (deleted.next && document.getElementById("proj-toggle-" + deleted.next)) ||
      document.getElementById("new-project-page");
    if (control) control.focus();
  });

  // A price chart's range and the mining calculator's hashrate, once picked
  // (a range button, "Update"), are asked for again whenever the widget
  // loads afresh: every edit that re-renders its card (a task added, a
  // widget removed) loads its widgets anew (hx-trigger="load"), and the chart
  // went back to its default range, the calculator to its default hashrate.
  // What the widget showed after the pick is kept by its load URL.
  var widgetPicks = {};

  function widgetOf(el) {
    return el && el.matches && el.matches(".widget-chart[hx-get], .widget-calc[hx-get]") ? el : null;
  }

  document.addEventListener("htmx:afterSwap", function (event) {
    var widget = widgetOf(event.detail.target);
    var elt = event.detail.requestConfig && event.detail.requestConfig.elt;
    if (!widget || !elt || elt === widget) return;  // its own load picks nothing
    var range = widget.querySelector('[data-days][aria-pressed="true"]');
    var hashrate = widget.querySelector('input[name="hashrate_ths"]');
    var url = widget.getAttribute("hx-get");
    if (range) widgetPicks[url] = { days: range.getAttribute("data-days") };
    else if (hashrate) widgetPicks[url] = { hashrate_ths: hashrate.value };
  });

  document.addEventListener("htmx:configRequest", function (event) {
    var widget = widgetOf(event.detail.elt);
    var picked = widget && widgetPicks[widget.getAttribute("hx-get")];
    if (!picked) return;
    Object.keys(picked).forEach(function (name) {
      event.detail.parameters[name] = picked[name];
    });
  });
})();
