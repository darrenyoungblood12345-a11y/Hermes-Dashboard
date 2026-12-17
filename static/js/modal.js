/* Alpine modals (.modal-backdrop > .modal): ✕, Cancel, a backdrop click and
   Esc close them; focus moves into the dialog on open, Tab and Shift+Tab stay
   inside it, and focus goes back to the control that opened it on close (or
   on to the control passed to close(next)).

     <div x-data="modal()"> … <button @click="show($el)">Open</button>
       <div class="modal-backdrop" x-show="open" x-cloak @click.self="close()"
            @keydown.escape="close()" @keydown.tab="trap($event)">
         <div class="modal" x-ref="dialog" role="dialog" aria-modal="true" tabindex="-1">

   modal(true, openerId) is a dialog that is open as soon as it loads (an htmx
   partial). openerId names the control focus returns to: it may have been
   re-rendered since, so it is looked up when the dialog closes. The control
   marked data-modal-focus gets focus on open; without one, the dialog itself
   does (tabindex="-1" also keeps focus, and so Esc, in the dialog when its
   text is clicked). modal(true, openerId, selector) loads open at the control
   the selector picks instead, and later opens still go to data-modal-focus.
   A dialog an htmx response re-renders loads at its [autofocus] control, and
   stays closed if it was closed meanwhile (below).
   Loaded before Alpine, which fires alpine:init. */
(function () {
  var FOCUSABLE = "a[href], button, input, select, textarea, [tabindex]";

  // What Tab can reach in the dialog: enabled, tabbable and rendered (x-show
  // hides the fields of the other widget types with display: none).
  function tabbables(dialog) {
    return Array.prototype.filter.call(dialog.querySelectorAll(FOCUSABLE), function (el) {
      return !el.disabled && el.tabIndex >= 0 && el.getClientRects().length > 0;
    });
  }

  // Wrap Tab from the last control to the first, and Shift+Tab back, so focus
  // never reaches the page behind the backdrop.
  function trapFocus(event, dialog) {
    var items = tabbables(dialog);
    if (!items.length) {
      event.preventDefault();
      dialog.focus();
      return;
    }
    var first = items[0];
    var last = items[items.length - 1];
    var active = document.activeElement;
    var outside = items.indexOf(active) === -1;
    if (event.shiftKey && (outside || active === first)) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (outside || active === last)) {
      event.preventDefault();
      first.focus();
    }
  }

  // A dialog closed while a response that re-renders it was on its way (a
  // task add, rename or remove in the project modal, which swaps the whole
  // .modal-backdrop) stays closed: the new one, modal(true), opened again and
  // took focus back from the page. The list behind still refreshes
  // (projects-changed).
  var closedSwaps = new WeakSet(); // responses that replace a closed dialog
  var keepClosed = new WeakSet();  // the dialogs they put in its place

  document.addEventListener("htmx:beforeSwap", function (event) {
    var target = event.detail.target;
    if (!target || !target.matches || !target.matches(".modal-backdrop[x-data]") || !window.Alpine) return;
    if (window.Alpine.$data(target).open === false) closedSwaps.add(event.detail.xhr);
  });

  document.addEventListener("htmx:afterSwap", function (event) {
    if (closedSwaps.has(event.detail.xhr)) keepClosed.add(event.target);
  });

  function modal(open, openerId, focusOnLoad) {
    return {
      open: !!open,
      opener: null,
      init: function () {
        var self = this;
        if (!this.open) return;
        if (keepClosed.has(this.$el)) {
          this.open = false;
          return;
        }
        // A re-rendered dialog marks the control to focus [autofocus] (a
        // refused edit's task, the add input). htmx focuses it only once the
        // swap settles, so the dialog itself had focus meanwhile, and a
        // screen reader announced it again: it gets focus now.
        this.$nextTick(function () {
          var dialog = self.$refs.dialog;
          self.focusIn(dialog && dialog.querySelector("[autofocus]") ? "[autofocus]" : focusOnLoad);
        });
      },
      // A rejected submit's message (.form-error, actions.py _form_error) was
      // about what was sent then: reopening starts without it (it showed again
      // before anything was typed), and keeps the typed values.
      show: function (opener) {
        var self = this;
        var dialog = this.$refs.dialog;
        if (dialog) {
          Array.prototype.forEach.call(dialog.querySelectorAll(".form-error"), function (slot) {
            slot.textContent = "";
          });
        }
        this.opener = opener || document.activeElement;
        this.open = true;
        this.$nextTick(function () { self.focusIn(); });
      },
      // `next` is where a dialog that hands the user on to another control
      // sends focus instead of its opener: "Plan with Hermes" continues in the
      // chat box (partials/projects.html), far from "+ New Project".
      close: function (next) {
        if (!this.open) return;
        this.open = false;
        var target = next || (this.opener && this.opener.isConnected
          ? this.opener
          : (openerId && document.getElementById(openerId)));
        if (target) target.focus();
      },
      // A re-rendered dialog (the task editor swaps the project modal) keeps
      // the focus htmx restored inside it.
      focusIn: function (selector) {
        var dialog = this.$refs.dialog;
        if (!dialog || dialog.contains(document.activeElement)) return;
        (dialog.querySelector(selector || "[data-modal-focus]") || dialog).focus();
      },
      trap: function (event) {
        if (this.$refs.dialog) trapFocus(event, this.$refs.dialog);
      }
    };
  }

  document.addEventListener("alpine:init", function () {
    window.Alpine.data("modal", modal);
  });
})();
