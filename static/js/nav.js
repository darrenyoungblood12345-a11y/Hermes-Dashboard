// A phone's nav scrolls sideways once its tabs outgrow the bar (app.css): the
// tab of the page shown is brought into view. With six tabs the last ones
// start past the bar's edge, and on Economics the bar showed every tab but
// the one you were on.
(function () {
  "use strict";

  // Room left between the tab and the bar's edge, so the tab doesn't read as cut.
  var EDGE = 8;

  function showCurrentTab() {
    var nav = document.querySelector(".nav");
    var tab = nav && nav.querySelector('.nav-tab[aria-current="page"]');
    if (!tab || nav.scrollWidth <= nav.clientWidth) return;
    var bar = nav.getBoundingClientRect();
    var box = tab.getBoundingClientRect();
    if (box.right > bar.right) nav.scrollLeft += box.right - bar.right + EDGE;
    else if (box.left < bar.left) nav.scrollLeft -= bar.left - box.left + EDGE;
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", showCurrentTab);
  else showCurrentTab();
  // A boosted navigation swaps the body, and the nav with it: the new bar
  // starts at its left end again.
  document.addEventListener("htmx:afterSettle", function (event) {
    if (event.detail && event.detail.target === document.body) showCurrentTab();
  });
})();
