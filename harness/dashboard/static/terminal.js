/* The project's PowerShell (xterm.js over a WebSocket; protocol in harness/dashboard/terminal.py). The shell lives in
   the dashboard server: this page only shows it, so leaving or reloading the page does not end it. */
(function () {
  "use strict";
  var page = document.getElementById("term-page");
  if (!page || !window.Terminal || !window.FitAddon) return;
  var state = document.getElementById("term-state"), start = document.getElementById("term-start");
  var note = document.getElementById("term-note"), kill = document.getElementById("term-kill");
  var RETRY_MS = 2000;
  var ws = null, replaying = false, running = false, closing = false;

  function colours() {  // from the page's theme (theme.css); the fallbacks are the plain look
    var css = getComputedStyle(document.documentElement);
    function v(name, plain) { return css.getPropertyValue(name).trim() || plain; }
    return {background: v("--term-bg", "#0c0c0c"), foreground: v("--term-ink", "#cccccc"),
            cursor: v("--term-cursor", "#ffffff"), selectionBackground: v("--term-select", "#ffffff4d")};
  }

  var term = new window.Terminal({
    cursorBlink: true, fontSize: 14, scrollback: 10000,
    fontFamily: '"Cascadia Mono", Consolas, ui-monospace, monospace',
    windowsPty: {backend: "conpty", buildNumber: Number(page.dataset.build)},
    theme: colours()
  });
  var fit = new window.FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(document.getElementById("term"));
  document.addEventListener("harness:theme", function () { term.options.theme = colours(); });

  function send(msg) { if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg)); }

  function show(on, label, cls) {
    running = on;
    state.textContent = label;
    state.className = "chip " + cls;
    kill.hidden = !on;
    if (on) start.hidden = true;
  }
  function offer(text) {
    note.textContent = text;
    start.hidden = false;
  }

  var HANDLE = {
    off: function () {
      show(false, "Not running", "c-idle");
      offer("No terminal is open for this project.");
    },
    replay: function (m) {
      term.reset();
      show(true, "Running", "c-progress");
      // programs in the replayed output asked the terminal questions that were answered long ago: stay silent
      replaying = true;
      term.write(m.d, function () { replaying = false; });
      fit.fit();
      send({t: "size", cols: term.cols, rows: term.rows});
      term.focus();
    },
    out: function (m) { term.write(m.d); },
    exit: function (m) {
      show(false, "Ended", "c-idle");
      offer(closing ? "The terminal was closed." : "The shell ended" + (m.code ? " (exit code " + m.code + ")" : "") + ".");
      closing = false;
    },
    error: function (m) {
      if (!running) { show(false, "Not running", "c-attention"); offer(m.d); }
      else term.write("\r\n" + m.d + "\r\n");
    }
  };

  function connect() {
    ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + page.dataset.ws);
    ws.onmessage = function (e) {
      var m = JSON.parse(e.data);
      if (HANDLE[m.t]) HANDLE[m.t](m);
    };
    ws.onclose = function (e) {
      show(false, "Disconnected", "c-attention");
      start.hidden = true;
      if (e.code === Number(page.dataset.closeLogin)) { location.href = page.dataset.login; return; }
      setTimeout(connect, RETRY_MS);  // the dashboard may be restarting
    };
  }

  term.onData(function (d) { if (running && !replaying) send({t: "in", d: d}); });
  term.onResize(function (s) { if (running) send({t: "size", cols: s.cols, rows: s.rows}); });
  term.attachCustomKeyEventHandler(function (e) {
    var key = e.key.toLowerCase(), ctrl = e.ctrlKey && !e.altKey && !e.metaKey;
    if (ctrl && key === "v") return false;  // the browser pastes; xterm takes it from the paste event
    if (ctrl && key === "c" && term.hasSelection()) {  // copy a selection; without one Ctrl+C interrupts as usual
      if (e.type === "keydown") {
        navigator.clipboard.writeText(term.getSelection());
        term.clearSelection();
        e.preventDefault();
      }
      return false;
    }
    if (key === "enter" && e.shiftKey && !ctrl) {  // a new line in Claude Code's prompt (what it sets up in VS Code)
      if (e.type === "keydown") { send({t: "in", d: "\x1b\r"}); e.preventDefault(); }
      return false;
    }
    return true;
  });

  function open(run) {
    fit.fit();
    send({t: "start", cols: term.cols, rows: term.rows, run: run});
  }
  document.getElementById("term-run").addEventListener("click", function () { open(true); });
  document.getElementById("term-shell").addEventListener("click", function () { open(false); });
  kill.addEventListener("click", function () {
    if (!window.confirm("Close this terminal?\n\nClaude Code and everything else running in it ends. The plan and its " +
                       "tasks are kept: start harness again to continue.")) return;
    closing = true;
    send({t: "kill"});
  });

  var fitTimer = null;
  new ResizeObserver(function () {
    clearTimeout(fitTimer);
    fitTimer = setTimeout(function () { fit.fit(); }, 100);
  }).observe(document.getElementById("term"));

  connect();
})();
