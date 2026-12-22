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
  // Where the open chat was being read as its reload (below) came in: its id
  // and scroll position; null at its end, or for any other load.
  var reading = null;

  function isTranscript(target) {
    return !!target && target.id === TRANSCRIPT;
  }

  // Loaded again after a sync, which the transcript asks for itself (a pick
  // is asked for by its row).
  function isReload(detail) {
    return !!detail.requestConfig && isTranscript(detail.requestConfig.elt);
  }

  function openChat() {
    var transcript = document.getElementById(TRANSCRIPT);
    var note = transcript && transcript.querySelector("[data-mirror-open]");
    return note ? note.getAttribute("data-mirror-open") : "";
  }

  function requestPath(detail) {
    return (detail && detail.pathInfo && detail.pathInfo.requestPath) || "";
  }

  // The chat on screen, marked in both lists (the side list, and the phone's),
  // also after a list was loaded again: by the note the transcript ends with.
  function markOpenRows() {
    if (!document.getElementById(TRANSCRIPT)) return;
    var open = openChat();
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
    if (!isTranscript(detail.target)) return;
    if (picked && requestPath(detail) !== picked) detail.shouldSwap = false;
    // A reload that failed leaves the chat being read as it was.
    if (isReload(detail) && detail.isError) detail.shouldSwap = false;
    if (!detail.shouldSwap) return;
    var box = detail.target;
    var atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 8;
    reading = isReload(detail) && !atEnd ? { chat: openChat(), top: box.scrollTop } : null;
  });

  // A sync has ended: the chat on screen is from the copy before it. The
  // lists and cards load themselves again (hermes_mirror.html).
  document.addEventListener("agent-synced", function () {
    if (!picked || !openChat()) return;
    window.htmx.ajax("GET", picked, { source: "#" + TRANSCRIPT, target: "#" + TRANSCRIPT, swap: "innerHTML" })
      .then(null, function () {});
  });

  document.addEventListener("htmx:afterSwap", function (e) {
    var detail = e.detail || {};
    // Once per swap: htmx fires this again for each out-of-band element,
    // with the same detail.target.
    if (e.target !== detail.target) return;
    if (isTranscript(detail.target)) {
      // A chat is read from its end, as the local agent's opens; one loaded
      // again, from where it was.
      detail.target.scrollTop = reading && reading.chat === openChat() ? reading.top : detail.target.scrollHeight;
      reading = null;
    }
    if (isTranscript(detail.target) || (detail.target && detail.target.id === "mirror-sessions")) markOpenRows();
  });
})();
