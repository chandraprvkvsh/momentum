// Push-to-talk for the Capture page. Progressive: the page works without it.
// The microphone is only offered on http://localhost or http://127.0.0.1. The recording goes to this app's own
// /voice route and comes back as text in the box. It is never submitted automatically.
(function () {
  "use strict";

  var panel = document.getElementById("voice-panel");
  var button = document.getElementById("voice-button");
  var textarea = document.getElementById("text");
  if (!panel || !button || !textarea || !textarea.form) {
    return;
  }
  var form = textarea.form;
  var status = document.getElementById("voice-status");
  var chipList = document.getElementById("voice-chips");
  var rawBox = document.getElementById("voice-raw");
  var rawText = document.getElementById("voice-raw-text");
  var cleanup = document.getElementById("voice-cleanup");
  var source = form.querySelector('select[name="source"]');
  var submit = form.querySelector('button[type="submit"]');
  var tokenField = form.querySelector('input[name="csrf_token"]');
  var MAX_MS = 60000;
  var HOLD_MS = 600;
  var MIME_CHOICES = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];

  var recorder = null;
  var stream = null;
  var pieces = [];
  var timer = null;
  var recording = false;
  var starting = false;
  var pendingStop = false;
  var startedByPointer = false;
  var downAt = 0;

  panel.hidden = false;

  function say(text) {
    status.textContent = text;
  }

  function isLocal() {
    var host = window.location.hostname;
    return host === "localhost" || host === "127.0.0.1";
  }

  function typing(el) {
    return el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable);
  }

  function disable(message) {
    button.disabled = true;
    say(message);
  }

  if (!isLocal()) {
    disable("The microphone is only used on http://localhost or http://127.0.0.1. Open this page there, or type instead.");
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof window.MediaRecorder === "undefined") {
    disable("This browser cannot record audio here. Type instead.");
    return;
  }

  fetch("/voice/status", { credentials: "same-origin" })
    .then(function (r) { return r.json(); })
    .then(function (info) {
      if (!info.available) {
        disable(info.message || "Voice is not set up.");
      }
    })
    .catch(function () { /* the first recording will report any problem */ });

  function pickMime() {
    for (var i = 0; i < MIME_CHOICES.length; i += 1) {
      if (window.MediaRecorder.isTypeSupported(MIME_CHOICES[i])) {
        return MIME_CHOICES[i];
      }
    }
    return "";
  }

  function setPressed(on) {
    button.setAttribute("aria-pressed", on ? "true" : "false");
    button.textContent = on ? "Stop recording" : "Start recording";
  }

  function release() {
    if (timer) {
      window.clearTimeout(timer);
      timer = null;
    }
    if (stream) {
      stream.getTracks().forEach(function (track) { track.stop(); });
      stream = null;
    }
    recording = false;
    setPressed(false);
  }

  function updateSubmitGate() {
    if (!submit) {
      return;
    }
    var boxes = chipList.querySelectorAll('input[type="checkbox"]');
    var open = false;
    boxes.forEach(function (box) {
      if (!box.checked) {
        open = true;
      }
    });
    submit.disabled = open;
  }

  function showChips(chips) {
    chipList.textContent = "";
    chips.forEach(function (chip) {
      var li = document.createElement("li");
      var quote = document.createElement("span");
      quote.className = "quote";
      quote.textContent = chip.text;
      var note = document.createElement("span");
      note.textContent = " " + chip.question;
      li.appendChild(quote);
      li.appendChild(note);
      if (chip.needs_confirm) {
        var label = document.createElement("label");
        label.className = "check";
        var box = document.createElement("input");
        box.type = "checkbox";
        box.addEventListener("change", updateSubmitGate);
        label.appendChild(box);
        label.appendChild(document.createTextNode(" Looks right"));
        li.appendChild(label);
      }
      chipList.appendChild(li);
    });
    updateSubmitGate();
  }

  function showText(data) {
    var existing = textarea.value.trim();
    textarea.value = existing ? existing + "\n" + data.text : data.text;
    if (source) {
      source.value = "voice";
    }
    if (data.cleaned) {
      rawText.textContent = data.raw;
      rawBox.hidden = false;
    } else {
      rawBox.hidden = true;
    }
    showChips(data.chips || []);
    var notes = (data.notices || []).join(" ");
    say("Heard. Fix any wrong words, tick the items below, then press Capture. " + notes);
    textarea.focus();
  }

  // Some refusals (an old page, a recording that is too large, a crash) come back as a page, not as JSON.
  function refusal(status) {
    if (status === 403) {
      return "This page was open too long. Reload it and record again, or type instead.";
    }
    if (status === 413) {
      return "That recording is too large. Record a shorter one, or type instead.";
    }
    return "Voice did not work (error " + status + "). Type instead.";
  }

  function handle(response) {
    return response.json().catch(function () {
      return { status: "error", message: response.ok ? "" : refusal(response.status) };
    }).then(function (data) {
      if (data.status === "ok") {
        showText(data);
      } else if (data.status === "held") {
        chipList.textContent = "";
        say(data.message);
      } else if (data.status === "empty") {
        say(data.message);
      } else {
        say(data.message || "Voice did not work. Type instead.");
      }
      updateSubmitGate();
    });
  }

  function send(blob) {
    say("Turning speech into text on this computer...");
    var headers = {
      "Content-Type": blob.type || "audio/webm",
      "X-CSRF-Token": tokenField ? tokenField.value : "",
      "X-Voice-Cleanup": cleanup && cleanup.checked ? "1" : "0"
    };
    fetch("/voice", { method: "POST", headers: headers, body: blob, credentials: "same-origin" })
      .then(handle)
      .catch(function () {
        say("Voice did not work. Type instead.");
        textarea.focus();
      });
  }

  function stop() {
    if (starting) {
      pendingStop = true;
      return;
    }
    if (recorder && recorder.state !== "inactive") {
      recorder.stop();
    }
  }

  function start() {
    if (recording || starting) {
      return;
    }
    starting = true;
    pendingStop = false;
    say("Asking the browser for the microphone...");
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (media) {
      starting = false;
      stream = media;
      pieces = [];
      var mime = pickMime();
      recorder = mime ? new window.MediaRecorder(media, { mimeType: mime }) : new window.MediaRecorder(media);
      recorder.addEventListener("dataavailable", function (event) {
        if (event.data && event.data.size > 0) {
          pieces.push(event.data);
        }
      });
      recorder.addEventListener("stop", function () {
        var type = recorder.mimeType || mime || "audio/webm";
        release();
        send(new Blob(pieces, { type: type }));
      });
      recorder.start();
      recording = true;
      setPressed(true);
      say("Recording. Press again, or release if you were holding, to stop.");
      timer = window.setTimeout(stop, MAX_MS);
      if (pendingStop) {
        stop();
      }
    }).catch(function (error) {
      starting = false;
      release();
      var name = error && error.name;
      if (name === "NotFoundError" || name === "OverconstrainedError") {
        say("No microphone was found. Type instead.");
      } else {
        say("The microphone is blocked. Allow it for this site in the browser's address bar, or type instead.");
      }
      textarea.focus();
    });
  }

  function toggle() {
    if (recording || starting) {
      stop();
    } else {
      start();
    }
  }

  button.addEventListener("pointerdown", function (event) {
    if (event.button !== 0 || recording || starting) {
      return;
    }
    startedByPointer = true;
    downAt = Date.now();
    start();
  });
  function pointerEnd() {
    if (startedByPointer && Date.now() - downAt >= HOLD_MS) {
      stop();
    }
  }
  button.addEventListener("pointerup", pointerEnd);
  button.addEventListener("pointercancel", function () {
    pointerEnd();
    startedByPointer = false;
  });
  button.addEventListener("click", function () {
    if (startedByPointer) {
      startedByPointer = false;
      return;
    }
    toggle();
  });

  document.addEventListener("keydown", function (event) {
    if (event.key === "v" && !event.ctrlKey && !event.metaKey && !event.altKey && !typing(event.target)) {
      event.preventDefault();
      toggle();
    }
  });
})();
