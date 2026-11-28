// Small progressive enhancements. Every page works without this file.
(function () {
  "use strict";

  function typing(el) {
    return el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable);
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
    // c opens Capture, unless the person is typing or using a modifier key.
    if (event.key === "c" && !event.ctrlKey && !event.metaKey && !event.altKey && !typing(el)) {
      window.location.assign("/capture");
    }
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
