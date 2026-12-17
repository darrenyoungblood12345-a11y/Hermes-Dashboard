// The read-only chat on a mirror agent's page (templates/hermes_mirror.html):
// another machine's Hermes, shown from a copy. chat.js drives the local
// agent's chat by its ids (#chat-msgs, #chat-sessions) and does nothing with
// this one, which has ids of its own: #mirror-msgs shows the chat picked
// from the lists, whose rows carry data-mirror-session.
(function () {
  "use strict";

  var TRANSCRIPT = "mirror-msgs";
  // The address of the chat picked last. Picks don't abort each other (htmx
  // logs every abort as console errors): each load runs to its end, and an
  // answer for any chat but the one picked last is dropped before it swaps
  // in, whichever order the answers come back in.
  var picked = "";

  function isTranscript(target) {
    return !!target && target.id === TRANSCRIPT;
  }

  function requestPath(detail) {
    return (detail && detail.pathInfo && detail.pathInfo.requestPath) || "";
  }

  // The chat on screen, marked in both lists (the side list, and the phone's),
  // also after a list was loaded again: by the note the transcript ends with.
  function markOpenRows() {
    var transcript = document.getElementById(TRANSCRIPT);
    if (!transcript) return;
    var note = transcript.querySelector("[data-mirror-open]");
    var open = note ? note.getAttribute("data-mirror-open") : "";
    document.querySelectorAll("[data-mirror-session]").forEach(function (row) {
      var isOpen = !!open && row.getAttribute("data-mirror-session") === open;
      row.classList.toggle("is-open", isOpen);
      if (isOpen) row.setAttribute("aria-current", "true");
      else row.removeAttribute("aria-current");
    });
  }

  // htmx:confirm fires on every trigger, before hx-sync can hold a request
  // back, so a pick counts at once (as chat.js does for the Cost card).
  document.addEventListener("htmx:confirm", function (e) {
    var detail = e.detail || {};
    if (isTranscript(detail.target) && typeof detail.path === "string") picked = detail.path;
  });

  document.addEventListener("htmx:beforeSwap", function (e) {
    var detail = e.detail || {};
    if (isTranscript(detail.target) && picked && requestPath(detail) !== picked) detail.shouldSwap = false;
  });

  document.addEventListener("htmx:afterSwap", function (e) {
    var detail = e.detail || {};
    // Once per swap: htmx fires this again for each out-of-band element,
    // with the same detail.target.
    if (e.target !== detail.target) return;
    if (isTranscript(detail.target)) {
      // A chat is read from its end, as the local agent's opens.
      detail.target.scrollTop = detail.target.scrollHeight;
    }
    if (isTranscript(detail.target) || (detail.target && detail.target.id === "mirror-sessions")) markOpenRows();
  });
})();
