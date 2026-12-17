/* The Board tab (templates/partials/board.html): drag a card to another
   column with a mouse.

   A drop clicks the card's own move button for that column
   ([data-move-to], partials/board_card.html), so a drag is the very request
   the keyboard and a phone make: one endpoint, one hx-sync slot, one
   response. Nothing is draggable for a touch or pen pointer: a long press
   there scrolls and selects, and the buttons are in reach.

   While a card is being dragged the columns aren't refreshed: the 20 s
   reload would swap the card out from under the pointer. A refresh that
   was already on its way is not swapped in; the next one is. */
(function () {
  var dragging = null; // {id, from} of the card in the air

  function finePointer() {
    return !!window.matchMedia && window.matchMedia("(hover: hover) and (pointer: fine)").matches;
  }

  function board() {
    return document.getElementById("sec-board");
  }

  function makeDraggable() {
    var section = board();
    if (!section || !finePointer()) return;
    Array.prototype.forEach.call(section.querySelectorAll("[data-board-card]"), function (card) {
      card.setAttribute("draggable", "true");
    });
  }

  function column(target) {
    return target && target.closest ? target.closest("[data-board-col]") : null;
  }

  function clearTargets() {
    Array.prototype.forEach.call(document.querySelectorAll(".board-col.is-drop-target"), function (col) {
      col.classList.remove("is-drop-target");
    });
  }

  function endDrag() {
    if (dragging) {
      var card = document.getElementById("board-card-" + dragging.id);
      if (card) card.classList.remove("is-dragging");
    }
    dragging = null;
    clearTargets();
  }

  document.addEventListener("dragstart", function (event) {
    var card = event.target && event.target.closest ? event.target.closest("[data-board-card]") : null;
    if (!card) return;
    dragging = { id: card.getAttribute("data-board-card"), from: card.getAttribute("data-status") };
    card.classList.add("is-dragging");
    if (event.dataTransfer) {
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", dragging.id);
    }
  });

  document.addEventListener("dragover", function (event) {
    var col = column(event.target);
    if (!dragging || !col || col.getAttribute("data-board-col") === dragging.from) return;
    event.preventDefault(); // this column takes the drop
    if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
    if (!col.classList.contains("is-drop-target")) {
      clearTargets();
      col.classList.add("is-drop-target");
    }
  });

  document.addEventListener("drop", function (event) {
    var col = column(event.target);
    var dropped = dragging;
    if (!dropped || !col) return;
    event.preventDefault();
    var to = col.getAttribute("data-board-col");
    // Before the click: the move's own request must not be held back as a
    // refresh during a drag is (below).
    endDrag();
    if (to === dropped.from) return;
    var button = document.querySelector("#board-card-" + dropped.id + ' [data-move-to="' + to + '"]');
    if (button) button.click();
  });

  document.addEventListener("dragend", endDrag);

  // No refresh of the columns starts while a card is in the air…
  document.addEventListener("htmx:beforeRequest", function (event) {
    var detail = event.detail || {};
    var verb = detail.requestConfig && detail.requestConfig.verb;
    if (dragging && detail.elt === board() && verb === "get") event.preventDefault();
  });

  // …and one that was on its way isn't swapped in under it.
  document.addEventListener("htmx:beforeSwap", function (event) {
    var detail = event.detail || {};
    var verb = detail.requestConfig && detail.requestConfig.verb;
    if (dragging && detail.target === board() && verb === "get") detail.shouldSwap = false;
  });

  // The columns were swapped in (a load, a refresh, an action's answer): the
  // new cards are draggable. Only for the section itself: the event also
  // fires for each element a response swaps out of band. A column's "Show
  // more" swaps its button for the next cards, and the event fires for each
  // of them: that card is draggable.
  document.addEventListener("htmx:afterSwap", function (event) {
    var added = event.target;
    if (added && added.getAttribute && added.getAttribute("data-board-card") !== null) {
      if (finePointer()) added.setAttribute("draggable", "true");
      return;
    }
    if (!event.detail || event.detail.target !== board() || event.target !== event.detail.target) return;
    if (dragging && !document.getElementById("board-card-" + dragging.id)) endDrag();
    makeDraggable();
  });

  document.addEventListener("DOMContentLoaded", makeDraggable);
})();
