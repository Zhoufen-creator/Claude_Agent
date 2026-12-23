/* The Bloom look (theme.css): theme switch, the stage under the top bar (flower, mood picture, words), key charms,
   drifting petals and ice, and what happens when a task or the whole plan is done. All of it lives outside #live,
   which polling replaces.
   Motion comes in moments. Anything that moves makes the browser draw the page again for every frame of the screen (144
   times a second here), which kept two CPU cores busy. So things move for a few seconds when there is a reason (the page
   opens, the pointer comes to the stage, something changed) and then rest: html[data-rest] pauses every animation. Only
   the mood picture keeps moving. It costs what its frame rate costs: keep the clips near 12 frames a second. */
(function () {
  "use strict";
  var root = document.documentElement, H = window.HARNESS || {}, KEY = "harness.theme", MET = "harness.met";
  var DRIFTING = 10, STARS = 26, BURST = 14, RAIN = 40;
  var AWAKE_MS = 4000, STILL_PX = 192;  // how long things move; size of the still pictures (shown at 128 px at most)
  var HELLO_MS = 3200, DONE_MS = 5000, FINALE_MS = 9000;  // the hello clip runs once; how long a celebration stays
  var MAX_PETALS = 32, SVG = "http://www.w3.org/2000/svg";
  var calm = window.matchMedia("(prefers-reduced-motion: reduce)");
  var stage = document.getElementById("stage"), moods = JSON.parse(stage.dataset.moods), tall = root.dataset.stage === "tall";

  function on() { return root.dataset.theme === "bloom"; }
  function between(a, b) { return a + Math.random() * (b - a); }
  function pick(list) { return list[Math.floor(Math.random() * list.length)]; }
  function store(where, key, value) {  // storage may be off: then the choice lasts for this page only
    try { if (value === undefined) return window[where].getItem(key); window[where].setItem(key, value); } catch (e) { /* off */ }
    return null;
  }

  /* ---------- moving and resting */
  var restAt = 0, restTimer = null, resting = false;
  function wake(ms) {
    if (!on() || calm.matches) return;
    restAt = Math.max(restAt, Date.now() + (ms || AWAKE_MS));
    clearTimeout(restTimer);
    restTimer = setTimeout(rest, restAt - Date.now());
    resting = false;
    delete root.dataset.rest;
  }
  function rest() {
    resting = true;
    root.dataset.rest = "";
  }

  document.getElementById("theme-toggle").addEventListener("click", function () {
    root.dataset.theme = on() ? "plain" : "bloom";
    store("localStorage", KEY, root.dataset.theme);
    document.dispatchEvent(new Event("harness:theme"));
    wake();
    refresh();
  });

  /* ---------- behind the page: petals on the left, ice on the right, stars */
  var sky = document.getElementById("sky");
  function particle(parent, cls, style) {
    var el = document.createElement("i");
    el.className = cls;
    Object.keys(style).forEach(function (k) { el.style.setProperty(k, style[k]); });
    parent.appendChild(el);
    return el;
  }
  function drift(parent, cls, x, seconds, delay) {
    return particle(parent, cls, {left: x + "%", "--dx": between(-120, 120) + "px", "--size": between(8, 17) + "px",
                                  "animation-duration": seconds + "s", "animation-delay": delay + "s"});
  }
  for (var j = 0; j < STARS; j++) {  // first: under the moving ones, so that they need no layers of their own
    particle(sky, "star", {left: between(0, 100) + "%", top: between(0, 100) + "%", opacity: between(0.3, 1)});
  }
  for (var i = 0; i < DRIFTING; i++) {
    var ice = root.dataset.host === "right" || (root.dataset.host === "both" && i % 2), secs = between(18, 34);
    drift(sky, ice ? "ice" : "petal", root.dataset.host === "both" ? between(0, 50) + (ice ? 50 : 0) : between(0, 100), secs, -between(0, secs));
  }

  /* ---------- words */
  var HELLO = [[5, "Khuya rồi đó"], [11, "Chào buổi sáng"], [14, "Trưa rồi nè"], [18, "Chào buổi chiều"], [24, "Chào buổi tối"]];
  var QUIPS = {
    left: ["Đừng cau mày nữa, cười một cái rồi mình làm tiếp nào ♪", "Mỗi task xong là một cánh hoa dành cho bạn đó.",
           "Bông đẹp nhất là bông sắp nở, đừng bỏ dở nhé ♪", "Nhớ uống nước nha, agent cứ để mình trông.",
           "Lỗi cũng chỉ là một mặt cắt của viên pha lê thôi."],
    right: ["Mình nhớ hết từng bước bạn đã đi qua ♪", "Gợn sóng nhỏ hôm nay, câu chuyện lớn ngày mai.",
            "Chuyện cũ đều nằm ở đây, cứ lật lại khi cần.", "Viết xong trang này, mình cùng lật sang trang mới nhé ♪",
            "Hít thở một chút, thời gian vẫn đợi bạn mà."]};
  var side = root.dataset.host === "both" ? pick(["left", "right"]) : root.dataset.host;
  var quip = document.getElementById("st-quip"), hour = new Date().getHours();
  function say(who) {
    var next = pick(QUIPS[who].filter(function (q) { return q !== quip.textContent; }));
    quip.textContent = next;
    quip.className = "quip " + who;
  }
  document.getElementById("st-hello").textContent = HELLO.filter(function (h) { return hour < h[0]; })[0][1] + " ♪";
  say(side);

  /* ---------- the mood picture in the heart of the flower */
  var face = document.getElementById("face"), mood = "hello", held = null, holdTimer = null;
  var stills = {};  // picture URL -> promise of a URL with its first frame only: CSS cannot pause a picture
  function still(url) {
    if (stills[url]) return stills[url];
    var img = new Image();
    img.src = url;
    stills[url] = img.decode().then(function () {
      var c = document.createElement("canvas"), scale = Math.min(1, STILL_PX / Math.max(img.naturalWidth, img.naturalHeight));
      c.width = Math.round(img.naturalWidth * scale);
      c.height = Math.round(img.naturalHeight * scale);
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      return new Promise(function (done, fail) { c.toBlob(function (b) { if (b) done(URL.createObjectURL(b)); else fail(new Error("no still")); }); });
    });
    return stills[url];
  }
  function show(name) {
    var url = moods[name] || moods.hello || moods.working, img = face.querySelector("img");
    if (name !== face.dataset.mood) wake();
    face.dataset.mood = name;
    if (!url || !img || img.dataset.of === url) return;
    img.dataset.of = url;
    if (!calm.matches) { img.src = url; return; }
    still(url).then(function (s) { if (img.dataset.of === url) img.src = s; }).catch(function () { img.src = url; });
  }
  // running and failed cards and empty pages show stills too; the clips would never stop there
  ["working", "failed", "empty"].forEach(function (name) {
    if (moods[name]) still(moods[name]).then(function (s) { root.style.setProperty("--pic-" + name, 'url("' + s + '")'); }).catch(function () { /* no picture then */ });
  });
  function hold(name, ms) {  // for a moment instead of the current mood
    wake(ms);
    held = name;
    show(name);
    clearTimeout(holdTimer);
    holdTimer = setTimeout(function () { held = null; show(mood); }, ms);
  }

  /* ---------- the flower: one petal per task, in the order done, working, needs you, ready, waiting */
  var ORDER = ["done", "progress", "attention", "ready", "waiting"], flower = document.getElementById("flower"), drawn = "";
  function el(name, attrs) {
    var n = document.createElementNS(SVG, name);
    Object.keys(attrs).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    return n;
  }
  function kite(r0, r1, w, angle, cls) {  // a crystal: two facets that meet on the middle line
    var mid = r0 + (r1 - r0) * 0.62, g = el("g", {transform: "rotate(" + angle + ")"}), p = el("g", {"class": "petal " + cls});
    p.appendChild(el("path", {"class": "lit", d: "M0 " + -r0 + "L" + -w + " " + -mid + "L0 " + -r1 + "Z"}));
    p.appendChild(el("path", {"class": "shade", d: "M0 " + -r0 + "L" + w + " " + -mid + "L0 " + -r1 + "Z"}));
    p.appendChild(el("path", {"class": "edge", d: "M0 " + -r0 + "L" + w + " " + -mid + "L0 " + -r1 + "L" + -w + " " + -mid + "Z"}));
    p.style.setProperty("--t", Math.round(50 + 50 * Math.sin(angle * Math.PI / 180)) + "%");  // rose on the left, ice on the right
    g.appendChild(p);
    return g;
  }
  function petals(counts) {  // which state each petal shows; a long plan is drawn to scale
    var total = ORDER.reduce(function (n, k) { return n + (counts[k] || 0); }, 0), out = [], step = Math.max(1, total / MAX_PETALS), seen = 0;
    ORDER.forEach(function (k) {
      seen += counts[k] || 0;
      while (out.length < Math.round(seen / step)) out.push(k);
    });
    return out;
  }
  function draw(scene) {
    var list = petals(scene.counts), key = list.join();
    if (key === drawn && drawn) return;
    var before = drawn ? drawn.split(",") : [];
    drawn = key || "none";
    flower.textContent = "";
    for (var k = 0; k < 24; k++) flower.appendChild(kite(50, k % 2 ? 96 : 108, 4, k * 15 + 7.5, "ghost"));
    wake();
    if (!list.length) list = ["waiting", "waiting", "waiting", "waiting", "waiting", "waiting", "waiting", "waiting"];
    var w = Math.min(33, 78 * Math.PI / list.length * 0.96);  // neighbours just touch
    list.forEach(function (state, n) {
      var fresh = state === "done" && before.length && before[n] !== "done";
      flower.appendChild(kite(40, state === "done" ? 100 : state === "waiting" ? 88 : 95, w, 360 * n / list.length, "p-" + state + (fresh ? " fresh" : "")));
    });
    flower.setAttribute("aria-label", (scene.counts.done || 0) + " of " + scene.total + " tasks done");
  }

  /* ---------- celebrations */
  function pop(names, whole) {
    var box = document.createElement("div"), text = document.createElement("div"), url = moods[whole ? "plan-done" : "done"];
    box.className = whole ? "pop whole" : "pop";
    box.setAttribute("role", "status");
    if (url) {
      var pic = document.createElement("img");
      pic.src = url;
      pic.alt = "";
      box.appendChild(pic);
    }
    var head = document.createElement("strong"), sub = document.createElement("div");
    head.textContent = whole ? "Cả kế hoạch đã nở hoa!" : names.length > 1 ? names.length + " task đã xong ♪" : "Xong một task ♪";
    sub.textContent = whole ? "Cảm ơn bạn đã đi cùng tụi mình đến cuối ♪" : names.join(", ");
    text.appendChild(head);
    text.appendChild(sub);
    box.appendChild(text);
    document.querySelectorAll(".pop").forEach(function (old) { old.remove(); });
    document.body.appendChild(box);
    setTimeout(function () { box.remove(); }, whole ? FINALE_MS : DONE_MS);
  }
  function celebrate(names, whole) {
    pop(names, whole);
    hold(whole ? "plan-done" : "done", whole ? FINALE_MS : DONE_MS);
    if (!whole) return;
    stage.classList.add("finale");
    var rain = document.createElement("div");
    rain.className = "rain";
    rain.setAttribute("aria-hidden", "true");
    if (!calm.matches) for (var k = 0; k < RAIN; k++) drift(rain, k % 2 ? "ice" : "petal", between(0, 100), between(3, 6), between(0, 3));
    document.body.appendChild(rain);
    setTimeout(function () { stage.classList.remove("finale"); rain.remove(); }, FINALE_MS);
  }

  /* ---------- live data */
  var line = document.getElementById("st-line"), sub = document.getElementById("st-sub"), last = null, timer = null;
  function facts(c, total) {
    var out = [];
    if (total) out.push((c.done || 0) + "/" + total + " task đã nở hoa");
    if (c.progress) out.push(c.progress + " đang làm");
    if (c.attention) out.push(c.attention + " cần xem lại");
    return out.join(" · ");
  }
  function apply(scene) {
    line.textContent = scene.line;
    if (scene.href) line.setAttribute("href", scene.href); else line.removeAttribute("href");
    sub.textContent = facts(scene.counts, scene.total);
    draw(scene);
    mood = scene.mood;
    if (!held) show(mood);
    if (last && last.plan && last.plan === scene.plan) {
      var known = {}, fresh = [];
      last.done.forEach(function (t) { known[t.id] = true; });
      scene.done.forEach(function (t) { if (!known[t.id]) fresh.push(t.title); });
      if (fresh.length) celebrate(fresh, scene.done.length === scene.total);
    }
    last = scene;
  }
  function refresh() {
    clearTimeout(timer);
    if (!on() || document.hidden) return;  // started again by the events below
    fetch(stage.dataset.src, {credentials: "same-origin"})
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(apply)
      .catch(function () { /* the server restarts or the project has a problem: keep what is shown */ })
      .then(function () { clearTimeout(timer); timer = setTimeout(refresh, Math.max(H.pollMs || 5000, 2000)); });
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden) wake(); refresh(); });
  draw({counts: {}, total: 0});
  if (tall && moods.hello && !store("sessionStorage", MET)) {
    store("sessionStorage", MET, "1");
    hold("hello", HELLO_MS);
  }
  if (calm.matches) rest(); else wake();
  refresh();

  /* ---------- key charms: a click swings the charm, shows its next picture and another line */
  document.querySelectorAll("[data-sticker]").forEach(function (charm, n) {
    var urls = JSON.parse(charm.dataset.sticker), img = charm.querySelector("img"), at = Math.floor(Math.random() * urls.length);
    if (img && at) img.src = urls[at];  // another picture on each visit
    charm.addEventListener("click", function () {
      if (img && urls.length > 1) { at = (at + 1) % urls.length; img.src = urls[at]; }
      say(n % 2 ? "left" : "right");
      wake();
      charm.classList.add("swing");
    });
    charm.addEventListener("animationend", function (e) { if (e.target === charm) charm.classList.remove("swing"); });
  });

  /* ---------- the figures follow the pointer a little */
  stage.addEventListener("pointermove", function (e) {
    if (calm.matches) return;
    if (resting) wake();
    var r = stage.getBoundingClientRect();
    stage.style.setProperty("--px", ((e.clientX - r.left) / r.width - 0.5).toFixed(3));
    stage.style.setProperty("--py", ((e.clientY - r.top) / r.height - 0.5).toFixed(3));
  });
  stage.addEventListener("pointerleave", function () { stage.style.setProperty("--px", 0); stage.style.setProperty("--py", 0); });

  /* ---------- a burst on board cards that have just reached Done */
  var done = null;  // ids seen in the Done column; null until the board is first shown
  function burst(card) {
    var r = card.getBoundingClientRect();
    if (r.bottom < 0 || r.top > window.innerHeight) return;
    for (var k = 0; k < BURST; k++) {
      var a = (k / BURST) * 2 * Math.PI, d = between(50, 120);
      particle(document.body, k % 2 ? "burst cold" : "burst", {left: r.left + r.width / 2 + "px", top: r.top + r.height / 2 + "px",
               "--dx": Math.cos(a) * d + "px", "--dy": Math.sin(a) * d + "px"}).addEventListener("animationend", function () { this.remove(); });
    }
  }
  document.body.addEventListener("htmx:afterSwap", function (e) {
    var live = e.detail && e.detail.target;
    if (!live || live.id !== "live" || !live.querySelector(".board")) return;
    var now = {};
    live.querySelectorAll(".col.done .card").forEach(function (card) {
      var id = card.querySelector(".id").textContent;
      now[id] = true;
      if (done && !done[id] && on() && !calm.matches) burst(card);
    });
    done = now;
  });
})();
