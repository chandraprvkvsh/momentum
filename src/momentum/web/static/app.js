// Small progressive enhancements. Every page works without this file.
(function () {
  "use strict";

  function typing(el) {
    return el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable);
  }

  // Keyboard shortcuts are off unless the person turned them on (the server sets data-shortcuts="on" on <html>).
  var GO = { t: "/", c: "/capture", p: "/plan", g: "/goals", h: "/habits", r: "/reminders", v: "/review", x: "/context", s: "/settings" };
  var pending = false;
  var pendingTimer = null;

  function shortcut(event) {
    if (document.documentElement.getAttribute("data-shortcuts") !== "on") {
      return;
    }
    if (event.ctrlKey || event.metaKey || event.altKey || typing(event.target)) {
      return;
    }
    if (pending) {
      pending = false;
      window.clearTimeout(pendingTimer);
      if (GO[event.key]) {
        event.preventDefault();
        window.location.assign(GO[event.key]);
      }
      return;
    }
    if (event.key === "g") {
      pending = true;
      pendingTimer = window.setTimeout(function () { pending = false; }, 1500);
    } else if (event.key === "c") {
      window.location.assign("/capture");
    } else if (event.key === "?") {
      window.location.assign("/settings/appearance#shortcuts");
    }
  }

  // Ctrl+Enter (or Cmd+Enter) submits the form around a textarea marked data-ctrl-enter.
  document.addEventListener("keydown", function (event) {
    var el = event.target;
    if (el && el.hasAttribute && el.hasAttribute("data-ctrl-enter") && event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      if (el.form && el.form.reportValidity()) {
        el.form.requestSubmit();
      }
      return;
    }
    shortcut(event);
  });

  // A button guarded by a typed phrase stays disabled until the phrase matches exactly.
  document.querySelectorAll("input[data-confirm-phrase]").forEach(function (input) {
    var button = document.getElementById(input.getAttribute("data-confirm-target"));
    if (!button) {
      return;
    }
    button.disabled = true;
    input.addEventListener("input", function () {
      button.disabled = input.value.trim() !== input.getAttribute("data-confirm-phrase");
    });
  });

  // Move focus to the first new proposal card, if the page was opened to show some.
  var first = document.querySelector("article.proposal");
  if (first && window.location.search.indexOf("batch=") !== -1) {
    first.focus();
  }
})();
