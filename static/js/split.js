/* /projects and /repos on a wide screen: one open card sits beside the list.

   Opening a card used to give it a row of its own across the grid, which
   moved every card after it and left the one before it alone on its row. Now,
   while exactly one card is open and there is at least one other, the grid
   is split (.is-split, app.css): the other cards stay in a narrow column and
   the open one fills the rest. The class is set here, so without this script
   the grid is as it was.

   Opening another card from that column takes the first one's place: the
   first is collapsed with its own "▾ collapse" and hidden (.is-leaving) as
   that request goes out, so the layout doesn't pass through two open cards.
   htmx wires a swapped-in card's controls only as it settles, 20 ms after
   the swap: when the second card comes in before the first has settled, the
   first stays in view until it has, and is collapsed then. A card that holds
   something typed and not yet sent is left open instead, and two open cards
   stack across the grid as before. Below the wide layout nothing is
   collapsed for you.

   --split-rows is how many cards the column holds: the open card spans that
   many rows plus a last flexible one, which takes whatever it is taller by,
   so the column's cards keep their own heights. A column longer than the
   window (.is-long) keeps the open card in view as the page scrolls. */
(function () {
  var WIDE = window.matchMedia ? window.matchMedia("(min-width: 1100px)") : null;

  function isCard(el) {
    return el.nodeType === 1 && el.classList.contains("project-card") && !el.hidden;
  }

  function isOpen(el) {
    return el.classList.contains("expanded") && !el.classList.contains("is-leaving");
  }

  // Something typed in the card and not sent: a text field that no longer
  // holds what it was rendered with.
  function holdsTyping(card) {
    return Array.prototype.some.call(card.querySelectorAll('input[type="text"], textarea'), function (field) {
      return field.value !== field.defaultValue;
    });
  }

  // A card is hidden only once htmx has sent its collapse: htmx then says how
  // it ended (htmx:afterRequest), and one that failed is shown again
  // (showAgain). A click htmx did not see found the control not wired yet:
  // the card stays in view and waits for its settle (collapseSettled). One
  // htmx saw and did not send (refused, or queued behind the card's request
  // in flight) leaves the card open. True if the card is on its way out.
  function collapse(card) {
    var toggle = card.querySelector('.project-card-head [aria-expanded="true"]');
    if (!toggle || toggle.disabled) return false;
    var seen = false;
    var sent = false;
    function note(event) {
      if (event.target !== toggle) return;
      if (event.type === "htmx:beforeSend") sent = true;
      else seen = true;
    }
    card.addEventListener("htmx:trigger", note);
    card.addEventListener("htmx:beforeSend", note);
    toggle.click();
    card.removeEventListener("htmx:trigger", note);
    card.removeEventListener("htmx:beforeSend", note);
    card._splitWaits = !seen;
    if (sent) card.classList.add("is-leaving");
    return sent || !seen;
  }

  function sync(grid) {
    var cards = Array.prototype.filter.call(grid.children, isCard);
    // The open cards that stay: not those waiting to be collapsed.
    var staying = cards.filter(function (card) { return isOpen(card) && !card._splitWaits; });
    var before = grid._splitOpen;
    if (staying.length > 1 && staying.indexOf(before) !== -1 && WIDE && WIDE.matches && !holdsTyping(before)) {
      if (collapse(before)) staying.splice(staying.indexOf(before), 1);
    }
    var open = cards.filter(isOpen);
    var listed = cards.filter(function (card) { return !card.classList.contains("expanded"); });
    var split = open.length === 1 && listed.length > 0;
    // While some wait for their settle, the one card staying open is the
    // next to give way.
    grid._splitOpen = split ? open[0] : open.length > 1 && staying.length === 1 ? staying[0] : null;
    grid.classList.toggle("is-split", split);
    if (!split) {
      grid.classList.remove("is-long");
      grid.style.removeProperty("--split-rows");
      return;
    }
    grid.style.setProperty("--split-rows", String(listed.length));
    var last = listed[listed.length - 1];
    var height = last.getBoundingClientRect().bottom - grid.getBoundingClientRect().top;
    grid.classList.toggle("is-long", height > window.innerHeight - 120);
  }

  function syncAll(root) {
    var scope = root && root.querySelectorAll ? root : document;
    if (scope.classList && scope.classList.contains("projects-grid")) sync(scope);
    Array.prototype.forEach.call(scope.querySelectorAll(".projects-grid"), sync);
  }

  // A card that could not be collapsed (the request failed) is shown again.
  function showAgain(event) {
    var elt = event.detail && event.detail.elt;
    var card = elt && elt.closest ? elt.closest(".project-card.is-leaving") : null;
    if (!card || (event.detail && event.detail.successful)) return;
    card.classList.remove("is-leaving");
    var grid = card.closest(".projects-grid");
    if (!grid) return;
    // Both stay open, stacked: collapsing the other one now could fail the
    // same way, and each failure would ask for the next.
    grid._splitOpen = null;
    sync(grid);
  }

  // A card waiting for its settle is collapsed once htmx has wired it, if
  // another card stays open and it is still wide and holds nothing typed.
  // Else it stays open, and so do the others, stacked, as after a failed
  // collapse. Either way it no longer waits; a card gone before its settle
  // never gets here.
  function collapseSettled(event) {
    var root = event.target;
    var grid = root && root.closest ? root.closest(".projects-grid") : null;
    if (!grid) return;
    var cards = Array.prototype.filter.call(grid.children, isCard);
    var waiting = cards.filter(function (card) { return card._splitWaits && root.contains(card); });
    if (!waiting.length) return;
    waiting.forEach(function (card) {
      card._splitWaits = false;
      var others = cards.filter(function (other) { return other !== card && isOpen(other) && !other._splitWaits; });
      if (isOpen(card) && others.length && WIDE && WIDE.matches && !holdsTyping(card) && collapse(card)) return;
      grid._splitOpen = null;
    });
    sync(grid);
  }

  function start() {
    syncAll(document);
    // Cards come and go by htmx swaps of the grid's children (open, collapse,
    // create, delete) and whole pages by boosted navigation: seen here as
    // they happen, before the browser paints.
    new MutationObserver(function (changes) {
      changes.forEach(function (change) {
        var target = change.target;
        if (target.nodeType === 1 && target.classList.contains("projects-grid")) {
          sync(target);
          return;
        }
        Array.prototype.forEach.call(change.addedNodes, function (node) {
          if (node.nodeType === 1) syncAll(node);
        });
      });
    }).observe(document.body, { childList: true, subtree: true });
    document.body.addEventListener("htmx:afterRequest", showAgain);
    document.body.addEventListener("htmx:afterSettle", collapseSettled);
    window.addEventListener("resize", function () { syncAll(document); });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
