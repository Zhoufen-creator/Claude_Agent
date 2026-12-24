/* Dashboard behaviour shared by project pages: navigation badges and board drag and drop. */
(function () {
  "use strict";
  var H = window.HARNESS || {};
  var SEEN_KEY = "harness.seenAlert:" + H.base, TERM_KEY = "harness.seenTerminal:" + H.base;

  /* ---------- toast */
  var toastTimer = null;
  function toast(msg, kind) {
    var t = document.getElementById("toast");
    if (!t) return;
    t.textContent = msg;
    t.className = kind || "";
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.hidden = true; }, 6000);
  }

  /* ---------- polling without jumps
     Every poll used to replace #live, which reset scrolled board columns and lists. A response that matches what
     is shown (apart from the "Updated hh:mm:ss" line) now only updates that line; a real change restores the
     scroll positions after the swap. */
  var UPDATED_RE = /<div class="updated">[^<]*<\/div>/;
  var lastHtml = null, saved = null;
  function scrollers(root) {
    var out = [];
    root.querySelectorAll("*").forEach(function (el) {
      if (el.scrollHeight > el.clientHeight || el.scrollWidth > el.clientWidth) out.push(el);
    });
    return out;
  }
  function scrollKey(el, root) {  // the same element across swaps: tag, class, column and position among equals
    var cls = el.getAttribute("class") || "", col = el.closest("[data-col]"), n = 0, found = -1;
    root.querySelectorAll(el.tagName).forEach(function (x) {
      if ((x.getAttribute("class") || "") !== cls) return;
      if (x === el) found = n;
      n++;
    });
    return el.tagName + "|" + cls + "|" + (col ? col.getAttribute("data-col") : "") + "|" + found;
  }
  document.body.addEventListener("htmx:beforeSwap", function (e) {
    var live = e.detail && e.detail.target;
    if (!live || live.id !== "live" || !e.detail.xhr || e.detail.xhr.status !== 200) return;
    var html = e.detail.serverResponse || "";
    var bare = html.replace(UPDATED_RE, "");
    if (lastHtml !== null && bare === lastHtml) {
      e.detail.shouldSwap = false;
      var m = html.match(UPDATED_RE), cur = live.querySelector(".updated");
      if (m && cur) cur.outerHTML = m[0];
      return;
    }
    lastHtml = bare;
    saved = {x: window.scrollX, y: window.scrollY, els: {}};
    scrollers(live).forEach(function (el) {
      if (el.scrollTop || el.scrollLeft) saved.els[scrollKey(el, live)] = [el.scrollTop, el.scrollLeft];
    });
    saved.open = Array.prototype.map.call(live.querySelectorAll("details[open]"), function (d) { return scrollKey(d, live); });
  });
  document.body.addEventListener("htmx:afterSwap", function (e) {
    var live = e.detail && e.detail.target;
    if (!live || live.id !== "live" || !saved) return;
    var s = saved;
    saved = null;
    live.querySelectorAll("details").forEach(function (d) { if (s.open.indexOf(scrollKey(d, live)) >= 0) d.open = true; });
    scrollers(live).forEach(function (el) {
      var v = s.els[scrollKey(el, live)];
      if (v) { el.scrollTop = v[0]; el.scrollLeft = v[1]; }
    });
    if (window.scrollX !== s.x || window.scrollY !== s.y) window.scrollTo(s.x, s.y);
  });

  /* ---------- all projects: card options menu (rename, edit, delete) */
  function openMenu() { return document.querySelector(".proj-menu-btn[aria-expanded='true']"); }
  function closeMenus() {
    document.querySelectorAll(".proj-menu-btn[aria-expanded='true']").forEach(function (b) {
      b.setAttribute("aria-expanded", "false");
      var list = b.parentNode.querySelector(".proj-menu-list");
      if (list) list.hidden = true;
    });
  }
  // polling would replace the card list under an open menu or a rename prompt
  document.body.addEventListener("htmx:beforeRequest", function (e) {
    if (openMenu() && e.detail && e.detail.elt && e.detail.elt.id === "live") e.preventDefault();
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeMenus(); });

  function postJSON(url, body, onRefused) {
    return fetch(url, {
      method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().then(function (j) { return {status: r.status, body: j}; });
    }).then(function (res) {
      if (res.status === 401 && res.body.login) {
        if (window.confirm(res.body.message + " Open the login page?")) window.location.href = res.body.login;
        return null;
      }
      if (!res.body.ok && onRefused) onRefused(res.body.message);
      else toast(res.body.message, res.body.ok ? "ok" : "err");
      return res.body.ok ? res.body : null;
    }).catch(function () { toast("Could not reach the dashboard server", "err"); return null; });
  }

  H.postJSON = postJSON;  // the settings page saves with it

  document.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target : null;
    if (!t) return;
    var toggle = t.closest("[data-menu]");
    if (toggle) {
      e.preventDefault();
      var wasOpen = toggle.getAttribute("aria-expanded") === "true";
      closeMenus();
      if (!wasOpen) {
        toggle.setAttribute("aria-expanded", "true");
        toggle.parentNode.querySelector(".proj-menu-list").hidden = false;
      }
      return;
    }
    var rename = t.closest("[data-rename]");
    var remove = t.closest("[data-remove]");
    if (!t.closest(".proj-menu")) { closeMenus(); return; }
    if (!rename && !remove) return;
    e.preventDefault();
    var btn = rename || remove;
    var name = btn.dataset.name;
    if (rename) {
      var next = window.prompt("New name for " + name + ":", name);
      closeMenus();
      if (next === null) return;
      next = next.trim();
      if (!next || next === name) return;
      postJSON("/projects/" + btn.dataset.rename + "/rename", {name: next}).then(function (ok) {
        if (!ok) return;
        var wrap = btn.closest(".proj-wrap");
        var label = wrap && wrap.querySelector(".proj .name");
        if (label) label.textContent = ok.name;
        if (wrap) wrap.querySelectorAll("[data-name]").forEach(function (el) { el.dataset.name = ok.name; });
      });
      return;
    }
    closeMenus();
    if (!window.confirm("Delete " + name + " from the project list?\n\nOnly the list entry goes: the folder, its " +
                        "files and its harness database stay. Running harness in that folder adds it back.")) return;
    postJSON("/projects/" + btn.dataset.remove + "/remove", {}).then(function (ok) {
      if (!ok) return;
      var wrap = btn.closest(".proj-wrap");
      if (wrap) wrap.remove();
    });
  });

  if (!H.base) return;  // the rest is for project pages

  /* ---------- owner summaries, one at a time
     The server answers summaries one by one (one model request at a time). Asking for all of them at once
     would hold every browser connection to the dashboard (about 6) until they finish, so a review's Send and
     the badge polls would wait minutes behind them. Here at most one summary request is open, and
     stopSummaries() ends it at once (the review form calls it on Send). */
  var sumQueue = Array.prototype.slice.call(document.querySelectorAll("[data-summary-src]"));
  var sumCtl = null, sumStopped = false;
  function loadSummary(el, signal) {
    return fetch(el.getAttribute("data-summary-src"), {credentials: "same-origin", signal: signal})
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) {
        if (html && el.isConnected) {
          var box = document.createElement("div");
          box.innerHTML = html;
          var fresh = box.firstElementChild;
          if (fresh) {
            var wasOpen = el.querySelector("details[open]");  // keep "Chi tiết" open if the owner opened it
            el.replaceWith(fresh);
            if (wasOpen && fresh.querySelector("details")) fresh.querySelector("details").open = true;
            fresh.dispatchEvent(new Event("harness:summary", {bubbles: true}));  // the review card shows its main line
          }
        }
      })
      .catch(function () { /* stopped, or the server is busy: the card text is still under Chi tiết */ });
  }
  function nextSummary() {
    if (sumStopped) return;
    var el = sumQueue.shift();
    if (!el) return;
    sumCtl = window.AbortController ? new AbortController() : null;
    loadSummary(el, sumCtl ? sumCtl.signal : undefined).then(function () { sumCtl = null; nextSummary(); });
  }
  H.stopSummaries = function () {
    sumStopped = true;
    if (sumCtl) sumCtl.abort();
  };
  window.addEventListener("beforeunload", H.stopSummaries);
  nextSummary();

  /* ---------- quick view: a task opens over the page; Ctrl/middle click still opens its own page */
  var peek = document.getElementById("peek"), peekCtl = null;
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("[data-peek]");
    if (!a || e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    fetch(H.base + "/p/peek/" + encodeURIComponent(a.dataset.peek), {credentials: "same-origin"})
      .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.text(); })
      .then(function (html) {
        peek.innerHTML = html;
        if (!peek.open) peek.showModal();
        var sum = peek.querySelector("[data-summary-src]");
        peekCtl = window.AbortController ? new AbortController() : null;
        if (sum) loadSummary(sum, peekCtl ? peekCtl.signal : undefined);
      })
      .catch(function () { window.location.href = a.href; });
  });
  peek.addEventListener("click", function (e) { if (e.target === peek || e.target.closest("[data-close]")) peek.close(); });
  peek.addEventListener("close", function () { if (peekCtl) peekCtl.abort(); peek.innerHTML = ""; });

  /* ---------- activity filter (on <body>, so polling does not reset it) */
  document.body.dataset.show = "all";
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-filter]");
    if (b) document.body.dataset.show = b.dataset.filter;
  });

  /* ---------- go on past a usage limit */
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest("[data-allow-usage]");
    if (!btn) return;
    btn.disabled = true;
    postJSON(H.base + "/usage/allow", {}).then(function (ok) {
      btn.disabled = false;
      var live = document.getElementById("live");
      if (ok && live && window.htmx) window.htmx.trigger(live, "refresh");
    });
  });

  /* ---------- merge or leave a finished plan; the panel shows the progress when it is polled */
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest("[data-plan-end]");
    if (!btn || (btn.dataset.ask && !window.confirm(btn.dataset.ask))) return;
    btn.disabled = true;
    postJSON(H.base + "/plan", {action: btn.dataset.planEnd, plan_id: btn.dataset.plan}).then(function (ok) {
      btn.disabled = false;
      var live = document.getElementById("live");
      if (live && window.htmx) window.htmx.trigger(live, "refresh");
      return ok;
    });
  });

  /* ---------- navigation badges */
  function setBadge(key, n, soft) {
    var b = document.querySelector('[data-badge="' + key + '"]');
    if (!b) return;
    if (n > 0) {
      b.textContent = n > 99 ? "99+" : String(n);
      b.hidden = false;
      b.classList.toggle("soft", !!soft);
    } else {
      b.hidden = true;
    }
  }
  var baseTitle = document.title;
  /* The Inbox and Approval pages carry forms, so they are not polled: when what they show changes (a new or
     answered question, a new plan revision), reload them, unless the owner is typing or ticking; then say so. */
  var watch = H.page === "inbox" ? "inbox_ids" : (H.page === "approval" ? "proposal" : null);
  var watched;  // undefined until the first badge answer
  function busyForm() {
    var main = document.querySelector("main");
    if (!main) return false;
    if (main.querySelector("dialog[open]")) return true;  // reading a task card
    var a = document.activeElement;
    if (a && main.contains(a) && /^(TEXTAREA|INPUT|SELECT)$/.test(a.tagName) && a.type !== "hidden") return true;
    return Array.prototype.some.call(main.querySelectorAll("textarea"), function (t) { return t.value.trim(); }) ||
      Array.prototype.some.call(main.querySelectorAll("input[type=checkbox]"), function (c) { return c.checked; });
  }
  function onWatched(d) {
    if (!watch) return;
    var v = JSON.stringify(d[watch] === undefined ? null : d[watch]);
    if (watched === undefined) { watched = v; return; }
    if (v === watched) return;
    if (!busyForm()) { window.location.reload(); return; }
    watched = v;
    toast(watch === "inbox_ids" ? "The questions changed: reload the page to see them (your typed answer is kept until you do)."
                                : "The plan changed: reload the page to review the new revision.", "err");
  }
  function refreshBadges() {
    fetch(H.base + "/p/badges", {credentials: "same-origin"})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        var ids = d.alert_ids || [];
        var newest = ids.length ? ids[0] : 0;
        var seen = parseInt(localStorage.getItem(SEEN_KEY) || "-1", 10);
        if (seen < 0 || H.page === "activity") {  // first visit, or looking at Activity now: all seen
          localStorage.setItem(SEEN_KEY, String(newest));
          seen = newest;
        }
        var fresh = ids.filter(function (i) { return i > seen; }).length;
        setBadge("overview", (d.overview || 0) + (d.inbox || 0));  // an open question shows as a callout on the board
        setBadge("approval", d.approval || 0);
        setBadge("activity", fresh, true);
        // the orchestrator's turn ended or a prompt is open: a dot until the owner has looked at the terminal
        var waiting = d.terminal_id || 0;
        if (H.page === "terminal") localStorage.setItem(TERM_KEY, String(waiting));
        setBadge("terminal", waiting > parseInt(localStorage.getItem(TERM_KEY) || "0", 10) ? 1 : 0, true);
        var urgent = (d.approval || 0) + (d.inbox || 0);
        document.title = (urgent ? "(" + urgent + ") " : "") + baseTitle;
        onWatched(d);
      })
      .catch(function () { /* the server may be restarting */ });
  }
  // a hidden page is not polled (only the badges are, for the count in its title): catch up when it is shown again
  document.addEventListener("visibilitychange", function () {
    var live = document.getElementById("live");
    if (!document.hidden && live && live.hasAttribute("hx-get") && window.htmx && !dragging) window.htmx.trigger(live, "refresh");
  });
  refreshBadges();
  setInterval(refreshBadges, Math.max(H.pollMs || 5000, 2000));

  /* ---------- board drag and drop */
  var dragging = null;  // {id, col, el}
  var moves = H.moves || {};

  // do not let polling replace the board under the pointer
  document.body.addEventListener("htmx:beforeRequest", function (e) {
    if (dragging && e.detail && e.detail.elt && e.detail.elt.id === "live") e.preventDefault();
  });

  function board() { return document.querySelector(".board"); }
  function clearMarks() {
    var b = board();
    if (!b) return;
    b.classList.remove("drag-on");
    b.querySelectorAll(".col").forEach(function (c) { c.classList.remove("can-drop", "no-drop", "over"); });
  }

  document.addEventListener("dragstart", function (e) {
    var card = e.target.closest && e.target.closest(".card[data-task]");
    if (!card) return;
    dragging = {id: card.dataset.task, col: card.dataset.col, status: card.dataset.status, el: card};
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", dragging.id);
    card.classList.add("dragging");
    var b = board();
    if (!b) return;
    b.classList.add("drag-on");
    var ok = moves[dragging.col] || [];
    b.querySelectorAll(".col[data-col]").forEach(function (c) {
      if (c.dataset.col === dragging.col) return;
      c.classList.add(ok.indexOf(c.dataset.col) >= 0 ? "can-drop" : "no-drop");
    });
  });

  document.addEventListener("dragend", function () {
    if (dragging && dragging.el) dragging.el.classList.remove("dragging");
    dragging = null;
    clearMarks();
  });

  document.addEventListener("dragover", function (e) {
    if (!dragging) return;
    var col = e.target.closest && e.target.closest(".col.can-drop");
    if (!col) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    board().querySelectorAll(".col.over").forEach(function (c) { if (c !== col) c.classList.remove("over"); });
    col.classList.add("over");
  });

  document.addEventListener("dragleave", function (e) {
    var col = e.target.closest && e.target.closest(".col.over");
    if (col && !col.contains(e.relatedTarget)) col.classList.remove("over");
  });

  document.addEventListener("drop", function (e) {
    if (!dragging) return;
    var col = e.target.closest && e.target.closest(".col.can-drop");
    if (!col) return;
    e.preventDefault();
    var d = dragging, to = col.dataset.col;
    if (d.col === "progress" && to === "ready") {
      var warn = d.status === "running" || d.status === "reviewing"
        ? d.id + " is " + (d.status === "running" ? "being worked on" : "in review") + ". Move it back to Ready?\n\n" +
          "Its open run is closed as interrupted and the same attempt starts again. Do this only when no subagent " +
          "is really working on it (for example a dispatch that never started)."
        : "Move " + d.id + " back to Ready? Its finished run is set aside and the same attempt starts again.";
      if (!window.confirm(warn)) return;
    }
    fetch(H.base + "/board/move", {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({task_id: d.id, to: to})
    }).then(function (r) {
      return r.json().then(function (j) { return {status: r.status, body: j}; });
    }).then(function (res) {
      if (res.status === 401 && res.body.login) {
        if (window.confirm(res.body.message + " Open the login page?")) window.location.href = res.body.login;
        return;
      }
      toast(res.body.message || (res.body.ok ? "Moved" : "Not moved"), res.body.ok ? "ok" : "err");
      if (res.body.ok) {
        var live = document.getElementById("live");
        if (live && window.htmx) window.htmx.trigger(live, "refresh");
        refreshBadges();
      }
    }).catch(function () { toast("Could not reach the dashboard server", "err"); });
  });
})();
