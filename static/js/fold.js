// Fold cards (details.fold-card[data-fold], hermes.html): Projects, Memory and
// Skills under the chat. A card stays open or closed as it was left, between
// visits too, and the line beside its title repeats what its section says of
// itself (data-fold-summary-text on the section's card), so a closed card
// still tells how many projects there are or how full the memory is.
(function () {
  "use strict";

  var KEY = "hermes-os:fold:";

  function stored(name) {
    try { return window.localStorage.getItem(KEY + name); } catch (error) { return null; }
  }

  function store(name, open) {
    try { window.localStorage.setItem(KEY + name, open ? "open" : "closed"); } catch (error) { /* private window */ }
  }

  function summarize(card) {
    var source = card.querySelector("[data-fold-summary-text]");
    var target = card.querySelector("summary [data-fold-summary]");
    if (source && target) target.textContent = source.getAttribute("data-fold-summary-text");
  }

  // Only ever opens: a card the page itself opened (Plan with Hermes) stays open.
  function restore(root) {
    if (!root || !root.querySelectorAll) return;
    Array.prototype.forEach.call(root.querySelectorAll("details.fold-card[data-fold]"), function (card) {
      if (stored(card.getAttribute("data-fold")) === "open") card.open = true;
      summarize(card);
    });
  }

  // toggle doesn't bubble: caught on its way down.
  document.addEventListener("toggle", function (event) {
    var card = event.target;
    if (!card || !card.matches || !card.matches("details.fold-card[data-fold]")) return;
    store(card.getAttribute("data-fold"), card.open);
  }, true);

  document.addEventListener("htmx:afterSwap", function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var card = target.closest("details.fold-card");
    if (card) summarize(card);
    else restore(target); // a boosted navigation swapped the page in
  });

  document.addEventListener("DOMContentLoaded", function () { restore(document); });
})();
